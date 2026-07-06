from __future__ import annotations

import threading
import time
from typing import Optional

import requests


class RateLimiter:
    """Process-wide minimum delay between requests."""

    def __init__(self, min_interval: float = 0.35):
        self.min_interval = max(0.0, min_interval)
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            wait_for = self.min_interval - (now - self.last)
            if wait_for > 0:
                time.sleep(wait_for)
            self.last = time.monotonic()


class RequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        status_code: int = 0,
    ):
        super().__init__(message)
        self.attempts = attempts
        self.status_code = status_code


def retry_after_delay(value: Optional[str], fallback: float) -> float:
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            pass
    return fallback


def request_with_retry(
    session: requests.Session,
    url: str,
    *,
    params=None,
    timeout=(15, 45),
    stream=False,
    limiter: Optional[RateLimiter] = None,
    attempts: int = 6,
    user_agent: str = "",
    backoff_cap: float = 60.0,
) -> requests.Response:
    last_error = None
    last_status = 0
    headers = {"User-Agent": user_agent} if user_agent else None

    for attempt in range(attempts):
        try:
            if limiter:
                limiter.wait()
            response = session.get(
                url,
                params=params,
                timeout=timeout,
                stream=stream,
                allow_redirects=True,
                headers=headers,
            )
            last_status = response.status_code
            if response.status_code in (429, 500, 502, 503, 504):
                fallback = min(backoff_cap, 2 ** attempt)
                time.sleep(retry_after_delay(response.headers.get("Retry-After"), fallback))
                continue
            response.raise_for_status()
            return response
        except Exception as exc:
            last_error = exc
            time.sleep(min(backoff_cap, 2 ** attempt))

    raise RequestError(
        f"Request failed after {attempts} attempts: {url} ({last_error})",
        attempts=attempts,
        status_code=last_status,
    )


def get_thread_session(
    thread_local: threading.local,
    *,
    user_agent: str,
) -> requests.Session:
    session = getattr(thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": user_agent})
        thread_local.session = session
    return session
