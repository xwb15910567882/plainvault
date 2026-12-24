"""Deterministic offline privacy gates and opt-in intake prefilters.

"""
from __future__ import annotations

import re
import unicodedata

MAX_SAFE_TEXT_LEN = 3000

SENSITIVE = re.compile(
    r"(?i)(?:api[_ -]?key|token|secret|password|密钥|口令|验证码|密码|身份证|手机号)\s*[:：=\s]|"
    r"-----BEGIN [A-Z ]+PRIVATE KEY-----|[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}|"
    r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)|(?<!\d)\d{17}[\dX](?!\d)"
)

PREVIEW_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|"
    r"(?:api[_-]?key|secret|access[_-]?token)\s*[:=]\s*\S{8,}|bearer\s+\S{12,})",
    re.IGNORECASE,
)

RX_PRIV = re.compile(
    r"https?://|www\.|[a-z]:\\|[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b\d{6,}\b|[a-z0-9_-]{28,}|"
    r"(?:[A-Za-z]{2,12} ){2,}[A-Z][a-z]+|"
    "\u5bc6\u7801|\u9a8c\u8bc1\u7801|\u53e3\u4ee4|\u767b\u5f55\u540d|\u901a\u8baf\u5f55|"
    "\u624b\u673a\u53f7|\u8d26\u53f7|\u94f6\u884c\u5361|\u4f4f\u5740|\u8eab\u4efd\u8bc1|"
    "\u771f\u540d|\u7535\u8bdd\u53f7|\u5355\u4f4d\u540d|\u90ae\u7bb1|\u533b\u9662|"
    "\u75c5\u5386|\u4f4f\u9662|\u533b\u7597|\u65b0\u95fb\u5ba2\u6237\u540d|\u75c5\u60c5|"
    "\u6807\u975e\u516c\u5f00|\u6211\u53eb|\u540d\u5b57\u53eb",
    re.I,
)

RX_SENSITIVE_CN = re.compile(
    r"隐私|亲属|地址|账号|凭据|工资|银行卡|病例|病历|住址|密码|武器|漏洞|绕过|破解|提权"
)

KEEP = (False, "keep_for_review")
SKIP = (True, "verified_one_batch_option")


def p3_safe(text: str) -> bool:
    """Return True only when text passes the deterministic local privacy gate."""
    if not isinstance(text, str):
        return False
    if RX_PRIV.search(unicodedata.normalize("NFKC", text)):
        return False
    if RX_SENSITIVE_CN.search(text):
        return False
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cs") or (cat == "Cc" and ch not in "\n\r\t"):
            return False
    return True


def is_safe_for_screening(text: str) -> bool:
    """Combined deterministic safety gate matching closeout.run + p3_safe."""
    if not isinstance(text, str) or len(text) > MAX_SAFE_TEXT_LEN:
        return False
    if SENSITIVE.search(text):
        return False
    return p3_safe(text)


def preview_snippet(raw: str, limit: int = 34, *, is_title: bool = False) -> str:
    """Format a safe, single-line human-readable preview (memory-only, never persisted)."""
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.split())
    if not text:
        return ""
    if not is_title and (PREVIEW_SECRET_RE.search(raw) or SENSITIVE.search(raw)):
        return "含敏感词预览已隐藏"
    return text if len(text) <= limit else text[:limit] + "…"


def exclude_one_batch_option(selection: dict, card: dict) -> tuple[bool, str]:
    """Opt-in intake filter for verified UI option receipts (ported from p3_one_batch_prefilter)."""
    if type(selection) is not dict or type(card) is not dict:
        return KEEP
    if selection.get("provider_verified") is not True or card.get("provider_verified") is not True:
        return KEEP
    if selection.get("role") != "user" or selection.get("event_kind") != "option_selection":
        return KEEP
    if selection.get("source_selection_cleared", False) is not False:
        return KEEP
    convo = card.get("conversation_id")
    parent = card.get("message_id")
    if type(convo) is not str or not convo or type(parent) is not str or not parent:
        return KEEP
    if selection.get("conversation_id") != convo or selection.get("reply_to_id") != parent:
        return KEEP
    chosen = selection.get("selected")
    options = card.get("options")
    scopes = card.get("scope_by_option")
    if type(chosen) is not int or type(options) not in (list, tuple) or type(scopes) not in (list, tuple):
        return KEEP
    if len(scopes) != len(options) or not 0 <= chosen < len(options) or len(options) < 2:
        return KEEP
    if any(type(o) is not str or not o.strip() for o in options) or len(set(options)) != len(options):
        return KEEP
    if scopes[chosen] != "one_batch" or selection.get("text") != options[chosen]:
        return KEEP
    return SKIP
