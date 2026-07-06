#!/bin/bash
set -e
cd "$(dirname "$0")"
python3 -m pip install -r requirements.txt
python3 live_cobrasnake_matcher.py --refs references --top 75
echo
echo "Finished. Open cobrasnake_live_results/top_matches.html"
