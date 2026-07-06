# Cobrasnake Image Matcher

The four cropped images from this conversation are already included in the
`references` folder.

## Start here: current live Cobrasnake website only

This first pass searches the current pages and images on
`thecobrasnake.com`, including images served through the site's CDN.

```bash
cd ~/Downloads/cobrasnake_matcher
bash run_live_first.sh
```

When it finishes, open:

```text
cobrasnake_live_results/top_matches.html
```

### What it downloads

The live scan does not permanently save every website image. It requests a
medium-size version, compares it in memory, and discards it. Only images that
look like plausible matches are saved in the results folder.

The script still has to transfer each candidate image once in order to compare
it visually. The current live site should be a much smaller and faster first
pass than the complete Wayback archive.

## Run the full live scan on GitHub Actions

The repository includes a workflow at:

```text
.github/workflows/cobrasnake-live.yml
```

To run it without heating up your laptop:

1. Open the repository on GitHub.
2. Click **Actions**.
3. Choose **Cobrasnake live matcher**.
4. Click **Run workflow**.
5. Keep the defaults unless you want a smaller test run:
   - `chunk_size`: `5000`
   - `page_limit`: `0`
   - `workers`: `2`
   - `delay`: `0.5`

The workflow has three stages:

- `discover`: crawls the live site once and uploads `live_candidates.jsonl`.
  Candidate URLs are appended as they are found, so a discovery timeout can
  still leave a partial candidate list artifact.
- `scan`: splits that candidate list into 30 offset-based chunks.
- `combine`: merges completed chunk logs into one final result folder.

The default 30 chunks at 5,000 images each cover up to 150,000 discovered
images.

Each scan chunk writes every completed comparison immediately to
`scan_log.jsonl`. If a chunk fails or times out, the uploaded artifact still
contains the completed work from that chunk. Re-running the same command with
the same output folder and `scan_log.jsonl` skips images already processed.
A brand-new GitHub Actions run starts on fresh runners, so it does not
automatically resume from a previous run unless those prior chunk artifacts are
downloaded/restored into the same output paths.

When the workflow finishes, download the artifact named:

```text
cobrasnake-live-combined
```

Open this file from the downloaded artifact:

```text
top_matches.html
```

The combined artifact also includes:

- `matches.csv`: the top ranked successful matches.
- `errors.csv`: failed downloads or image decodes.

Chunk artifacts are also uploaded as `chunk-results-*`. These are useful if a
full run is interrupted before the combined artifact is produced. GitHub keeps
the workflow artifacts for 30 days.

## Use the archive only if the live scan fails

Fast Wayback image-index scan:

```bash
cd ~/Downloads/cobrasnake_matcher
bash run_fast.sh
```

Deeper Wayback gallery/CDN scan:

```bash
cd ~/Downloads/cobrasnake_matcher
bash run_deep.sh
```

The archive scripts also process images one at a time. They do not retain all
of them, but they may transfer thousands of archived candidates.

## Quick limited test

Scan at most 100 live pages and compare at most 1,000 images:

```bash
python3 live_cobrasnake_matcher.py \
  --refs references \
  --page-limit 100 \
  --max-images 1000 \
  --workers 1 \
  --delay 0.75
```

## Reading the results

The strongest signal is **Geometric inliers**:

- 25 or more: very strong candidate
- 15–24: strong candidate
- 8–14: worth closely checking
- below 8: usually weak unless the source is very small or compressed

The matcher does not identify anyone. It looks for the same underlying
photograph despite cropping, blurred borders, resizing, and compression.
