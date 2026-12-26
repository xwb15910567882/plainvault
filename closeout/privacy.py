"""Deterministic, shared local privacy screening and opt-in intake filters.

This is a conservative risk detector, not a sensitivity classifier, identity
proof, or guarantee that a message contains no private data. All checks use
a normalization-only copy; original approved-for-review text is not changed
by normalization. Actual disclosure and formal retention still need a human
decision; a loopback endpoint is not proof its service never forwards/logs data.
"""
from __future__ import annotations

import re
import unicodedata

MAX_SAFE_TEXT_LEN = 3000

# These regex names remain for compatibility with older code. For decisions,
# use is_safe_for_screening() rather than any individual pattern.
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

# Explicit credential markers and conservative short token patterns. Unlike
# the general P3 long-string heuristic, these also catch recognizable short
# naked PATs and access-key IDs. A key ID is not by itself authentication;
# it is still high-risk metadata. Bounded gaps allow ordinary line wrapping
# or grouping without removing arbitrary prose/Chinese punctuation.
_GAP = r"[ \t\r\n]{0,3}"
_TOKEN_CHAR = r"[A-Za-z0-9_-]"
_AWS_CHAR = r"[A-Z0-9]"
_AWS_GAP = r"[ \t\r\n-]{0,3}"

def _wrapped_prefix(name: str) -> str:
    return _GAP.join(re.escape(c) for c in name)

_CREDENTIAL_FORMAT = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + r"(?:" + "|".join(_wrapped_prefix(x) for x in (
        "glpat", "gldt", "glrt", "sk", "xoxb", "xoxp", "xoxa", "xoxr",
        "xapp", "pypi",
    )) + r")" + _GAP + r"-" + _GAP
    + r"(?:" + _TOKEN_CHAR + _GAP + r"){16}"
    + r"|(?:" + "|".join(_wrapped_prefix(x) for x in (
        "ghp", "gho", "ghu", "ghs", "ghr", "github_pat", "npm", "hf",
    )) + r")" + _GAP + r"_" + _GAP
    + r"(?:" + _TOKEN_CHAR + _GAP + r"){16}"
    + r"|(?:" + _wrapped_prefix("AKIA") + "|" + _wrapped_prefix("ASIA") + r")"
    + _AWS_GAP + r"(?:" + _AWS_CHAR + _AWS_GAP + r"){16}"
    + r"|AIza(?:" + _TOKEN_CHAR + _GAP + r"){20}"
    + r"|eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}"
    + r")", re.IGNORECASE,
)
# Recognizable values following an explicit credential or personal identifier
# label, including Chinese phrasing rather than colon/value only. Do not
# treat ordinary mentions of work, study, AI or names as a new risk category.
_EXPLICIT_VALUE = re.compile(
    r"(?:api[ _-]?key|access[ _-]?token|secret[ _-]?key|private[ _-]?key|"
    r"client[ _-]?secret|password|密钥|口令|访问令牌|验证码|密码|"
    r"真实姓名|姓名|证件号码|身份证号码|身份证号|联系方式|电话号码|"
    r"家庭住址|家庭地址|住址|银行卡号|银行账号|社保号码)"
    r"\s*(?:[:=]|是|为|如下|值为)\s*\S",
    re.IGNORECASE,
)
_PHONE_GROUPED = re.compile(
    r"(?<!\d)(?:\+?86[ \t-]{0,2})?\(?1[3-9]\d\)?[ \t-]{0,2}"
    r"\d{4}[ \t-]{0,2}\d{4}(?!\d)"
)
_PRIVATE_PATH = re.compile(r"(?:[a-z]:[\\/]|\\\\[^\\\s]+\\|/(?:home|Users)/[^\s/]+/|~/)", re.I)
# Base64-style opaque strings with punctuation evade the old long [a-z0-9_-]
# test. Recognize sizeable mixed chunks, including a small number of wrapped
# groups. This deliberately means "risky opaque data", not "proven secret".
_OPAQUE_RUN = re.compile(
    r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{6,}"
    r"(?:[ \t\r\n]{1,3}[A-Za-z0-9+/=]{6,}){0,8}(?![A-Za-z0-9+/=])"
)
_DASHES = str.maketrans({ch:"-" for ch in "\u2010\u2011\u2012\u2013\u2014\u2212"})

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


def _safe_chars(text: str) -> bool:
    return all(
        unicodedata.category(ch) not in ("Cf","Cs")
        and (unicodedata.category(ch)!="Cc" or ch in "\n\r\t")
        for ch in text
    )


def _normalize_for_check(text: str) -> str | None:
    """Normalize for detection only; never use this value as the saved text."""
    if not isinstance(text,str) or len(text)>MAX_SAFE_TEXT_LEN or not _safe_chars(text):
        return None
    normalized=unicodedata.normalize("NFKC",text).translate(_DASHES)
    if len(normalized)>MAX_SAFE_TEXT_LEN or not _safe_chars(normalized):
        return None
    return normalized


def _opaque_shaped(text: str) -> bool:
    for match in _OPAQUE_RUN.finditer(text):
        value="".join(match.group().split())
        if (len(value)>=32 and any(ch in "+/=" for ch in value)
                and any("A"<=ch<="Z" for ch in value)
                and any("a"<=ch<="z" for ch in value)
                and any("0"<=ch<="9" for ch in value)):
            return True
    return False


def _explicit_risk(normalized: str) -> bool:
    return bool(
        SENSITIVE.search(normalized) or PREVIEW_SECRET_RE.search(normalized)
        or _CREDENTIAL_FORMAT.search(normalized) or _EXPLICIT_VALUE.search(normalized)
        or _PHONE_GROUPED.search(normalized) or _PRIVATE_PATH.search(normalized)
        or _opaque_shaped(normalized)
    )


def has_explicit_sensitive_pattern(text: str) -> bool:
    """Conservative explicit-pattern helper for already structurally checked fields.

    Invalid/overlong/control-bearing values also return True. This intentionally
    excludes the generic P3 long-string/topic-word heuristics so it can assist
    a separate provider-specific ID validator. It is not an ID validator and
    must never authorize a free-form field or substitute for the full text gate.
    """
    normalized=_normalize_for_check(text)
    return normalized is None or _explicit_risk(normalized)


def is_safe_for_screening(text: str) -> bool:
    """Unified local risk gate for intake, preview, model input and export.

    False means hide/block the original, not rewrite it. True is only a
    heuristic pass; it does not establish safety, ownership or authorization.
    """
    normalized=_normalize_for_check(text)
    return (
        normalized is not None and not _explicit_risk(normalized)
        and not RX_PRIV.search(normalized) and not RX_SENSITIVE_CN.search(normalized)
    )


def p3_safe(text: str) -> bool:
    """Compatibility alias: callers must not use a weaker privacy lane."""
    return is_safe_for_screening(text)


def preview_snippet(raw: str, limit: int = 34, *, is_title: bool = False) -> str:
    """Format safe preview in memory; title is not exempt from the risk gate."""
    if not isinstance(raw,str):
        return ""
    if not raw.strip():
        return ""
    # Gate the complete original before clipping/formatting a harmless snippet.
    if not is_safe_for_screening(raw):
        return "含敏感词预览已隐藏"
    text=" ".join(raw.split())
    return text if len(text)<=limit else text[:limit]+"…"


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
