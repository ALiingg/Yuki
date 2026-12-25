"""Core Privacy Boundary & Visibility Hard-Isolation Policy (P0-A).

Provides generic pattern-based sensitivity classification, channel visibility
resolution, fail-closed visibility allowlists, safe fallback summaries, and
channel/voice/notification/report redaction without hardcoding any real
identities, accounts, or example values.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

SENSITIVITY_LEVELS = ("normal", "restricted", "sensitive")
SENSITIVITY_RANK: dict[str, int] = {
    "normal": 0,
    "restricted": 1,
    "sensitive": 2,
}

_EXTERNAL_CHANNELS = {
    "dingtalk",
    "external",
    "webhook",
    "slack",
    "wecom",
    "feishu",
    "lark",
    "email",
    "ntfy",
    "telegram",
    "discord",
}

# --- Generic secret / credential / private-key patterns ---
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.]{16,}", re.I),
    re.compile(
        r"(?:password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|"
        r"access[_-]?key|totp[_-]?secret|session[_-]?key|cookie|"
        r"密码|口令|秘钥|密钥|私钥|令牌)\s*[:=：]\s*\S+",
        re.I,
    ),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
)

# --- Explicit classification markers ---
_EXPLICIT_SENSITIVE_RE = re.compile(
    r"\[(?:SENSITIVE|SECRET|CONFIDENTIAL|PII|PRIVATE_PII)\]|"
    r"(?:高度敏感|绝密|敏感信息|涉密|个人隐私信息)",
    re.I,
)
_EXPLICIT_RESTRICTED_RE = re.compile(
    r"\[(?:PRIVATE|RESTRICTED|INTERNAL|INTERNAL_ONLY)\]|"
    r"(?:仅限?私聊|请勿外传|禁止外传|内部受限|受限信息|受限核查|私密备忘)",
    re.I,
)

# --- Generic PII patterns ---
# Mainland China 18-digit resident ID number
_CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
# Mainland China 11-digit mobile number
_CN_MOBILE_RE = re.compile(r"(?<!\d)(?:\+?86[\-\s]?)?1[3-9]\d{9}(?!\d)")
# International phone with explicit country code or phone cue
_INTL_PHONE_RE = re.compile(
    r"(?:(?:tel|phone|mobile|手机|电话|联系方式)\s*[:=：]?\s*)?"
    r"\+\d{1,3}[\-\s]?\(?\d{2,4}\)?[\-\s]?\d{3,4}[\-\s]?\d{3,4}\b",
    re.I,
)
# Email address
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# SSN / Bank card when paired with context cues
_SSN_RE = re.compile(r"\b(?:ssn|social\s+security)\s*[:=#]?\s*\d{3}-\d{2}-\d{4}\b", re.I)
_BANK_CARD_RE = re.compile(
    r"(?:银行卡|卡号|bank\s*card|card\s*(?:no|num|number))\s*[:=#：]?\s*\d{12,19}\b",
    re.I,
)

# --- Generic identity mapping / employee ID / account + usage patterns ---
_EMPLOYEE_ID_RE = re.compile(
    r"(?:工号|员工号|员工编号|职员号|emp(?:loyee)?[_\s-]?id|staff[_\s-]?id|badge[_\s-]?(?:no|id))"
    r"\s*(?:[:=#：为是]|\s)\s*[A-Za-z0-9_\-]{3,24}",
    re.I,
)
_IDENTITY_LABEL_VAL_RE = re.compile(
    r"(?:真实姓名|员工姓名|用户姓名|实名|姓名|真名|对应人|归属人|持有人|"
    r"real[_\s-]?name|full[_\s-]?name|employee[_\s-]?name|person[_\s-]?name|identity)"
    r"\s*(?:[:=：为是]|\s)\s*[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]{1,36}",
    re.I,
)
_ACCOUNT_LABEL_VAL_RE = re.compile(
    r"(?:关联账号|子账号|登录名|用户名|账号|帐号|"
    r"account(?:[_\s-]?(?:id|name))?|acct(?:[_\s-]?id)?|login(?:[_\s-]?id)?|user[_\s-]?id|\buid)"
    r"\s*(?:[:=#：为是]|\s)\s*[A-Za-z0-9_.\-@]{3,48}",
    re.I,
)
_ACCOUNT_TOKEN_RE = re.compile(
    r"\b(?:acct|account|emp|staff|uid|usr|member|login)_[A-Za-z0-9_\-]{3,}\b",
    re.I,
)
_USAGE_LABEL_VAL_RE = re.compile(
    r"(?:使用用途|个人用途|消费用途|使用目的|用途|主要用于|用于|个人爱好|兴趣爱好|访问记录|"
    r"purpose|usage|hobby)"
    r"\s*(?:[:=：为是]|\s)\s*[^\s,，。;；\n]{2,48}",
    re.I,
)

# Domain cues used for combination detection (identity + account + usage/purpose)
_IDENTITY_CUE_RE = re.compile(
    r"(?:姓名|实名|真名|真实身份|身份映射|人员|员工|归属人|持有人|对应人|"
    r"real[_\s-]?name|identity|employee|person|owner)",
    re.I,
)
_ACCOUNT_CUE_RE = re.compile(
    r"(?:账号|帐号|登录名|用户名|工号|员工号|子账号|关联账号|"
    r"account|acct|uid|user[_\s-]?id|login[_\s-]?id|emp[_\s-]?id)",
    re.I,
)
_USAGE_CUE_RE = re.compile(
    r"(?:用途|使用目的|主要用于|用于|消费记录|使用记录|访问记录|个人爱好|行为记录|偏好记录|"
    r"purpose|usage|hobby|activity\s+log|audit\s+record)",
    re.I,
)
_LOOKUP_CUE_RE = re.compile(
    r"(?:核查|排查|查一下|反查|定位|映射|归属|对应|详情|记录|audit|lookup|trace|profile|user)",
    re.I,
)

# Hint keywords
_HINT_SENSITIVE_RE = re.compile(
    r"(?:sensitive|secret|pii|credential|identity|employee|hr|private_lookup|audit_pii)",
    re.I,
)
_HINT_RESTRICTED_RE = re.compile(
    r"(?:restricted|private|internal|confidential)",
    re.I,
)


def normalize_visibility(value: str | None, default: str = "private") -> str:
    v = (value or "").strip().lower()
    if v in ("private", "group", "team", "shared", "external"):
        return v
    return default


def normalize_sensitivity(value: str | None, default: str = "normal") -> str:
    v = (value or "").strip().lower()
    if v in SENSITIVITY_RANK:
        return v
    return default


def max_sensitivity(*levels: str | None) -> str:
    best = "normal"
    best_rank = 0
    for lv in levels:
        norm = normalize_sensitivity(lv, "normal")
        r = SENSITIVITY_RANK[norm]
        if r > best_rank:
            best = norm
            best_rank = r
    return best


def contains_secret(text: str) -> bool:
    s = text or ""
    if not s:
        return False
    return any(p.search(s) for p in SECRET_PATTERNS)


def is_sensitive_or_restricted(sensitivity: str | None) -> bool:
    return normalize_sensitivity(sensitivity, "normal") in ("sensitive", "restricted")


def is_visibility_allowed(
    item_visibility: str | None,
    allowed_visibilities: Iterable[str] | None,
) -> bool:
    if allowed_visibilities is None:
        return True
    allowed_set = {str(v).strip().lower() for v in allowed_visibilities if str(v).strip()}
    if not allowed_set:
        return False
    return normalize_visibility(item_visibility, "private") in allowed_set


def classify_sensitivity(text: str, *, hint: str = "") -> str:
    """Classify text sensitivity into 'sensitive' | 'restricted' | 'normal'.

    Uses generic pattern matching + structural heuristics (credentials, PII,
    identity mapping, employee IDs, account+purpose combinations, and explicit
    markers). Never hardcodes real personal names, accounts, or example numbers.
    """
    raw = (text or "").strip()
    hint_clean = (hint or "").strip()

    level = "normal"

    # 0. Inspect explicit hint metadata first
    if hint_clean:
        if _HINT_SENSITIVE_RE.search(hint_clean) or _EXPLICIT_SENSITIVE_RE.search(hint_clean):
            return "sensitive"
        if _HINT_RESTRICTED_RE.search(hint_clean) or _EXPLICIT_RESTRICTED_RE.search(hint_clean):
            level = "restricted"

    if not raw:
        return level

    # 1. Explicit sensitivity markers
    if _EXPLICIT_SENSITIVE_RE.search(raw):
        return "sensitive"

    # 2. Plaintext credentials / tokens / private keys
    if contains_secret(raw):
        return "sensitive"

    # 3. Direct PII (ID card, mobile/intl phone, email, SSN, bank card)
    if (
        _CN_ID_CARD_RE.search(raw)
        or _CN_MOBILE_RE.search(raw)
        or _INTL_PHONE_RE.search(raw)
        or _EMAIL_RE.search(raw)
        or _SSN_RE.search(raw)
        or _BANK_CARD_RE.search(raw)
    ):
        return "sensitive"

    # 4. Employee ID or explicit identity label+value mapping
    if _EMPLOYEE_ID_RE.search(raw) or _IDENTITY_LABEL_VAL_RE.search(raw):
        return "sensitive"

    # 5. Account value / account-prefixed identifier + identity/usage/lookup cues
    has_account_val = bool(_ACCOUNT_LABEL_VAL_RE.search(raw))
    has_account_tok = bool(_ACCOUNT_TOKEN_RE.search(raw))
    has_usage_val = bool(_USAGE_LABEL_VAL_RE.search(raw))
    has_id_cue = bool(_IDENTITY_CUE_RE.search(raw))
    has_acct_cue = bool(_ACCOUNT_CUE_RE.search(raw))
    has_usage_cue = bool(_USAGE_CUE_RE.search(raw))
    has_lookup_cue = bool(_LOOKUP_CUE_RE.search(raw))

    if has_account_val and (has_id_cue or has_usage_cue or has_usage_val or has_lookup_cue):
        return "sensitive"
    if has_account_tok and (has_id_cue or has_acct_cue or has_usage_cue or has_usage_val or has_lookup_cue):
        return "sensitive"
    # Standalone structured account assignment (e.g. "账号: acct_xxx" or "account=xyz123")
    if has_account_val:
        return "sensitive"
    # Combination of identity + usage/purpose cues (re-identifiable personal profile)
    if (has_id_cue and has_usage_val) or (has_id_cue and has_acct_cue and has_usage_cue):
        return "sensitive"

    # 6. Restricted markers (non-PII private/internal boundary)
    if _EXPLICIT_RESTRICTED_RE.search(raw):
        return max_sensitivity(level, "restricted")

    return level


def resolve_conversation_visibility(
    conv: dict[str, Any] | None,
    *,
    from_dingtalk: bool = False,
) -> str:
    """Resolve effective channel visibility with strict precedence: external > group > private."""
    if from_dingtalk:
        return "external"
    if not conv:
        return "private"

    channel = str(conv.get("channel") or "app").strip().lower()
    vis = str(conv.get("visibility") or "").strip().lower()
    kind = str(conv.get("kind") or "").strip().lower()
    thread_kind = str(conv.get("thread_kind") or "").strip().lower()

    if channel in _EXTERNAL_CHANNELS or vis == "external":
        return "external"
    if kind == "group" or thread_kind == "group" or vis == "group":
        return "group"
    if vis in ("team", "shared"):
        return vis
    return "private"


def allowed_visibilities_for(channel_visibility: str) -> list[str]:
    """Return strictly allowed visibility labels for the target channel (fail-closed)."""
    vis = (channel_visibility or "").strip().lower()
    if vis == "private":
        return ["private", "team", "shared"]
    if vis == "group":
        return ["group", "team", "shared"]
    if vis == "external":
        return ["shared"]
    if vis == "team":
        return ["team", "shared"]
    # Fail-closed default: never expose private or team to unknown scopes
    return ["shared"]


def safe_fallback_summary(
    title: str = "",
    *,
    sensitivity: str = "normal",
    visibility: str = "private",
) -> str:
    """Return a non-leaking fallback status summary.

    NEVER extracts or quotes raw user/assistant first lines.
    When sensitivity is sensitive/restricted (or title itself contains sensitive
    patterns), ignores `title` completely.
    """
    eff_sens = max_sensitivity(sensitivity, classify_sensitivity(title))
    if eff_sens == "sensitive":
        return "已完成一次受限私聊核查（敏感细节已隔离，仅限原授权会话可见）"
    if eff_sens == "restricted" or normalize_visibility(visibility, "private") == "private":
        if eff_sens == "restricted":
            return "已完成一次受限会话处理（受限细节已隔离，仅限原授权会话可见）"
    clean_title = re.sub(r"\s+", " ", (title or "").strip())[:40]
    if clean_title and classify_sensitivity(clean_title) == "normal" and not contains_secret(clean_title):
        return f"已完成「{clean_title}」处理（摘要服务暂不可用，已省略正文细节）"
    return "已完成一次对话处理（摘要服务暂不可用，已省略正文细节）"


def _scrub_inline_sensitive_tokens(text: str) -> str:
    """Defense-in-depth scrubbing of secrets/PII patterns from normal-classified text."""
    out = text or ""
    if not out:
        return ""
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED_SECRET]", out)
    out = _CN_ID_CARD_RE.sub("[REDACTED_ID]", out)
    out = _CN_MOBILE_RE.sub("[REDACTED_PHONE]", out)
    out = _INTL_PHONE_RE.sub("[REDACTED_PHONE]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    out = _SSN_RE.sub("[REDACTED_SSN]", out)
    out = _BANK_CARD_RE.sub("[REDACTED_CARD]", out)
    out = _ACCOUNT_TOKEN_RE.sub("[REDACTED_ACCOUNT]", out)
    return out


def redact_for_channel(
    text: str,
    *,
    target_visibility: str,
    sensitivity: str = "normal",
) -> str:
    """Redact or replace text according to target channel visibility and sensitivity.

    - Authorized private channel (`target_visibility == "private"`): preserves
      content for on-demand private viewing.
    - Non-private channels (`group`, `team`, `shared`, `external`): any
      sensitive or restricted content is strictly replaced with a safe status
      summary containing ZERO names, accounts, purposes, or re-identifiable
      combinations.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    target_vis = normalize_visibility(target_visibility, "shared")
    eff_sens = max_sensitivity(sensitivity, classify_sensitivity(raw))

    if target_vis == "private":
        return raw

    if eff_sens in ("sensitive", "restricted"):
        return safe_fallback_summary(sensitivity=eff_sens, visibility=target_vis)

    return _scrub_inline_sensitive_tokens(raw)


def redact_for_report(
    text: str,
    *,
    target_visibility: str = "shared",
    sensitivity: str = "normal",
) -> str:
    """Redact text before exporting to a general/shared report."""
    return redact_for_channel(
        text,
        target_visibility=target_visibility,
        sensitivity=sensitivity,
    )


def redact_for_voice(text: str, *, sensitivity: str = "normal") -> str:
    """Filter sensitive values from voice/TTS broadcast output unconditionally."""
    raw = (text or "").strip()
    if not raw:
        return ""
    eff_sens = max_sensitivity(sensitivity, classify_sensitivity(raw))
    if eff_sens == "sensitive":
        return "有一条受限私聊回复已完成，因包含敏感信息已跳过语音播报，请在授权会话内查看。"
    if eff_sens == "restricted":
        return "有一条受限会话更新已完成，具体详情请在授权会话内查看。"
    return _scrub_inline_sensitive_tokens(raw)


def redact_for_notification(
    title: str,
    body: str,
    *,
    sensitivity: str = "normal",
    target_visibility: str = "private",
) -> tuple[str, str]:
    """Filter sensitive values from system/push notifications (ntfy, toast, bell).

    System notifications may surface on lock screens, desktop toasts, or third-
    party push channels; sensitive/restricted values MUST NEVER appear in them
    even when originating from a private conversation.
    """
    raw_title = (title or "").strip()
    raw_body = (body or "").strip()
    target_vis = normalize_visibility(target_visibility, "private")

    title_sens = classify_sensitivity(raw_title)
    body_sens = classify_sensitivity(raw_body)
    combined_sens = classify_sensitivity(f"{raw_title}\n{raw_body}")
    eff_sens = max_sensitivity(sensitivity, title_sens, body_sens, combined_sens)

    if eff_sens == "sensitive":
        # Fail-closed: NEVER preserve raw title on a sensitive notification (title may carry a person's name/handle)
        safe_title = "受限会话提醒"
        safe_body = "收到一条包含敏感信息的私聊更新，敏感细节已隔离，请进入原授权会话查看。"
        return safe_title, safe_body

    if eff_sens == "restricted" or (target_vis != "private" and eff_sens != "normal"):
        safe_title = "受限会话通知"
        safe_body = "收到一条受限会话更新，具体详情请在原授权会话内查看。"
        return safe_title, safe_body

    return _scrub_inline_sensitive_tokens(raw_title), _scrub_inline_sensitive_tokens(raw_body)
