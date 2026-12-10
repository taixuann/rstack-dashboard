#!/usr/bin/env python3
"""Parse Keithley-2400 LabVIEW measurement files and crossbar metadata (stdlib only).

Reads (never modifies) raw files under a data root (default: data/YYYY-MM-DD/)
and stores per-device junction notes/status as JSON under data/metadata/.

Usage:
  python3 dashboard/keithley_parser.py --selftest
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

LABVIEW_EXTS = {".txt", ".lvm", ".tsv", ".dat"}
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
JUNCTION_RE = re.compile(
    r"(?:^|[^a-z0-9])r(\d{1,2})[-_]?c(\d{1,2})(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
ARTIFACT_RE = re.compile(r"^(backup.*|.*\.tmp|~.*)$", re.IGNORECASE)
IGNORE_NAMES = {".DS_Store", ".gitkeep", ".intake.log"}

HEADER_DATE_RE = re.compile(r"^\s*Date[\t: ]+(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b", re.IGNORECASE)
HEADER_TIME_RE = re.compile(r"^\s*Time[\t: ]+(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?\b", re.IGNORECASE)
VOLTAGE_LIST_RE = re.compile(r"Voltage list:\s*([0-9eE.+\-;,\s]+)", re.IGNORECASE)
COMPLIANCE_RE = re.compile(r"Compliance level:\s*([0-9eE.+\-,]+)", re.IGNORECASE)

VALID_STATUSES = ("untested", "ok", "short", "open", "noisy", "forming-only")
JUNCTION_KEY_RE = re.compile(r"^r\d{1,2}-c\d{1,2}$")
MAX_READ_LINES = 300_000


def safe_device_id(device_id: str) -> str:
    """Return a filesystem-safe filename stem for a device identifier."""
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", device_id).lstrip(".")
    return safe or "device"


def _parse_num(text: str) -> float | None:
    """Parse a float, accepting comma decimals such as '0,05' when unambiguous."""
    s = text.strip()
    if not s:
        return None
    if "," in s and "." not in s and s.count(",") == 1:
        s = s.replace(",", ".")
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def fmt_si_current(val: float) -> str:
    """Format a current in amperes with SI prefix."""
    a = abs(val)
    if a == 0:
        return "0 A"
    if a >= 1e-3:
        return f"{val * 1e3:.3g} mA"
    if a >= 1e-6:
        return f"{val * 1e6:.3g} µA"
    if a >= 1e-9:
        return f"{val * 1e9:.3g} nA"
    return f"{val:.2e} A"


def fmt_si_voltage(val: float) -> str:
    """Format a voltage in volts with mV for sub-volt magnitudes."""
    if abs(val) < 1 and val != 0:
        return f"{val * 1e3:.3g} mV"
    return f"{val:.3g} V"


def summarize_voltage_sweep(vs: list[float]) -> tuple[str | None, str | None, str | None]:
    """Summarize a voltage sequence into (sweep_str, step_str, v_range)."""
    if len(vs) < 2:
        return None, None, None
    diffs = [round(vs[i + 1] - vs[i], 6) for i in range(len(vs) - 1) if abs(vs[i + 1] - vs[i]) > 1e-9]
    step = min((abs(d) for d in diffs), default=None)
    step_str = fmt_si_voltage(step) if step is not None else None

    v_min, v_max = min(vs), max(vs)
    if abs(v_min + v_max) < 1e-6 and v_max > 0:
        v_range = f"±{v_max:g} V"
    else:
        v_range = f"{v_min:g} .. {v_max:g} V"

    pts = [vs[0]]
    prev_dir = 0
    for i in range(len(vs) - 1):
        d = vs[i + 1] - vs[i]
        cur_dir = 1 if d > 1e-9 else (-1 if d < -1e-9 else 0)
        if cur_dir != 0:
            if prev_dir != 0 and cur_dir != prev_dir:
                pts.append(vs[i])
            prev_dir = cur_dir
    pts.append(vs[-1])

    clean: list[float] = []
    for p in pts:
        if not clean or abs(p - clean[-1]) > 1e-6:
            clean.append(p)
    if len(clean) > 8:
        sweep_str = v_range
    else:
        fmt_pts = [f"{p:+.2f}".rstrip("0").rstrip(".") if abs(p) > 1e-6 else "0" for p in clean]
        sweep_str = " → ".join(fmt_pts) + " V"
    return sweep_str, step_str, v_range


def parse_keithley_comment(comment_str: str) -> dict[str, str]:
    """Parse Voltage list, Compliance level, and any extra remark text from a Comment cell."""
    out = {
        "sweep": "",
        "step": "",
        "v_range": "",
        "compliance": "",
        "comment": "",
        "raw_comment": (comment_str or "").strip(),
    }
    if not out["raw_comment"]:
        return out

    raw = out["raw_comment"]
    m_v = VOLTAGE_LIST_RE.search(raw)
    if m_v:
        vs: list[float] = []
        ok = True
        for tok in m_v.group(1).strip().split(";"):
            tok = tok.strip()
            if not tok:
                continue
            num = _parse_num(tok)
            if num is None:
                ok = False
                break
            vs.append(num)
        if ok and len(vs) >= 2:
            sw, st, vr = summarize_voltage_sweep(vs)
            out["sweep"] = sw or ""
            out["step"] = st or ""
            out["v_range"] = vr or ""

    m_c = COMPLIANCE_RE.search(raw)
    if m_c:
        num = _parse_num(m_c.group(1))
        if num is not None:
            out["compliance"] = fmt_si_current(num)

    # Keep any user/extra remark after stripping structured Voltage list / Compliance clauses.
    parts = [p.strip() for p in raw.split("|")]
    extras: list[str] = []
    for part in parts:
        if not part:
            continue
        cleaned = VOLTAGE_LIST_RE.sub("", part)
        cleaned = COMPLIANCE_RE.sub("", cleaned).strip(" \t|")
        if cleaned:
            extras.append(cleaned)
    out["comment"] = " | ".join(extras)
    return out


def downsample_indices(n: int, max_pts: int = 300) -> list[int]:
    """Return at most max_pts evenly spaced indices covering [0, n - 1]."""
    if n <= 0:
        return []
    if n <= max_pts:
        return list(range(n))
    if max_pts <= 1:
        return [0]
    step = (n - 1) / (max_pts - 1)
    return [round(i * step) for i in range(max_pts)]


def extract_junction(path: Path, data_dir: Path) -> tuple[str, int | None, int | None]:
    """Match loose r<row>-c<col> in filename stem, falling back to parent subfolder name."""
    candidates = [path.stem]
    if path.parent != data_dir and not DATE_DIR_RE.match(path.parent.name):
        candidates.append(path.parent.name)
    for cand in candidates:
        m = JUNCTION_RE.search(cand)
        if m:
            r, c = int(m.group(1)), int(m.group(2))
            if r >= 1 and c >= 1:
                return "junction", r, c
    return "unassigned", None, None


def infer_device_and_folder_date(
    path: Path, data_dir: Path, header_date: str
) -> tuple[str, str]:
    """Determine (device_id, folder_date) from directory layout and header/mtime date."""
    rel = path.relative_to(data_dir)
    parts = rel.parts
    if len(parts) >= 2 and DATE_DIR_RE.match(parts[0]):
        folder_date = parts[0]
        if len(parts) >= 3:
            device_id = "/".join(parts[1:-1])
        else:
            device_id = parts[0]
        return device_id, folder_date

    if len(parts) >= 2:
        device_id = "/".join(parts[:-1])
    else:
        device_id = "default"
    return device_id, header_date


def _pick_vi_columns(header: list[str], numeric: list[bool], cols_num: list[list[float | None]]) -> tuple[int | None, int | None]:
    """Identify Voltage and Current column indices from column names or varying numeric columns."""
    num_idxs = [i for i, ok in enumerate(numeric) if ok]
    if not num_idxs:
        return None, None

    def _varies(idx: int) -> bool:
        vals = [v for v in cols_num[idx] if v is not None]
        return len(vals) > 1 and min(vals) != max(vals)

    v_idx = next((i for i in num_idxs if re.search(r"voltage|potential|\(v\)|^v$", header[i], re.I)), None)
    if v_idx is None:
        v_idx = next((i for i in num_idxs if _varies(i)), num_idxs[0])

    i_idx = next((i for i in num_idxs if i != v_idx and re.search(r"current|\(a\)|^i$", header[i], re.I)), None)
    if i_idx is None:
        i_idx = next((i for i in num_idxs if i != v_idx and _varies(i)), None)
    if i_idx is None:
        i_idx = next((i for i in num_idxs if i != v_idx), None)
    return v_idx, i_idx


def parse_keithley_file(path: Path, max_pts: int = 300) -> tuple[dict[str, Any] | None, str]:
    """Parse one Keithley-2400 LabVIEW Measurement file.

    Returns (parsed_dict, skip_reason). On success skip_reason is ''.
    """
    if path.suffix.lower() not in LABVIEW_EXTS:
        return None, f"unsupported extension ({path.suffix or 'none'})"

    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as f:
            lines = [ln.rstrip("\r\n") for _, ln in zip(range(MAX_READ_LINES), f)]
    except OSError as exc:
        return None, f"read error: {exc}"

    if not lines or not lines[0].startswith("LabVIEW Measurement"):
        return None, "not a LabVIEW Measurement file"

    ends = [i for i, ln in enumerate(lines) if ln.startswith("***End_of_Header***")]
    if not ends:
        return None, "missing ***End_of_Header***"
    last_hdr = ends[-1]

    hdr_date = ""
    hdr_time = ""
    for ln in lines[:last_hdr]:
        if not hdr_date:
            md = HEADER_DATE_RE.match(ln)
            if md:
                hdr_date = f"{int(md.group(1)):04d}-{int(md.group(2)):02d}-{int(md.group(3)):02d}"
        if not hdr_time:
            mt = HEADER_TIME_RE.match(ln)
            if mt:
                hdr_time = f"{int(mt.group(1)):02d}:{int(mt.group(2)):02d}:{int(mt.group(3)):02d}"
        if hdr_date and hdr_time:
            break

    stat = path.stat()
    mtime_dt = datetime.fromtimestamp(stat.st_mtime)
    if not hdr_date:
        hdr_date = mtime_dt.strftime("%Y-%m-%d")
    if not hdr_time:
        hdr_time = mtime_dt.strftime("%H:%M:%S")

    after = [ln for ln in lines[last_hdr + 1:] if ln.strip()]
    if not after:
        return None, "empty data section"

    delim = "\t"
    if "\t" not in after[0]:
        delim = max((";", ","), key=lambda d: after[0].count(d))
        if after[0].count(delim) == 0:
            return None, "no delimited columns after header"

    grid = [ln.split(delim) for ln in after]
    width = len(grid[0])
    grid = [(row + [""] * width)[:width] for row in grid]

    # Drop leading X_Value column when every data row leaves it blank.
    if (
        len(grid) >= 2
        and width >= 2
        and grid[0][0].strip() == "X_Value"
        and all(not row[0].strip() for row in grid[1:])
    ):
        grid = [row[1:] for row in grid]
        width -= 1

    # Drop trailing blank header column (caused by trailing delimiter) if all rows are blank there.
    if (
        len(grid) >= 2
        and width >= 2
        and not grid[0][-1].strip()
        and all(not row[-1].strip() for row in grid[1:])
    ):
        grid = [row[:-1] for row in grid]
        width -= 1

    has_header = any(_parse_num(c) is None for c in grid[0])
    header = (
        [c.strip() or f"col{i + 1}" for i, c in enumerate(grid[0])]
        if has_header
        else [f"col{i + 1}" for i in range(width)]
    )
    body = grid[1:] if has_header else grid
    if not body:
        return None, "no data rows"

    # Deduplicate identical column names cleanly so JSON series keys never collide.
    seen_names: dict[str, int] = {}
    unique_header: list[str] = []
    for name in header:
        cnt = seen_names.get(name, 0) + 1
        seen_names[name] = cnt
        unique_header.append(name if cnt == 1 else f"{name} ({cnt})")
    header = unique_header

    cols_num = [[_parse_num(row[i]) for row in body] for i in range(width)]
    numeric = [bool(col) and sum(v is not None for v in col) >= 0.9 * len(col) for col in cols_num]

    comment_col = next((i for i, h in enumerate(header) if h.strip().lower() == "comment"), None)
    raw_comment = ""
    if comment_col is not None:
        raw_comment = next((row[comment_col].strip() for row in body if row[comment_col].strip()), "")
    if not raw_comment:
        for i in range(width):
            if numeric[i]:
                continue
            hit = next(
                (
                    row[i].strip()
                    for row in body
                    if VOLTAGE_LIST_RE.search(row[i]) or COMPLIANCE_RE.search(row[i])
                ),
                "",
            )
            if hit:
                raw_comment = hit
                break

    comment_info = parse_keithley_comment(raw_comment)

    v_idx, i_idx = _pick_vi_columns(header, numeric, cols_num)
    if not comment_info["sweep"] and v_idx is not None:
        vs = [v for v in cols_num[v_idx] if v is not None]
        sw, st, vr = summarize_voltage_sweep(vs)
        comment_info["sweep"] = sw or ""
        comment_info["step"] = st or ""
        comment_info["v_range"] = vr or ""

    i_max = 0.0
    if i_idx is not None:
        abs_i = [abs(v) for v in cols_num[i_idx] if v is not None]
        if abs_i:
            i_max = float(f"{max(abs_i):.4g}")

    idxs = downsample_indices(len(body), max_pts=max_pts)
    series = {
        header[col_i]: [
            None if cols_num[col_i][row_i] is None else float(f"{cols_num[col_i][row_i]:.6g}")
            for row_i in idxs
        ]
        for col_i in range(width)
        if numeric[col_i]
    }
    ranges = {}
    for col_i in range(width):
        if not numeric[col_i]:
            continue
        vals = [v for v in cols_num[col_i] if v is not None]
        if vals:
            ranges[header[col_i]] = [min(vals), max(vals)]

    preview = {
        "header": header,
        "numeric": numeric,
        "n_rows": len(body),
        "size": stat.st_size,
        "head": body[:12],
        "series": series,
        "range": ranges,
        "iMax": i_max,
        "vRange": comment_info["v_range"],
        "sweep": comment_info["sweep"],
        "step": comment_info["step"],
        "compliance": comment_info["compliance"],
        "comment": comment_info["comment"],
        "raw_comment": comment_info["raw_comment"],
    }

    return {
        "date": hdr_date,
        "time": hdr_time,
        "size": stat.st_size,
        "i_max": i_max,
        "n_rows": len(body),
        "v_range": comment_info["v_range"],
        "sweep": comment_info["sweep"],
        "step": comment_info["step"],
        "compliance": comment_info["compliance"],
        "comment": comment_info["comment"],
        "raw_comment": comment_info["raw_comment"],
        "preview": preview,
    }, ""


def _should_skip_name(name: str) -> bool:
    return name.startswith(".") or name in IGNORE_NAMES or bool(ARTIFACT_RE.match(name))


def load_metadata(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load per-device junction metadata JSON files from <data_dir>/metadata/*.json."""
    meta_dir = data_dir / "metadata"
    out: dict[str, dict[str, Any]] = {}
    if not meta_dir.is_dir():
        return out
    for p in sorted(meta_dir.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        dev_id = str(doc.get("device") or p.stem)
        junctions = doc.get("junctions")
        if isinstance(junctions, dict):
            out[dev_id] = junctions
    return out


def validate_and_clean_junctions(junctions: Any) -> tuple[dict[str, dict[str, Any]] | None, str]:
    """Validate junction metadata map from an API request or caller.

    Returns (cleaned_dict, error_message).
    """
    if not isinstance(junctions, dict):
        return None, "bad payload: junctions must be an object"
    clean: dict[str, dict[str, Any]] = {}
    for k, v in junctions.items():
        ks = str(k)
        if not JUNCTION_KEY_RE.fullmatch(ks) or not isinstance(v, dict):
            return None, f"bad junction {k!r}"
        st = v.get("status", "untested")
        fl = v.get("flags", [])
        if st not in VALID_STATUSES:
            return None, f"invalid status {st!r} for {ks}"
        if not isinstance(fl, list) or not all(isinstance(x, str) and len(x) < 60 for x in fl):
            return None, f"invalid flags for {ks}"
        note = str(v.get("note", ""))[:2000]
        if st != "untested" or fl or note:
            clean[ks] = {"status": st, "flags": fl, "note": note}
    return clean, ""


def save_device_metadata(data_dir: Path, device_id: str, junctions: Any) -> tuple[Path | None, str]:
    """Validate and write <data_dir>/metadata/<safe_device_id>.json."""
    if not device_id or len(device_id) > 120 or ".." in Path(device_id).parts:
        return None, "bad device id"
    clean, err = validate_and_clean_junctions(junctions)
    if err or clean is None:
        return None, err

    meta_dir = data_dir / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    safe_name = safe_device_id(device_id)
    out_path = (meta_dir / f"{safe_name}.json").resolve()
    if meta_dir.resolve() not in out_path.parents:
        return None, "invalid metadata path"

    payload = {
        "device": device_id,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "junctions": clean,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path, ""


def _walk_data_files(data_dir: Path) -> list[Path]:
    """Walk data_dir recursively, skipping metadata/, hidden entries, and temp/backup artifacts."""
    if not data_dir.is_dir():
        return []
    found: list[Path] = []
    root = data_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(root)
        # Prune metadata/ at top level and hidden/backup/temp directories everywhere.
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _should_skip_name(d) and not (rel_dir == Path(".") and d == "metadata")
        )
        for fname in sorted(filenames):
            if _should_skip_name(fname):
                continue
            found.append(cur / fname)
    found.sort(key=lambda p: p.relative_to(root).as_posix())
    return found


def scan_data(data_dir: Path, max_pts: int = 300) -> dict[str, Any]:
    """Scan data_dir for Keithley-2400 LabVIEW files, device groups, and junction metadata."""
    data_dir = Path(data_dir).resolve()
    metadata = load_metadata(data_dir)
    records: list[dict[str, Any]] = []
    previews: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, str]] = []

    for fpath in _walk_data_files(data_dir):
        rel = fpath.relative_to(data_dir).as_posix()
        parsed, reason = parse_keithley_file(fpath, max_pts=max_pts)
        if parsed is None:
            skipped.append({"name": fpath.name, "path": rel, "reason": reason})
            continue

        device_id, folder_date = infer_device_and_folder_date(fpath, data_dir, parsed["date"])
        scope, row, col = extract_junction(fpath, data_dir)
        bundle_key = safe_device_id(folder_date or "misc")

        rec = {
            "path": rel,
            "name": fpath.name,
            "device_id": device_id,
            "scope": scope,
            "row": row,
            "col": col,
            "folder_date": folder_date,
            "date": parsed["date"],
            "time": parsed["time"],
            "bundle_key": bundle_key,
            "v_range": parsed["v_range"],
            "sweep": parsed["sweep"],
            "step": parsed["step"],
            "compliance": parsed["compliance"],
            "i_max": parsed["i_max"],
            "n_rows": parsed["n_rows"],
            "comment": parsed["comment"],
            "raw_comment": parsed["raw_comment"],
            "size": parsed["size"],
        }
        records.append(rec)
        previews[rel] = parsed["preview"]

    devices_map: dict[str, dict[str, Any]] = {}
    dates_map: dict[str, dict[str, Any]] = {}

    for rec in records:
        dk = rec["device_id"]
        if dk not in devices_map:
            devices_map[dk] = {
                "id": dk,
                "name": dk,
                "rows": 6,
                "cols": 6,
                "dates": set(),
                "file_count": 0,
                "junction_count": 0,
                "unassigned_count": 0,
                "cells": defaultdict(int),
                "cell_first_ts": {},
                "stages": {},
            }
        dev = devices_map[dk]
        dev["dates"].add(rec["folder_date"])
        dev["file_count"] += 1
        st_key = (rec["folder_date"], rec["scope"])
        dev["stages"][st_key] = dev["stages"].get(st_key, 0) + 1
        ts = f"{rec['date']} {rec['time']}"
        if rec["scope"] == "junction" and rec["row"] is not None and rec["col"] is not None:
            dev["junction_count"] += 1
            dev["rows"] = max(dev["rows"], rec["row"])
            dev["cols"] = max(dev["cols"], rec["col"])
            ck = f"r{rec['row']}-c{rec['col']}"
            dev["cells"][ck] += 1
            if ck not in dev["cell_first_ts"] or ts < dev["cell_first_ts"][ck]:
                dev["cell_first_ts"][ck] = ts
        else:
            dev["unassigned_count"] += 1

        fd = rec["folder_date"]
        if fd not in dates_map:
            dates_map[fd] = {"date": fd, "file_count": 0, "devices": set()}
        dates_map[fd]["file_count"] += 1
        dates_map[fd]["devices"].add(dk)

    devices: list[dict[str, Any]] = []
    for dk in sorted(devices_map):
        d = devices_map[dk]
        ordered_cells = [
            k for k, _ in sorted(d["cell_first_ts"].items(), key=lambda kv: (kv[1], kv[0]))
        ]
        devices.append({
            "id": d["id"],
            "name": d["name"],
            "rows": d["rows"],
            "cols": d["cols"],
            "dates": sorted(d["dates"]),
            "file_count": d["file_count"],
            "junction_count": d["junction_count"],
            "unassigned_count": d["unassigned_count"],
            "cells": dict(d["cells"]),
            "cell_order": {k: i + 1 for i, k in enumerate(ordered_cells)},
            "stages": [
                {"date": k[0], "scope": k[1], "count": v}
                for k, v in sorted(d["stages"].items())
            ],
        })

    dates = [
        {"date": fd, "file_count": info["file_count"], "devices": sorted(info["devices"])}
        for fd, info in sorted(dates_map.items(), reverse=True)
    ]

    return {
        "devices": devices,
        "records": records,
        "previews": previews,
        "metadata": metadata,
        "dates": dates,
        "skipped": skipped,
    }


def selftest() -> None:
    """Exercise LabVIEW parsing, junction matching, folder grouping, and JSON metadata."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "data"
        d_day = root / "2026-12-10"
        d_sub = d_day / "SampleA"
        d_nested = d_day / "Lot1" / "ChipB"
        d_nodate = root / "BenchRun"
        d_parent_junc = d_day / "SampleC" / "r4_c5"
        for p in (d_day, d_sub, d_nested, d_nodate, d_parent_junc, root / "metadata"):
            p.mkdir(parents=True, exist_ok=True)

        # Should be skipped during walk
        (root / "metadata" / "ignored.json").write_text('{"device":"x","junctions":{}}', encoding="utf-8")
        (d_day / ".DS_Store").write_bytes(b"junk")
        (d_day / "backup_old.txt").write_text("LabVIEW Measurement\n", encoding="utf-8")
        (d_day / "scratch.tmp").write_text("LabVIEW Measurement\n", encoding="utf-8")
        (d_day / "~temp.txt").write_text("LabVIEW Measurement\n", encoding="utf-8")
        (d_day / "notes.txt").write_text("Plain text note without LabVIEW header\n", encoding="utf-8")

        # 1. Multi-block header > 60 lines, ragged Comment column, Date/Time normalization
        long_pad = "\n".join(f"Meta_{i}\tval_{i}" for i in range(65))
        f1 = d_sub / "sample_R2-C3_sweep.txt"
        f1.write_text(
            "LabVIEW Measurement\n"
            "Date\t2026/12/10\n"
            "Time\t09:15:30.456\n"
            f"{long_pad}\n"
            "***End_of_Header***\n"
            "Channels\t3\n"
            "***End_of_Header***\n"
            "X_Value\tUntitled\tUntitled 1\tUntitled 2\tComment\n"
            "\t0.00\t1e-9\t0\tVoltage list: 0.00;0.05;1.00;0.00;-1.00;0.00 | Compliance level: 0.000100 | post-anneal\n"
            "\t0.05\t2.5e-6\t1\n"
            "\t1.00\t5.0e-5\t2\n",
            encoding="utf-8",
        )

        # 2. Comma decimals, > 300 rows for downsampling, loose r01-c06, missing header Date/Time
        rows_400 = "\n".join(f"\t{i * 0.0025:.4f}".replace(".", ",") + f"\t{(i + 1) * 1e-7:.3e}".replace(".", ",") for i in range(400))
        f2 = d_nested / "run_r01-c06_test.lvm"
        f2.write_text(
            "LabVIEW Measurement\n"
            "***End_of_Header***\n"
            "X_Value\tVoltage (V)\tCurrent (A)\tComment\n"
            f"{rows_400}\n",
            encoding="utf-8",
        )

        # 3. Direct in data/YYYY-MM-DD/ with sample_r3c2_01
        f3 = d_day / "sample_r3c2_01.txt"
        f3.write_text(
            "LabVIEW Measurement\n"
            "Date\t2026-12-10\n"
            "Time\t14:05:09\n"
            "***End_of_Header***\n"
            "X_Value\tV\tI\n"
            "\t0\t1e-8\n"
            "\t0.5\t3e-6\n",
            encoding="utf-8",
        )

        # 4. Direct in data/ (unassigned, device = default) and non-date subfolder
        f4 = root / "quick_check.txt"
        f4.write_text(
            "LabVIEW Measurement\n"
            "Date\t2026/12/09\n"
            "Time\t11:22:33\n"
            "***End_of_Header***\n"
            "X_Value\tV\tI\n"
            "1\t0.1\t1e-5\n"
            "2\t0.2\t2e-5\n",
            encoding="utf-8",
        )

        # 5. Junction only in parent subfolder name, with >6 row/col expansion check (r4_c5 stays 6x6; r8-c2 expands)
        f5 = d_parent_junc / "sweep.txt"
        f5.write_text(
            "LabVIEW Measurement\n"
            "***End_of_Header***\n"
            "X_Value\tV\tI\n"
            "\t0\t1e-7\n"
            "\t1\t1e-4\n",
            encoding="utf-8",
        )
        f6 = d_nodate / "device_r8c2.txt"
        f6.write_text(
            "LabVIEW Measurement\n"
            "Date\t2026/12/08\n"
            "***End_of_Header***\n"
            "X_Value\tV\tI\n"
            "\t0\t1e-8\n"
            "\t0.5\t2e-6\n",
            encoding="utf-8",
        )

        saved_path, err = save_device_metadata(
            root,
            "SampleA",
            {
                "r2-c3": {"status": "ok", "flags": ["forming"], "note": "clean HRS/LRS"},
                "r1-c1": {"status": "untested", "flags": [], "note": ""},
            },
        )
        assert err == "" and saved_path is not None and saved_path.suffix == ".json"
        saved_nested, err2 = save_device_metadata(
            root,
            "Lot1/ChipB",
            {"r1-c6": {"status": "noisy", "flags": [], "note": "rt-noise"}},
        )
        assert err2 == "" and saved_nested is not None

        res = scan_data(root)
        by_name = {r["name"]: r for r in res["records"]}
        assert set(by_name) == {
            "sample_R2-C3_sweep.txt",
            "run_r01-c06_test.lvm",
            "sample_r3c2_01.txt",
            "quick_check.txt",
            "sweep.txt",
            "device_r8c2.txt",
        }, set(by_name)
        assert [s["name"] for s in res["skipped"]] == ["notes.txt"], res["skipped"]

        r1 = by_name["sample_R2-C3_sweep.txt"]
        assert r1["device_id"] == "SampleA"
        assert r1["folder_date"] == "2026-12-10"
        assert r1["date"] == "2026-12-10" and r1["time"] == "09:15:30"
        assert r1["scope"] == "junction" and r1["row"] == 2 and r1["col"] == 3
        assert r1["v_range"] == "±1 V"
        assert r1["compliance"] == "100 µA"
        assert r1["comment"] == "post-anneal"
        assert r1["i_max"] == 5e-5
        assert res["previews"][r1["path"]]["header"][0] == "Untitled"  # X_Value dropped

        r2 = by_name["run_r01-c06_test.lvm"]
        assert r2["device_id"] == "Lot1/ChipB"
        assert r2["row"] == 1 and r2["col"] == 6
        assert r2["n_rows"] == 400
        assert len(res["previews"][r2["path"]]["series"]["Voltage (V)"]) == 300
        assert len(res["previews"][r2["path"]]["head"]) == 12

        r3 = by_name["sample_r3c2_01.txt"]
        assert r3["device_id"] == "2026-12-10"
        assert r3["row"] == 3 and r3["col"] == 2

        r4 = by_name["quick_check.txt"]
        assert r4["device_id"] == "default"
        assert r4["folder_date"] == "2026-12-09"
        assert r4["scope"] == "unassigned" and r4["row"] is None
        assert res["previews"][r4["path"]]["header"][0] == "X_Value"  # non-empty X_Value kept

        r5 = by_name["sweep.txt"]
        assert r5["device_id"] == "SampleC/r4_c5"
        assert r5["scope"] == "junction" and r5["row"] == 4 and r5["col"] == 5

        devs = {d["id"]: d for d in res["devices"]}
        assert devs["SampleA"]["rows"] == 6 and devs["SampleA"]["cols"] == 6
        assert devs["BenchRun"]["rows"] == 8 and devs["BenchRun"]["cols"] == 6
        assert res["metadata"]["SampleA"]["r2-c3"]["status"] == "ok"
        assert "r1-c1" not in res["metadata"]["SampleA"]
        assert res["metadata"]["Lot1/ChipB"]["r1-c6"]["status"] == "noisy"

    print("keithley_parser selftest passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    else:
        sys.exit("Run dashboard/build_dashboard.py to build or serve the dashboard, or pass --selftest.")
