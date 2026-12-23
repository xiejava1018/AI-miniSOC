"""P2-T1：OpenSearch 统一字段映射层单测"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.opensearch.os_field_map import (
    extract_vuln_fields,
    OSFieldProbe,
    PATHS_STATES,
    PATHS_ALERTS,
)


# ──────────────── states 索引样本（顶层结构）────────────────
# Wazuh 5.0（2026-12-23 实测）：vulnerability.*/package.* 仍在顶层，但 agent 字段
# 搬到 wazuh.agent.*（agent.id / agent.name 实测 0 条）。

STATES_HIT_TOP = {
    "wazuh": {"agent": {"id": "001", "name": "host-a"}},
    "vulnerability": {
        "id": "CVE-2024-1234",
        "description": "Test vulnerability in OpenSSL",
        "severity": "High",
        "score": {"base": 7.5, "version": "3.1"},
        "reference": "https://example.com/cve,https://nvd.nist.gov/cve-2024-1234",
        "published_at": "2024-03-15T12:00:00Z",
        "detected_at": "2026-06-15T08:30:00Z",
    },
    "package": {
        "name": "openssl",
        "version": "1.1.1k",
        "architecture": "x86_64",
    },
}


# ──────────────── alerts 源样本 ────────────
# Wazuh 5.0：漏洞告警在 wazuh-findings-v5-*，与 states 同为顶层 vulnerability.* +
# wazuh.agent.*，但没有 vulnerability.detected_at，检出时间用 @timestamp。
ALERTS_HIT_TOP = {
    "wazuh": {"agent": {"id": "002", "name": "host-b"}},
    "vulnerability": {
        "id": "CVE-2024-5678",
        "description": "Test vulnerability in curl",
        "severity": "Critical",
        "score": {"base": 9.8},
        "reference": "https://curl.se/cve",
        "published_at": "2024-01-10T00:00:00Z",
    },
    "package": {
        "name": "curl",
        "version": "7.81.0",
        "architecture": "amd64",
    },
    "@timestamp": "2026-06-15T09:00:00Z",
}

# 4.x 旧 alerts 的 data.vulnerability.* 嵌套结构（现网已无数据，仅作违规探针样本）
ALERTS_HIT_V4_DATA_DOTTED = {
    "agent": {"id": "002", "name": "host-b"},
    "data": {
        "vulnerability": {
            "id": "CVE-2024-5678",
            "severity": "Critical",
            "score": {"base": 9.8},
        },
        "package": {"name": "curl", "version": "7.81.0", "architecture": "amd64"},
    },
    "@timestamp": "2026-06-15T09:00:00Z",
}


def test_extract_states_basic_fields():
    """states 索引：所有顶层字段均能取到。"""
    f = extract_vuln_fields(STATES_HIT_TOP, source="states")
    assert f.cve_id == "CVE-2024-1234"
    assert f.severity == "High"
    assert f.cvss_score == 7.5
    assert f.description == "Test vulnerability in OpenSSL"
    assert f.agent_id == "001"
    assert f.agent_name == "host-a"
    assert f.package == {
        "name": "openssl", "version": "1.1.1k", "architecture": "x86_64", "condition": None,
    }


def test_extract_alerts_data_dotted_path():
    """5.0 alerts 源：顶层 vulnerability.* + wazuh.agent.*，detected_at 退回 @timestamp。"""
    f = extract_vuln_fields(ALERTS_HIT_TOP, source="alerts")
    assert f.cve_id == "CVE-2024-5678"
    assert f.severity == "Critical"
    assert f.cvss_score == 9.8
    assert f.agent_id == "002"
    assert f.package == {
        "name": "curl", "version": "7.81.0", "architecture": "amd64", "condition": None,
    }
    # 5.0 findings 没有 vulnerability.detected_at，用 @timestamp
    assert f.detected_at == "2026-06-15T09:00:00Z"
    assert f.agent_name == "host-b"


def test_states_v4_agent_path_no_longer_resolved():
    """5.0 states 里 agent 在 wazuh.agent.*：旧的顶层 agent.* 文档取不到 agent（不再静默串用）。"""
    f = extract_vuln_fields(STATES_HIT_TOP | {"agent": {"id": "999"}}, source="states")
    assert f.agent_id == "001"          # 以 wazuh.agent.id 为准


def test_alerts_v4_data_dotted_source_kept_for_reference():
    """alerts_v4（data.vulnerability.*）仅保留给历史对照，不在默认源里。"""
    from app.services.opensearch.os_field_map import PATHS_BY_SOURCE

    assert PATHS_BY_SOURCE["alerts_v4"]["cve_id"] == "data.vulnerability.id"
    assert PATHS_BY_SOURCE["alerts"]["cve_id"] == "vulnerability.id"


def test_index_by_source_uses_schema_layer():
    from app.services.opensearch.os_field_map import INDEX_BY_SOURCE
    from app.services.opensearch.wazuh_schema import V5_SCHEMA, VULN_SCHEMA

    assert INDEX_BY_SOURCE == {"states": VULN_SCHEMA.index_pattern, "alerts": V5_SCHEMA.index_pattern}
    assert INDEX_BY_SOURCE["states"] == "wazuh-states-vulnerabilities-*"


def test_cve_id_normalized_to_uppercase():
    """CVE 编号统一大写（避免 unique 约束大小写重复）。"""
    f = extract_vuln_fields(
        {"vulnerability": {"id": "cve-2024-9999", "severity": "Low"}},
        source="states",
    )
    assert f.cve_id == "CVE-2024-9999"


def test_cvss_invalid_range_returns_none():
    """CVSS 越界值（>10 / <0）应返回 None。"""
    f = extract_vuln_fields(
        {"vulnerability": {"id": "CVE-X", "severity": "Low", "score": {"base": 15.0}}},
        source="states",
    )
    assert f.cvss_score is None


def test_reference_string_split_to_list():
    """reference 单数字符串逗号分隔 → 列表。"""
    f = extract_vuln_fields(
        {"vulnerability": {"id": "CVE-X", "severity": "Low", "reference": "a.com,b.com"}},
        source="states",
    )
    assert f.references == ["a.com", "b.com"]


def test_reference_list_passthrough():
    """reference 已是 list 时直接透传。"""
    f = extract_vuln_fields(
        {"vulnerability": {"id": "CVE-X", "severity": "Low", "reference": ["a.com"]}},
        source="states",
    )
    assert f.references == ["a.com"]


def test_missing_fields_return_none():
    """关键字段缺失时返回 None（非抛错），由探针告警。"""
    f = extract_vuln_fields({"vulnerability": {}}, source="states")
    assert f.cve_id is None
    assert f.severity is None
    assert f.cvss_score is None


def test_field_probe_detects_missing_required():
    """OSFieldProbe 能识别缺失的关键字段。"""
    probe = OSFieldProbe()
    fields = extract_vuln_fields({"vulnerability": {"id": "CVE-X"}}, source="states")
    missing = probe.check(fields)
    assert "severity" in missing
    assert "cve_id" not in missing


def test_field_probe_detects_legacy_data_dotted_path():
    """探针：旧 data.vulnerability.* 路径视为违规。"""
    probe = OSFieldProbe()
    assert probe.has_data_vulnerability_legacy(ALERTS_HIT_V4_DATA_DOTTED) is True
    assert probe.has_data_vulnerability_legacy(STATES_HIT_TOP) is False


def test_invalid_source_raises():
    """未知 source 应报错（防止上层写错路径）。"""
    try:
        extract_vuln_fields({}, source="bogus")
        assert False, "should raise"
    except ValueError:
        pass


def test_paths_have_same_keys():
    """各源路径字典必须字段对齐（漏字段会致多源取数不一致）。"""
    assert set(PATHS_STATES.keys()) == set(PATHS_ALERTS.keys())