#!/usr/bin/env python3
"""Idempotent Keithley-2400 raw-intake renamer (stdlib only).

Renames raw LabVIEW measurement files under a data directory into:
  YYYYMMDD-HHMMSS_<clean_stem>_[r<row>-c<col>]_NNN.ext
(or without _[r<row>-c<col>] when no junction token is found, and without
_<clean_stem> if the stem is empty after stripping the junction token).

Usage:
  python3 dashboard/intake.py [--data DIR] [--dry-run]
  python3 dashboard/intake.py --selftest
"""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import keithley_parser  # noqa: E402

INGESTED_RE = re.compile(r"^\d{8}-\d{6}_")


def _clean_stem(stem: str) -> str:
    """Strip any matched junction token and collapse extra separators."""
    cleaned = keithley_parser.JUNCTION_RE.sub("_", stem)
    cleaned = re.sub(r"[\s_]+", "_", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned)
    cleaned = re.sub(r"_-|-_", "_", cleaned)
    return cleaned.strip("_- ")


def _format_target_name(
    date_str: str,
    time_str: str,
    clean_stem: str,
    row: int | None,
    col: int | None,
    seq: int,
    ext: str,
) -> str:
    """Build the standardized filename for a given sequence number."""
    ts_prefix = f"{date_str.replace('-', '')}-{time_str.replace(':', '')}"
    parts = [ts_prefix]
    if clean_stem:
        parts.append(clean_stem)
    if row is not None and col is not None:
        parts.append(f"[r{row}-c{col}]")
    parts.append(f"{seq:03d}")
    return "_".join(parts) + ext


def run_intake(data_dir: Path, dry_run: bool = False) -> dict[str, Any]:
    """Scan data_dir for un-ingested Keithley-2400 files and standardize their names."""
    root = Path(data_dir).resolve()
    items: list[dict[str, str]] = []
    skipped = 0
    reserved: set[Path] = set()
    log_entries: list[str] = []

    for fpath in keithley_parser._walk_data_files(root):
        if INGESTED_RE.match(fpath.name):
            skipped += 1
            continue

        parsed, _ = keithley_parser.parse_keithley_file(fpath, max_pts=1)
        if parsed is None:
            skipped += 1
            continue

        date_str = parsed["date"]
        time_str = parsed["time"]
        scope, row, col = keithley_parser.extract_junction(fpath, root)
        if scope != "junction":
            row, col = None, None

        stem_clean = _clean_stem(fpath.stem)
        dest_dir = root / date_str if fpath.parent.resolve() == root else fpath.parent

        seq = 1
        while True:
            target_name = _format_target_name(
                date_str, time_str, stem_clean, row, col, seq, fpath.suffix
            )
            dest_path = dest_dir / target_name
            if not dest_path.exists() and dest_path not in reserved:
                break
            seq += 1

        reserved.add(dest_path)
        old_rel = fpath.relative_to(root).as_posix()
        new_rel = dest_path.relative_to(root).as_posix()

        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            fpath.rename(dest_path)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log_entries.append(f"{now_str}\t{old_rel} -> {new_rel}\n")

        items.append({"old": old_rel, "new": new_rel})

    if not dry_run and log_entries:
        log_path = root / ".intake.log"
        with log_path.open("a", encoding="utf-8") as lf:
            lf.writelines(log_entries)

    return {"renamed": len(items), "skipped": skipped, "items": items}


def selftest() -> None:
    """Verify intake renaming, folder placement, collisions, idempotence, and logging."""
    def _labview(date_line: str = "2026/12/10", time_line: str = "09:15:30") -> str:
        return (
            "LabVIEW Measurement\n"
            f"Date\t{date_line}\n"
            f"Time\t{time_line}\n"
            "***End_of_Header***\n"
            "X_Value\tV\tI\n"
            "\t0.0\t1e-9\n"
            "\t0.5\t2e-5\n"
        )

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "data"
        root.mkdir(parents=True)

        # 1. Fresh file in data/ root -> moved to data/YYYY-MM-DD/
        (root / "fresh_r1-c2.txt").write_text(_labview("2026/12/10", "08:00:00"), encoding="utf-8")

        # 2. File in data/2026-12-10/SampleA/ -> renamed in place
        sub = root / "2026-12-10" / "SampleA"
        sub.mkdir(parents=True)
        (sub / "sweep_r2-c3.txt").write_text(_labview("2026/12/10", "09:30:00"), encoding="utf-8")

        # 3. Collision: two files with same timestamp & name -> _001 and _002
        col_dir = root / "2026-12-10" / "SampleB"
        col_dir.mkdir(parents=True)
        (col_dir / "dup.txt").write_text(_labview("2026/12/10", "10:00:00"), encoding="utf-8")
        # Use two different source names that clean to the same stem (e.g. empty stem with same junction)
        (col_dir / "r3-c4.txt").write_text(_labview("2026/12/10", "10:00:00"), encoding="utf-8")
        (col_dir / "r3_c4.txt").write_text(_labview("2026/12/10", "10:00:00"), encoding="utf-8")

        # 4. Non-LabVIEW .txt file -> left untouched
        notes = root / "2026-12-10" / "notes.txt"
        notes.write_text("plain text note\n", encoding="utf-8")

        res1 = run_intake(root)
        assert res1["renamed"] == 5, res1
        assert (root / "2026-12-10" / "20261210-080000_fresh_[r1-c2]_001.txt").is_file()
        assert (sub / "20261210-093000_sweep_[r2-c3]_001.txt").is_file()
        assert (col_dir / "20261210-100000_dup_001.txt").is_file()
        assert (col_dir / "20261210-100000_[r3-c4]_001.txt").is_file()
        assert (col_dir / "20261210-100000_[r3-c4]_002.txt").is_file()
        assert notes.is_file() and notes.read_text(encoding="utf-8") == "plain text note\n"

        # 5. Second run -> strictly idempotent
        res2 = run_intake(root)
        assert res2["renamed"] == 0, res2

        # 6. .intake.log records the renames
        log_text = (root / ".intake.log").read_text(encoding="utf-8")
        assert "fresh_r1-c2.txt -> 2026-12-10/20261210-080000_fresh_[r1-c2]_001.txt" in log_text
        assert "2026-12-10/SampleA/sweep_r2-c3.txt -> 2026-12-10/SampleA/20261210-093000_sweep_[r2-c3]_001.txt" in log_text

    print("intake selftest passed")


def main() -> None:
    if sys.argv[1:] == ["--selftest"]:
        selftest()
        return

    ap = argparse.ArgumentParser(description="Standardize Keithley-2400 raw filenames in data_dir.")
    ap.add_argument(
        "--data",
        default=str(REPO_ROOT / "data"),
        help="Root data directory (default: ../data)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Preview renames without modifying files")
    args = ap.parse_args()

    res = run_intake(Path(args.data), dry_run=args.dry_run)
    for item in res["items"]:
        prefix = "[dry-run] " if args.dry_run else ""
        print(f"{prefix}{item['old']} -> {item['new']}")
    print(f"renamed={res['renamed']} skipped={res['skipped']}")


if __name__ == "__main__":
    main()
