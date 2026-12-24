#!/usr/bin/env python3
"""G1 发布查漏显式状态持久化与告警去重包装（Python 3.12 标准库）。

设计约束：
- 仅调用同目录只读核心 `gap_check.inspect`；不修改知识库，不自动归档或删除。
- 所有路径与日期均由调用参数显式给出；不读环境变量、宿主名、用户主目录或系统时钟。
- 状态文件必须位于 `--root` 之外；`--init` 仅允许新建，已有状态禁止重置覆盖。
- 损坏状态、布局不符、写入失败均返回 STOP（退出 2）并保留原状态文件不变。
- `new_alert` 仅表示出现未曾记录的新问题，不代表通知已送达。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path, PureWindowsPath

if __package__:
    from . import gap_check
else:
    import gap_check

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_MAX_STATE_BYTES = 2 * 1024 * 1024


def _emit_err(reason: str) -> int:
    sys.stderr.write(json.dumps({"status": "STOP", "reason": reason, "read_only_vault": True, "state_written": False}, ensure_ascii=False) + "\n")
    return 2


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: ARG002
        _emit_err("INVALID_ARGUMENTS")
        raise SystemExit(2)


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


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if hasattr(path, "is_junction"):
        try:
            if path.is_junction():
                return True
        except OSError:
            return True
    if _REPARSE_ATTR:
        try:
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR:
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


def _check_component(path: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "PATH_NOT_FOUND"
    except OSError:
        return None, "PATH_UNREADABLE"
    if stat.S_ISLNK(st.st_mode):
        return None, "UNSAFE_LINK_DETECTED"
    if _REPARSE_ATTR and (getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR):
        return None, "UNSAFE_LINK_DETECTED"
    if _is_link(path):
        return None, "UNSAFE_LINK_DETECTED"
    return st, None


def _validate_path(path_str: str, *, expect_dir: bool) -> tuple[Path | None, str | None]:
    if not isinstance(path_str, str) or not path_str.strip() or _CONTROL_RE.search(path_str):
        return None, "INVALID_PATH"
    if _is_unc(path_str):
        return None, "UNC_PATH_REJECTED"
    if _is_unsupported_win_form(path_str):
        return None, "UNSUPPORTED_PATH_FORM"

    raw = Path(path_str)
    if raw.is_absolute():
        cursor = Path(raw.anchor)
        parts = list(raw.parts[1:])
        st, err = _check_component(cursor)
        if err is not None:
            return None, err
    else:
        try:
            cwd = Path(os.getcwd())
        except OSError:
            return None, "PATH_UNREADABLE"
        if _is_unc(str(cwd)):
            return None, "UNC_PATH_REJECTED"
        cursor = Path(cwd.anchor)
        st, err = _check_component(cursor)
        if err is not None:
            return None, err
        for seg in cwd.parts[1:]:
            cursor = cursor / seg
            st, err = _check_component(cursor)
            if err is not None:
                return None, err
        parts = [p for p in re.split(r"[\\/]+", path_str) if p]

    for seg in parts:
        if seg == ".":
            continue
        if seg == "..":
            st, err = _check_component(cursor)
            if err is not None:
                return None, err
            cursor = cursor.parent
            st, err = _check_component(cursor)
            if err is not None:
                return None, err
            continue
        cursor = cursor / seg
        st, err = _check_component(cursor)
        if err is not None:
            return None, err

    if st is None:
        return None, "PATH_NOT_FOUND"
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        return None, "NOT_A_DIRECTORY"
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        return None, "UNSAFE_FILE_TYPE"
    try:
        return cursor.resolve(strict=True), None
    except OSError:
        return None, "PATH_UNREADABLE"


def _validate_state_path(root: Path, state_str: str) -> tuple[Path | None, str | None]:
    if not isinstance(state_str, str) or not state_str.strip() or _CONTROL_RE.search(state_str):
        return None, "INVALID_STATE_PATH"
    if _is_unc(state_str):
        return None, "UNC_PATH_REJECTED"
    if _is_unsupported_win_form(state_str):
        return None, "UNSUPPORTED_PATH_FORM"
    raw = Path(state_str)
    if not raw.name or raw.name in (".", ".."):
        return None, "INVALID_STATE_PATH"
    parent, p_err = _validate_path(str(raw.parent), expect_dir=True)
    if p_err is not None or parent is None:
        return None, p_err or "INVALID_STATE_PATH"
    target = parent / raw.name
    if target == root or target.is_relative_to(root):
        return None, "STATE_INSIDE_VAULT"
    if _is_link(target):
        return None, "UNSAFE_LINK_DETECTED"
    if target.exists():
        _, f_err = _validate_path(str(target), expect_dir=False)
        if f_err is not None:
            return None, f_err
    return target, None


def _load_state(path: Path, expected_layout: str) -> dict:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_STATE_BYTES:
        raise ValueError("STATE_FILE_INVALID")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.get("schema") != 2
        or not isinstance(data.get("trusted"), dict)
        or not isinstance(data.get("known"), list)
        or not isinstance(data.get("alerts"), list)
    ):
        raise ValueError("STATE_SCHEMA_INVALID")
    actual_layout = data.get("layout", "classic")
    if actual_layout != expected_layout:
        raise ValueError("STATE_LAYOUT_MISMATCH")
    return data


def _write_temp_state(directory: Path, payload: dict) -> Path:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = directory / (".tmp-g1-state-" + uuid.uuid4().hex + ".part")
    try:
        with tmp.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        rb = tmp.read_bytes()
        if rb != data or not isinstance(json.loads(rb.decode("utf-8")), dict):
            raise ValueError("STATE_TEMP_READBACK_FAILED")
        return tmp
    except Exception:
        try:
            if tmp.exists() or _is_link(tmp):
                tmp.unlink()
        except OSError:
            pass
        raise


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() or _is_link(path):
            path.unlink()
    except OSError:
        pass


def run_guard_state(
    root_str: str,
    state_str: str,
    today_str: str,
    *,
    init: bool = False,
    enroll: str | None = None,
    layout: str = "classic",
) -> tuple[dict, int]:
    """Run gap_check.inspect and persist next_state safely outside --root."""
    # Lexical preflight across ALL explicit paths before any filesystem IO.
    for p_str in (root_str, state_str):
        if _is_unc(p_str):
            return {"status": "STOP", "reason": "UNC_PATH_REJECTED", "read_only_vault": True, "state_written": False}, 2
        if _is_unsupported_win_form(p_str):
            return {"status": "STOP", "reason": "UNSUPPORTED_PATH_FORM", "read_only_vault": True, "state_written": False}, 2

    if init and enroll:
        return {"status": "STOP", "reason": "INVALID_OPTIONS", "read_only_vault": True, "state_written": False}, 2

    try:
        today = gap_check.parse_iso_date(today_str)
    except ValueError:
        return {"status": "STOP", "reason": "INVALID_DATE", "read_only_vault": True, "state_written": False}, 2

    root, r_err = _validate_path(root_str, expect_dir=True)
    if r_err is not None or root is None:
        return {"status": "STOP", "reason": r_err or "INVALID_ROOT", "read_only_vault": True, "state_written": False}, 2

    state_path, s_err = _validate_state_path(root, state_str)
    if s_err is not None or state_path is None:
        return {"status": "STOP", "reason": s_err or "INVALID_STATE_PATH", "read_only_vault": True, "state_written": False}, 2

    prev: dict | None = None
    if init:
        if state_path.exists():
            return {"status": "STOP", "reason": "STATE_ALREADY_EXISTS", "read_only_vault": True, "state_written": False}, 2
    else:
        if not state_path.exists():
            return {"status": "STOP", "reason": "STATE_MISSING", "read_only_vault": True, "state_written": False}, 2
        try:
            prev = _load_state(state_path, layout)
        except (OSError, ValueError, UnicodeDecodeError):
            return {"status": "STOP", "reason": "STATE_INVALID", "read_only_vault": True, "state_written": False}, 2

    try:
        report = gap_check.inspect(root, prev, init=init, enroll=enroll, today=today, layout=layout)
    except (KeyError, ValueError, OSError, UnicodeError) as exc:
        return {"status": "STOP", "reason": str(exc), "read_only_vault": True, "state_written": False}, 2

    next_state = report["next_state"]
    tmp: Path | None = None
    try:
        tmp = _write_temp_state(state_path.parent, next_state)
        if init:
            os.link(tmp, state_path)
            _unlink_quiet(tmp)
            tmp = None
        else:
            os.replace(tmp, state_path)
            tmp = None
        reloaded = _load_state(state_path, layout)
        if reloaded != next_state:
            raise ValueError("STATE_READBACK_MISMATCH")
    except FileExistsError:
        _unlink_quiet(tmp)
        return {"status": "STOP", "reason": "STATE_ALREADY_EXISTS", "read_only_vault": True, "state_written": False}, 2
    except (OSError, ValueError, UnicodeDecodeError):
        _unlink_quiet(tmp)
        return {"status": "STOP", "reason": "STATE_WRITE_FAILED", "read_only_vault": True, "state_written": False}, 2

    out = dict(report)
    out["state_written"] = True
    out["new_alert_means_delivery"] = False
    out["can_move"] = False
    return out, (1 if out.get("issues") else 0)


def main(argv: list[str] | None = None) -> int:
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--root", required=True, help="显式知识库根目录")
    parser.add_argument("--today", required=True, help="显式复核日 YYYY-MM-DD")
    parser.add_argument("--state-file", required=True, help="库外显式状态 JSON 文件路径")
    parser.add_argument("--layout", choices=("classic", "community"), default="classic")
    parser.add_argument("--init", action="store_true", help="仅新建首次状态文件（禁止覆盖已有文件）")
    parser.add_argument("--enroll", help="显式补接入项目名")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    out, code = run_guard_state(
        args.root,
        args.state_file,
        args.today,
        init=args.init,
        enroll=args.enroll,
        layout=args.layout,
    )
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
