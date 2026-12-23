"""Wazuh 5.0 适配回归：索引/字段路径 schema 层 + AlertQueryService 查询构造

签字条件（2026-12-23，.40 迁 Wazuh 5.0.0 后）：
1. 索引名与字段路径只在 wazuh_schema 里出现一次，服务层查询体全部由它生成
2. 5.x 档位字符串不能 range / stats / 直接排序——必须走 terms / 自定义聚合 / painless
3. 归一化后的 rule.level 是 4.x 等价数字，下游数字比较不用改
4. informational（4.x 的 0-3）与 4.x 的 level<4 同口径，不计入分级计数
5. legacy 只读索引与 findings 字段布局相同，但身份管道仍走规则号 + 正则

样本结构取自 192.168.0.40 实测文档（脱敏），不连 OpenSearch。
"""

import pytest

from app.services.alert_query import AlertQueryService
from app.services.opensearch import wazuh_schema
from app.services.opensearch.wazuh_schema import (
    ALERT_SCHEMA,
    V4_LEGACY_SCHEMA,
    V4_SCHEMA,
    V5_SCHEMA,
    V5_STATES_VULN_SCHEMA,
    alert_schema_for_index,
    alert_schema_for_source,
    default_alert_schema,
    levels_for,
)

# ────────────────────────── 样本 ──────────────────────────

# 5.0 findings（实测结构：wazuh.* + ECS；host.ip 为空，agent IP 在 wazuh.agent.host.ip）
V5_FINDING = {
    "@timestamp": "2026-12-23T07:59:51.000Z",
    "wazuh": {
        "agent": {
            "id": "008", "name": "aliCloudECS-agent",
            "host": {"ip": "172.16.0.10", "hostname": "iZwz9"},
            "groups": ["aliCloud"],
        },
        "integration": {"name": "system-auth", "category": "system-activity"},
        "protocol": {"location": "journald"},
        "rule": {
            "id": "a5ff9fd1-0239-54f9-8dab-70fb09d69423",
            "level": "high",
            "title": "Successful user authentication - root",
            "tags": ["high", "attack.t1078"],
            "mitre": {"technique": {"id": ["T1078"]}, "tactic": {"id": ["TA0001"]}},
        },
    },
    "event": {"kind": "alert", "original": "sshd[1]: Accepted publickey for root", "outcome": "success"},
    "source": {"ip": "175.11.168.162", "port": 58308},
    "user": {"name": "root"},
    "host": {"hostname": "iZwz9"},
}

# legacy 只读索引：顶层与 5.0 同构，原 4.x 结构在 legacy.alert.*
LEGACY_ALERT = {
    "@timestamp": "2026-07-03T07:01:42.000Z",
    "legacy": {"alert": {"rule": {"id": "5715", "level": 3}, "agent": {"id": "002", "ip": "192.168.0.30"}}},
    "wazuh": {
        "agent": {"id": "002", "name": "fnos-vm-ubuntu01", "host": {"ip": "192.168.0.30"}},
        "integration": {"name": "system-auth", "category": "system-activity"},
        "protocol": {"location": "journald"},
        "rule": {
            "id": "5715", "level": "informational", "title": "sshd: authentication success.",
            "tags": ["syslog", "sshd"],
        },
    },
    "event": {"severity": 3, "original": "Jul 03 07:01:42 host sshd[770837]: Accepted publickey for xiejava from 192.168.0.128"},
    "source": {"ip": "192.168.0.128"},
}

# 4.x 旧索引（迁移前结构）
V4_ALERT = {
    "@timestamp": "2026-08-22T01:00:00.000Z",
    "id": "wazuh-alerts-4.x-2026.08.22:abc",
    "rule": {"id": "5710", "level": 12, "description": "sshd: Attempt to login using a non-existent user",
             "groups": ["syslog", "sshd", "authentication_failed"]},
    "agent": {"id": "002", "name": "fnos-vm-ubuntu01", "ip": "192.168.0.30"},
    "location": "/var/log/auth.log",
    "full_log": "sshd[1]: Invalid user admin from 1.2.3.4",
    "data": {"srcip": "1.2.3.4"},
    "decoder": {"name": "sshd"},
}


class _FakeResolver:
    config = {"endpoint": "https://opensearch.invalid:9200", "username": "u", "password": "p"}


def _service(monkeypatch, responses):
    """构造不连 DB / OpenSearch 的 AlertQueryService；responses 为 index -> callable(body)。"""
    import app.services.data_source_resolver as dsr

    monkeypatch.setattr(dsr.data_source_resolver, "resolve", lambda *a, **k: _FakeResolver())
    svc = AlertQueryService(db=None)
    calls = []

    def fake(body, index=None):
        idx = index or default_alert_schema().index_pattern
        calls.append((idx, body))
        return responses[idx](body)

    monkeypatch.setattr(svc, "_os_search", fake)
    svc.calls = calls
    return svc


# ────────────────────────── schema 层 ──────────────────────────

@pytest.mark.unit
class TestSchemaRegistry:
    def test_default_is_v5_findings(self):
        assert default_alert_schema() is V5_SCHEMA
        assert V5_SCHEMA.index_pattern == "wazuh-findings-v5-*"

    def test_v5_field_paths(self):
        assert V5_SCHEMA.rule_level == "wazuh.rule.level"
        assert V5_SCHEMA.agent_name == "wazuh.agent.name"
        assert V5_SCHEMA.agent_id == "wazuh.agent.id"
        # 任务描述写的是 host.ip，但实测 host.ip 在 findings 里 0 条
        assert V5_SCHEMA.agent_ip == "wazuh.agent.host.ip"
        assert V5_SCHEMA.raw_log == "event.original"
        assert V5_SCHEMA.rule_description == "wazuh.rule.title"
        assert V5_SCHEMA.level_is_string is True

    def test_legacy_uses_v5_layout(self):
        """legacy 索引 version 是 4.x-legacy，但字段必须是 5.0 布局（曾按 version 误判成 4.x）。"""
        assert V4_LEGACY_SCHEMA.index_pattern == "wazuh-legacy-4x-alerts-*"
        assert V4_LEGACY_SCHEMA.level_is_string is True
        assert V4_LEGACY_SCHEMA.agent_ip == "wazuh.agent.host.ip"
        assert V4_LEGACY_SCHEMA.agent_id == "wazuh.agent.id"
        assert V4_LEGACY_SCHEMA.rule_level == "wazuh.rule.level"
        assert V4_LEGACY_SCHEMA.legacy_prefix == "legacy.alert"
        # legacy 不保证有结构化认证字段 → 身份管道走规则号 + 正则
        assert V4_LEGACY_SCHEMA.structured_auth is False

    def test_v4_layout_unchanged(self):
        assert V4_SCHEMA.rule_level == "rule.level"
        assert V4_SCHEMA.agent_ip == "agent.ip"
        assert V4_SCHEMA.level_is_string is False

    def test_states_vuln_agent_moved(self):
        """漏洞 states 索引的 agent 字段也搬到 wazuh.agent.*。"""
        assert V5_STATES_VULN_SCHEMA.agent_id == "wazuh.agent.id"
        assert V5_STATES_VULN_SCHEMA.index_pattern == "wazuh-states-vulnerabilities-*"

    @pytest.mark.parametrize("pattern,want", [
        ("wazuh-findings-v5-*", V5_SCHEMA),
        (".ds-wazuh-findings-v5-system-activity-000001", V5_SCHEMA),
        ("wazuh-legacy-4x-alerts-2026.07", V4_LEGACY_SCHEMA),
        ("wazuh-alerts-4.x-*", V4_SCHEMA),
        ("wazuh-alerts-*", V4_SCHEMA),
    ])
    def test_schema_for_index(self, pattern, want):
        assert alert_schema_for_index(pattern) is want

    def test_unknown_index_raises(self):
        with pytest.raises(ValueError):
            alert_schema_for_index("wazuh-events-v5-*")
        with pytest.raises(ValueError):
            alert_schema_for_index("")

    def test_schema_for_source(self):
        assert alert_schema_for_source(None) is V5_SCHEMA
        assert alert_schema_for_source("legacy") is V4_LEGACY_SCHEMA
        assert alert_schema_for_source("v4") is V4_SCHEMA
        with pytest.raises(ValueError):
            alert_schema_for_source("nope")

    def test_no_hardcoded_index_outside_schema(self):
        """红线：app/ 下除 schema 层外，非文档字符串里不得再写死 Wazuh **告警类**索引名。

        注：inventory states 索引（wazuh-states-inventory-*，wazuh_inventory_service）
        不在本次适配范围内，只读账号无权访问、无法实测，故不纳入本红线。
        """
        import ast
        import pathlib
        import re

        root = pathlib.Path(__file__).resolve().parents[2] / "app"
        pat = re.compile(r"wazuh-(alerts|findings|legacy|events)-[\w.\-*]*")
        offenders = []
        for f in root.rglob("*.py"):
            if f.name == "wazuh_schema.py":
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"))
            docstrings = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    body = getattr(node, "body", [])
                    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                        docstrings.add(id(body[0].value))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and id(node) not in docstrings and pat.search(node.value)):
                    offenders.append(f"{f.relative_to(root)}:{node.lineno}: {node.value.strip()[:70]}")
        assert offenders == [], "索引名写死在 schema 层之外:\n" + "\n".join(offenders)


@pytest.mark.unit
class TestLevelTranslation:
    def test_levels_for_tier_string(self):
        assert levels_for("high", True) == ("high", "critical")
        assert levels_for("Medium", True) == ("medium", "high", "critical")

    def test_levels_for_numeric_on_v5_is_superset(self):
        # 4.x 的 12/13 与 10/11 在 5.0 同属 high，level>=12 只能取超集，不能漏
        assert levels_for(12, True) == ("high", "critical")
        assert levels_for(13, True) == ("high", "critical")
        assert levels_for(10, True) == ("high", "critical")
        assert levels_for(7, True) == ("medium", "high", "critical")
        assert levels_for(4, True) == ("low", "medium", "high", "critical")
        assert levels_for(15, True) == ("critical",)

    def test_levels_for_on_v4(self):
        assert levels_for(10, False) == (10,)
        assert levels_for("high", False) == (10,)   # 档位 → 数字区间下界
        assert levels_for(None, False) == ()

    def test_level_filter_shapes(self):
        assert V5_SCHEMA.level_filter(10) == {"terms": {"wazuh.rule.level": ["high", "critical"]}}
        assert V5_SCHEMA.level_filter("critical") == {"term": {"wazuh.rule.level": "critical"}}
        assert V5_SCHEMA.level_filter(None) is None
        assert V4_SCHEMA.level_filter(10) == {"range": {"rule.level": {"gte": 10}}}
        assert V4_SCHEMA.level_filter("medium") == {"range": {"rule.level": {"gte": 7}}}

    def test_severe_filter(self):
        assert V5_SCHEMA.severe_filter() == {"terms": {"wazuh.rule.level": ["high", "critical"]}}
        assert V4_SCHEMA.severe_filter() == {"range": {"rule.level": {"gte": 12}}}

    def test_level_sort_v5_uses_painless_rank(self):
        clause = V5_SCHEMA.level_sort_clause("asc")
        src = clause[0]["_script"]["script"]["source"]
        # 字符串不能直接 sort（字典序 critical < high）；.value() 在本集群被禁，须用 .get(0)
        assert "painless" == clause[0]["_script"]["script"]["lang"]
        assert ".get(0)" in src and ".value()" not in src
        assert clause[0]["_script"]["order"] == "asc"

    def test_level_sort_v4_plain_field(self):
        assert V4_SCHEMA.level_sort_clause("desc") == [{"rule.level": {"order": "desc", "missing": "_last"}}]

    def test_level_stats_v5_terms_not_stats(self):
        agg = V5_SCHEMA.level_stats_agg()
        assert "terms" in agg and "stats" not in agg
        assert V5_SCHEMA.level_stats_parse({"buckets": [{"key": "low"}, {"key": "critical"}]}) == (4, 14)
        assert V5_SCHEMA.level_stats_parse({}) == (None, None)

    def test_level_stats_v4(self):
        assert V4_SCHEMA.level_stats_agg() == {"stats": {"field": "rule.level"}}
        assert V4_SCHEMA.level_stats_parse({"min": 4, "max": 13}) == (4, 13)


@pytest.mark.unit
class TestExtract:
    def test_v5_extract_normalizes_to_4x_numeric_level(self):
        out = V5_SCHEMA.extract(V5_FINDING)
        assert out["rule"]["level"] == 10              # high 档 → 4.x 等价数字
        assert out["rule"]["level_string"] == "high"   # 原始档位保留
        assert out["rule"]["description"] == "Successful user authentication - root"
        assert out["rule"]["id"] == "a5ff9fd1-0239-54f9-8dab-70fb09d69423"
        assert out["agent"] == {"id": "008", "name": "aliCloudECS-agent",
                                "ip": "172.16.0.10", "groups": ["aliCloud"]}
        assert out["full_log"] == "sshd[1]: Accepted publickey for root"
        assert out["decoder"]["name"] == "system-auth"
        assert out["location"] == "journald"

    @pytest.mark.parametrize("tier,num", [
        ("informational", 0), ("low", 4), ("medium", 7), ("high", 10), ("critical", 14),
    ])
    def test_each_tier_maps_to_severity_consistent_number(self, tier, num):
        """归一化数字代回 level_to_severity 必须得到同档 severity。"""
        from app.core.alert_levels import level_to_severity
        from app.services.opensearch.wazuh_schema import WazuhSchema

        out = WazuhSchema.extract(V5_SCHEMA, {**V5_FINDING, "wazuh": {
            **V5_FINDING["wazuh"], "rule": {**V5_FINDING["wazuh"]["rule"], "level": tier}}})
        assert out["rule"]["level"] == num
        if tier != "informational":
            assert level_to_severity(out["rule"]["level"]) == tier

    def test_legacy_extract(self):
        out = V4_LEGACY_SCHEMA.extract(LEGACY_ALERT)
        assert out["rule"]["id"] == "5715"
        assert out["rule"]["level"] == 0 and out["rule"]["level_string"] == "informational"
        assert out["agent"]["ip"] == "192.168.0.30"
        assert "Accepted publickey" in out["full_log"]

    def test_v4_extract_unchanged(self):
        out = V4_SCHEMA.extract(V4_ALERT)
        assert out["id"] == "wazuh-alerts-4.x-2026.08.22:abc"
        assert out["rule"]["level"] == 12 and out["rule"]["level_string"] is None
        assert out["agent"]["ip"] == "192.168.0.30"
        assert out["rule"]["groups"] == ["syslog", "sshd", "authentication_failed"]
        assert out["decoder"]["name"] == "sshd"

    def test_extract_non_dict(self):
        assert V5_SCHEMA.extract(None) == {}


# ────────────────────────── AlertQueryService 查询构造 ──────────────────────────

def _hits(*sources):
    return {"hits": {"total": {"value": len(sources)},
                     "hits": [{"_id": f"id{i}", "_index": "x", "_source": s} for i, s in enumerate(sources)]}}


@pytest.mark.unit
class TestAlertQueryV5:
    def test_get_alerts_index_and_fields(self, monkeypatch):
        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: lambda b: _hits(V5_FINDING)})
        res = svc.get_alerts(level=10, agent_id="008", limit=5)
        idx, body = svc.calls[0]
        assert idx == "wazuh-findings-v5-*"
        flt = body["query"]["bool"]["must"]
        # 数字 10 在 5.0 被翻译成档位 terms，而不是对字符串做 range
        assert {"terms": {"wazuh.rule.level": ["high", "critical"]}} in flt
        assert {"term": {"wazuh.agent.id": "008"}} in flt
        assert res["total"] == 1
        assert res["items"][0]["rule"]["level"] == 10
        assert res["items"][0]["_id"] == "id0"

    def test_get_alerts_level_sort(self, monkeypatch):
        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: lambda b: _hits()})
        svc.get_alerts(sort_by="level", sort_order="asc")
        assert "_script" in svc.calls[0][1]["sort"][0]

    def test_get_alerts_by_ip_uses_agent_host_ip_term(self, monkeypatch):
        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: lambda b: _hits(V5_FINDING)})
        svc.get_alerts_by_ip("172.16.0.10")
        body = svc.calls[0][1]
        assert body["query"]["bool"]["filter"] == [{"term": {"wazuh.agent.host.ip": "172.16.0.10"}}]

    def test_level_buckets_by_ip_aggregation(self, monkeypatch):
        def resp(body):
            assert body["size"] == 0                      # 必须聚合，不能取文档客户端分桶
            assert body["aggs"]["by_level"]["terms"]["field"] == "wazuh.rule.level"
            assert body["query"]["bool"]["filter"][0] == {"term": {"wazuh.agent.host.ip": "172.16.0.10"}}
            return {"aggregations": {"by_level": {"buckets": [
                {"key": "informational", "doc_count": 470000},   # 噪音档，不计入
                {"key": "low", "doc_count": 503},
                {"key": "medium", "doc_count": 99},
                {"key": "high", "doc_count": 635},
                {"key": "critical", "doc_count": 4},
            ]}}}

        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: resp})
        out = svc.get_level_buckets_by_ip("172.16.0.10", days=7)
        assert out["critical"] == 4 and out["high"] == 635 and out["medium"] == 99
        assert out["low"] == 503
        assert out["total"] == 1241 and out["exact"] is True

    def test_level_buckets_v4_still_ignores_noise(self, monkeypatch):
        def resp(body):
            return {"aggregations": {"by_level": {"buckets": [
                {"key": 3, "doc_count": 470000}, {"key": 7, "doc_count": 2}, {"key": 13, "doc_count": 1}]}}}

        svc = _service(monkeypatch, {V4_SCHEMA.index_pattern: resp})
        out = svc.get_level_buckets_by_ip("192.168.0.30", schema=V4_SCHEMA)
        assert out == {"critical": 1, "high": 0, "medium": 2, "low": 0,
                       "total": 3, "window_days": 7, "exact": True}

    def test_trend_uses_severe_superset(self, monkeypatch):
        def resp(body):
            flt = body["aggs"]["by_hour"]["aggs"]["critical"]["filter"]
            assert flt == {"terms": {"wazuh.rule.level": ["high", "critical"]}}
            return {"aggregations": {"by_hour": {"buckets": [
                {"key_as_string": "2026-12-23 00:00", "doc_count": 5, "critical": {"doc_count": 2}}]}}}

        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: resp})
        assert svc.get_alert_trend()[0]["critical"] == 2

    def test_top_assets_aggregates_on_agent_host_ip(self, monkeypatch):
        def resp(body):
            assert body["aggs"]["by_asset"]["terms"]["field"] == "wazuh.agent.host.ip"
            return {"aggregations": {"by_asset": {"buckets": [
                {"key": "172.16.0.10", "doc_count": 9, "critical": {"doc_count": 3},
                 "last_alert": {"value_as_string": "2026-12-23T08:00:00Z"}}]}}}

        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: resp})
        out = svc.get_top_alert_assets()
        assert out[0] == {"ip": "172.16.0.10", "alert_count": 9, "critical_count": 3,
                          "last_alert_at": "2026-12-23T08:00:00Z"}

    def test_statistics_aggregation_fields(self, monkeypatch):
        def resp(body):
            aggs = body["aggs"]
            assert aggs["by_agent"]["terms"]["field"] == "wazuh.agent.name"
            assert aggs["by_description"]["terms"]["field"] == "wazuh.rule.title"
            return {"aggregations": {}}

        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: resp})
        assert svc.get_alert_statistics() == {"by_level": [], "by_agent": [], "by_description": []}

    def test_alert_groups_level_min_max_are_numeric(self, monkeypatch):
        """告警簇的 level_min/max 恒为数字（落 AlertGroupSnapshot 的 Integer 列）。"""
        def resp(body):
            comp = body["aggs"]["groups"]["composite"]["sources"]
            assert comp == [{"rule_id": {"terms": {"field": "wazuh.rule.id"}}},
                            {"agent_id": {"terms": {"field": "wazuh.agent.id"}}}]
            assert "terms" in body["aggs"]["groups"]["aggs"]["level_stats"]
            return {"aggregations": {"groups": {"buckets": [{
                "key": {"rule_id": "a5ff9fd1-0239", "agent_id": "008"}, "doc_count": 42,
                "level_stats": {"buckets": [{"key": "medium"}, {"key": "high"}]},
                "first_seen": {"value_as_string": "a"}, "last_seen": {"value_as_string": "b"},
                "sample": {"hits": {"hits": [{"_id": "x", "_index": "i", "_source": V5_FINDING}]}},
            }]}}}

        svc = _service(monkeypatch, {V5_SCHEMA.index_pattern: resp})
        g = svc.get_alert_groups()["groups"][0]
        assert (g["level_min"], g["level_max"]) == (7, 10)
        assert g["fingerprint"] == "a5ff9fd1-0239|008"
        assert g["agent_ip"] == "172.16.0.10"

    def test_legacy_source_end_to_end(self, monkeypatch):
        """4.x 历史回查：同一服务换 schema 即可查 legacy 索引。"""
        def resp(body):
            assert {"terms": {"wazuh.rule.level": ["low", "medium", "high", "critical"]}} \
                in body["query"]["bool"]["must"]
            return _hits(LEGACY_ALERT)

        svc = _service(monkeypatch, {V4_LEGACY_SCHEMA.index_pattern: resp})
        out = svc.get_alerts(level=4, schema=alert_schema_for_source("legacy"))
        assert svc.calls[0][0] == "wazuh-legacy-4x-alerts-*"
        assert out["items"][0]["rule"]["id"] == "5715"
        assert out["items"][0]["agent"]["ip"] == "192.168.0.30"

    def test_v4_schema_still_builds_numeric_range(self, monkeypatch):
        svc = _service(monkeypatch, {V4_SCHEMA.index_pattern: lambda b: _hits(V4_ALERT)})
        out = svc.get_alerts(level=10, schema=V4_SCHEMA)
        body = svc.calls[0][1]
        assert body["query"]["bool"]["must"] == [{"range": {"rule.level": {"gte": 10}}}]
        assert out["items"][0]["rule"]["level"] == 12

    def test_srcip_candidates(self):
        assert V5_SCHEMA.src_ip_candidates()[0] == "source.ip"
        assert V4_SCHEMA.src_ip_candidates()[0] == "data.srcip"


def test_module_exports_stable():
    assert ALERT_SCHEMA is V5_SCHEMA
    assert set(wazuh_schema.ALERT_SOURCES) == {"v5", "legacy", "v4"}
