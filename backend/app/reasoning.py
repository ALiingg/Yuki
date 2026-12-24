"""Zero-latency dynamic reasoning effort router for Yuki.

When runtime `reasoning_effort` is set to `"auto"`, chooses `"low"`, `"medium"`,
or `"high"` based on message complexity without any extra LLM round-trip.
"""

from __future__ import annotations

import re

_HIGH_EXPLICIT_PATTERNS = [
    r"深度思考|深度分析|仔细分析|仔细想想|认真分析|严谨推导|全面评估|深入剖析",
    r"架构设计|系统设计|技术方案|重构方案|根因分析|性能瓶颈|并发安全|分布式事务|死锁|内存泄漏",
    r"权衡|利弊分析|最优解|复杂度证明|数学推导|安全审计",
    r"(?i)\b(think deeply|deep dive|root cause|architecture|trade-?offs?|formal proof|security audit)\b",
]

_MEDIUM_PATTERNS = [
    r"```",
    r"为什么|怎么实现|如何设计|如何优化|怎么排查|排查一下|对比|区别|优缺点|怎么选|选型",
    r"报错|异常|崩溃|超时|卡顿|慢查询|索引|迁移|重构|代码审查|写一个|帮我写",
    r"(?i)\b(traceback|exception|error:|panic|stack trace|select\s+.+\s+from|dockerfile|kubernetes|k8s|nginx|sql|regex|api)\b",
]

_FAST_DELEGATE_OR_CASUAL_PATTERNS = [
    r"^(你好|嗨|hi|hello|早安|晚安|好的|收到|嗯|行|可以|谢谢|辛苦|在吗|哈哈|ok|okay)[！!。.~～\s]*$",
    r"续期|查一下天气|天气怎么样|画一张|画个|帮我搜|搜一下|提醒我|设个提醒|巡检一下|看下容器|看下日志",
]


def choose_reasoning_effort(
    user_message: str,
    has_image: bool = False,
    configured: str = "auto",
    bot_name: str = "Yuki",
) -> tuple[str, str]:
    """Return (effort, status_label) where effort is one of none/low/medium/high."""
    name = (bot_name or "Yuki").strip() or "Yuki"
    labels = {
        "low": f"{name} 正在快速思考 (low)…",
        "medium": f"{name} 正在推理分析 (medium)…",
        "high": f"{name} 正在深度思考 (high)…",
    }
    mode = (configured or "auto").strip().lower()
    if mode in ("none", "off", "disabled"):
        return "none", ""
    if mode in ("low", "medium", "high"):
        return mode, labels[mode]

    text = (user_message or "").strip()
    length = len(text)

    # 1. Explicit deep reasoning triggers -> high
    for pat in _HIGH_EXPLICIT_PATTERNS:
        if re.search(pat, text):
            return "high", labels["high"]

    # 2. Count medium technical/analytical complexity signals
    med_hits = sum(1 for pat in _MEDIUM_PATTERNS if re.search(pat, text))
    has_code_block = "```" in text
    multi_line = text.count("\n") >= 4

    # 3. Very short casual chat or pure execution delegation -> low
    if length <= 32 and med_hits == 0 and not has_image:
        return "low", labels["low"]

    is_fast_exec = any(re.search(pat, text) for pat in _FAST_DELEGATE_OR_CASUAL_PATTERNS)
    if is_fast_exec and med_hits == 0 and length < 120:
        return "low", labels["low"]

    # 4. High complexity escalation: long multi-signal prompt
    if (length >= 220 and med_hits >= 2) or (has_code_block and length >= 320) or (length >= 150 and med_hits >= 3):
        return "high", labels["high"]

    # 5. Medium complexity: technical/code/error/comparison/image-with-question/long text
    if med_hits >= 1 or multi_line or length >= 110 or (has_image and length >= 20):
        return "medium", labels["medium"]

    return "low", labels["low"]
