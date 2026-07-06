#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import shutil
from pathlib import Path

from live_cobrasnake_matcher import LiveResult, write_outputs


def read_results(root: Path, output_dir: Path) -> list[LiveResult]:
    results: list[LiveResult] = []
    seen: set[str] = set()

    log_paths = sorted(root.glob("**/scan_log.jsonl"))
    if not log_paths:
        log_paths = sorted(root.glob("**/matches.csv"))

    for path in log_paths:
        chunk_dir = path.parent
        with path.open(newline="", encoding="utf-8") as handle:
            if path.suffix == ".csv":
                rows = csv.DictReader(handle)
            else:
                rows = (json.loads(line) for line in handle if line.strip())
            for row in rows:
                image_url = row.get("image_url", "")
                if not image_url or image_url in seen:
                    continue
                seen.add(image_url)

                local_image = row.get("local_image", "")
                if local_image:
                    source = chunk_dir / local_image
                    target = output_dir / local_image
                    if source.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, target)
                    else:
                        local_image = ""

                results.append(
                    LiveResult(
                        score=float(row.get("score") or 0),
                        inliers=int(row.get("inliers") or 0),
                        good_matches=int(row.get("good_matches") or 0),
                        method=row.get("method", ""),
                        image_url=image_url,
                        fetch_url=row.get("fetch_url", ""),
                        source_page=row.get("source_page", ""),
                        width=int(row.get("width") or 0),
                        height=int(row.get("height") or 0),
                        local_image=local_image,
                        error=row.get("error", ""),
                        attempt_count=int(row.get("attempt_count") or 0),
                        http_status=int(row.get("http_status") or 0),
                    )
                )

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Combine live Cobrasnake matcher chunk outputs."
    )
    parser.add_argument("--input", default="downloaded-chunks")
    parser.add_argument("--output", default="cobrasnake_live_combined")
    parser.add_argument("--top", type=int, default=75)
    args = parser.parse_args()

    input_dir = Path(args.input).expanduser().resolve()
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    results = read_results(input_dir, output_dir)
    write_outputs(results, output_dir, args.top)
    print(f"Combined {len(results):,} results into {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
