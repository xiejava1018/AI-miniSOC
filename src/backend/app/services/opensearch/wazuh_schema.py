"""Wazuh OpenSearch 索引模式与字段路径的唯一真相层（2026-12-23）

背景
----
2026-12-22 Wazuh 服务器 192.168.0.40 从 **4.14.6** 迁到 **5.0.0**，索引体系整体换代：

=================  ==================================  =========================================
世代              索引通配符                           说明
=================  ==================================  =========================================
4.x（旧）         ``wazuh-alerts-4.x-*``              迁移后已无数据（实测 0 条），仅作离线/旧库兼容
4.x（只读）       ``wazuh-legacy-4x-alerts-*``        历史告警只读迁移；顶层有 ECS 副本 ``wazuh.*``，
                                                       原始 4.x 结构在 ``legacy.alert.*``
5.0（新）         ``wazuh-findings-v5-*``              检测/告警主索引（含少量 ``event.kind=event``）
5.0（事件）       ``wazuh-events-v5-*``                归一化事件索引
5.0（漏洞）       ``wazuh-states-vulnerabilities-*``   漏洞状态
=================  ==================================  =========================================

字段路径（**实测 192.168.0.40:9200，2026-12-23**，与迁移前拿到的口头说明有三处出入）：

=================  ==================  ======================  ======================
逻辑字段           4.x alerts          5.0 findings           5.0 legacy
=================  ==================  ======================  ======================
规则 ID            ``rule.id``(数字串)  ``wazuh.rule.id``(UUID)  ``wazuh.rule.id``(数字串)
规则描述            ``rule.description`` ``wazuh.rule.title``    ``wazuh.rule.title``
等级                ``rule.level`` 数字   ``wazuh.rule.level`` 档位 ``wazuh.rule.level`` 档位
Agent ID           ``agent.id``         ``wazuh.agent.id``       ``wazuh.agent.id``
Agent 名           ``agent.name``       ``wazuh.agent.name``     ``wazuh.agent.name``
Agent IP           ``agent.ip``         ``wazuh.agent.host.ip``  ``wazuh.agent.host.ip``
原始日志            ``full_log``         ``event.original``       ``event.original``
解码器              ``decoder.name``     ``wazuh.integration.*``  ``wazuh.integration.*``
规则分组            ``rule.groups``      ``wazuh.rule.tags``      ``wazuh.rule.tags``
攻击源 IP          ``data.srcip``       ``source.ip``            ``source.ip``
时间                ``@timestamp``       ``@timestamp``           ``@timestamp``
=================  ==================  ======================  ======================

实测得到、与任务描述不同的三个事实：

1. **``host.ip`` 在 findings 里 0 条**（任务描述里写的 ``host.ip`` 不可用）。Agent IP 的
   真实路径是 ``wazuh.agent.host.ip``（3,011,417 条），且是单值 keyword，用 ``term`` 即可。
2. **档位有 5 个而不是 4 个**：``informational | low | medium | high | critical``。
   4.x 的 0-3 并入 informational（即 4.x 的「噪音」档）。
   数字 → 档位（legacy 索引 ``wazuh.rule.level`` × ``legacy.alert.rule.level`` 配对聚合）：
   informational←{3} / low←{4,5,6} / medium←{7,8,9} / high←{10,11,12,13} / critical←{15}。
   14 未出现，按 14-15 归 critical（待 owner 确认）。
3. **漏洞 states 索引的结构也变了**：agent 字段从 ``agent.*`` 搬到 ``wazuh.agent.*``
   （``agent.id`` / ``agent.ip`` / ``host.ip`` 实测均 0 条），``vulnerability.*`` 仍在顶层。
   漏洞告警在 findings 里同样是顶层 ``vulnerability.*``，不再有 ``data.vulnerability.*``。

另有两个实现层面的坑：

* 档位是字符串，**不能 range / 不能 stats 聚合 / 不能直接排序**（字典序是
  critical < high < informational < low < medium）。本层提供 :meth:`WazuhSchema.level_filter`
  / :meth:`WazuhSchema.level_stats_agg` / :meth:`WazuhSchema.level_sort_clause` 统一处理。
* ``event.original`` 在 5.0 索引里 **不建索引、无 doc_values**：只能从 ``_source`` 取，
  不能对其做 match/exists 查询。

设计
----
本模块是**唯一**允许出现 Wazuh 索引名与告警/漏洞字段路径字面量的地方。上层服务
（alert_query / identity / entity_resolver / graph builders / os_field_map / scap_sync）
一律通过本模块取索引通配符与字段路径。

**归一化等级**：:meth:`WazuhSchema.extract` 输出的 ``rule.level`` 一律是 **4.x 等价数字**
（取档位在数字体系里的区间下界：informational=0 / low=4 / medium=7 / high=10 /
critical=14），这样下游所有「level ≥ N」比较、``AlertGroupSnapshot.level_min/max``
(Integer 列)、``level_to_severity`` 都不用改；原始档位串放在 ``rule.level_string``。

用法::

    from app.services.opensearch.wazuh_schema import ALERT_SCHEMA

    body = {"query": {"bool": {"filter": [ALERT_SCHEMA.agent_ip_filter(ip)]}}}
    resp = svc._os_search(body, index=ALERT_SCHEMA.index_pattern)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.core.alert_levels import (
    LEVEL_STRING_MIN_NUMERIC,
    LEVEL_STRING_ORDER,
    SEVERE_LEVEL,
    levels_at_or_above,
    levels_for_min_numeric,
)

# ─────────────────────────────────────────────────────────────────
# 等级：输入归一
# ─────────────────────────────────────────────────────────────────

_TIER_SET = set(LEVEL_STRING_ORDER)


def _as_number(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def is_level_string(value) -> bool:
    """value 是否是 5.0 档位字符串。"""
    return isinstance(value, str) and value.strip().lower() in _TIER_SET


def levels_for(level, string_schema: bool) -> Tuple[str, ...]:
    """把任意口径的「最低等级」翻译成该 schema 下的过滤值集合。

    * 档位字符串 → 该档及以上
    * 数字（4.x 语义 level≥N）→ 与 [N, 15] 有交集的全部档位（超集，宁多勿漏）
    * ``None`` → 不限制（返回空元组，表示不加过滤）

    >>> levels_for(12, True)
    ('high', 'critical')
    >>> levels_for('medium', True)
    ('medium', 'high', 'critical')
    """
    if level is None or level == "":
        return ()
    if string_schema:
        if is_level_string(level):
            return levels_at_or_above(level)
        num = _as_number(level)
        if num is not None:
            if num <= 0:
                return ()
            return levels_for_min_numeric(num)
        return ()
    # 数字 schema
    if is_level_string(level):
        num = LEVEL_STRING_MIN_NUMERIC.get(level.strip().lower())
        return () if num is None else (num,)
    num = _as_number(level)
    return () if num is None else (num,)


# ─────────────────────────────────────────────────────────────────
# 认证事件（身份管道用）
# ─────────────────────────────────────────────────────────────────

# 5.0 findings 里认证类记录带结构化 ECS 字段（event.dataset=system-auth），
# 4.x 的数字规则号（5715 等）在 findings 里已变成 UUID，无法再按规则号筛。
AUTH_DATASET = "system-auth"

#: 5.0 event.action → (IdentityEvent.event_type, success)
_AUTH_ACTION_MAP: Dict[str, Tuple[str, bool]] = {
    "logged-in": ("auth_success", True),
    "logged-out": ("session_close", False),
    "authentication-failure": ("auth_failed", False),
}

_RE_SSH = re.compile(
    r"(?:Accepted|Failed)\s+\S+\s+for\s+(?:invalid user\s+)?(\S+)\s+from\s+(\d{1,3}(?:\.\d{1,3}){3})",
    re.IGNORECASE,
)
_RE_PAM_OPEN = re.compile(r"session opened for user\s*\(?([a-zA-Z0-9_.-]+)\$?\)?")
_RE_PAM_FAIL = re.compile(r"authentication failure.*?user=(\S+)")


# ─────────────────────────────────────────────────────────────────
# Schema 定义
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class WazuhSchema:
    """一个 Wazuh 索引世代的「索引通配符 + 字段路径」集合 + 查询构造助手。

    Attributes:
        version: 世代标识
        index_pattern: OpenSearch 索引通配符
        timestamp: 时间字段（两代都是 ``@timestamp``）
        rule_id / rule_description / rule_title / rule_groups: 规则字段
        rule_mitre_technique / rule_mitre_tactic: MITRE 字段（无则为 None）
        rule_level: 等级字段
        level_is_string: 等级是否为 5.x 档位字符串
        agent_id / agent_name / agent_ip / agent_groups: Agent 字段
        raw_log: 原始日志行
        decoder_name / decoder_category: 解码器（5.0 为 wazuh.integration.*）
        location: 日志来源路径
        src_ip / dst_ip: 攻击源 / 目标 IP（尽力而为，可能不存在数据）
        structured_auth: 是否带 5.0 结构化认证字段（决定身份管道走 ECS 还是正则）
        legacy_prefix: 4.x 历史只读索引的原始结构前缀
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
    level_is_string: bool
    agent_id: str
    agent_name: str
    agent_ip: str
    agent_groups: Optional[str]
    raw_log: str
    decoder_name: Optional[str]
    decoder_category: Optional[str]
    location: Optional[str]
    src_ip: Optional[str] = None
    dst_ip: Optional[str] = None
    structured_auth: bool = False
    timestamp: str = "@timestamp"
    legacy_prefix: Optional[str] = None

    # ── 等级 ─────────────────────────────────────────

    def levels_for(self, min_level) -> Tuple[str, ...]:
        """「等级 ≥ min_level」在本 schema 下的过滤值集合（空 = 不过滤）。"""
        return levels_for(min_level, self.level_is_string)

    def level_filter(self, min_level) -> Optional[dict]:
        """构造「等级 ≥ min_level」的 filter 片段；无阈值返回 None。

        * 5.x 档位字符串 → ``terms``（字符串不能 range）
        * 4.x 数字 → ``range.gte``
        """
        vals = self.levels_for(min_level)
        if not vals:
            return None
        if not self.level_is_string:
            return {"range": {self.rule_level: {"gte": vals[0]}}}
        if len(vals) == 1:
            return {"term": {self.rule_level: vals[0]}}
        return {"terms": {self.rule_level: list(vals)}}

    def severe_filter(self) -> Optional[dict]:
        """「严重」过滤：等价于 4.x 的 ``level >= SEVERE_LEVEL``。

        5.0 下 12/13 与 10/11 同属 high 档无法区分，取超集 (high, critical)——
        宁可多报不可漏报。
        """
        return self.level_filter(SEVERE_LEVEL)

    def level_sort_clause(self, order: str = "desc") -> list:
        """按等级排序的 sort 片段（保证档位语义，而非字典序）。

        5.0 用 painless 把档位映射成 rank 再排。注意 ``doc['x'].value()`` 在
        本集群被禁（dynamic method not found），必须用 ``.get(0)``（已实测）。
        """
        order = order if order in ("asc", "desc") else "desc"
        if self.level_is_string:
            branches = "".join(
                f"else if (s == '{name}') {{ v = {i}; }} "
                for i, name in enumerate(LEVEL_STRING_ORDER)
            ).replace("else if", "if", 1)
            script = {
                "source": (
                    f"int v = -1; "
                    f"if (doc['{self.rule_level}'].size() != 0) {{ "
                    f"String s = doc['{self.rule_level}'].get(0); {branches}}}"
                ),
                "lang": "painless",
            }
            return [{"_script": {"script": script, "type": "number", "order": order}}]
        return [{self.rule_level: {"order": order, "missing": "_last"}}]

    def level_stats_agg(self) -> dict:
        """「等级最小/最大」聚合片段，配 :meth:`level_stats_parse` 解析。

        5.0 档位是字符串，``stats`` 聚合不可用，退化为 terms 再在客户端取端点。
        """
        if self.level_is_string:
            return {"terms": {"field": self.rule_level, "size": len(LEVEL_STRING_ORDER)}}
        return {"stats": {"field": self.rule_level}}

    def level_stats_parse(self, agg: Optional[dict]) -> Tuple[Optional[int], Optional[int]]:
        """解析 :meth:`level_stats_agg` 的结果 → (level_min, level_max)。

        返回值恒为 **4.x 等价数字**，与 ``AlertGroupSnapshot.level_min/max`` 整数列兼容。
        """
        if not agg:
            return (None, None)
        if not self.level_is_string:
            return (agg.get("min"), agg.get("max"))
        nums = [
            LEVEL_STRING_MIN_NUMERIC[b["key"]]
            for b in agg.get("buckets", [])
            if b.get("key") in LEVEL_STRING_MIN_NUMERIC
        ]
        return (min(nums), max(nums)) if nums else (None, None)

    # ── Agent / 时间 ────────────────────────────────

    def agent_id_filter(self, agent_id: str) -> Optional[dict]:
        if not agent_id:
            return None
        return {"term": {self.agent_id: agent_id}}

    def agent_ip_filter(self, ip: str) -> Optional[dict]:
        """按 Agent IP 过滤。``wazuh.agent.host.ip`` / ``agent.ip`` 均为单值 keyword。"""
        if not ip:
            return None
        return {"term": {self.agent_ip: ip}}

    @staticmethod
    def time_range(start=None, end=None) -> Optional[dict]:
        """``@timestamp`` 区间过滤；start/end 为 datetime 或 ISO 字符串。"""
        fmt = lambda d: d if isinstance(d, str) else d.strftime("%Y-%m-%dT%H:%M:%SZ")
        tr = {}
        if start:
            tr["gte"] = fmt(start)
        if end:
            tr["lte"] = fmt(end)
        return {"range": {"@timestamp": tr}} if tr else None

    def src_ip_candidates(self) -> List[str]:
        """攻击者源 IP 的候选字段（按优先级；类型不匹配时由调用方降级）。"""
        cands = [self.src_ip] if self.src_ip else []
        return [c for c in cands + ["source.ip", "data.srcip", "data.srcip.keyword"] if c]

    # ── 认证事件（身份管道）─────────────────────────

    def auth_filter(self, legacy_rule_ids: List[str]) -> dict:
        """身份管道的认证类记录过滤片段。"""
        if self.structured_auth:
            return {"term": {"event.dataset": AUTH_DATASET}}
        return {"terms": {self.rule_id: legacy_rule_ids}}

    def auth_extract(self, src: dict, legacy_rule_ids: List[str]) -> Optional[dict]:
        """从一条认证类记录抽取 ``rule_id / event_type / success / account / src_ip``。

        * 5.0（``structured_auth``）：用 ECS 结构化字段 ``event.action`` /
          ``event.outcome`` / ``user.name`` / ``source.ip``，不靠正则。
          ``event.action`` 不在已知映射内（如 sudo）返回 None（与 4.x 规则集口径保持一致）。
        * 4.x：按数字规则号 + ``full_log`` 正则。

        Returns:
            dict 或 None（无法识别 / 账号与源 IP 都取不到）。
        """
        if not isinstance(src, dict):
            return None
        log = self._dig(src, self.raw_log) or ""
        if self.structured_auth:
            event = src.get("event") or {}
            action = str(event.get("action") or "")
            mapped = _AUTH_ACTION_MAP.get(action)
            if not mapped:
                return None
            event_type, success = mapped
            account = (src.get("user") or {}).get("name")
            src_ip = (src.get("source") or {}).get("ip")
            rule_label = action
        else:
            rule_label = str(self._dig(src, self.rule_id) or "")
            if rule_label not in legacy_rule_ids:
                return None
            event_type, success = self._legacy_rule_event_type(rule_label, log)
            account, src_ip = self._regex_extract(log)

        account = str(account)[:64] if account else None
        src_ip = str(src_ip) if src_ip else None
        if not account and not src_ip:
            return None
        return {
            "rule_id": rule_label,
            "event_type": event_type,
            "success": success,
            "account": account,
            "src_ip": src_ip,
        }

    @staticmethod
    def _legacy_rule_event_type(rule_id: str, log: str) -> Tuple[str, bool]:
        if rule_id == "5715":
            return "auth_success", True
        if rule_id in ("5760", "5763", "5503", "5551"):
            return "auth_failed", False
        if rule_id == "5501":
            return "session_open", True
        if rule_id == "5502":
            return "session_close", False
        if "Failed" in log or "failure" in log:
            return "auth_failed", False
        return "auth_success", True

    @staticmethod
    def _regex_extract(log: str) -> Tuple[Optional[str], Optional[str]]:
        """从原始日志行正则提取 (account, src_ip)。"""
        m = _RE_SSH.search(log or "")
        if m:
            return m.group(1), m.group(2)
        m = _RE_PAM_OPEN.search(log or "")
        if m:
            return m.group(1), None
        m = _RE_PAM_FAIL.search(log or "")
        if m:
            return m.group(1), None
        return None, None

    # ── 归一化 ─────────────────────────────────────

    @staticmethod
    def _dig(src: dict, path: Optional[str]):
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

    def level_to_numeric(self, level) -> Optional[int]:
        """把本 schema 的原始等级值归一成 4.x 等价数字。

        5.x 档位 → 区间下界（high→10, critical→14）；4.x 数字原样返回。
        未知值返回 None。
        """
        num = _as_number(level)
        if num is not None:
            return num
        key = str(level).strip().lower() if level else ""
        return LEVEL_STRING_MIN_NUMERIC.get(key)

    def extract(self, src: dict) -> dict:
        """从 ``_source`` 抽取**统一告警结构**（跨世代同构）。

        与 ``AlertQueryService._normalize_alerts`` 的 4.x 归一化结构兼容：
        ``id`` / ``timestamp`` / ``rule`` / ``agent`` / ``location`` / ``full_log``
        / ``data`` / ``decoder``，外加 5.0 ECS 段 ``event`` / ``source`` / ``user``
        / ``process``。``rule.level`` 恒为 4.x 等价数字，``rule.level_string`` 为原始档位。
        """
        if not isinstance(src, dict):
            return {}

        raw_level = self._dig(src, self.rule_level)
        rule = {
            "id": self._dig(src, self.rule_id),
            "description": self._dig(src, self.rule_description),
            "level": self.level_to_numeric(raw_level),
            "level_string": raw_level if self.level_is_string else None,
            "title": self._dig(src, self.rule_title),
            "groups": self._dig(src, self.rule_groups),
        }
        for name, path in (("mitre_technique", self.rule_mitre_technique),
                           ("mitre_tactic", self.rule_mitre_tactic)):
            if path:
                rule[name] = self._dig(src, path)

        agent = {
            "id": self._dig(src, self.agent_id),
            "name": self._dig(src, self.agent_name),
            "ip": self._dig(src, self.agent_ip),
        }
        if self.agent_groups:
            agent["groups"] = self._dig(src, self.agent_groups)

        decoder = None
        if self.decoder_name:
            decoder = {
                "name": self._dig(src, self.decoder_name),
                "category": self._dig(src, self.decoder_category),
            }

        return {
            "id": src.get("id"),   # 4.x 的逻辑 id；5.0 无此字段，由 _id 兜底
            "timestamp": src.get(self.timestamp),
            "rule": rule,
            "agent": agent,
            "location": self._dig(src, self.location),
            "full_log": self._dig(src, self.raw_log),
            "data": src.get("data"),
            "decoder": decoder,
            "manager": src.get("manager"),
            "event": src.get("event"),
            "source": src.get("source"),
            "user": src.get("user"),
            "process": src.get("process"),
        }


def _schema(version: str, index_pattern: str, ecs_layout: bool, **overrides) -> WazuhSchema:
    """构造 schema：未显式覆盖的字段按字段布局取默认值。

    ``ecs_layout=True`` 为 5.0 布局（``wazuh.*`` + 档位字符串 + ECS 字段），
    findings 与 legacy 只读索引都用它；False 为 4.x 布局。**不要**用 version 字符串
    推断布局——legacy 索引的 version 是 "4.x-legacy" 但字段是 5.0 布局。
    """
    is_v5 = ecs_layout
    base = dict(
        version=version,
        index_pattern=index_pattern,
        rule_id="wazuh.rule.id",
        rule_description="wazuh.rule.title",
        rule_level="wazuh.rule.level",
        rule_title="wazuh.rule.title",
        rule_groups="wazuh.rule.tags",
        rule_mitre_technique="wazuh.rule.mitre.technique.id",
        rule_mitre_tactic="wazuh.rule.mitre.tactic.id",
        level_is_string=is_v5,
        agent_id="wazuh.agent.id" if is_v5 else "agent.id",
        agent_name="wazuh.agent.name" if is_v5 else "agent.name",
        agent_ip="wazuh.agent.host.ip" if is_v5 else "agent.ip",
        agent_groups="wazuh.agent.groups" if is_v5 else None,
        raw_log="event.original" if is_v5 else "full_log",
        decoder_name="wazuh.integration.name" if is_v5 else "decoder.name",
        decoder_category="wazuh.integration.category" if is_v5 else None,
        location="wazuh.protocol.location" if is_v5 else "location",
        src_ip="source.ip" if is_v5 else "data.srcip",
        dst_ip="destination.ip" if is_v5 else "data.dstip",
        structured_auth=is_v5,
    )
    base.update(overrides)
    return WazuhSchema(**base)


# ─────────────────────────────────────────────────────────────────
# Schema 常量
# ─────────────────────────────────────────────────────────────────

#: 4.x 旧索引（迁移后已无数据；保留以兼容旧库 / 离线环境 / 既有单测夹具）
V4_SCHEMA = _schema(
    "4.x", "wazuh-alerts-4.x-*", ecs_layout=False,
    rule_id="rule.id", rule_description="rule.description", rule_title=None,
    rule_level="rule.level", rule_groups="rule.groups", rule_mitre_technique=None, rule_mitre_tactic=None,
    decoder_category=None,
)

#: 4.x 历史只读迁移索引 ``wazuh-legacy-4x-alerts-<YYYY.MM>``。
#:
#: 顶层是与 5.0 同构的 ECS 副本（``wazuh.rule.id`` 仍是 4.x 数字规则号串，
#: ``wazuh.rule.level`` 是档位串，``wazuh.agent.host.ip`` 可聚合），
#: 故复用 5.0 的字段路径；原 4.x 结构在 ``legacy.alert.*`` 下，本层不用。
V4_LEGACY_SCHEMA = _schema(
    "4.x-legacy", "wazuh-legacy-4x-alerts-*", ecs_layout=True,
    structured_auth=False,   # legacy 不保证有 ECS 认证字段，身份管道仍走规则号 + 正则
    legacy_prefix="legacy.alert",
)

#: 5.0 主索引（检测/告警）
V5_SCHEMA = _schema("5.0", "wazuh-findings-v5-*", ecs_layout=True)

#: 5.0 归一化事件索引
V5_EVENTS_SCHEMA = _schema("5.0-events", "wazuh-events-v5-*", ecs_layout=True)

#: 5.0 漏洞状态索引（``vulnerability.*`` 在顶层，agent 在 ``wazuh.agent.*``）
V5_STATES_VULN_SCHEMA = _schema("5.0-states-vuln", "wazuh-states-vulnerabilities-*", ecs_layout=True)

# ─────────────────────────────────────────────────────────────────
# 5.0 states 索引（inventory / sca / fim）
#
# Wazuh 5.0 把 manager API 的 /syscollector/*、/syscheck/*、/sca/* 全部移除
# （管理员账号实测 404），这些数据只存在索引器的 states 索引里。
# 2026-12-27 实测 .40：全部 7 个 states 索引的 agent 字段都在 wazuh.agent.id /
# wazuh.agent.name（旧 agent.id 0 条）；没有 @timestamp，时间字段是 state.modified_at。
#
# 一个 agent 在各索引的文档量（实测最大值，决定是否需要分页）：
#   packages 3322 / ports 321 / processes 606 / hardware 1 / system 1 / networks 18
#   sca 279 / fim 7777
# ─────────────────────────────────────────────────────────────────

#: 5.0 syscollector 清单（packages / ports / processes / hardware / system / networks）
V5_INVENTORY_SCHEMA = _schema("5.0-inventory", "wazuh-states-inventory-*", ecs_layout=True)

#: 5.0 SCA 基线检查（**每条文档是一个 check**，不是按 policy 汇总）
V5_SCA_SCHEMA = _schema("5.0-sca", "wazuh-states-sca-*", ecs_layout=True)

#: 5.0 FIM 文件完整性（当前状态快照）
V5_FIM_SCHEMA = _schema("5.0-fim", "wazuh-states-fim-*", ecs_layout=True)

#: 各 syscollector 清单的索引通配符（共用的 agent 字段路径见上面的 schema）
INVENTORY_INDEX: Dict[str, str] = {
    "packages": "wazuh-states-inventory-packages-*",
    "ports": "wazuh-states-inventory-ports-*",
    "processes": "wazuh-states-inventory-processes-*",
    "hardware": "wazuh-states-inventory-hardware-*",
    "system": "wazuh-states-inventory-system-*",
    "networks": "wazuh-states-inventory-networks-*",
}

#: 5.0 的 SCA check.result 取值（实测，首字母大写；4.x 的 API 返回的是小写 pass/fail）
SCA_RESULT_PASSED = "Passed"
SCA_RESULT_FAILED = "Failed"
SCA_RESULT_NOT_APPLICABLE = "Not applicable"

# ─────────────────────────────────────────────────────────────────
# 默认选择
# ─────────────────────────────────────────────────────────────────

#: 默认告警 Schema（Wazuh 5.0 findings）。仍跑 4.x 的环境可用 ``WAZUH_ALERT_INDEX``
#: 指定旧索引通配符，:func:`default_alert_schema` 会据此选回 V4_SCHEMA。
ALERT_SCHEMA = V5_SCHEMA

#: 默认漏洞 Schema
VULN_SCHEMA = V5_STATES_VULN_SCHEMA

#: 告警类 schema 清单，按 index pattern 前缀（长前缀优先）匹配
_ALERT_SCHEMAS: Tuple[Tuple[str, WazuhSchema], ...] = (
    (V4_LEGACY_SCHEMA.index_pattern, V4_LEGACY_SCHEMA),
    (V5_SCHEMA.index_pattern, V5_SCHEMA),
    (V4_SCHEMA.index_pattern, V4_SCHEMA),
)

#: 「来源」别名 → schema（供 API 的 ``source`` 参数与配置使用）
ALERT_SOURCES: Dict[str, WazuhSchema] = {
    "v5": V5_SCHEMA,
    "legacy": V4_LEGACY_SCHEMA,
    "v4": V4_SCHEMA,
}


def alert_schema_for_index(index_pattern: str) -> WazuhSchema:
    """按索引通配符（或完整索引名/数据流名）选择**告警类** Schema。

    匹配固定前缀，长前缀优先；``.ds-wazuh-findings-v5-xxx-000001`` 这类数据流名
    也归到对应通配符下。

    Raises:
        ValueError: 无已知告警 schema 匹配。
    """
    if not index_pattern or not str(index_pattern).strip():
        raise ValueError("index_pattern 不能为空")
    norm = str(index_pattern).strip()
    # 数据流名形如 ".ds-wazuh-findings-v5-system-activity-000001"，去掉 ".ds-" 前缀再比
    if norm.startswith(".ds-"):
        norm = norm[4:]
    # 前缀 = 通配符之前的固定部分（"wazuh-findings-v5-*" → "wazuh-findings-v5-"）
    candidates = [(pattern.rstrip("*"), sch) for pattern, sch in _ALERT_SCHEMAS]
    # 泛化的 4.x 通配（历史代码里的 "wazuh-alerts-*"）也归到 V4_SCHEMA
    candidates.append(("wazuh-alerts-", V4_SCHEMA))
    best: Optional[Tuple[int, WazuhSchema]] = None
    for prefix, sch in candidates:
        if norm.startswith(prefix) and (best is None or len(prefix) > best[0]):
            best = (len(prefix), sch)
    if best is None:
        raise ValueError(
            f"未知的 Wazuh 告警索引模式: {index_pattern!r}；"
            f"已知: {[p for p, _ in _ALERT_SCHEMAS]}"
        )
    return best[1]


def alert_schema_for_source(source: Optional[str]) -> WazuhSchema:
    """按「来源」别名取告警 schema：``v5``（默认）/ ``legacy`` / ``v4``。"""
    key = (source or "v5").strip().lower()
    if key not in ALERT_SOURCES:
        raise ValueError(f"未知的告警来源: {source!r}；已知: {sorted(ALERT_SOURCES)}")
    return ALERT_SOURCES[key]


def default_alert_schema() -> WazuhSchema:
    """当前部署的默认告警 schema。

    由配置 ``WAZUH_ALERT_INDEX``（索引通配符）决定，未配置时为 5.0 findings。
    按索引前缀选世代（:func:`alert_schema_for_index`），所以同一个二进制在
    未迁移的 4.x 服务器上只需改 env 即可，不用改代码。
    """
    from app.core.config import settings

    pattern = getattr(settings, "WAZUH_ALERT_INDEX", None)
    if not pattern:
        return ALERT_SCHEMA
    return alert_schema_for_index(pattern)
