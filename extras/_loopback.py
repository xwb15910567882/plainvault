"""Shared loopback-only HTTP helper (no proxy, no redirects, stdlib only)."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import re
import sys
from urllib.parse import urlsplit

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class LoopbackError(ValueError):
    """Raised when an endpoint or loopback HTTP exchange violates policy."""


def _emit_arg_error() -> None:
    sys.stderr.write(json.dumps({"ok": False, "error": "INVALID_ARGUMENTS"}, ensure_ascii=False) + "\n")


class _SafeParser(argparse.ArgumentParser):
    """ArgumentParser that never echoes raw paths, tokens, or user values."""

    def error(self, message: str) -> None:  # noqa: ARG002
        _emit_arg_error()
        raise SystemExit(2)


def parse_loopback_endpoint(endpoint: str, *, allowed_paths: tuple[str, ...]) -> tuple[str, int, str]:
    """Parse and strictly validate a literal HTTP loopback URL."""
    if not isinstance(endpoint, str) or not endpoint.strip() or _CONTROL_RE.search(endpoint):
        raise LoopbackError("INVALID_ENDPOINT")
    try:
        parsed = urlsplit(endpoint.strip())
    except ValueError as exc:
        raise LoopbackError("INVALID_ENDPOINT") from exc
    if parsed.scheme != "http":
        raise LoopbackError("NON_LOOPBACK_ENDPOINT")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise LoopbackError("INVALID_ENDPOINT")
    host = parsed.hostname
    if not host:
        raise LoopbackError("INVALID_ENDPOINT")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        # Reject DNS names such as "localhost" to prevent hosts-file / resolver redirection.
        raise LoopbackError("NON_LOOPBACK_ENDPOINT") from exc
    if not ip.is_loopback:
        raise LoopbackError("NON_LOOPBACK_ENDPOINT")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LoopbackError("INVALID_ENDPOINT") from exc
    if port is None or port < 1 or port > 65535:
        raise LoopbackError("INVALID_ENDPOINT")
    if parsed.path not in allowed_paths:
        raise LoopbackError("INVALID_ENDPOINT_PATH")
    return str(ip), port, parsed.path


def loopback_request_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout: float = 15.0,
    max_response_bytes: int = 65536,
) -> object:
    """Issue one direct HTTP/1.1 request to a validated loopback IP with zero redirects."""
    if method not in ("GET", "POST"):
        raise LoopbackError("METHOD_NOT_ALLOWED")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
        raise LoopbackError("INVALID_TIMEOUT")
    if timeout < 1.0 or timeout > 60.0:
        raise LoopbackError("INVALID_TIMEOUT")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise LoopbackError("NON_LOOPBACK_ENDPOINT") from exc
    if not ip.is_loopback:
        raise LoopbackError("NON_LOOPBACK_ENDPOINT")

    req_headers: dict[str, str] = {"Connection": "close"}
    if headers:
        req_headers.update(headers)
    if body_bytes is not None:
        req_headers.setdefault("Content-Length", str(len(body_bytes)))

    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(str(ip), port, timeout=float(timeout))
        conn.request(method, path, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            resp.close()
            raise LoopbackError("REDIRECT_FORBIDDEN")
        if resp.status != 200:
            resp.close()
            raise LoopbackError(f"HTTP_STATUS_{resp.status}")
        raw = resp.read(max_response_bytes + 1)
        if len(raw) > max_response_bytes:
            raise LoopbackError("RESPONSE_TOO_LARGE")
    except LoopbackError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise LoopbackError("ENDPOINT_UNREACHABLE") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    try:
        text = raw.decode("utf-8")
        return json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise LoopbackError("INVALID_SERVER_JSON") from exc
