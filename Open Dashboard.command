#!/bin/bash
cd "$(dirname "$0")"
python3 dashboard/build_dashboard.py --intake --serve --open
