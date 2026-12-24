"""Optional P2 Syncthing loopback read-only status adapter (stdlib only).

Security guarantees:
- GET requests only (`/rest/system/ping`, `/rest/db/status`, `/rest/db/completion`).
- Literal loopback IP only; no redirects, no proxy usage, no external fallback.
- API key is read strictly from an explicit `--api-key-file` (regular file, no symlinks/junctions,
  never echoed in stdout/stderr/errors).
- Read-only local status does NOT independently prove remote device readback.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from pathlib import Path, PureWindowsPath
from typing import Sequence

from ._loopback import LoopbackError, _SafeParser, loopback_request_json, parse_loopback_endpoint

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_MAX_KEY_BYTES = 4096
_IDLE_STATES = frozenset({"idle"})
_BUSY_STATES = frozenset(
    {"scanning", "scan-waiting", "sync-preparing", "syncing", "sync-waiting", "cleaning", "clean-waiting"}
)
_ERROR_STATES = frozenset({"error"})
_ALLOWED_STATES = _IDLE_STATES | _BUSY_STATES | _ERROR_STATES


def _is_unc(path_str: str) -> bool:
    if not isinstance(path_str, str):
        return False
    if len(path_str) >= 2 and path_str[0] in ("\\", "/") and path_str[1] in ("\\", "/"):
        return True
    try:
        return PureWindowsPath(path_str).drive.startswith("\\\\")
    except ValueError:
        return True


def _is_unsupported_win_form(path_str: str) -> bool:
    if os.name != "nt" or not isinstance(path_str, str) or _is_unc(path_str):
        return False
    try:
        pw = PureWindowsPath(path_str)
    except ValueError:
        return True
    return bool(pw.drive) != bool(pw.root)


def _check_component(path: Path) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise LoopbackError("API_KEY_FILE_MISSING") from exc
    except OSError as exc:
        raise LoopbackError("API_KEY_FILE_UNREADABLE") from exc
    if stat.S_ISLNK(st.st_mode):
        raise LoopbackError("UNSAFE_LINK_DETECTED")
    if _REPARSE_ATTR and (getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR):
        raise LoopbackError("UNSAFE_LINK_DETECTED")
    if hasattr(path, "is_junction"):
        try:
            if path.is_junction():
                raise LoopbackError("UNSAFE_LINK_DETECTED")
        except OSError as exc:
            raise LoopbackError("UNSAFE_LINK_DETECTED") from exc
    return st


def _read_api_key_file(path_str: str) -> str:
    if not isinstance(path_str, str) or not path_str.strip() or _CONTROL_RE.search(path_str):
        raise LoopbackError("INVALID_API_KEY_PATH")
    if _is_unc(path_str):
        raise LoopbackError("UNC_PATH_REJECTED")
    if _is_unsupported_win_form(path_str):
        raise LoopbackError("UNSUPPORTED_PATH_FORM")

    raw = Path(path_str)
    if raw.is_absolute():
        cursor = Path(raw.anchor)
        parts = list(raw.parts[1:])
        st = _check_component(cursor)
    else:
        try:
            cwd = Path(os.getcwd())
        except OSError as exc:
            raise LoopbackError("API_KEY_FILE_UNREADABLE") from exc
        if _is_unc(str(cwd)):
            raise LoopbackError("UNC_PATH_REJECTED")
        cursor = Path(cwd.anchor)
        st = _check_component(cursor)
        for seg in cwd.parts[1:]:
            cursor = cursor / seg
            st = _check_component(cursor)
        parts = [p for p in re.split(r"[\\/]+", path_str) if p]

    for seg in parts:
        if seg == ".":
            continue
        if seg == "..":
            _check_component(cursor)
            cursor = cursor.parent
            st = _check_component(cursor)
            continue
        cursor = cursor / seg
        st = _check_component(cursor)

    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_KEY_BYTES:
        raise LoopbackError("INVALID_API_KEY_FILE")
    try:
        key = cursor.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise LoopbackError("API_KEY_FILE_UNREADABLE") from exc
    if not key or _CONTROL_RE.search(key):
        raise LoopbackError("INVALID_API_KEY_VALUE")
    return key


def query_syncthing_folder(
    endpoint: str,
    api_key_file: str,
    folder_id: str,
    *,
    timeout: float = 10.0,
) -> dict[str, object]:
    """Query read-only Syncthing status for one folder over literal loopback HTTP."""
    host, port, _ = parse_loopback_endpoint(endpoint, allowed_paths=("", "/"))
    if not isinstance(folder_id, str) or not _FOLDER_ID_RE.fullmatch(folder_id):
        raise LoopbackError("INVALID_FOLDER_ID")
    api_key = _read_api_key_file(api_key_file)
    headers = {"X-API-Key": api_key}

    ping = loopback_request_json(host, port, "GET", "/rest/system/ping", headers=headers, timeout=timeout)
    if not isinstance(ping, dict) or ping.get("ping") != "pong":
        raise LoopbackError("INVALID_SERVER_JSON")

    status_data = loopback_request_json(
        host,
        port,
        "GET",
        f"/rest/db/status?folder={folder_id}",
        headers=headers,
        timeout=timeout,
    )
    comp_data = loopback_request_json(
        host,
        port,
        "GET",
        f"/rest/db/completion?folder={folder_id}",
        headers=headers,
        timeout=timeout,
    )
    if not isinstance(status_data, dict) or not isinstance(comp_data, dict):
        raise LoopbackError("INVALID_SERVER_JSON")

    raw_state = status_data.get("state")
    if not isinstance(raw_state, str) or raw_state not in _ALLOWED_STATES:
        raise LoopbackError("INVALID_SYNCTHING_STATUS")
    if "needBytes" not in status_data or "needItems" not in status_data:
        raise LoopbackError("INVALID_SYNCTHING_STATUS")
    need_bytes = status_data["needBytes"]
    need_items = status_data["needItems"]
    if type(need_bytes) is not int or need_bytes < 0 or type(need_items) is not int or need_items < 0:
        raise LoopbackError("INVALID_SYNCTHING_STATUS")
    if "completion" not in comp_data:
        raise LoopbackError("INVALID_SYNCTHING_STATUS")
    raw_pct = comp_data["completion"]
    if (
        isinstance(raw_pct, bool)
        or not isinstance(raw_pct, (int, float))
        or not math.isfinite(raw_pct)
    ):
        raise LoopbackError("INVALID_SYNCTHING_STATUS")
    completion_pct = float(raw_pct)
    if completion_pct < 0.0 or completion_pct > 100.0:
        raise LoopbackError("INVALID_SYNCTHING_STATUS")

    if raw_state in _ERROR_STATES:
        out_status, out_reason = "FAIL", "SYNCTHING_FOLDER_ERROR"
    elif raw_state in _BUSY_STATES or need_bytes > 0 or need_items > 0 or completion_pct < 100.0:
        out_status, out_reason = "WARN", "SYNC_PENDING"
    else:
        out_status, out_reason = "PASS", "LOCAL_STATE_IDLE"

    return {
        "schema": 1,
        "status": out_status,
        "reason": out_reason,
        "read_only": True,
        "folder_id": folder_id,
        "state": raw_state,
        "need_bytes": need_bytes,
        "need_items": need_items,
        "completion_pct": completion_pct,
        "note": "Local Syncthing status is read-only and does not independently prove remote device readback.",
    }


def build_parser() -> _SafeParser:
    parser = _SafeParser(
        prog="extras.syncthing_adapter",
        description="Optional loopback-only read-only Syncthing status adapter.",
    )
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--api-key-file", required=True)
    parser.add_argument("--folder", required=True)
    parser.add_argument("--timeout", type=float, default=10.0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    try:
        result = query_syncthing_folder(args.endpoint, args.api_key_file, args.folder, timeout=args.timeout)
    except LoopbackError as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": str(exc), "read_only": True}, ensure_ascii=False) + "\n")
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
