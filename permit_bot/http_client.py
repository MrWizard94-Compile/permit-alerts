"""Polite, fault-tolerant HTTP GET for public open-data APIs.

* Custom User-Agent on every request.
* Retries with exponential backoff on 429/500/502/503/504, timeouts, and
  connection errors (Socrata returns 503 "service-unavailable" during its
  overnight maintenance windows).
* Honors Retry-After when the server sends it (capped).
* Raises FetchError (never crashes the whole run); callers decide what to do.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 120.0
MAX_WAIT = 120.0  # never sleep more than 2 minutes between attempts


class FetchError(RuntimeError):
    """A data source could not be read after all retries."""


def get_json(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 90,
    attempts: int = 4,
    backoff: float = 10,
    session: Any = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    http = session or requests
    last_problem = "unknown error"
    for attempt in range(1, max(1, attempts) + 1):
        try:
            resp = http.get(url, params=params, headers=headers, timeout=timeout)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_problem = f"{type(exc).__name__}: {exc}"
            wait = backoff * (2 ** (attempt - 1))
        else:
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise FetchError(f"{url}: response was not JSON ({exc})") from exc
            body = (resp.text or "")[:200].replace("\n", " ").strip()
            last_problem = f"HTTP {resp.status_code}: {body or '(empty body)'}"
            if resp.status_code not in RETRY_STATUSES:
                # 4xx (bad query, bad field name, auth) will not fix itself.
                raise FetchError(f"{url}: {last_problem}")
            wait = backoff * (2 ** (attempt - 1))
            retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
            if retry_after:
                try:
                    wait = min(float(retry_after), MAX_RETRY_AFTER)
                except ValueError:
                    pass
        wait = min(wait, MAX_WAIT)
        if attempt < attempts:
            log.warning("%s failed (%s); retry %d/%d in %.0fs", url, last_problem, attempt, attempts - 1, wait)
            sleep(wait)
    raise FetchError(f"{url}: gave up after {attempts} attempts ({last_problem})")
