import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Offline project checks")
    modes = parser.add_subparsers(dest="mode", required=True)
    brief = modes.add_parser("brief")
    brief.add_argument("current", type=Path)
    brief.add_argument("--compare", type=Path)
    backup = modes.add_parser("snapshot")
    backup.add_argument("report", type=Path)
    backup.add_argument("--source", required=True)
    backup.add_argument("--days", type=int, required=True)
    backup.add_argument("--now", type=datetime.fromisoformat, help="ISO timestamp with timezone for replay")
    args = parser.parse_args()
    if args.mode == "brief":
        document = render(args.current)
        if args.compare:
            if read_local(args.compare).decode("utf-8-sig").replace("\r\n", "\n") != document:
                sys.exit("POINTER_MISMATCH")
            print("MATCH")
        else:
            sys.stdout.buffer.write(document.encode())
    else:
        report = json.loads(read_local(args.report).decode("utf-8-sig"))
        if args.now and args.now.tzinfo is None:
            raise ValueError("timezone required")
        result = snapshot(report, args.source, args.days, args.now or datetime.now(timezone.utc))
        if result != "RECENT_REPORT":
            sys.exit(result)
        print(result)


def read_local(path):
    if path.anchor or ".." in path.parts or ":" in str(path):
        raise ValueError
    for item in (*reversed(path.parents), path):
        if item.is_symlink() or item.is_junction():
            raise ValueError
    if not path.is_file():
        raise ValueError
    return path.read_bytes()


def render(path):
    raw = read_local(path)
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    start, end = "<!-- current-brief:start -->", "<!-- current-brief:end -->"
    if path.name != "CURRENT.md" or text.count(start) != 1 or text.count(end) != 1:
        raise ValueError
    match = re.search(rf"(?ms)^{start}\n(.*?)\n{end}$", text)
    if not match or not match[1].strip():
        raise ValueError
    body = match[1].strip("\n")
    revision = hashlib.sha256(body.encode()).hexdigest().upper()
    if len(text.splitlines()) > 150 or len(raw) > 20480:
        print("LONG_CURRENT: review manually", file=sys.stderr)
    label = json.dumps(path.as_posix(), ensure_ascii=False)
    return (f"---\ndoc_type: current_execution_mirror\nsource_path: {label}\n"
            f"source_section: current-brief\nsource_revision_id: {revision}\n"
            f"short_revision_id: {revision[:8]}\n---\n{body}\n")


def snapshot(report, source, days, now):
    if not source.strip() or days < 0:
        raise ValueError
    records = report if isinstance(report, list) else [report]
    matches = []
    for row in records:
        if row["source"]["path"] != source:
            continue
        stamp = datetime.fromisoformat(row["endTime"])
        if stamp.tzinfo is None:
            raise ValueError
        matches.append((stamp, row))
    if not matches:
        return "NO_SNAPSHOT"
    latest = max(t for t, _ in matches)
    rows = [r for t, r in matches if t == latest]
    if len(rows) != 1 or latest > now:
        return "UNKNOWN"
    row = rows[0]
    errors = row["stats"]["errorCount"]
    if type(errors) is not int or errors < 0 or row.get("incompleteReason"):
        return "UNKNOWN"
    if errors:
        return "SNAPSHOT_ERRORS"
    if now - latest > timedelta(days=days):
        return "STALE"
    return "RECENT_REPORT"


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, OverflowError):
        sys.exit("UNKNOWN: check local input, markers, timestamps and permissions")
