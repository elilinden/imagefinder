#!/usr/bin/env python3
# Crawls only the current live thecobrasnake.com website, discovers gallery
# pages and image/CDN URLs, and compares those images with cropped references.
# Images are fetched temporarily and discarded unless they look like matches.

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import (
    urljoin, urlparse, urlunparse, parse_qsl, urlencode
)

import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

from cobrasnake_matcher import FeatureMatcher, load_image_from_bytes, safe_filename

BASE_URL = "https://www.thecobrasnake.com/"
DEFAULT_SEEDS = [
    BASE_URL,
    "https://www.thecobrasnake.com/lifestyle",
    "https://www.thecobrasnake.com/throwback",
]
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 Chrome/150 Safari/537.36 "
    "CobrasnakeLiveMatcher/1.0"
)
MAX_DOWNLOAD_BYTES = 14 * 1024 * 1024
IMAGE_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|webp|gif|bmp|tiff?)(?:$|[?#])", re.I
)
RAW_IMAGE_URL_RE = re.compile(
    r'''(?:"|')((?:https?:)?//[^"'<>\\\s]+?(?:jpe?g|png|webp|gif)(?:\?[^"'<>\\\s]*)?)(?:"|')''',
    re.I,
)
IMG_ATTRS = (
    "src", "data-src", "data-image", "data-original", "data-lazy-src",
    "data-url", "content"
)
EXCLUDED_PAGE_PREFIXES = (
    "/cart",
    "/account",
    "/search",
    "/shop",
    "/press",
    "/about",
    "/contact",
    "/privacy",
    "/terms",
    "/portfolio",
)
THREAD_LOCAL = threading.local()


class RateLimiter:
    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, min_interval)
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            pause = self.min_interval - (now - self.last)
            if pause > 0:
                time.sleep(pause)
            self.last = time.monotonic()


@dataclass(frozen=True)
class LiveCandidate:
    image_url: str
    source_page: str
    fetch_url: str


@dataclass
class LiveResult:
    score: float
    inliers: int
    good_matches: int
    method: str
    image_url: str
    fetch_url: str
    source_page: str
    width: int
    height: int
    local_image: str = ""
    error: str = ""


def request_with_retry(
    session: requests.Session,
    url: str,
    *,
    limiter: RateLimiter,
    timeout=(15, 60),
    stream=False,
    attempts=5,
) -> requests.Response:
    last_error = None
    for attempt in range(attempts):
        try:
            limiter.wait()
            response = session.get(
                url,
                timeout=timeout,
                stream=stream,
                allow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            )
            if response.status_code in (429, 500, 502, 503, 504):
                retry_after = response.headers.get("Retry-After")
                if retry_after and retry_after.replace(".", "", 1).isdigit():
                    delay = float(retry_after)
                else:
                    delay = min(45, 2 ** attempt)
                time.sleep(delay)
                continue
            response.raise_for_status()
            return response
        except Exception as exc:
            last_error = exc
            time.sleep(min(45, 2 ** attempt))
    raise RuntimeError(f"Request failed: {url} ({last_error})")


def clean_url(raw: str, page_url: str) -> Optional[str]:
    if not raw:
        return None
    value = html.unescape(raw.strip())
    value = value.replace("\\u002F", "/").replace("\\/", "/")
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith(("data:", "blob:", "javascript:", "mailto:", "tel:")):
        return None
    absolute = urljoin(page_url, value)
    parsed = urlparse(absolute)
    if parsed.scheme not in ("http", "https"):
        return None
    return absolute


def is_live_page_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host not in ("thecobrasnake.com", "www.thecobrasnake.com"):
        return False
    path = parsed.path.lower()
    if IMAGE_EXT_RE.search(path):
        return False
    if path.startswith(EXCLUDED_PAGE_PREFIXES):
        return False
    return True


def is_probable_image_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if IMAGE_EXT_RE.search(url):
        return True
    return any(
        token in host or token in path
        for token in (
            "images.squarespace-cdn.com",
            "static1.squarespace.com",
            "/content/v1/",
            "/s/",
        )
    )


def low_bandwidth_fetch_url(url: str, width: int = 750) -> str:
    parsed = urlparse(url)
    if "squarespace" not in parsed.netloc.lower():
        return url
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["format"] = f"{width}w"
    return urlunparse(parsed._replace(query=urlencode(query)))


def get_thread_session() -> requests.Session:
    session = getattr(THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        THREAD_LOCAL.session = session
    return session


def sitemap_urls(
    session: requests.Session,
    limiter: RateLimiter,
    sitemap_url: str,
    max_sitemaps: int = 20,
) -> set[str]:
    pages: set[str] = set()
    pending = [sitemap_url]
    visited = set()

    while pending and len(visited) < max_sitemaps:
        current = pending.pop(0)
        if current in visited:
            continue
        visited.add(current)
        try:
            response = request_with_retry(session, current, limiter=limiter)
            root = ET.fromstring(response.content)
        except Exception:
            continue

        for node in root.iter():
            if not node.tag.lower().endswith("loc") or not node.text:
                continue
            loc = node.text.strip()
            if loc.lower().endswith(".xml"):
                pending.append(loc)
            elif is_live_page_url(loc):
                pages.add(loc)
    return pages


def extract_from_page(page_url: str, body: bytes) -> tuple[set[str], set[str]]:
    soup = BeautifulSoup(body, "html.parser")
    page_links: set[str] = set()
    image_urls: set[str] = set()

    for tag in soup.find_all("a", href=True):
        value = clean_url(tag.get("href", ""), page_url)
        if value and is_live_page_url(value):
            parsed = urlparse(value)
            page_links.add(urlunparse(parsed._replace(fragment="")))

    for tag in soup.find_all(["img", "source", "meta", "a"]):
        for attr in IMG_ATTRS:
            value = tag.get(attr)
            if isinstance(value, str):
                absolute = clean_url(value, page_url)
                if absolute and is_probable_image_url(absolute):
                    image_urls.add(absolute)

        for attr in ("srcset", "data-srcset"):
            srcset = tag.get(attr)
            if not isinstance(srcset, str):
                continue
            for item in srcset.split(","):
                raw = item.strip().split(" ")[0]
                absolute = clean_url(raw, page_url)
                if absolute and is_probable_image_url(absolute):
                    image_urls.add(absolute)

        href = tag.get("href")
        if isinstance(href, str):
            absolute = clean_url(href, page_url)
            if absolute and is_probable_image_url(absolute):
                image_urls.add(absolute)

    text = body.decode("utf-8", "ignore")
    text = text.replace("\\u002F", "/").replace("\\/", "/")
    for match in RAW_IMAGE_URL_RE.finditer(text):
        absolute = clean_url(match.group(1), page_url)
        if absolute and is_probable_image_url(absolute):
            image_urls.add(absolute)

    return page_links, image_urls


def canonical_image_key(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment=""))


def write_candidates(candidates: list[LiveCandidate], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for candidate in candidates:
            handle.write(json.dumps(asdict(candidate), sort_keys=True) + "\n")


def append_candidate(path: Path, candidate: LiveCandidate) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(candidate), sort_keys=True) + "\n")
        handle.flush()


def read_candidates(path: Path) -> list[LiveCandidate]:
    candidates: dict[str, LiveCandidate] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            candidate = LiveCandidate(
                image_url=row["image_url"],
                source_page=row["source_page"],
                fetch_url=row.get("fetch_url") or low_bandwidth_fetch_url(row["image_url"]),
            )
            candidates[canonical_image_key(candidate.image_url)] = candidate
    return [candidates[key] for key in sorted(candidates)]


def read_scan_log(path: Path) -> dict[str, LiveResult]:
    results: dict[str, LiveResult] = {}
    if not path.exists():
        return results
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                result = LiveResult(
                    score=float(row.get("score") or 0),
                    inliers=int(row.get("inliers") or 0),
                    good_matches=int(row.get("good_matches") or 0),
                    method=row.get("method", ""),
                    image_url=row["image_url"],
                    fetch_url=row.get("fetch_url", ""),
                    source_page=row.get("source_page", ""),
                    width=int(row.get("width") or 0),
                    height=int(row.get("height") or 0),
                    local_image=row.get("local_image", ""),
                    error=row.get("error", ""),
                )
            except Exception:
                continue
            results[result.image_url] = result
    return results


def append_scan_log(path: Path, result: LiveResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(result), sort_keys=True) + "\n")
        handle.flush()


def crawl_live_site(
    session: requests.Session,
    limiter: RateLimiter,
    page_limit: int,
    candidate_log: Optional[Path] = None,
) -> list[LiveCandidate]:
    discovered_pages = set(DEFAULT_SEEDS)
    discovered_pages.update(
        sitemap_urls(session, limiter, urljoin(BASE_URL, "sitemap.xml"))
    )
    queue = sorted(discovered_pages)
    visited_pages: set[str] = set()
    candidates: dict[str, LiveCandidate] = {}
    if candidate_log and candidate_log.exists():
        candidates = {
            canonical_image_key(candidate.image_url): candidate
            for candidate in read_candidates(candidate_log)
        }

    progress = tqdm(
        total=page_limit if page_limit else None,
        desc="Scanning live gallery pages",
        unit="page",
    )
    try:
        while queue and (page_limit <= 0 or len(visited_pages) < page_limit):
            page_url = queue.pop(0)
            if page_url in visited_pages:
                continue
            visited_pages.add(page_url)
            try:
                response = request_with_retry(session, page_url, limiter=limiter)
                content_type = response.headers.get("Content-Type", "").lower()
                if (
                    "html" not in content_type
                    and b"<html" not in response.content[:1000].lower()
                ):
                    progress.update(1)
                    continue
                links, images = extract_from_page(page_url, response.content)
            except Exception:
                progress.update(1)
                continue

            for link in sorted(links):
                if link not in visited_pages and link not in discovered_pages:
                    discovered_pages.add(link)
                    queue.append(link)

            for image_url in sorted(images):
                key = canonical_image_key(image_url)
                if key not in candidates:
                    candidate = LiveCandidate(
                        image_url=image_url,
                        source_page=page_url,
                        fetch_url=low_bandwidth_fetch_url(image_url),
                    )
                    candidates[key] = candidate
                    if candidate_log:
                        append_candidate(candidate_log, candidate)

            progress.set_postfix(
                pages=len(visited_pages),
                images=len(candidates),
            )
            progress.update(1)
    finally:
        progress.close()

    return [candidates[key] for key in sorted(candidates)]


def fetch_bytes(
    session: requests.Session,
    url: str,
    limiter: RateLimiter,
) -> bytes:
    response = request_with_retry(
        session,
        url,
        limiter=limiter,
        stream=True,
        timeout=(15, 75),
    )
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/html" in content_type:
        raise RuntimeError("Server returned HTML instead of an image")

    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_DOWNLOAD_BYTES:
            raise RuntimeError("Image exceeded safety size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def process_candidate(
    candidate: LiveCandidate,
    matcher: FeatureMatcher,
    output_dir: Path,
    limiter: RateLimiter,
    save_threshold: int,
    save_score: float,
    rescore_inliers: int,
    rescore_score: float,
    rescore_width: int,
) -> LiveResult:
    session = get_thread_session()
    try:
        data = fetch_bytes(session, candidate.fetch_url, limiter)
        image = load_image_from_bytes(data)
        if image is None:
            raise RuntimeError("Could not decode image")
        h, w = image.shape[:2]
        if min(h, w) < 45:
            raise RuntimeError("Image too small")

        score, inliers, good = matcher.compare(image)
        fetch_url = candidate.fetch_url

        if (
            rescore_width > 0
            and (inliers >= rescore_inliers or score >= rescore_score)
        ):
            high_fetch_url = low_bandwidth_fetch_url(
                candidate.image_url,
                width=rescore_width,
            )
            if high_fetch_url != candidate.fetch_url:
                try:
                    high_data = fetch_bytes(session, high_fetch_url, limiter)
                    high_image = load_image_from_bytes(high_data)
                    if high_image is not None and min(high_image.shape[:2]) >= 45:
                        high_score, high_inliers, high_good = matcher.compare(high_image)
                        if (high_score, high_inliers, high_good) >= (score, inliers, good):
                            data = high_data
                            image = high_image
                            score = high_score
                            inliers = high_inliers
                            good = high_good
                            h, w = image.shape[:2]
                            fetch_url = high_fetch_url
                except Exception:
                    pass

        local_image = ""
        if inliers >= save_threshold or score >= save_score:
            extension = Path(urlparse(candidate.image_url).path).suffix.lower()
            if extension not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                extension = ".jpg"
            filename = safe_filename(candidate.image_url, extension)
            target = output_dir / "candidate_images" / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            local_image = f"candidate_images/{filename}"

        return LiveResult(
            score=score,
            inliers=inliers,
            good_matches=good,
            method=matcher.method,
            image_url=candidate.image_url,
            fetch_url=fetch_url,
            source_page=candidate.source_page,
            width=w,
            height=h,
            local_image=local_image,
        )
    except Exception as exc:
        return LiveResult(
            score=0.0,
            inliers=0,
            good_matches=0,
            method=matcher.method,
            image_url=candidate.image_url,
            fetch_url=candidate.fetch_url,
            source_page=candidate.source_page,
            width=0,
            height=0,
            error=str(exc)[:300],
        )


def write_outputs(
    results: list[LiveResult],
    output_dir: Path,
    top_n: int,
) -> None:
    ranked = sorted(
        [r for r in results if not r.error],
        key=lambda r: (r.score, r.inliers, r.good_matches),
        reverse=True,
    )[:top_n]

    fields = [
        "score", "inliers", "good_matches", "method", "image_url",
        "fetch_url", "source_page", "width", "height",
        "local_image", "error",
    ]
    with (output_dir / "matches.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for result in ranked:
            writer.writerow(asdict(result))

    with (output_dir / "errors.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["image_url", "fetch_url", "source_page", "error"],
        )
        writer.writeheader()
        for result in results:
            if result.error:
                writer.writerow(
                    {
                        "image_url": result.image_url,
                        "fetch_url": result.fetch_url,
                        "source_page": result.source_page,
                        "error": result.error,
                    }
                )

    cards = []
    for i, result in enumerate(ranked, 1):
        image_src = result.local_image or result.fetch_url
        cards.append(f'''
<article class="card">
  <a href="{html.escape(result.image_url)}" target="_blank" rel="noreferrer">
    <img src="{html.escape(image_src)}" loading="lazy" alt="Candidate {i}">
  </a>
  <div class="details">
    <h2>#{i} — score {result.score:.1f}</h2>
    <p><b>Geometric inliers:</b> {result.inliers}
       &nbsp; <b>Good feature matches:</b> {result.good_matches}</p>
    <p><a href="{html.escape(result.source_page)}" target="_blank"
       rel="noreferrer">Open live gallery page</a></p>
    <p><a href="{html.escape(result.image_url)}" target="_blank"
       rel="noreferrer">Open live image</a></p>
    <p class="url">{html.escape(result.image_url)}</p>
  </div>
</article>
''')

    page = f'''<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Live Cobrasnake matches</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif;
       margin: 24px; background: #f4f4f4; }}
h1 {{ margin-bottom: 4px; }}
.note {{ color: #555; margin-top: 0; }}
.grid {{ display: grid;
         grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
         gap: 18px; }}
.card {{ background: white; border: 1px solid #ddd;
         border-radius: 12px; overflow: hidden; }}
.card img {{ width: 100%; height: 320px; object-fit: contain;
             background: #111; display: block; }}
.details {{ padding: 14px; }}
.details h2 {{ margin: 0 0 8px; font-size: 18px; }}
.details p {{ margin: 6px 0; }}
.url {{ overflow-wrap: anywhere; font-size: 12px; color: #555; }}
</style>
</head>
<body>
<h1>Top matches from the live Cobrasnake website</h1>
<p class="note">Images were compared temporarily; only plausible candidates were saved.</p>
<div class="grid">{''.join(cards)}</div>
</body>
</html>
'''
    (output_dir / "top_matches.html").write_text(page, encoding="utf-8")


def collect_refs(path_text: str) -> list[Path]:
    path = Path(path_text).expanduser().resolve()
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise FileNotFoundError(path)
    supported = {
        ".jpg", ".jpeg", ".png", ".webp", ".gif",
        ".bmp", ".tif", ".tiff",
    }
    refs = sorted(
        p for p in path.iterdir() if p.suffix.lower() in supported
    )
    if not refs:
        raise RuntimeError(f"No reference images found in {path}")
    return refs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Search only the current live thecobrasnake.com website."
    )
    parser.add_argument("--refs", default="references")
    parser.add_argument("--output", default="cobrasnake_live_results")
    parser.add_argument("--scan-log", default="")
    parser.add_argument("--candidates-file", default="")
    parser.add_argument("--save-candidates", default="")
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--top", type=int, default=75)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--delay", type=float, default=0.30)
    parser.add_argument(
        "--page-limit",
        type=int,
        default=0,
        help="Maximum live pages to scan; 0 means all discovered pages",
    )
    parser.add_argument(
        "--max-images",
        type=int,
        default=0,
        help="Maximum live images to compare; 0 means all",
    )
    parser.add_argument(
        "--image-offset",
        type=int,
        default=0,
        help="Skip this many discovered live images before comparing",
    )
    parser.add_argument(
        "--save-inliers",
        type=int,
        default=4,
        help="Only save images with at least this many geometric inliers",
    )
    parser.add_argument(
        "--save-score",
        type=float,
        default=45,
        help="Also save images with at least this score",
    )
    parser.add_argument(
        "--rescore-inliers",
        type=int,
        default=8,
        help="High-res rescore images with at least this many low-res inliers",
    )
    parser.add_argument(
        "--rescore-score",
        type=float,
        default=1000000000,
        help="Also high-res rescore images with at least this low-res score",
    )
    parser.add_argument(
        "--rescore-width",
        type=int,
        default=1500,
        help="Squarespace width for high-res rescoring; 0 disables it",
    )
    args = parser.parse_args()

    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    scan_log = (
        Path(args.scan_log).expanduser().resolve()
        if args.scan_log
        else output_dir / "scan_log.jsonl"
    )

    if args.image_offset < 0:
        parser.error("--image-offset must be 0 or greater")
    if args.max_images < 0:
        parser.error("--max-images must be 0 or greater")

    limiter = RateLimiter(args.delay)
    save_candidates_path = (
        Path(args.save_candidates).expanduser().resolve()
        if args.save_candidates
        else None
    )
    if args.candidates_file:
        candidates_path = Path(args.candidates_file).expanduser().resolve()
        print(f"\nPhase 1: loading live image candidates from {candidates_path}")
        candidates = read_candidates(candidates_path)
    else:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        print("\nPhase 1: crawling only the current live Cobrasnake website...")
        candidates = crawl_live_site(
            session,
            limiter,
            args.page_limit,
            candidate_log=save_candidates_path,
        )
        session.close()

    if save_candidates_path:
        write_candidates(candidates, save_candidates_path)
        print(f"Saved candidate list:\n  {save_candidates_path}")

    if args.discover_only:
        print(f"\nDiscovered {len(candidates):,} unique live images.")
        return 0

    total_candidates = len(candidates)
    if args.image_offset:
        candidates = candidates[args.image_offset:]
    if args.max_images > 0:
        candidates = candidates[:args.max_images]

    print(f"\nUnique live images found: {total_candidates:,}")
    if args.image_offset or args.max_images:
        end = args.image_offset + len(candidates)
        print(
            f"Comparing image slice: {args.image_offset:,} to {end:,} "
            f"({len(candidates):,} images)"
        )
    print(
        "Phase 2: comparing them one at a time. They are fetched "
        "temporarily and discarded unless they look like a match.\n"
    )

    refs = collect_refs(args.refs)
    print("Preparing crop-resistant matcher from:")
    for ref in refs:
        print(f"  - {ref}")
    matcher = FeatureMatcher(refs)
    print(
        f"Matcher: {matcher.method}; "
        f"reference variants: {len(matcher.references)}"
    )

    slice_urls = {candidate.image_url for candidate in candidates}
    previous = {
        url: result
        for url, result in read_scan_log(scan_log).items()
        if url in slice_urls
    }
    pending = [c for c in candidates if c.image_url not in previous]
    print(f"Already scanned in this slice: {len(previous):,}")
    print(f"Pending in this slice: {len(pending):,}")
    print(f"Checkpoint log: {scan_log}\n")

    results: list[LiveResult] = list(previous.values())
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, min(args.workers, 6))
        ) as executor:
            futures = {
                executor.submit(
                    process_candidate,
                    candidate,
                    matcher,
                    output_dir,
                    limiter,
                    args.save_inliers,
                    args.save_score,
                    args.rescore_inliers,
                    args.rescore_score,
                    args.rescore_width,
                ): candidate
                for candidate in pending
            }
            for future in tqdm(
                as_completed(futures),
                total=len(futures),
                desc="Comparing live images",
                unit="image",
            ):
                result = future.result()
                append_scan_log(scan_log, result)
                results.append(result)
    except KeyboardInterrupt:
        print("\nStopped early. Writing the matches found so far.")

    results = [
        result
        for url, result in read_scan_log(scan_log).items()
        if url in slice_urls
    ]
    write_outputs(results, output_dir, args.top)
    ranked = sorted(
        [r for r in results if not r.error],
        key=lambda r: (r.score, r.inliers, r.good_matches),
        reverse=True,
    )

    print("\nFinished.")
    print(f"Open:\n  {output_dir / 'top_matches.html'}")
    if ranked:
        best = ranked[0]
        print(
            f"\nBest result: inliers={best.inliers}, "
            f"good_matches={best.good_matches}, "
            f"score={best.score:.1f}\n"
            f"Gallery: {best.source_page}\n"
            f"Image: {best.image_url}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
