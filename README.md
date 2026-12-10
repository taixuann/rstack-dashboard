# rstack-dashboard (Keithley-2400)

Standalone, read-only dashboard for browsing Keithley-2400 LabVIEW `.txt` measurement files on a 6×6 crossbar map with I–V curve overlays and per-junction notes. Runs on Python 3 stdlib with no external packages.

## Folder layout

```
rstack-dashboard/
├── data/
│   ├── 2026-12-10/              # drop measurement folders by YYYY-MM-DD
│   │   ├── sweep_r1-c2.txt      # loose filename, grouped under 2026-12-10
│   │   └── SampleA/             # optional per-sample subfolder -> device "SampleA"
│   │       └── test_r2-c3.txt
│   └── metadata/                # saved junction status, flags, and notes (JSON)
└── dashboard/
    ├── keithley_parser.py       # Keithley-2400 LabVIEW parser and folder scanner
    ├── intake.py                # idempotent raw-intake filename standardizer
    ├── build_dashboard.py       # static builder and local HTTP server
    ├── template.html            # dashboard UI template
    ├── index.html               # generated output (gitignored)
    └── assets/preview/          # generated I–V preview bundles (gitignored)
```

## Quick start

1. Copy your Keithley-2400 `.txt` files into `data/` or `data/YYYY-MM-DD/` (or `data/YYYY-MM-DD/<sample>/`).
2. Double-click `Open Dashboard.command` on macOS (or `open_dashboard.bat` on Windows), or run from the terminal:

```bash
python3 dashboard/build_dashboard.py --intake --serve --open
```

To build a static HTML bundle without starting a server (can be zipped and shared):

```bash
python3 dashboard/build_dashboard.py
```

Options: `--data DIR`, `--out PATH`, `--intake`, `--serve`, `--port 8785`, `--open`.

In live server mode, the top bar also includes an **Intake & Refresh** button that standardizes newly dropped raw files (`YYYYMMDD-HHMMSS_<name>_[r<row>-c<col>]_NNN.ext`), logs renames to `data/.intake.log`, and reloads the dashboard.

## How files are parsed

No custom filename grammar is required:

- **Date & Time**: Read from the LabVIEW header (`Date` and `Time` lines before `***End_of_Header***`), falling back to file modification time if absent.
- **Sweep & Compliance**: Extracted from the `Comment` column (`Voltage list:` and `Compliance level:`), plus any extra free-text comment.
- **Crossbar Junction**: Detected anywhere in the filename (or parent subfolder) via case-insensitive `r<row>-c<col>` (`r1-c2`, `R2-C3`, `r1_c4`, `r3c2`). Files without a match remain visible under **Unassigned**.
- **Grid Size**: Defaults to **6×6** and expands automatically if higher row/column indices appear.
- **Read-only Raw Data**: Raw measurement files are never modified. Junction statuses (`untested`, `ok`, `short`, `open`, `noisy`, `forming-only`), flags, and notes save to `data/metadata/<device>.json` when served, or download as JSON in static mode.

## Self-tests

```bash
python3 dashboard/intake.py --selftest
python3 dashboard/keithley_parser.py --selftest
python3 dashboard/build_dashboard.py --selftest
```
