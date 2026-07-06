#!/usr/bin/env python3
"""
Cobrasnake Image Matcher

Automatically searches archived images from thecobrasnake.com and ranks them
against one or more cropped reference images using local-feature matching
(SIFT/ORB). This is designed to survive cropping, resizing, blurred borders,
and moderate compression.

Typical usage:
    python3 cobrasnake_matcher.py \
      --refs "/Users/you/Desktop/cobrasnake_refs" \
      --from-year 2004 \
      --to-year 2014 \
      --top 75

For a deeper second pass that discovers images embedded in archived HTML pages:
    python3 cobrasnake_matcher.py \
      --refs "/Users/you/Desktop/cobrasnake_refs" \
      --from-year 2004 \
      --to-year 2014 \
      --top 75 \
      --discover-pages

The script saves:
  - matches.csv
  - top_matches.html
  - candidate thumbnails
  - a resumable scan log
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import cv2
import numpy as np
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from tqdm import tqdm

from matcher_http import (
    RateLimiter,
    RequestError,
    get_thread_session,
    request_with_retry,
)

CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
WAYBACK_RAW = "https://web.archive.org/web/{timestamp}id_/{url}"
DEFAULT_DOMAIN = "thecobrasnake.com"
IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|bmp|tiff?)(?:$|[?#])", re.I)
IMG_ATTRS = ("src", "data-src", "data-image", "data-original", "data-lazy-src", "data-url")
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 Chrome/150 Safari/537.36 "
    "CobrasnakeMatcher/1.0"
)
THREAD_LOCAL = threading.local()


@dataclass
class Candidate:
    timestamp: str
    original: str
    source_page: str = ""
    mime: str = ""
    digest: str = ""
    length: int = 0

    @property
    def archive_url(self) -> str:
        return WAYBACK_RAW.format(timestamp=self.timestamp, url=self.original)


@dataclass
class MatchResult:
    score: float
    inliers: int
    good_matches: int
    method: str
    timestamp: str
    original: str
    archive_url: str
    source_page: str
    width: int
    height: int
    error: str = ""
    attempt_count: int = 0
    http_status: int = 0


def cdx_query(
    session: requests.Session,
    *,
    domain: str,
    from_year: int,
    to_year: int,
    mimetype_filter: str,
    collapse: str,
    limit: int,
    page_size: int,
    limiter: RateLimiter,
) -> tuple[list[dict], int]:
    fields = ["timestamp", "original", "mimetype", "statuscode", "digest", "length"]
    base_params = [
        ("url", domain),
        ("matchType", "domain"),
        ("output", "txt"),
        ("fl", ",".join(fields)),
        ("filter", "statuscode:200"),
        ("filter", f"mimetype:{mimetype_filter}"),
        ("collapse", collapse),
        ("from", str(from_year)),
        ("to", str(to_year)),
        ("limit", str(max(1, page_size))),
        ("showResumeKey", "true"),
    ]
    rows: list[dict] = []
    resume_key = ""
    pages = 0

    while True:
        params = list(base_params)
        if resume_key:
            params.append(("resumeKey", resume_key))
        response = request_with_retry(session, CDX_ENDPOINT, params=params, limiter=limiter)
        pages += 1

        next_resume_key = ""
        page_rows = 0
        for line in response.text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(" ", len(fields) - 1)
            if len(parts) == len(fields) and parts[0].isdigit():
                rows.append(dict(zip(fields, parts)))
                page_rows += 1
                if limit > 0 and len(rows) >= limit:
                    return rows[:limit], pages
            else:
                next_resume_key = line

        if not next_resume_key or page_rows == 0:
            return rows, pages
        resume_key = next_resume_key


def direct_image_candidates(
    session: requests.Session,
    domain: str,
    from_year: int,
    to_year: int,
    cdx_limit: int,
    cdx_page_size: int,
    limiter: RateLimiter,
) -> tuple[list[Candidate], int]:
    rows, cdx_pages = cdx_query(
        session,
        domain=domain,
        from_year=from_year,
        to_year=to_year,
        mimetype_filter="image/.*",
        collapse="digest",
        limit=cdx_limit,
        page_size=cdx_page_size,
        limiter=limiter,
    )
    candidates = []
    seen = set()
    for row in rows:
        original = row.get("original", "")
        digest = row.get("digest", "")
        key = digest or original
        if not original or key in seen:
            continue
        seen.add(key)
        try:
            length = int(row.get("length") or 0)
        except ValueError:
            length = 0
        # Skip tiny tracking pixels/icons while keeping small thumbnails.
        if 0 < length < 4_000:
            continue
        candidates.append(
            Candidate(
                timestamp=row.get("timestamp", ""),
                original=original,
                mime=row.get("mimetype", ""),
                digest=digest,
                length=length,
            )
        )
    return candidates, cdx_pages


def discover_embedded_candidates(
    session: requests.Session,
    domain: str,
    from_year: int,
    to_year: int,
    cdx_limit: int,
    cdx_page_size: int,
    page_limit: int,
    limiter: RateLimiter,
) -> tuple[list[Candidate], int]:
    rows, cdx_pages = cdx_query(
        session,
        domain=domain,
        from_year=from_year,
        to_year=to_year,
        mimetype_filter="text/html",
        collapse="urlkey",
        limit=cdx_limit,
        page_size=cdx_page_size,
        limiter=limiter,
    )
    if page_limit > 0:
        rows = rows[:page_limit]

    found: dict[str, Candidate] = {}
    progress = tqdm(rows, desc="Discovering images in archived pages", unit="page")
    for row in progress:
        timestamp = row.get("timestamp", "")
        page_original = row.get("original", "")
        if not timestamp or not page_original:
            continue
        archived_page = WAYBACK_RAW.format(timestamp=timestamp, url=page_original)
        try:
            response = request_with_retry(
                session, archived_page, timeout=(15, 60), limiter=limiter, attempts=4
            )
            content_type = response.headers.get("Content-Type", "")
            if "html" not in content_type.lower() and b"<html" not in response.content[:500].lower():
                continue
            soup = BeautifulSoup(response.content, "html.parser")
        except Exception:
            continue

        urls: set[str] = set()
        for tag in soup.find_all(["img", "source"]):
            for attr in IMG_ATTRS:
                value = tag.get(attr)
                if isinstance(value, str) and value.strip():
                    urls.add(value.strip())
            srcset = tag.get("srcset")
            if isinstance(srcset, str):
                for item in srcset.split(","):
                    value = item.strip().split(" ")[0]
                    if value:
                        urls.add(value)

        for link in soup.find_all("a", href=True):
            href = link.get("href", "").strip()
            if IMAGE_EXT_RE.search(href):
                urls.add(href)

        for raw_url in urls:
            if raw_url.startswith(("data:", "javascript:", "blob:")):
                continue
            absolute = urljoin(page_original, raw_url)
            parsed = urlparse(absolute)
            if parsed.scheme not in ("http", "https"):
                continue
            # Remove Wayback rewriting if the HTML already contains it.
            match = re.search(r"/web/\d+(?:[a-z_]+)?/(https?://.+)$", absolute)
            if match:
                absolute = match.group(1)
            if absolute not in found:
                found[absolute] = Candidate(
                    timestamp=timestamp,
                    original=absolute,
                    source_page=page_original,
                )
    return list(found.values()), cdx_pages


def load_image_from_bytes(data: bytes) -> Optional[np.ndarray]:
    if not data:
        return None
    arr = np.frombuffer(data, dtype=np.uint8)
    image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if image is not None:
        return image

    # PIL fallback for formats OpenCV may not decode cleanly.
    try:
        with Image.open(io.BytesIO(data)) as pil:
            pil = ImageOps.exif_transpose(pil).convert("RGB")
            return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    except Exception:
        return None


def resize_for_features(image: np.ndarray, max_side: int = 1100) -> np.ndarray:
    h, w = image.shape[:2]
    scale = min(1.0, max_side / max(h, w))
    if scale < 1.0:
        image = cv2.resize(
            image,
            (max(1, int(w * scale)), max(1, int(h * scale))),
            interpolation=cv2.INTER_AREA,
        )
    return image


def make_reference_variants(image: np.ndarray) -> list[np.ndarray]:
    """Keep the full image plus one central crop for blurred side padding."""
    h, w = image.shape[:2]
    variants = [image]
    x1, x2 = int(w * 0.15), int(w * 0.85)
    if x2 - x1 >= 80 and h >= 80:
        variants.append(image[:, x1:x2])
    return variants


class FeatureMatcher:
    def __init__(
        self,
        reference_paths: list[Path],
        *,
        prefilter_good_matches: int = 4,
    ):
        self.method = "SIFT"
        self.prefilter_good_matches = max(0, prefilter_good_matches)
        try:
            self.detector = cv2.SIFT_create(nfeatures=2500, contrastThreshold=0.025)
            self.norm = cv2.NORM_L2
        except Exception:
            self.method = "ORB"
            self.detector = cv2.ORB_create(nfeatures=3500, fastThreshold=8)
            self.norm = cv2.NORM_HAMMING

        self.references = []
        self.full_references = []
        self.total_descriptors = 0
        for path in reference_paths:
            data = path.read_bytes()
            image = load_image_from_bytes(data)
            if image is None:
                print(f"Warning: could not open reference image: {path}", file=sys.stderr)
                continue
            for idx, variant in enumerate(make_reference_variants(image)):
                prepared = self._prepare(variant)
                keypoints, descriptors = self.detector.detectAndCompute(prepared, None)
                if descriptors is not None and len(keypoints) >= 8:
                    reference = {
                        "name": f"{path.name}#crop{idx}",
                        "keypoints": keypoints,
                        "descriptors": descriptors,
                        "shape": prepared.shape[:2],
                        "is_full": idx == 0,
                    }
                    self.references.append(reference)
                    self.total_descriptors += len(descriptors)
                    if idx == 0:
                        self.full_references.append(reference)
        if not self.references:
            raise RuntimeError("No usable feature descriptors were found in the reference images.")

    def diagnostic_summary(self) -> str:
        return (
            f"full references: {len(self.full_references)}; "
            f"usable variants: {len(self.references)}; "
            f"reference descriptors: {self.total_descriptors:,}; "
            f"prefilter good-match threshold: {self.prefilter_good_matches}"
        )

    def _prepare(self, image: np.ndarray) -> np.ndarray:
        image = resize_for_features(image)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        # Light normalization helps with flash photography and compression.
        clahe = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(8, 8))
        return clahe.apply(gray)

    def _good_matches(self, matcher: cv2.BFMatcher, ref: dict, cand_desc) -> list:
        try:
            pairs = matcher.knnMatch(ref["descriptors"], cand_desc, k=2)
        except cv2.error:
            return []

        ratio = 0.76 if self.method == "SIFT" else 0.80
        good = []
        for pair in pairs:
            if len(pair) != 2:
                continue
            m, n = pair
            if m.distance < ratio * n.distance:
                good.append(m)
        return good

    def compare(self, candidate_image: np.ndarray) -> tuple[float, int, int]:
        prepared = self._prepare(candidate_image)
        cand_kp, cand_desc = self.detector.detectAndCompute(prepared, None)
        if cand_desc is None or len(cand_kp) < 8:
            return 0.0, 0, 0

        matcher = cv2.BFMatcher(self.norm)
        if self.prefilter_good_matches > 0:
            passed_prefilter = any(
                len(self._good_matches(matcher, ref, cand_desc))
                >= self.prefilter_good_matches
                for ref in self.full_references
            )
            if not passed_prefilter:
                return 0.0, 0, 0

        best_score = 0.0
        best_inliers = 0
        best_good = 0

        for ref in self.references:
            good = self._good_matches(matcher, ref, cand_desc)
            if len(good) < 4:
                continue

            src_pts = np.float32(
                [ref["keypoints"][m.queryIdx].pt for m in good]
            ).reshape(-1, 1, 2)
            dst_pts = np.float32([cand_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)

            inliers = 0
            try:
                _, mask = cv2.findHomography(
                    src_pts, dst_pts, cv2.RANSAC, 5.0, maxIters=2500, confidence=0.995
                )
                if mask is not None:
                    inliers = int(mask.ravel().sum())
            except cv2.error:
                pass

            # Strongly reward geometrically consistent matches.
            # A true cropped-source match generally has many more inliers than lookalikes.
            score = float(inliers * 12 + len(good) * 1.5)
            if inliers >= 8:
                score += 60
            if inliers >= 15:
                score += 150
            if inliers >= 25:
                score += 300

            if score > best_score:
                best_score = score
                best_inliers = inliers
                best_good = len(good)

        return best_score, best_inliers, best_good


def fetch_image_bytes(
    session: requests.Session,
    candidate: Candidate,
    limiter: RateLimiter,
) -> bytes:
    response = request_with_retry(
        session,
        candidate.archive_url,
        timeout=(15, 75),
        stream=True,
        limiter=limiter,
        attempts=5,
    )
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/html" in content_type:
        raise RuntimeError("Wayback returned HTML instead of an image")

    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_DOWNLOAD_BYTES:
            raise RuntimeError("Image exceeded size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def safe_filename(text: str, suffix: str = ".jpg") -> str:
    digest = hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:16]
    return f"{digest}{suffix}"


def read_scan_log(path: Path) -> dict[str, MatchResult]:
    results = {}
    if not path.exists():
        return results
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                item = json.loads(line)
                item.setdefault("attempt_count", 0)
                item.setdefault("http_status", 0)
                result = MatchResult(**item)
                results[result.original] = result
            except Exception:
                continue
    return results


def append_scan_log(path: Path, result: MatchResult, lock: threading.Lock) -> None:
    with lock:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")
            handle.flush()


def process_candidate(
    candidate: Candidate,
    matcher: FeatureMatcher,
    output_dir: Path,
    limiter: RateLimiter,
    log_path: Path,
    log_lock: threading.Lock,
) -> MatchResult:
    session = get_thread_session(THREAD_LOCAL, user_agent=USER_AGENT)
    try:
        data = fetch_image_bytes(session, candidate, limiter)
        image = load_image_from_bytes(data)
        if image is None:
            raise RuntimeError("Could not decode image")
        h, w = image.shape[:2]
        if min(h, w) < 45:
            raise RuntimeError("Image too small")
        score, inliers, good = matcher.compare(image)
        result = MatchResult(
            score=score,
            inliers=inliers,
            good_matches=good,
            method=matcher.method,
            timestamp=candidate.timestamp,
            original=candidate.original,
            archive_url=candidate.archive_url,
            source_page=candidate.source_page,
            width=w,
            height=h,
        )

        # Save plausible candidates immediately so interrupted runs still retain them.
        if inliers >= 4 or score >= 30:
            ext = Path(urlparse(candidate.original).path).suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                ext = ".jpg"
            target = output_dir / "candidate_images" / safe_filename(candidate.original, ext)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    except Exception as exc:
        request_attempts = exc.attempts if isinstance(exc, RequestError) else 0
        http_status = exc.status_code if isinstance(exc, RequestError) else 0
        result = MatchResult(
            score=0.0,
            inliers=0,
            good_matches=0,
            method=matcher.method,
            timestamp=candidate.timestamp,
            original=candidate.original,
            archive_url=candidate.archive_url,
            source_page=candidate.source_page,
            width=0,
            height=0,
            error=str(exc)[:300],
            attempt_count=request_attempts,
            http_status=http_status,
        )

    append_scan_log(log_path, result, log_lock)
    return result


def write_results(results: list[MatchResult], output_dir: Path, top_n: int) -> None:
    ranked = sorted(
        [r for r in results if not r.error],
        key=lambda r: (r.score, r.inliers, r.good_matches),
        reverse=True,
    )[:top_n]

    csv_path = output_dir / "matches.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(asdict(ranked[0]).keys()) if ranked else [
            "score", "inliers", "good_matches", "method", "timestamp", "original",
            "archive_url", "source_page", "width", "height", "error",
            "attempt_count", "http_status",
        ])
        writer.writeheader()
        for result in ranked:
            writer.writerow(asdict(result))

    with (output_dir / "errors.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "image_url", "fetch_url", "source_page", "error",
                "attempt_count", "http_status",
            ],
        )
        writer.writeheader()
        for result in results:
            if result.error:
                writer.writerow(
                    {
                        "image_url": result.original,
                        "fetch_url": result.archive_url,
                        "source_page": result.source_page,
                        "error": result.error,
                        "attempt_count": result.attempt_count,
                        "http_status": result.http_status,
                    }
                )

    cards = []
    for index, result in enumerate(ranked, start=1):
        ext = Path(urlparse(result.original).path).suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            ext = ".jpg"
        local_name = safe_filename(result.original, ext)
        local_path = output_dir / "candidate_images" / local_name
        image_src = f"candidate_images/{local_name}" if local_path.exists() else result.archive_url
        cards.append(f"""
        <article class="card">
          <a href="{html.escape(result.archive_url)}" target="_blank" rel="noreferrer">
            <img src="{html.escape(image_src)}" loading="lazy" alt="Candidate {index}">
          </a>
          <div class="details">
            <h2>#{index} — score {result.score:.1f}</h2>
            <p><b>Geometric inliers:</b> {result.inliers} &nbsp; <b>Good matches:</b> {result.good_matches}</p>
            <p><b>Archived:</b> {html.escape(result.timestamp)}</p>
            <p class="url">{html.escape(result.original)}</p>
            <p><a href="{html.escape(result.archive_url)}" target="_blank" rel="noreferrer">Open archived image</a></p>
            {f'<p><b>Found on page:</b> {html.escape(result.source_page)}</p>' if result.source_page else ''}
          </div>
        </article>
        """)

    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Cobrasnake image matches</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 24px; background: #f5f5f5; }}
h1 {{ margin-bottom: 4px; }}
.note {{ margin-top: 0; color: #555; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 18px; }}
.card {{ background: white; border: 1px solid #ddd; border-radius: 12px; overflow: hidden; }}
.card img {{ width: 100%; height: 320px; object-fit: contain; background: #111; display: block; }}
.details {{ padding: 14px; }}
.details h2 {{ margin: 0 0 8px; font-size: 18px; }}
.details p {{ margin: 6px 0; }}
.url {{ overflow-wrap: anywhere; font-size: 12px; color: #555; }}
</style>
</head>
<body>
<h1>Top Cobrasnake matches</h1>
<p class="note">Open the strongest candidates first. A high geometric-inlier count is the most important signal.</p>
<div class="grid">
{''.join(cards)}
</div>
</body>
</html>
"""
    (output_dir / "top_matches.html").write_text(html, encoding="utf-8")


def collect_reference_paths(ref_arg: str) -> list[Path]:
    path = Path(ref_arg).expanduser().resolve()
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise FileNotFoundError(f"Reference path does not exist: {path}")
    supported = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
    paths = sorted(p for p in path.iterdir() if p.suffix.lower() in supported)
    if not paths:
        raise RuntimeError(f"No supported images found in: {path}")
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find cropped source photos in The Cobrasnake's archived image collection."
    )
    parser.add_argument("--refs", required=True, help="Reference image file or folder")
    parser.add_argument("--domain", default=DEFAULT_DOMAIN)
    parser.add_argument("--from-year", type=int, default=2004)
    parser.add_argument("--to-year", type=int, default=2014)
    parser.add_argument("--top", type=int, default=75)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--delay", type=float, default=0.40, help="Minimum seconds between archive requests")
    parser.add_argument("--cdx-limit", type=int, default=0, help="Maximum CDX rows per query; 0 means no limit")
    parser.add_argument("--cdx-page-size", type=int, default=50000)
    parser.add_argument("--prefilter-good-matches", type=int, default=4)
    parser.add_argument("--max-images", type=int, default=0, help="0 means no limit")
    parser.add_argument(
        "--discover-pages",
        action="store_true",
        help="Also inspect archived HTML pages for external/CDN image URLs",
    )
    parser.add_argument(
        "--page-limit",
        type=int,
        default=0,
        help="Maximum archived HTML pages to inspect; 0 means no limit",
    )
    parser.add_argument(
        "--output",
        default="cobrasnake_results",
        help="Output folder (default: cobrasnake_results)",
    )
    args = parser.parse_args()

    if args.from_year > args.to_year:
        parser.error("--from-year must not be later than --to-year")
    if args.workers < 1 or args.workers > 8:
        parser.error("--workers must be between 1 and 8")
    if args.cdx_limit < 0:
        parser.error("--cdx-limit must be 0 or greater")
    if args.cdx_page_size < 1:
        parser.error("--cdx-page-size must be at least 1")

    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "scan_log.jsonl"
    log_lock = threading.Lock()
    limiter = RateLimiter(args.delay)

    reference_paths = collect_reference_paths(args.refs)
    print("Reference images:")
    for path in reference_paths:
        print(f"  - {path}")

    print("\nPreparing crop-resistant feature matcher...")
    matcher = FeatureMatcher(
        reference_paths,
        prefilter_good_matches=args.prefilter_good_matches,
    )
    print(f"Matcher: {matcher.method}; {matcher.diagnostic_summary()}")

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    print(
        f"\nGetting archived image index for {args.domain}, "
        f"{args.from_year}–{args.to_year}..."
    )
    direct, direct_cdx_pages = direct_image_candidates(
        session,
        args.domain,
        args.from_year,
        args.to_year,
        args.cdx_limit,
        args.cdx_page_size,
        limiter,
    )
    print(
        f"Direct archived image candidates: {len(direct):,} "
        f"from {direct_cdx_pages:,} CDX page(s)"
    )

    candidates_by_url: dict[str, Candidate] = {c.original: c for c in direct}

    if args.discover_pages:
        print("\nDeep pass enabled: discovering images embedded in archived HTML pages...")
        embedded, embedded_cdx_pages = discover_embedded_candidates(
            session,
            args.domain,
            args.from_year,
            args.to_year,
            args.cdx_limit,
            args.cdx_page_size,
            args.page_limit,
            limiter,
        )
        before = len(candidates_by_url)
        for candidate in embedded:
            candidates_by_url.setdefault(candidate.original, candidate)
        print(
            f"Embedded/CDN candidates discovered: {len(embedded):,}; "
            f"new unique candidates added: {len(candidates_by_url) - before:,}; "
            f"CDX pages loaded: {embedded_cdx_pages:,}"
        )

    session.close()
    print(f"Total unique archive candidates loaded: {len(candidates_by_url):,}")

    candidates = list(candidates_by_url.values())
    if args.max_images > 0:
        candidates = candidates[: args.max_images]

    previous = read_scan_log(log_path)
    pending = [c for c in candidates if c.original not in previous]
    print(f"\nAlready scanned: {len(previous):,}")
    print(f"Pending: {len(pending):,}")
    print(f"Output: {output_dir}")
    print("You can stop with Control-C and rerun the same command later; it will resume.\n")

    all_results = list(previous.values())

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(
                    process_candidate,
                    candidate,
                    matcher,
                    output_dir,
                    limiter,
                    log_path,
                    log_lock,
                ): candidate
                for candidate in pending
            }
            for future in tqdm(
                as_completed(futures),
                total=len(futures),
                desc="Comparing images",
                unit="image",
            ):
                try:
                    all_results.append(future.result())
                except Exception as exc:
                    candidate = futures[future]
                    print(f"\nUnexpected failure for {candidate.original}: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nStopped. Writing current results; rerun the same command to resume.")

    # Re-read log to include everything written by workers before interruption.
    all_results = list(read_scan_log(log_path).values())
    write_results(all_results, output_dir, args.top)

    valid = [r for r in all_results if not r.error]
    ranked = sorted(valid, key=lambda r: (r.score, r.inliers, r.good_matches), reverse=True)
    print("\nDone.")
    print(f"Open this file in your browser:\n  {output_dir / 'top_matches.html'}")
    print(f"CSV results:\n  {output_dir / 'matches.csv'}")
    if ranked:
        best = ranked[0]
        print(
            f"\nBest current result: score={best.score:.1f}, "
            f"inliers={best.inliers}, good_matches={best.good_matches}\n"
            f"{best.archive_url}"
        )
        if best.inliers < 8 and not args.discover_pages:
            print(
                "\nNo strong geometric match yet. Run the same command again with "
                "--discover-pages to search external/CDN images referenced by archived pages."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
