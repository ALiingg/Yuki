"""Local pure-Python monitoring resilience & analysis quality guards.

Implements two reusable, zero-external-IO components:
1. `AlertStateTracker` (P1-D / T11):
   - Separates `collection_health` (`ok` | `interrupted`) from per-object
     `business_health` keyed strictly by `(env, rule, object_id)`.
   - Never swallows distinct accounts/objects; missing `object_id` is
     explicitly normalized to `"unidentified"`.
   - Never emits fake recovery during collection outages; preserves the last
     valid business state and marks `collection_interrupted=True`.
   - On collection recovery, merges ongoing anomalies into the existing
     incident (incrementing hit count, never opening duplicate incidents), and
     emits exactly one true recovery notification only after fresh healthy
     metrics satisfy the consecutive recovery window.

2. `evaluate_analysis_quality` (P2 / T12):
   - Strictly separates denominators: `request_count`, `session_count`,
     `account_count`, `unique_input_count`.
   - Isolates empty inputs and ultra-short inputs (<= 2 words) as
     `insufficient_evidence` rather than forcing speculative labels to reduce
     the unknown rate.
   - Attaches explicit `counter_evidence` explanations when suspected samples
     match legitimate business campaigns/activities, and never outputs a
     direct personal-violation verdict label.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_alert_key(
    env: str,
    rule: str,
    object_id: str | None,
) -> tuple[str, str, str]:
    """Normalize an alert object key as `(env, rule, object_id)`.

    Missing or blank `object_id` is explicitly tagged as `"unidentified"`.
    """
    norm_env = (env or "").strip() or "default"
    norm_rule = (rule or "").strip() or "default"
    norm_obj = (object_id or "").strip() or "unidentified"
    return (norm_env, norm_rule, norm_obj)


class AlertStateTracker:
    """Alert health state machine separating collection health from business health."""

    def __init__(self, recovery_window: int = 2) -> None:
        if recovery_window < 1:
            raise ValueError("recovery_window must be >= 1")
        self.recovery_window: int = int(recovery_window)
        self.collection_health: str = "ok"
        self.collection_error: str = ""
        self.collection_interrupted_at: str = ""
        self.last_collection_ok_at: str = ""
        self.business_health: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _ensure_entry(
        self,
        key: tuple[str, str, str],
        observed_at: str,
    ) -> dict[str, Any]:
        entry = self.business_health.get(key)
        if entry is None:
            env, rule, object_id = key
            entry = {
                "key": key,
                "env": env,
                "rule": rule,
                "object_id": object_id,
                "status": "ok",
                "last_valid_status": "ok",
                "collection_interrupted": self.collection_health == "interrupted",
                "incident_id": "",
                "incident_seq": 0,
                "observation_count": 0,
                "healthy_streak": 0,
                "recovery_notified": False,
                "last_message": "",
                "last_observed_at": observed_at,
                "opened_at": "",
                "recovered_at": "",
            }
            self.business_health[key] = entry
        return entry

    def record_collection_interrupted(
        self,
        reason: str = "",
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Mark metrics collection as interrupted without emitting any fake recovery."""
        ts = (observed_at or "").strip() or _utc_now_iso()
        was_ok = self.collection_health != "interrupted"
        self.collection_health = "interrupted"
        self.collection_error = (reason or "").strip() or "collection_unavailable"
        if was_ok:
            self.collection_interrupted_at = ts

        for entry in self.business_health.values():
            # Preserve last_valid_status and active incident_id; mark collection_interrupted
            entry["collection_interrupted"] = True
            if entry["status"] == "alerting":
                # Interrupted ticks are NOT fresh healthy observations
                entry["healthy_streak"] = 0

        notifications: list[dict[str, Any]] = []
        if was_ok:
            notifications.append(
                {
                    "kind": "collection_interrupted",
                    "collection_health": "interrupted",
                    "reason": self.collection_error,
                    "observed_at": ts,
                    "preserved_incident_count": len(self.get_active_incidents()),
                }
            )

        return {
            "collection_health": self.collection_health,
            "notifications": notifications,
            "active_incidents": self.get_active_incidents(),
        }

    def record_collection_ok(
        self,
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Mark metrics collection as healthy again (does not auto-recover business alerts)."""
        ts = (observed_at or "").strip() or _utc_now_iso()
        was_interrupted = self.collection_health == "interrupted"
        self.collection_health = "ok"
        self.collection_error = ""
        self.last_collection_ok_at = ts

        for entry in self.business_health.values():
            entry["collection_interrupted"] = False

        notifications: list[dict[str, Any]] = []
        if was_interrupted:
            notifications.append(
                {
                    "kind": "collection_recovered",
                    "collection_health": "ok",
                    "observed_at": ts,
                    "active_incident_count": len(self.get_active_incidents()),
                }
            )

        return {
            "collection_health": self.collection_health,
            "notifications": notifications,
            "active_incidents": self.get_active_incidents(),
        }

    def observe(
        self,
        env: str,
        rule: str,
        object_id: str | None,
        *,
        is_alert: bool,
        message: str = "",
        observed_at: str | None = None,
        collection_ok: bool = True,
        collection_error: str = "",
    ) -> dict[str, Any]:
        """Ingest one metric observation for `(env, rule, object_id)`."""
        ts = (observed_at or "").strip() or _utc_now_iso()
        if not collection_ok:
            return self.record_collection_interrupted(
                reason=collection_error or message,
                observed_at=ts,
            )

        notifications: list[dict[str, Any]] = []
        if self.collection_health == "interrupted":
            rec = self.record_collection_ok(observed_at=ts)
            notifications.extend(rec["notifications"])
        else:
            self.last_collection_ok_at = ts

        key = make_alert_key(env, rule, object_id)
        entry = self._ensure_entry(key, ts)
        entry["collection_interrupted"] = False
        entry["last_observed_at"] = ts

        if is_alert:
            entry["healthy_streak"] = 0
            entry["last_message"] = (message or "").strip()
            if entry["status"] != "alerting":
                entry["incident_seq"] += 1
                incident_id = f"{key[0]}:{key[1]}:{key[2]}#{entry['incident_seq']}"
                entry["incident_id"] = incident_id
                entry["status"] = "alerting"
                entry["last_valid_status"] = "alerting"
                entry["observation_count"] = 1
                entry["recovery_notified"] = False
                entry["opened_at"] = ts
                entry["recovered_at"] = ""
                notifications.append(
                    {
                        "kind": "alert_opened",
                        "key": key,
                        "env": key[0],
                        "rule": key[1],
                        "object_id": key[2],
                        "incident_id": incident_id,
                        "observation_count": 1,
                        "message": entry["last_message"],
                        "observed_at": ts,
                    }
                )
                action = "alert_opened"
            else:
                # Ongoing anomaly (including right after collection recovery):
                # merge into existing incident instead of opening a duplicate.
                entry["observation_count"] += 1
                action = "incident_merged"
        else:
            if entry["status"] == "alerting":
                entry["healthy_streak"] += 1
                if (
                    entry["healthy_streak"] >= self.recovery_window
                    and not entry["recovery_notified"]
                ):
                    resolved_incident_id = entry["incident_id"]
                    entry["status"] = "ok"
                    entry["last_valid_status"] = "ok"
                    entry["recovery_notified"] = True
                    entry["recovered_at"] = ts
                    entry["last_message"] = (message or "").strip()
                    notifications.append(
                        {
                            "kind": "business_recovered",
                            "key": key,
                            "env": key[0],
                            "rule": key[1],
                            "object_id": key[2],
                            "incident_id": resolved_incident_id,
                            "healthy_streak": entry["healthy_streak"],
                            "observation_count": entry["observation_count"],
                            "observed_at": ts,
                        }
                    )
                    action = "business_recovered"
                else:
                    action = "recovery_pending_window"
            else:
                entry["healthy_streak"] += 1
                entry["last_message"] = (message or "").strip()
                action = "steady_ok"

        return {
            "collection_health": self.collection_health,
            "action": action,
            "key": key,
            "state": dict(entry),
            "notifications": notifications,
        }

    def ingest_batch(
        self,
        samples: list[dict[str, Any]],
        *,
        collection_ok: bool = True,
        collection_error: str = "",
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Process a full polling tick across multiple objects atomically."""
        ts = (observed_at or "").strip() or _utc_now_iso()
        if not collection_ok:
            return self.record_collection_interrupted(
                reason=collection_error,
                observed_at=ts,
            )

        notifications: list[dict[str, Any]] = []
        if self.collection_health == "interrupted":
            rec = self.record_collection_ok(observed_at=ts)
            notifications.extend(rec["notifications"])
        else:
            self.last_collection_ok_at = ts

        for sample in samples:
            res = self.observe(
                env=str(sample.get("env") or ""),
                rule=str(sample.get("rule") or ""),
                object_id=sample.get("object_id"),
                is_alert=bool(sample.get("is_alert")),
                message=str(sample.get("message") or ""),
                observed_at=str(sample.get("observed_at") or ts),
                collection_ok=True,
            )
            notifications.extend(res["notifications"])

        return {
            "collection_health": self.collection_health,
            "notifications": notifications,
            "active_incidents": self.get_active_incidents(),
            "business_health": {k: dict(v) for k, v in self.business_health.items()},
        }

    def get_object_state(
        self,
        env: str,
        rule: str,
        object_id: str | None,
    ) -> dict[str, Any] | None:
        key = make_alert_key(env, rule, object_id)
        entry = self.business_health.get(key)
        return dict(entry) if entry is not None else None

    def get_active_incidents(self) -> list[dict[str, Any]]:
        return [
            dict(entry)
            for entry in self.business_health.values()
            if entry["status"] == "alerting"
        ]

    def snapshot(self) -> dict[str, Any]:
        return {
            "collection_health": self.collection_health,
            "collection_error": self.collection_error,
            "collection_interrupted_at": self.collection_interrupted_at,
            "last_collection_ok_at": self.last_collection_ok_at,
            "recovery_window": self.recovery_window,
            "business_health": {k: dict(v) for k, v in self.business_health.items()},
        }


# --- P2 / T12: Analysis Quality Guard ---

_DEFAULT_BUSINESS_CAMPAIGN_KEYWORDS: tuple[str, ...] = (
    "campaign",
    "promotion",
    "promo",
    "marketing",
    "event",
    "launch",
    "official",
    "qa",
    "test",
    "demo",
    "活动",
    "营销",
    "宣传",
    "运营",
    "推广",
    "官方",
    "测试",
    "联名",
    "预热",
)

_DEFAULT_SUSPECTED_KEYWORDS: tuple[str, ...] = (
    "game",
    "gaming",
    "movie",
    "cinema",
    "entertainment",
    "horoscope",
    "lottery",
    "gossip",
    "novel",
    "music",
    "游戏",
    "电影",
    "追剧",
    "娱乐",
    "小说",
    "八卦",
    "星座",
    "抽卡",
    "攻略",
)

_SUSPECTED_INPUT_LABELS = frozenset(
    {
        "suspicious",
        "suspected",
        "entertainment",
        "non_work",
        "off_topic",
        "risk",
        "疑似",
        "娱乐",
        "非工作",
    }
)

_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")


def _count_meaningful_words(text: str) -> int:
    """Count words/tokens cleanly across English and CJK inputs.

    - Whitespace-separated English/mixed inputs count tokens (e.g. "hello world" -> 2).
    - Short unspaced CJK inputs of <= 2 characters (e.g. "你好", "测试") count as
      len(chars) (<= 2), while longer CJK phrases (e.g. "帮我写活动海报文案")
      are treated as multi-word (> 2).
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return 0
    ws_parts = [p for p in re.split(r"\s+", cleaned) if p]
    if len(ws_parts) > 1:
        return len(ws_parts)

    # Single contiguous token without spaces
    only = ws_parts[0]
    tokens = _WORD_TOKEN_RE.findall(only)
    if not tokens:
        return 0
    if len(tokens) == 1 and re.fullmatch(r"[\u4e00-\u9fff]+", tokens[0]):
        # Unspaced CJK run: <= 2 characters is ultra-short (<= 2 words)
        return len(tokens[0])
    return len(tokens)


def _normalize_input_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def evaluate_analysis_quality(
    records: list[dict[str, Any]],
    *,
    business_campaign_keywords: list[str] | tuple[str, ...] | None = None,
    suspected_keywords: list[str] | tuple[str, ...] | None = None,
    short_word_threshold: int = 2,
) -> dict[str, Any]:
    """Audit a small-sample behavioral/text analysis batch with strict quality guards.

    Guarantees:
    - Separates denominators: `request_count`, `session_count`, `account_count`,
      `unique_input_count`.
    - Buckets empty and ultra-short (<= `short_word_threshold` words) inputs into
      `insufficient_evidence` instead of forcing classifications to lower the
      unknown rate.
    - Documents explicit `counter_evidence` when suspected samples match business
      campaign/activity context, and NEVER outputs a direct personal-violation label.
    """
    campaign_kws = tuple(
        str(k).strip().lower()
        for k in (
            business_campaign_keywords
            if business_campaign_keywords is not None
            else _DEFAULT_BUSINESS_CAMPAIGN_KEYWORDS
        )
        if str(k).strip()
    )
    risk_kws = tuple(
        str(k).strip().lower()
        for k in (
            suspected_keywords
            if suspected_keywords is not None
            else _DEFAULT_SUSPECTED_KEYWORDS
        )
        if str(k).strip()
    )

    sessions_seen: set[str] = set()
    accounts_seen: set[str] = set()
    unique_inputs_seen: set[str] = set()

    insufficient_items: list[dict[str, Any]] = []
    empty_count = 0
    short_input_count = 0
    suspected_samples: list[dict[str, Any]] = []
    classified_normal_count = 0
    per_account: dict[str, dict[str, Any]] = {}
    audit_items: list[dict[str, Any]] = []

    for idx, rec in enumerate(records):
        req_id = str(
            rec.get("request_id") or rec.get("task_id") or rec.get("id") or f"req-{idx + 1}"
        ).strip()
        session_id = str(rec.get("session_id") or "").strip()
        account_id = str(rec.get("account_id") or rec.get("user_id") or "").strip()
        raw_text = rec.get("input_text")
        if raw_text is None:
            raw_text = rec.get("text") if rec.get("text") is not None else rec.get("prompt", "")
        text = str(raw_text or "")
        norm_text = _normalize_input_key(text)

        if session_id:
            sessions_seen.add(session_id)
        if account_id:
            accounts_seen.add(account_id)
        if norm_text:
            unique_inputs_seen.add(norm_text)

        acct_key = account_id or "unidentified"
        acct_bucket = per_account.setdefault(
            acct_key,
            {
                "account_id": acct_key,
                "request_count": 0,
                "_sessions": set(),
                "insufficient_evidence_count": 0,
                "suspected_count": 0,
                "counter_evidence_count": 0,
                "normal_count": 0,
            },
        )
        acct_bucket["request_count"] += 1
        if session_id:
            acct_bucket["_sessions"].add(session_id)

        word_count = _count_meaningful_words(text)
        if not text.strip():
            empty_count += 1
            acct_bucket["insufficient_evidence_count"] += 1
            item = {
                "request_id": req_id,
                "session_id": session_id,
                "account_id": account_id,
                "classification": "insufficient_evidence",
                "reason": "empty_input",
                "word_count": 0,
                "counter_evidence": "",
            }
            insufficient_items.append(item)
            audit_items.append(item)
            continue

        if word_count <= short_word_threshold:
            short_input_count += 1
            acct_bucket["insufficient_evidence_count"] += 1
            item = {
                "request_id": req_id,
                "session_id": session_id,
                "account_id": account_id,
                "classification": "insufficient_evidence",
                "reason": "short_input",
                "word_count": word_count,
                "counter_evidence": "",
            }
            insufficient_items.append(item)
            audit_items.append(item)
            continue

        # Check signals for suspected non-work / entertainment vs business counter-evidence
        raw_label = str(rec.get("label") or rec.get("category") or "").strip().lower()
        matched_risk_signals = [kw for kw in risk_kws if kw in norm_text]
        is_suspected = (raw_label in _SUSPECTED_INPUT_LABELS) or bool(matched_risk_signals)

        # Gather counter-evidence from explicit context fields and business keywords
        counter_reasons: list[str] = []
        for field_name in ("business_context", "campaign_tag", "counter_evidence"):
            val = rec.get(field_name)
            if isinstance(val, list):
                for sub in val:
                    s = str(sub or "").strip()
                    if s:
                        counter_reasons.append(f"{field_name}:{s}")
            elif val is not None:
                s = str(val).strip()
                if s:
                    counter_reasons.append(f"{field_name}:{s}")

        matched_campaign_kws = [kw for kw in campaign_kws if kw in norm_text]
        if matched_campaign_kws:
            counter_reasons.append(
                f"matched_business_keywords:{','.join(matched_campaign_kws)}"
            )

        if is_suspected:
            acct_bucket["suspected_count"] += 1
            has_counter = bool(counter_reasons)
            if has_counter:
                acct_bucket["counter_evidence_count"] += 1
                counter_text = (
                    "命中业务活动/合理反例，需人工结合业务背景复核："
                    + "; ".join(counter_reasons)
                )
                classification = "needs_manual_review"
            else:
                counter_text = ""
                classification = "suspected_non_work_review"

            sample_entry = {
                "request_id": req_id,
                "session_id": session_id,
                "account_id": account_id,
                "classification": classification,
                "has_counter_evidence": has_counter,
                "counter_evidence": counter_text,
                "counter_evidence_signals": counter_reasons,
                "suspected_signals": matched_risk_signals
                or ([raw_label] if raw_label else []),
                "review_note": "仅作人工复核线索，不直接作为纪律或归责结论",
                "word_count": word_count,
            }
            suspected_samples.append(sample_entry)
            audit_items.append(sample_entry)
        else:
            classified_normal_count += 1
            acct_bucket["normal_count"] += 1
            audit_items.append(
                {
                    "request_id": req_id,
                    "session_id": session_id,
                    "account_id": account_id,
                    "classification": "classified_normal",
                    "word_count": word_count,
                    "counter_evidence": "; ".join(counter_reasons) if counter_reasons else "",
                }
            )

    request_count = len(records)
    insufficient_count = len(insufficient_items)

    per_account_summary: dict[str, dict[str, Any]] = {}
    for acct_key, bucket in per_account.items():
        per_account_summary[acct_key] = {
            "account_id": acct_key,
            "request_count": bucket["request_count"],
            "session_count": len(bucket["_sessions"]),
            "insufficient_evidence_count": bucket["insufficient_evidence_count"],
            "suspected_count": bucket["suspected_count"],
            "counter_evidence_count": bucket["counter_evidence_count"],
            "normal_count": bucket["normal_count"],
        }

    counter_evidence_documented = all(
        bool(s["counter_evidence"])
        for s in suspected_samples
        if s["has_counter_evidence"]
    )

    return {
        "denominators": {
            "request_count": request_count,
            "session_count": len(sessions_seen),
            "account_count": len(accounts_seen),
            "unique_input_count": len(unique_inputs_seen),
        },
        "insufficient_evidence": {
            "count": insufficient_count,
            "empty_count": empty_count,
            "short_input_count": short_input_count,
            "ratio": round(insufficient_count / request_count, 4) if request_count else 0.0,
            "items": insufficient_items,
        },
        "suspected_samples": suspected_samples,
        "classified_normal_count": classified_normal_count,
        "per_account_summary": per_account_summary,
        "quality_checks": {
            "denominators_separated": True,
            "insufficient_evidence_isolated": True,
            "counter_evidence_documented": counter_evidence_documented,
            "forbids_direct_violation_verdict": True,
        },
        "items": audit_items,
    }
