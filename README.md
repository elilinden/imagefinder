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
  --max-images 1000
```

## Reading the results

The strongest signal is **Geometric inliers**:

- 25 or more: very strong candidate
- 15–24: strong candidate
- 8–14: worth closely checking
- below 8: usually weak unless the source is very small or compressed

The matcher does not identify anyone. It looks for the same underlying
photograph despite cropping, blurred borders, resizing, and compression.
