#!/bin/bash
set -e
cd "$(dirname "$0")"
python3 -m pip install -r requirements.txt
python3 cobrasnake_matcher.py --refs references --from-year 2004 --to-year 2014 --top 75 --discover-pages
echo
echo "Finished. Open cobrasnake_results/top_matches.html"
