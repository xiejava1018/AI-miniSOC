"""告警分级阈值 —— 全项目唯一权威定义

背景（2026-08-22 统一）：此前项目里同时存在 4 套阈值——
  alert_query/report_generator/impact_analysis/query_templates 用 13/10/7/4；
  ai_analysis 用 12/7（两处）与 12/8（一处）；asset_summary 用 12。
同一条 level-10 告警在「AI 分析」页显示"中风险"、在「安全报告」里计为 high，
生产实测 7 天内该区间有 4,921 条告警受影响。

对齐依据：report_generator.py 的 Wazuh 标准注释
  （level>=13 critical / >=10 high / >=7 medium / >=4 low；level<4 视为噪音）。

所有新代码一律 `from app.core.alert_levels import LEVEL_CRITICAL, ...`；
禁止再写裸数字比较。alert_query.AlertQueryService.LEVEL_* 从此处 re-export，
旧 import 不受影响。

─────────────── 2026-12-23：Wazuh 5.0 适配 ───────────────
Wazuh 5.0 的 ``wazuh.rule.level`` 不再是 0-15 数字，而是**档位字符串**：
``informational | low | medium | high | critical``。
本模块的阈值常量（13/10/7/4）保留为 **4.x 数字体系的权威口径**，
新增档位字符串口径的等价常量，两套口径通过
:func:`level_to_severity` / :func:`severity_rank` 互相转换。

数字 → 档位换算（实测 192.168.0.40 legacy 索引配对聚合得出）：
  0-3 → informational / 4-7 → low / 8-11 → medium / 12-14 → high / 15 → critical
"""

from typing import Optional

# ── 4.x 数字等级口径（保留，作为换算基准）─────────────────

LEVEL_CRITICAL = 13
LEVEL_HIGH = 10
LEVEL_MEDIUM = 7
LEVEL_LOW = 4

# 噪音下限：level < LEVEL_LOW 视为噪音，不计入分级计数
LEVEL_NOISE_BELOW = LEVEL_LOW

# 通知/处置阈值：level >= SEVERE_LEVEL 视为“严重”，触发站内通知 + WS 推送
# （app/api/webhooks.py）。注意：SEVERE_LEVEL(12) 与 LEVEL_HIGH(10) 是**两个
# 不同语义**——前者是“是否值得打扰人”，后者是“风险等级 high”。不可混用。
SEVERE_LEVEL = 12

# ── 5.0 档位字符串口径 ──────────────────────────────────

#: 5.0 档位字符串（严重度升序）
LEVEL_STRING_ORDER = ("informational", "low", "medium", "high", "critical")

#: 5.0 档位字符串 → 统一 severity 名（与 4.x 的 severity 命名一致）
LEVEL_STRING_TO_SEVERITY = {
    "informational": "low",   # 5.0 把 4.x 的 0-3 噪音档并入 informational，
                              # 但内部 severity 只有 critical/high/medium/low，
                              # 故 informational 归入 low（与 4.x level<4→low 同义）
    "low": "low",
    "medium": "medium",
    "high": "high",
    "critical": "critical",
}

#: 5.0 档位字符串 → 4.x 数字体系下界（用于把旧「level≥N」查询翻译成档位 terms）
LEVEL_STRING_MIN_NUMERIC = {
    "informational": 0,
    "low": 4,
    "medium": 8,
    "high": 12,
    "critical": 15,
}


def level_to_severity(level) -> str:
    """Wazuh rule.level → 事件/展示 severity(critical/high/medium/low)。

    **同时接受 4.x 数字等级（0-15）与 5.0 档位字符串**。

    权威口径：>=13 critical / >=10 high / >=7 medium / 其余 low。
    无效输入（None / 非数字 / 未知档位）回退 'low'，调用方不应因此崩溃。
    """
    if isinstance(level, str):
        s = level.strip().lower()
        if s in LEVEL_STRING_TO_SEVERITY:
            return LEVEL_STRING_TO_SEVERITY[s]
        # 兼容 "12" 这种数字字符串
        try:
            level = int(s)
        except (TypeError, ValueError):
            return "low"
    try:
        lv = int(level)
    except (TypeError, ValueError):
        return "low"
    if lv >= LEVEL_CRITICAL:
        return "critical"
    if lv >= LEVEL_HIGH:
        return "high"
    if lv >= LEVEL_MEDIUM:
        return "medium"
    return "low"


def level_to_priority(level) -> str:
    """Wazuh rule.level → AI 研判优先级 P0-P3。

    与 _PRIORITY_TO_SEVERITY（P0=critical/P1=high/P2=medium/P3=low）
    互为逆映射，供降级研判（_heuristic_verdict）与 LLM 路径对齐。
    """
    return {
        "critical": "P0",
        "high": "P1",
        "medium": "P2",
        "low": "P3",
    }[level_to_severity(level)]


def severity_rank(severity: str) -> int:
    """severity 名 → 严重度排名（low=0 … critical=3），未知 → -1。"""
    order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
    return order.get((severity or "").strip().lower(), -1)


def numeric_level_to_string(level) -> Optional[str]:
    """4.x 数字等级（0-15）→ 5.0 档位字符串。

    >>> numeric_level_to_string(12)
    'high'
    >>> numeric_level_to_string(3)
    'informational'
    >>> numeric_level_to_string(None) is None
    True
    """
    try:
        lv = int(level)
    except (TypeError, ValueError):
        return None
    if lv < 0:
        return None
    if lv <= 3:
        return "informational"
    if lv <= 7:
        return "low"
    if lv <= 11:
        return "medium"
    if lv <= 14:
        return "high"
    return "critical"


def string_level_to_min_numeric(level: str) -> Optional[int]:
    """5.0 档位字符串 → 该档位在 4.x 数字体系里的下界。

    >>> string_level_to_min_numeric("high")
    12
    """
    if not level:
        return None
    return LEVEL_STRING_MIN_NUMERIC.get(str(level).strip().lower())


def level_rank(level) -> int:
    """任意口径的 level → 统一严重度排名（越大越严重）。

    * 数字等级（4.x）：按 13/10/7/4 阈值映射到 severity 后取排名
    * 档位字符串（5.0）：informational=-1, low=0, medium=1, high=2, critical=3

    未知输入 → -1。
    """
    if isinstance(level, str) and level.strip().lower() in LEVEL_STRING_ORDER:
        s = level.strip().lower()
        return {"informational": -1, "low": 0, "medium": 1, "high": 2, "critical": 3}[s]
    return severity_rank(level_to_severity(level))
