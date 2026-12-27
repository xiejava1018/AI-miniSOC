"""Phase 0 身份管道测试：正则抽取 + 关系查询（不依赖 OpenSearch）"""

import datetime as dt

import pytest

from app.models.identity import IdentityBinding, IdentityEvent
from app.services.behavior_profile.identity import (
    _extract,
    _rule_event_type,
    get_relations,
)


# ── 抽取正则 ─────────────────────────────────────────────

def test_extract_ssh_accepted():
    log = ("Sep 01 11:59:58 host sshd[680397]: Accepted publickey for xiejava "
           "from 192.168.0.8 port 54077 ssh2")
    account, srcip = _extract(log, "5715")
    assert account == "xiejava"
    assert srcip == "192.168.0.8"


def test_extract_ssh_failed_invalid_user():
    log = "Sep 01 11:00:00 host sshd[1]: Failed password for invalid user admin from 1.2.3.4 port 22 ssh2"
    account, srcip = _extract(log, "5760")
    assert account == "admin"
    assert srcip == "1.2.3.4"


def test_extract_pam_session_open():
    account, _ = _extract("session opened for user(root) by (uid=0)", "5501")
    assert account == "root"


def test_rule_event_type():
    assert _rule_event_type("5715", "")[1] is True
    assert _rule_event_type("5760", "")[1] is False
    assert _rule_event_type("5501", "")[0] == "session_open"


# ── 关系查询 ─────────────────────────────────────────────

def _ev(ip, account, dst, success=True, n=1):
    base = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
    for i in range(n):
        yield IdentityEvent(
            es_index="wazuh-alerts-4.x-2026.09.01", es_doc_id=f"{ip}-{account}-{dst}-{i}",
            rule_id="5715", account=account, src_ip=ip, dst_ip=dst,
            success=success, event_type="auth_success" if success else "auth_failed",
            ts=base + dt.timedelta(hours=i),
        )


@pytest.fixture()
def _seed_identity(db_session):
    # xiejava 从 .8 登录 .102（成功 3 次）
    db_session.add_all(list(_ev("192.168.0.8", "xiejava", "192.168.0.102", True, 3)))
    # root 从 .8 登录 .102（成功 1 次）→ 设备共享度 = 2
    db_session.add_all(list(_ev("192.168.0.8", "root", "192.168.0.102", True, 1)))
    # 外部 1.2.3.4 攻击 .102（失败 2 次）
    db_session.add_all(list(_ev("1.2.3.4", "admin", "192.168.0.102", False, 2)))
    db_session.add(IdentityBinding(account="xiejava", ip="192.168.0.102", logins=3))
    db_session.commit()
    yield
    db_session.query(IdentityEvent).delete()
    db_session.query(IdentityBinding).delete()
    db_session.commit()


def test_get_relations_inbound(db_session, _seed_identity):
    r = get_relations(db_session, "192.168.0.102")
    assert r["device_shared_by"] == 2
    assert set(r["accounts_on_host"]) == {"xiejava", "root"}
    assert r["inbound_fail_total"] == 2
    assert r["external_attackers"] and r["external_attackers"][0]["ip"] == "1.2.3.4"
    inbound_map = {x["account"]: x["count"] for x in r["inbound"]}
    assert inbound_map["xiejava"] == 3


def test_get_relations_outbound(db_session, _seed_identity):
    r = get_relations(db_session, "192.168.0.8")
    assert any(x["ip"] == "192.168.0.102" for x in r["outbound"])


# ── Wazuh 5.0：结构化认证字段 ────────────────────────────

def test_v5_auth_extract_uses_ecs_fields():
    """5.0 规则号是 UUID，不能再按 5715 筛；改用 event.action / user.name / source.ip。"""
    from app.services.opensearch.wazuh_schema import V5_SCHEMA

    src = {
        "@timestamp": "2026-12-23T07:59:51.000Z",
        "event": {"dataset": "system-auth", "action": "logged-in", "outcome": "success",
                  "original": "sshd[1]: Accepted publickey for root from 175.11.168.162"},
        "user": {"name": "root"},
        "source": {"ip": "175.11.168.162"},
        "wazuh": {"agent": {"id": "008", "host": {"ip": "172.16.0.10"}},
                  "rule": {"id": "a5ff9fd1-0239-54f9-8dab-70fb09d69423", "level": "informational"}},
    }
    out = V5_SCHEMA.auth_extract(src, ["5715"])
    assert out == {"rule_id": "logged-in", "event_type": "auth_success", "success": True,
                   "account": "root", "src_ip": "175.11.168.162"}


def test_v5_auth_extract_actions():
    from app.services.opensearch.wazuh_schema import V5_SCHEMA

    def src(action, **kw):
        return {"event": {"action": action}, "user": {"name": "u"}, "source": {"ip": "9.9.9.9"}, **kw}

    assert V5_SCHEMA.auth_extract(src("authentication-failure"), ["5715"])["event_type"] == "auth_failed"
    assert V5_SCHEMA.auth_extract(src("logged-out"), ["5715"])["event_type"] == "session_close"
    # sudo 不在 4.x 的认证规则集口径内 → 不入库（与迁移前一致）
    assert V5_SCHEMA.auth_extract(src("sudo"), ["5715"]) is None


def test_v5_auth_query_filters_on_dataset_not_rule_id(monkeypatch):
    from app.services.behavior_profile import identity

    seen = {}

    def fake(body, schema=None):
        seen["body"] = body
        seen["schema"] = schema
        return {"hits": {"hits": []}}

    monkeypatch.setattr(identity, "_os_search", fake)
    import app.services.data_source_resolver as dsr
    monkeypatch.setattr(dsr, "get_config", lambda *_a, **_k: {})
    identity._fetch_auth_hits(dt.datetime(2026, 12, 1), schema=identity.default_alert_schema())
    flt = seen["body"]["query"]["bool"]["filter"]
    assert {"term": {"event.dataset": "system-auth"}} in flt
    assert flt[1]["range"]["@timestamp"]["gte"].startswith("2026-12-01")


def test_legacy_auth_query_still_filters_on_rule_id(monkeypatch):
    from app.services.behavior_profile import identity
    from app.services.opensearch.wazuh_schema import V4_LEGACY_SCHEMA

    seen = {}

    def fake(body, schema=None):
        seen["body"] = body
        seen["schema"] = schema
        return {"hits": {"hits": []}}

    monkeypatch.setattr(identity, "_os_search", fake)
    identity._fetch_auth_hits(dt.datetime(2026, 12, 1), schema=V4_LEGACY_SCHEMA)
    assert {"terms": {"wazuh.rule.id": identity.AUTH_RULES}} in seen["body"]["query"]["bool"]["filter"]


def test_default_schemas_cover_v5_and_legacy():
    from app.services.behavior_profile import identity
    from app.services.opensearch.wazuh_schema import V4_LEGACY_SCHEMA, V5_SCHEMA

    assert identity.DEFAULT_SCHEMAS == (V5_SCHEMA, V4_LEGACY_SCHEMA)


def test_legacy_auth_extract_via_rule_id_and_regex():
    from app.services.opensearch.wazuh_schema import V4_LEGACY_SCHEMA

    src = {
        "wazuh": {"rule": {"id": "5715"}, "agent": {"id": "002", "host": {"ip": "192.168.0.30"}}},
        "event": {"original": "Jul 03 07:01:42 host sshd[770837]: Accepted publickey for xiejava from 192.168.0.128"},
    }
    out = V4_LEGACY_SCHEMA.auth_extract(src, ["5715"])
    assert out["event_type"] == "auth_success" and out["success"] is True
    assert out["account"] == "xiejava" and out["src_ip"] == "192.168.0.128"
