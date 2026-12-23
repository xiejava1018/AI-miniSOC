"""Wazuh OpenSearch 索引模式与字段路径的唯一真相层（2026-12-23）

背景
----
2026-12-22 Wazuh 服务器 192.168.0.40 从 **4.14.6** 迁移到 **5.0.0**，
索引体系整体换代：

============  ==============================  ==========================
世代          索引通配符                       说明
============  ==============================  ==========================
4.x（旧）     ``wazuh-alerts-4.x-*``          迁移后已无新数据（实测 0 条）
4.x（只读）   ``wazuh-legacy-4x-alerts-*``   历史告警只读迁移，原字段在
                                             ``legacy.alert.*`` 下；顶层另有
                                             ECS 映射副本 ``wazuh.*``
5.0（新）     ``wazuh-findings-v5-*``         检测/告警主索引
5.0（事件）   ``wazuh-events-v5-*``           归一化事件索引
5.0（漏洞）   ``wazuh-states-vulnerabilities-*``  漏洞状态（ECS 顶层）
============  ==============================  ==========================

字段路径差异（**实测 192.168.0.40:9200，2026-12-23**）：

=================  ==================  ======================  ================
逻辑字段           4.x alerts          5.0 findings           5.0 legacy
=================  ==================  ======================  ================
规则 ID             ``rule.id``          ``wazuh.rule.id``        ``wazuh.rule.id``
规则描述            ``rule.description`` ``wazuh.rule.title``    ``wazuh.rule.description``
等级                ``rule.level`` (0-15 数字) ``wazuh.rule.level``   ``wazuh.rule.level``
                                        (档位字符串)           (档位字符串)
Agent ID           ``agent.id``         ``wazuh.agent.id``      ``wazuh.agent.id``
Agent 名           ``agent.name``       ``wazuh.agent.name``    ``wazuh.agent.name``
Agent IP           ``agent.ip``         ``wazuh.agent.host.ip`` ``wazuh.agent.host.ip``
原始日志            ``full_log``         ``event.original``      ``event.original``
解码器              ``decoder.name``     ``wazuh.integration.*``  ``wazuh.integration.*``
=================  ==================  ======================  ================

⚠️ 两个必须知道的实测坑：

1. **``host.ip`` 在 findings 索引里 0 条**（ECS 通用字段未被 Wazuh 填充）。
   Agent IP 的真实路径是 ``wazuh.agent.host.ip``（实测 3,011,417 条）。
2. **``wazuh.rule.level`` 在 5.0 是档位字符串**，取值集合为
   ``informational | low | medium | high | critical``（**含 informational**，
   4.x 数字体系的 0-3 档被合并成 informational）。
   数字 → 档位换算（与 ``legacy.alert.rule.level`` 实测配对一致）：
   0-3 → informational / 4-7 → low / 8-11 → medium / 12-14 → high / 15 → critical。

设计
----
本模块是**唯一**允许出现 Wazuh 索引名与字段路径字面量的地方。上层服务
（alert_query / identity / entity_resolver / graph builders / os_field_map）
一律通过本模块取索引通配符与字段路径，禁止再写死。

用法::

    from app.services.opensearch.wazuh_schema import (
        ALERT_SCHEMA, LEVEL_STRING_ORDER,
    )

    body = {
        "query": {"bool": {"filter": [
            {"terms": {ALERT_SCHEMA.agent_ip: [ip]}},
        ]}},
    }
    resp = self._os_search(body, index=ALERT_SCHEMA.index_pattern)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────
# 等级档位
# ─────────────────────────────────────────────────────────────────

#: 5.0 档位字符串的严重度升序（用于「≥某档」的阈值比较与排序）
LEVEL_STRING_ORDER: Tuple[str, ...] = (
    "informational",
    "low",
    "medium",
    "high",
    "critical",
)

#: 4.x 数字等级 → 5.0 档位字符串 的换算边界。
#: 实测依据：192.168.0.40 上 ``wazuh-legacy-4x-alerts-*`` 同时保留
#: ``wazuh.rule.level``（字符串）与 ``legacy.alert.rule.level``（数字），
#: 两者配对聚合结果为 informational→{3} / low→{4,5,6} / medium→{7,8,9}
#: / high→{10,11,12,13} / critical→{15}。
LEVEL_NUMERIC_BOUNDS: Tuple[Tuple[int, str], ...] = (
    (3, "informational"),
    (7, "low"),
    (11, "medium"),
    (14, "high"),
)

#: 5.0 档位字符串 → 4.x 数字等级区间的下界（用于把旧的 level≥N 查询
#: 翻译成档位 terms 查询）。``informational`` 无下界（None）。
LEVEL_STRING_MIN_NUMERIC: Dict[str, Optional[int]] = {
    "informational": 0,
    "low": 4,
    "medium": 8,
    "high": 12,
    "critical": 15,
}


def level_string_rank(level: str) -> int:
    """档位字符串 → 严重度排名（0=informational … 4=critical）。

    未知/空档位返回 -1（比 informational 还低，视为噪音）。
    """
    if not level:
        return -1
    return LEVEL_STRING_ORDER.index(str(level).strip().lower()) \
        if str(level).strip().lower() in LEVEL_STRING_ORDER else -1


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
    for upper, name in LEVEL_NUMERIC_BOUNDS:
        if lv <= upper:
            return name
    return "critical"


def string_level_to_min_numeric(level: str) -> Optional[int]:
    """5.0 档位字符串 → 该档位在 4.x 数字体系里的下界。

    >>> string_level_to_min_numeric("high")
    12
    >>> string_level_to_min_numeric("critical")
    15
    """
    if not level:
        return None
    return LEVEL_STRING_MIN_NUMERIC.get(str(level).strip().lower())


def levels_at_or_above(level: str) -> Tuple[str, ...]:
    """返回「严重度 ≥ level」的全部档位字符串（含 level 本身）。

    >>> levels_at_or_above("high")
    ('high', 'critical')
    """
    rank = level_string_rank(level)
    if rank < 0:
        return ()
    return LEVEL_STRING_ORDER[rank:]


# ─────────────────────────────────────────────────────────────────
# Schema 定义
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class WazuhSchema:
    """一个 Wazuh 索引世代的「索引通配符 + 字段路径」集合。

    Attributes:
        version: 世代标识（``"4.x"`` / ``"5.0"``）
        index_pattern: OpenSearch 索引通配符
        rule_id: 规则 ID 字段路径
        rule_description: 规则描述字段路径
        rule_level: 等级字段路径
        rule_title: 规则标题字段路径（5.0 主描述字段）
        rule_groups: 规则分组/标签字段路径
        rule_mitre_technique: MITRE 技术 ID 字段路径
        rule_mitre_tactic: MITRE 战术 ID 字段路径
        agent_id: Agent ID 字段路径
        agent_name: Agent 名字段路径
        agent_ip: Agent IP 字段路径
        agent_groups: Agent 分组字段路径
        raw_log: 原始日志行字段路径
        decoder_name: 解码器名字段路径
        decoder_category: 解码器分类字段路径
        location: 日志来源路径字段路径
        event_id: 事件 ID 字段路径
        level_is_string: 等级是否为档位字符串（5.x=True / 4.x=False）
        legacy_prefix: 4.x 历史只读索引的原字段前缀（5.x 无）
    """

    version: str
    index_pattern: str
    rule_id: str
    rule_description: str
    rule_level: str
    rule_title: Optional[str]
    rule_groups: Optional[str]
    rule_mitre_technique: Optional[str]
    rule_mitre_tactic: Optional[str]
    agent_id: str
    agent_name: str
    agent_ip: str
    agent_groups: Optional[str]
    raw_log: str
    decoder_name: Optional[str]
    decoder_category: Optional[str]
    location: Optional[str]
    event_id: Optional[str]
    level_is_string: bool
    legacy_prefix: Optional[str] = None

    # ── 查询构造助手 ───────────────────────────────────

    def level_filter(self, min_level) -> Optional[dict]:
        """构造「等级 ≥ min_level」的 filter 片段。

        * 5.0 档位字符串 → ``terms`` 查询（**不能**用 range，字符串无法比大小）
        * 4.x 数字 → ``range`` 查询

        Args:
            min_level: 档位字符串（5.0）或数字等级（4.x）

        Returns:
            可直接放进 ``bool.filter`` 的 dict；min_level 为空返回 None。
        """
        if min_level is None or min_level == "":
            return None
        if self.level_is_string:
            lv = str(min_level).strip().lower()
            allowed = levels_at_or_above(lv)
            if not allowed:
                return None
            if len(allowed) == 1:
                return {"term": {self.rule_level: allowed[0]}}
            return {"terms": {self.rule_level: list(allowed)}}
        return {"range": {self.rule_level: {"gte": min_level}}}

    def level_sort_clause(self, order: str = "desc") -> list:
        """按等级排序的 sort 片段。

        5.0 档位是字符串，OpenSearch 默认按字典序排（critical < high < …）
        **语义错误**，故用 ``{"field": {"order": ..., "mode": "min"}}`` 不可靠；
        正确做法是查档位子聚合再回填，但代价太高。
        折中：用 ``_script`` 按显式 rank 排序，保证档位语义正确。

        4.x 数字等级直接按字段排序即可。
        """
        order = order if order in ("asc", "desc") else "desc"
        if self.level_is_string:
            script = {
                "source": (
                    "int v = 0;"
                    "if (doc['%s'].size() != 0) {"
                    "  String s = doc['%s'].value();"
                    "  if (s == 'informational') { v = 0; }"
                    "  else if (s == 'low') { v = 1; }"
                    "  else if (s == 'medium') { v = 2; }"
                    "  else if (s == 'high') { v = 3; }"
                    "  else if (s == 'critical') { v = 4; }"
                    "}"
                ) % (self.rule_level, self.rule_level),
                "lang": "painless",
            }
            return [{"_script": {"script": script, "type": "number", "order": order}}]
        return [{self.rule_level: {"order": order, "missing": "_last"}}]

    def agent_id_filter(self, agent_id: str) -> Optional[dict]:
        """按 Agent ID 精确过滤（5.0 是 keyword，可用 term）。"""
        if not agent_id:
            return None
        return {"term": {self.agent_id: agent_id}}

    def agent_ip_filter(self, ip: str) -> Optional[dict]:
        """按 Agent IP 过滤。

        5.0 的 ``wazuh.agent.host.ip`` 是 keyword 单值（实测 terms 聚合正常），
        用 term 精确匹配；4.x 的 ``agent.ip`` 同理。
        """
        if not ip:
            return None
        return {"term": {self.agent_ip: ip}}

    def extract(self, src: dict) -> dict:
        """从 ``_source`` 抽取**统一逻辑字段**（跨世代同结构）。

        返回 dict，键与 :class:`AlertQueryService._normalize_alerts` 的
        4.x 归一化结构兼容：

        ``id`` / ``timestamp`` / ``rule`` / ``agent`` / ``location``
        / ``full_log`` / ``data`` / ``decoder`` / ``manager``
        """
        if not isinstance(src, dict):
            return {}

        def dig(path: Optional[str]):
            if not path:
                return None
            cur = src
            for seg in path.split("."):
                if not isinstance(cur, dict):
                    return None
                cur = cur.get(seg)
                if cur is None:
                    return None
            return cur

        rule = {
            "id": dig(self.rule_id),
            "description": dig(self.rule_description),
            "level": dig(self.rule_level),
            "title": dig(self.rule_title),
            "groups": dig(self.rule_groups),
        }
        if self.rule_mitre_technique:
            rule["mitre_technique"] = dig(self.rule_mitre_technique)
            rule["mitre_tactic"] = dig(self.rule_mitre_tactic)

        agent = {
            "id": dig(self.agent_id),
            "name": dig(self.agent_name),
            "ip": dig(self.agent_ip),
        }
        if self.agent_groups:
            agent["groups"] = dig(self.agent_groups)

        decoder = None
        if self.decoder_name:
            decoder = {
                "name": dig(self.decoder_name),
                "category": dig(self.decoder_category),
            }

        return {
            "id": src.get("id") or src.get("event", {}).get("id"),
            "timestamp": src.get("@timestamp"),
            "rule": rule,
            "agent": agent,
            "location": dig(self.location),
            "full_log": dig(self.raw_log),
            "data": src.get("data"),
            "decoder": decoder,
            "manager": src.get("manager"),
            # 5.0 独有的 ECS 字段，供上层按需取用
            "event": src.get("event"),
            "source": src.get("source"),
            "user": src.get("user"),
            "process": src.get("process"),
        }


# ─────────────────────────────────────────────────────────────────
# 三套 Schema 常量
# ─────────────────────────────────────────────────────────────────

#: 4.x 旧索引（迁移后已无新数据，仅作历史对照；保留以兼容旧库/离线环境）
V4_SCHEMA = WazuhSchema(
    version="4.x",
    index_pattern="wazuh-alerts-4.x-*",
    rule_id="rule.id",
    rule_description="rule.description",
    rule_level="rule.level",
    rule_title=None,
    rule_groups="rule.groups",
    rule_mitre_technique=None,
    rule_mitre_tactic=None,
    agent_id="agent.id",
    agent_name="agent.name",
    agent_ip="agent.ip",
    agent_groups=None,
    raw_log="full_log",
    decoder_name="decoder.name",
    decoder_category=None,
    location="location",
    event_id="event.id",
    level_is_string=False,
)

#: 4.x 历史只读迁移索引（``wazuh-legacy-4x-alerts-<YYYY.MM>``）。
#:
#: 实测该索引**同时**保留两套结构：
#:   - 顶层 ECS 映射副本：``wazuh.rule.level``（档位字符串）、
#:     ``wazuh.rule.id``、``wazuh.agent.id/name``、``wazuh.agent.host.ip``
#:   - 原 4.x 结构：``legacy.alert.rule.level``（**数字** 0-15）、
#:     ``legacy.alert.rule.id``、``legacy.alert.agent.*``、``legacy.alert.full_log``
#:
#: 本 Schema 走**顶层 ECS 副本**（与 5.0 findings 字段名一致），因此
#: 可与 V5_SCHEMA 共用绝大多数逻辑代码；但等级是字符串（档位），
#: 与 4.x 数字语义需通过 :func:`numeric_level_to_string` 互转。
V4_LEGACY_SCHEMA = WazuhSchema(
    version="4.x-legacy",
    index_pattern="wazuh-legacy-4x-alerts-*",
    rule_id="wazuh.rule.id",
    rule_description="wazuh.rule.description",
    rule_level="wazuh.rule.level",
    rule_title="wazuh.rule.title",
    rule_groups="wazuh.rule.tags",
    rule_mitre_technique="wazuh.rule.mitre.technique.id",
    rule_mitre_tactic="wazuh.rule.mitre.tactic.id",
    agent_id="wazuh.agent.id",
    agent_name="wazuh.agent.name",
    agent_ip="wazuh.agent.host.ip",
    agent_groups="wazuh.agent.groups",
    raw_log="event.original",
    decoder_name="wazuh.integration.name",
    decoder_category="wazuh.integration.category",
    location="wazuh.protocol.location",
    event_id="event.id",
    level_is_string=True,
    legacy_prefix="legacy.alert",
)

#: 5.0 主索引（检测/告警）
V5_SCHEMA = WazuhSchema(
    version="5.0",
    index_pattern="wazuh-findings-v5-*",
    rule_id="wazuh.rule.id",
    rule_description="wazuh.rule.title",
    rule_level="wazuh.rule.level",
    rule_title="wazuh.rule.title",
    rule_groups="wazuh.rule.tags",
    rule_mitre_technique="wazuh.rule.mitre.technique.id",
    rule_mitre_tactic="wazuh.rule.mitre.tactic.id",
    agent_id="wazuh.agent.id",
    agent_name="wazuh.agent.name",
    agent_ip="wazuh.agent.host.ip",
    agent_groups="wazuh.agent.groups",
    raw_log="event.original",
    decoder_name="wazuh.integration.name",
    decoder_category="wazuh.integration.category",
    location="wazuh.protocol.location",
    event_id="event.id",
    level_is_string=True,
)

#: 5.0 归一化事件索引
V5_EVENTS_SCHEMA = WazuhSchema(
    version="5.0-events",
    index_pattern="wazuh-events-v5-*",
    rule_id="wazuh.rule.id",
    rule_description="wazuh.rule.title",
    rule_level="wazuh.rule.level",
    rule_title="wazuh.rule.title",
    rule_groups="wazuh.rule.tags",
    rule_mitre_technique=None,
    rule_mitre_tactic=None,
    agent_id="wazuh.agent.id",
    agent_name="wazuh.agent.name",
    agent_ip="wazuh.agent.host.ip",
    agent_groups="wazuh.agent.groups",
    raw_log="event.original",
    decoder_name="wazuh.integration.name",
    decoder_category="wazuh.integration.category",
    location="wazuh.protocol.location",
    event_id="event.id",
    level_is_string=True,
)

#: 5.0 漏洞状态索引（ECS 顶层 ``vulnerability.*``，结构与 4.x states 相同）
V5_STATES_VULN_SCHEMA = WazuhSchema(
    version="5.0-states-vuln",
    index_pattern="wazuh-states-vulnerabilities-*",
    rule_id="wazuh.rule.id",
    rule_description="wazuh.rule.title",
    rule_level="wazuh.rule.level",
    rule_title="wazuh.rule.title",
    rule_groups="wazuh.rule.tags",
    rule_mitre_technique=None,
    rule_mitre_tactic=None,
    agent_id="wazuh.agent.id",
    agent_name="wazuh.agent.name",
    agent_ip="wazuh.agent.host.ip",
    agent_groups="wazuh.agent.groups",
    raw_log="event.original",
    decoder_name="wazuh.integration.name",
    decoder_category="wazuh.integration.category",
    location="wazuh.protocol.location",
    event_id="event.id",
    level_is_string=True,
)

# ─────────────────────────────────────────────────────────────────
# 默认选择与按模式取 schema
# ─────────────────────────────────────────────────────────────────

#: 默认告警 Schema（5.0）。Wazuh 5.0 迁移后所有新数据都在 findings 索引。
ALERT_SCHEMA = V5_SCHEMA

#: 默认漏洞 Schema（states 索引，结构未变）
VULN_SCHEMA = V5_STATES_VULN_SCHEMA

#: 全部已知 Schema，按 index pattern 通配前缀索引
_SCHEMA_REGISTRY = (
    V5_SCHEMA,
    V5_EVENTS_SCHEMA,
    V5_STATES_VULN_SCHEMA,
    V4_LEGACY_SCHEMA,
    V4_SCHEMA,
)


def schema_for_index(index_pattern: str) -> WazuhSchema:
    """按索引通配符选择对应的 Schema。

    匹配规则：取 pattern 中通配符之前的固定前缀，与已知 schema 的
    ``index_pattern`` 前缀比对（长的优先）。

    Args:
        index_pattern: 形如 ``"wazuh-findings-v5-*"`` 或 ``"wazuh-findings-v5-*"``

    Returns:
        匹配的 :class:`WazuhSchema`；无匹配时抛 ValueError。

    Raises:
        ValueError: 无任何已知 schema 匹配该 pattern。
    """
    if not index_pattern:
        raise ValueError("index_pattern 不能为空")
    norm = index_pattern.strip()
    best: Optional[WazuhSchema] = None
    best_len = -1
    for sch in _SCHEMA_REGISTRY:
        prefix = sch.index_pattern.split("*")[0]
        if norm.startswith(prefix) and len(prefix) > best_len:
            best, best_len = sch, len(prefix)
    if best is None:
        raise ValueError(
            f"未知的 Wazuh 索引模式: {index_pattern!r}；"
            f"已知: {[s.index_pattern for s in _SCHEMA_REGISTRY]}"
        )
    return best


def alert_schema_for_index(index_pattern: str) -> WazuhSchema:
    """按索引通配符选择**告警类** Schema（findings / legacy / 4.x alerts）。

    与 :func:`schema_for_index` 的区别：漏洞/事件索引不参与告警查询，
    误传时会明确报错而不是静默返回 states schema。
    """
    sch = schema_for_index(index_pattern)
    if sch in (V5_EVENTS_SCHEMA, V5_STATES_VULN_SCHEMA):
        raise ValueError(
            f"{index_pattern!r} 不是告警索引；告警查询请用 "
            f"{V5_SCHEMA.index_pattern!r} 或 {V4_LEGACY_SCHEMA.index_pattern!r}"
        )
    return sch


def known_index_patterns() -> Tuple[str, ...]:
    """返回所有已知索引通配符（供配置中心默认值 / 文档使用）。"""
    return tuple(s.index_pattern for s in _SCHEMA_REGISTRY)
