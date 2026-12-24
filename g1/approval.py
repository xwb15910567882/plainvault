"""Shared approval rules for G1 release and read-only checks."""
import re


BATCH = re.compile(r"(?<![A-Za-z0-9_-])(?:Sentinel_[A-Za-z0-9_-]{6,100}|D-[0-9]{3,8})(?![A-Za-z0-9_-])")


def approval_line(lines, batch, old, new):
    token = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(batch) + r"(?![A-Za-z0-9_-])")
    proof = [line for line in lines if token.search(line)
             and re.search("批准|撤回|撤销|否决|作废|拒绝", line)]
    if len(proof) != 1:
        return None
    line = proof[0]
    if (set(BATCH.findall(line)) == {batch}
            and bool(re.match(r"^- (?:用户)?明确批准", line))
            and not re.search("未批准|不批准|待批准|未生效|撤回|撤销|否决|作废|拒绝", line)
            and all(re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])", line)
                    for path in (old, new))):
        return line.strip()
    return None


def approved(lines, batch, old, new):
    return approval_line(lines, batch, old, new) is not None
