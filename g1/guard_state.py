#!/usr/bin/env python3
"""G1 发布查漏显式状态持久化与告警去重包装（Python 3.12 标准库）。

设计约束：
- 仅调用同目录只读核心 `gap_check.inspect`；不修改知识库，不自动归档或删除。
- 所有路径与日期均由调用参数显式给出；不读环境变量、宿主名、用户主目录或系统时钟。
- 状态文件必须位于 `--root` 之外；`--init` 仅允许新建，已有状态禁止重置覆盖。
- 损坏状态、布局不符、发布前写入失败均返回 STOP（退出 2）并保留原状态文件不变；已落盘但发布后回读未核实返回 `PUBLISHED_READBACK_UNVERIFIED`（退出 2，保留现场并人工核对，不自动重建）。
- 普通检查不自动将新发现项目加入可信基线；仅首次显式 `--init` 或显式 `--enroll <项目名>` 可纳入对应单个项目。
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


_LAYOUT_FOLDERS = {
    "classic": "10-项目",
    "community": "projects",
    "legacy-public": "projects",
    "v2": "02-Projects-项目",
}


def _normalize_layout(layout: str) -> str:
    if not isinstance(layout, str):
        raise ValueError("STATE_SCHEMA_INVALID")
    low = layout.strip().casefold()
    if low == "legacy":
        return "legacy-public"
    if low in _LAYOUT_FOLDERS:
        return low
    raise ValueError("STATE_SCHEMA_INVALID")


def _load_state(path: Path, expected_layout: str) -> dict:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_STATE_BYTES:
        raise ValueError("STATE_FILE_INVALID")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("STATE_SCHEMA_INVALID")
    if not (set(data.keys()) <= {"schema", "trusted", "known", "alerts", "layout"}):
        raise ValueError("STATE_SCHEMA_INVALID")
    schema_val = data.get("schema")
    if isinstance(schema_val, bool) or schema_val != 2:
        raise ValueError("STATE_SCHEMA_INVALID")
    if "layout" in data:
        raw_layout = data["layout"]
        if not isinstance(raw_layout, str):
            raise ValueError("STATE_SCHEMA_INVALID")
        actual_layout = _normalize_layout(raw_layout)
    else:
        actual_layout = "classic"
    if actual_layout != _normalize_layout(expected_layout):
        raise ValueError("STATE_LAYOUT_MISMATCH")

    known = data.get("known")
    if not isinstance(known, list) or not all(isinstance(x, str) and bool(x.strip()) for x in known):
        raise ValueError("STATE_SCHEMA_INVALID")

    alerts = data.get("alerts")
    if not isinstance(alerts, list) or not all(isinstance(x, str) for x in alerts):
        raise ValueError("STATE_SCHEMA_INVALID")

    trusted = data.get("trusted")
    if not isinstance(trusted, dict):
        raise ValueError("STATE_SCHEMA_INVALID")
    for proj_name, entry in trusted.items():
        if not isinstance(proj_name, str) or not proj_name.strip():
            raise ValueError("STATE_SCHEMA_INVALID")
        if not isinstance(entry, dict) or set(entry.keys()) != {"versions", "record"}:
            raise ValueError("STATE_SCHEMA_INVALID")
        rec = entry["record"]
        if rec is not None and (not isinstance(rec, str) or not rec.strip()):
            raise ValueError("STATE_SCHEMA_INVALID")
        versions = entry["versions"]
        if not isinstance(versions, dict) or not versions:
            raise ValueError("STATE_SCHEMA_INVALID")
        for fam_key, fam_val in versions.items():
            if not isinstance(fam_key, str) or not fam_key.strip():
                raise ValueError("STATE_SCHEMA_INVALID")
            if not isinstance(fam_val, dict) or set(fam_val.keys()) != {"file", "version"}:
                raise ValueError("STATE_SCHEMA_INVALID")
            fpath = fam_val["file"]
            fver = fam_val["version"]
            if not isinstance(fpath, str) or not fpath.strip():
                raise ValueError("STATE_SCHEMA_INVALID")
            if not isinstance(fver, str) or not gap_check.V.fullmatch(fver):
                raise ValueError("STATE_SCHEMA_INVALID")
    return data


def _registered_project_names(root: Path, layout: str) -> list[str]:
    folder = _LAYOUT_FOLDERS[_normalize_layout(layout)]
    index = gap_check.read(root / "AI-INDEX.md")
    project_re = re.compile(gap_check.PROJECT.format(folder=re.escape(folder)))
    return list(dict.fromkeys(x.replace("%20", " ") for x in project_re.findall(index)))


def _write_temp_state(directory: Path, payload: dict) -> Path:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > _MAX_STATE_BYTES:
        raise ValueError("STATE_TOO_LARGE")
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

    try:
        canon_layout = _normalize_layout(layout)
    except ValueError:
        return {"status": "STOP", "reason": "INVALID_LAYOUT", "read_only_vault": True, "state_written": False}, 2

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
    orig_known: set[str] = set()
    orig_trusted: set[str] = set()
    orig_alerts: set[str] = set()
    if init:
        if state_path.exists():
            return {"status": "STOP", "reason": "STATE_ALREADY_EXISTS", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
    else:
        if not state_path.exists():
            return {"status": "STOP", "reason": "STATE_MISSING", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
        try:
            prev = _load_state(state_path, canon_layout)
        except (OSError, ValueError, UnicodeDecodeError):
            return {"status": "STOP", "reason": "STATE_INVALID", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
        orig_known = set(prev["known"])
        orig_trusted = set(prev["trusted"])
        orig_alerts = set(prev["alerts"])

    if init:
        try:
            report = gap_check.inspect(root, None, init=True, enroll=None, today=today, layout=canon_layout)
        except (KeyError, ValueError, OSError, UnicodeError) as exc:
            return {"status": "STOP", "reason": str(exc), "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
    else:
        assert prev is not None
        effective_prev = json.loads(json.dumps(prev))
        try:
            reg_names = _registered_project_names(root, canon_layout)
        except (ValueError, OSError, UnicodeError):
            reg_names = []
        # Prevent gap_check.inspect from auto-enrolling any project other than the explicit --enroll target.
        effective_prev["known"] = sorted(orig_known | {n for n in reg_names if n != enroll})
        try:
            report = gap_check.inspect(root, effective_prev, init=False, enroll=enroll, today=today, layout=canon_layout)
        except (KeyError, ValueError, OSError, UnicodeError) as exc:
            return {"status": "STOP", "reason": str(exc), "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2

        allowed_trusted = orig_trusted | ({enroll} if enroll else set())
        if not (set(report["next_state"]["trusted"].keys()) <= allowed_trusted):
            return {"status": "STOP", "reason": "TRUST_SCOPE_VIOLATION", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2

        for issue in report["issues"]:
            if issue.get("kind") == "NEW_SCOPE":
                proj = issue.get("project")
                if proj not in orig_known and proj != enroll:
                    issue["detail"] = "未纳入可信基线的新项目，需显式 --enroll 纳入，不自动建立信任"
        alert_keys = sorted(set(gap_check.issue_key(i) for i in report["issues"]))
        report["next_state"]["alerts"] = alert_keys
        report["new_alert"] = bool(set(alert_keys) - orig_alerts)
        report["next_state"]["known"] = sorted(
            orig_known
            | set(report["unsupported"])
            | set(report["enrolled"])
            | set(report["next_state"]["trusted"].keys())
        )

    next_state = report["next_state"]
    tmp: Path | None = None
    published = False
    try:
        tmp = _write_temp_state(state_path.parent, next_state)
        if init:
            os.link(tmp, state_path)
            published = True
            _unlink_quiet(tmp)
            tmp = None
        else:
            os.replace(tmp, state_path)
            published = True
            tmp = None
    except FileExistsError:
        _unlink_quiet(tmp)
        return {"status": "STOP", "reason": "STATE_ALREADY_EXISTS", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
    except ValueError as exc:
        _unlink_quiet(tmp)
        reason = "STATE_TOO_LARGE" if str(exc) == "STATE_TOO_LARGE" else "STATE_WRITE_FAILED"
        return {"status": "STOP", "reason": reason, "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2
    except (OSError, UnicodeDecodeError):
        _unlink_quiet(tmp)
        if published:
            return {
                "status": "STOP",
                "reason": "PUBLISHED_READBACK_UNVERIFIED",
                "read_only_vault": True,
                "state_written": True,
                "published": True,
                "readback_verified": False,
                "action": "状态文件已落盘但发布后回读未核实，请保留现场并人工核对目标状态文件，勿自动重建。",
            }, 2
        return {"status": "STOP", "reason": "STATE_WRITE_FAILED", "read_only_vault": True, "state_written": False, "published": False, "readback_verified": False}, 2

    try:
        reloaded = _load_state(state_path, canon_layout)
        if reloaded != next_state:
            raise ValueError("STATE_READBACK_MISMATCH")
    except (OSError, ValueError, UnicodeDecodeError):
        return {
            "status": "STOP",
            "reason": "PUBLISHED_READBACK_UNVERIFIED",
            "read_only_vault": True,
            "state_written": True,
            "published": True,
            "readback_verified": False,
            "action": "状态文件已落盘但发布后回读未核实，请保留现场并人工核对目标状态文件，勿自动重建。",
        }, 2

    out = dict(report)
    out["state_written"] = True
    out["published"] = True
    out["readback_verified"] = True
    out["new_alert_means_delivery"] = False
    out["can_move"] = False
    return out, (1 if out.get("issues") else 0)


def main(argv: list[str] | None = None) -> int:
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--root", required=True, help="显式知识库根目录")
    parser.add_argument("--today", required=True, help="显式复核日 YYYY-MM-DD")
    parser.add_argument("--state-file", required=True, help="库外显式状态 JSON 文件路径")
    parser.add_argument("--layout", choices=("classic", "community", "legacy", "legacy-public", "v2"), default="classic")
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
