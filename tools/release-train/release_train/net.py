"""Small stdlib HTTP helper; reads are retried."""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "prometheus-collector-release-train/1"
_CREDENTIAL_HEADERS = ("Authorization", "Proxy-authorization", "Cookie")


class _SameOriginAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Follows redirects, but drops credentials when the redirect leaves the original scheme/host/port.

    urllib copies every header to the redirect target, so a bearer token would otherwise reach the blob
    storage that GitHub release assets and ADO artifacts redirect to.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(req.full_url) != _origin(new.full_url):
            for name in _CREDENTIAL_HEADERS:
                new.remove_header(name)
        return new


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port


_OPENER = urllib.request.build_opener(_SameOriginAuthRedirect)


class HttpError(Exception):
    def __init__(self, status: int, method: str, url: str, body: str, headers: dict | None = None):
        super().__init__(f"HTTP {status} for {method} {url}: {body[:500]}")
        self.status = status
        self.url = url
        self.body = body
        self.headers = dict(headers or {})


def request(method: str, url: str, headers: dict | None = None, body=None, timeout: float = 60,
            retries: int | None = None, sleep=time.sleep):
    """Returns (status, headers, bytes). Raises HttpError for non-2xx responses.

    Only GET and HEAD are retried: `retries` times (default 3) after a 429, a 5xx or a connection error, waiting as
    long as Retry-After asks, up to 30 seconds. Any other method is sent once, whatever `retries` says, so every
    write passes its caller's guard check (stop state and lease) right before it is sent.
    """
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
    idempotent = method.upper() in ("GET", "HEAD")
    attempts = (3 if retries is None else retries) if idempotent else 0
    delay = 2.0
    for attempt in range(attempts + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", "replace") if exc.fp else ""
            retryable = idempotent and (exc.code == 429 or exc.code >= 500)
            if retryable and attempt < attempts:
                wait = delay
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after and retry_after.isdigit():
                    wait = min(30.0, float(retry_after))
                sleep(wait)
                delay *= 2
                continue
            raise HttpError(exc.code, method, url, payload, dict(exc.headers or {})) from None
        except (urllib.error.URLError, socket.timeout, ConnectionError) as exc:
            if idempotent and attempt < attempts:
                sleep(delay)
                delay *= 2
                continue
            raise HttpError(0, method, url, str(exc)) from None
    raise HttpError(0, method, url, "retries exhausted")


def request_json(method: str, url: str, headers: dict | None = None, body=None, **kwargs):
    hdrs = {"Accept": "application/json"}
    hdrs.update(headers or {})
    _, _, raw = request(method, url, hdrs, body, **kwargs)
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))
