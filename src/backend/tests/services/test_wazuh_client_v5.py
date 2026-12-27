"""Wazuh 5.0 适配回归：WazuhClient / WazuhInventoryService 的 manager API 端点移除后的行为

签字条件（2026-12-27，.40 已是 Wazuh 5.0.0）：
1. Wazuh 5.0 移除了 manager API 的 /agents/{id}、/syscollector/{id}/*、/syscheck/{id}、
   /sca/{id}、/alerts/alerts（管理员账号实测 404）
2. get_agent_info：改用 GET /agents?agents_list=<id>；**agent 不存在时 Wazuh 返回
   HTTP 200 + 空 affected_items**（错误只在 failed_items），必须抛异常而不是返回 {}
   ——调用方靠异常走失败上报分支
3. get_processes / get_ports / get_agent_sysinfo：改查索引器 wazuh-states-inventory-*，
   agent 字段是 wazuh.agent.id（旧 agent.id 实测 0 条）；返回结构保持 4.x 键名
4. 无调用方的告警类方法：明确抛 WazuhEndpointRemovedError，不静默返回空
5. 索引器 403 → WazuhIndexerForbiddenError（与网络错误区分开）
6. WazuhInventoryService：agent 过滤字段走 schema 层，数据字段不变

样本结构取自 192.168.0.40 实测文档（脱敏），不连 Wazuh / OpenSearch。
"""

import pytest

from app.services.wazuh_client import (
    WazuhClient,
    WazuhEndpointRemovedError,
    WazuhIndexerForbiddenError,
    WazuhNotFoundError,
)
from app.services.opensearch.wazuh_schema import (
    INVENTORY_INDEX,
    SCA_RESULT_FAILED,
    SCA_RESULT_NOT_APPLICABLE,
    SCA_RESULT_PASSED,
    V5_INVENTORY_SCHEMA,
    V5_SCA_SCHEMA,
    V5_FIM_SCHEMA,
)

# ────────────────────────── 样本（.40 实测）──────────────────────────

AGENT_003 = {
    "id": "003", "name": "pve-kail-linux", "ip": "192.168.0.45", "status": "active",
    "version": "v5.0.0", "lastKeepAlive": "2026-12-27T08:10:58+00:00",
    "dateAdd": "2026-12-22T12:53:31+00:00", "group": ["homeDataCenter"], "os": {"platform": "ubuntu"},
}

# 5.0：agent 不存在 → HTTP 200 + 空 affected_items + failed_items
AGENTS_404_LIKE = {
    "data": {
        "affected_items": [], "total_affected_items": 0, "total_failed_items": 1,
        "failed_items": [{"id": ["999"], "error": {"code": 1701, "message": "Agent does not exist"}}],
    },
    "message": "No agent information was returned",
}

PROCESS_HIT = {"_id": "x", "_source": {"process": {
    "name": "nginx", "pid": 812, "parent": {"pid": 1}, "command_line": "nginx: master process",
    "state": "R", "start": 1734000000,
}}}

# 实测（.40，2026-12-27）：5.0 的 ECS ip 字段是**数组**，4.x 的 API 是字符串
PORT_HIT = {"_id": "x", "_source": {
    "source": {"ip": ["0.0.0.0"], "port": 443}, "destination": {"ip": ["0.0.0.0"], "port": 0},
    "network": {"transport": "tcp"}, "interface": {"state": "listening"},
    "process": {"name": "nginx", "pid": 812},
}}

HARDWARE_HIT = {"_source": {"host": {"cpu": {"cores": 4, "name": "Intel(R) Xeon(R)", "speed": 2400},
                                           "memory": {"total": 8000000, "free": 2000000},
                                           "serial_number": "SERIAL"},
                            "state": {"modified_at": "2026-12-27T07:40:11Z"}}}
SYSTEM_HIT = {"_source": {"host": {"hostname": "pve-kail-linux", "architecture": "x86_64",
                                   "os": {"name": "Ubuntu", "platform": "ubuntu", "type": "linux",
                                          "version": "22.04", "full": "Ubuntu 22.04.3 LTS"}}}}


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code, self._payload = status, payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("err", request=None, response=None)


def _client(monkeypatch, request_impl=None, os_impl=None):
    """构造不连网的 WazuhClient：manager API 走 request_impl，索引器走 os_impl。"""
    import app.services.data_source_resolver as dsr

    monkeypatch.setattr(dsr, "get_config", lambda *_a, **_k: {"endpoint": "https://os.invalid:9200", "username": "u", "password": "p"})
    monkeypatch.setattr(WazuhClient, "_resolve_config", staticmethod(lambda db: {"endpoint": "https://wazuh.invalid:55000", "username": "w", "password": "p"}))
    c = WazuhClient()
    monkeypatch.setattr(c, "_get_token", lambda: "tok")
    monkeypatch.setattr(c, "_request", request_impl or (lambda *a, **k: {}))
    calls = []
    if os_impl:
        monkeypatch.setattr(c, "_os_search", lambda index, body: calls.append((index, body)) or os_impl(index, body))
    c._test_calls = calls
    return c


# ────────────────────────── schema 层 ──────────────────────────

@pytest.mark.unit
class TestStatesSchema:
    def test_inventory_index_patterns(self):
        assert INVENTORY_INDEX["packages"] == "wazuh-states-inventory-packages-*"
        assert INVENTORY_INDEX["ports"] == "wazuh-states-inventory-ports-*"
        assert INVENTORY_INDEX["processes"] == "wazuh-states-inventory-processes-*"
        assert set(INVENTORY_INDEX) == {"packages", "ports", "processes", "hardware", "system", "networks"}

    def test_states_agent_field_moved(self):
        """实测：全部 states 索引的 agent.id 为 0 条，agent 字段在 wazuh.agent.id。"""
        for sch in (V5_INVENTORY_SCHEMA, V5_SCA_SCHEMA, V5_FIM_SCHEMA):
            assert sch.agent_id == "wazuh.agent.id"
            assert sch.agent_name == "wazuh.agent.name"

    def test_sca_result_values(self):
        """SCA check.result 首字母大写（4.x API 是小写 pass/fail）。"""
        assert (SCA_RESULT_PASSED, SCA_RESULT_FAILED, SCA_RESULT_NOT_APPLICABLE) == ("Passed", "Failed", "Not applicable")

    def test_states_indexes_not_alert_sources(self):
        from app.services.opensearch.wazuh_schema import alert_schema_for_index

        with pytest.raises(ValueError):
            alert_schema_for_index("wazuh-states-inventory-ports-*")


# ────────────────────────── WazuhClient.get_agent_info ──────────────────────────

@pytest.mark.unit
class TestGetAgentInfo:
    def test_uses_list_endpoint_filtered_by_id(self, monkeypatch):
        seen = {}

        def req(method, endpoint, params=None, data=None):
            seen.update(method=method, endpoint=endpoint, params=params)
            return {"data": {"affected_items": [AGENT_003], "failed_items": []}}

        c = _client(monkeypatch, request_impl=req)
        assert c.get_agent_info("003") == AGENT_003
        assert seen == {"method": "GET", "endpoint": "/agents", "params": {"agents_list": "003"}}
        # 不得再调用已移除的 /agents/{id}
        assert "{agent_id}" not in seen["endpoint"] and seen["endpoint"] != "/agents/003"

    def test_missing_agent_raises_not_returns_empty(self, monkeypatch):
        """5.0 陷阱：不存在的 agent 返回 200 + 空列表。返回 {} 会让调用方静默失败。"""
        c = _client(monkeypatch, request_impl=lambda *a, **k: AGENTS_404_LIKE)
        with pytest.raises(WazuhNotFoundError) as ei:
            c.get_agent_info("999")
        assert "999" in str(ei.value) and "1701" in str(ei.value) and "does not exist" in str(ei.value)

    def test_empty_without_failed_items_still_raises(self, monkeypatch):
        c = _client(monkeypatch, request_impl=lambda *a, **k: {"data": {"affected_items": []}})
        with pytest.raises(WazuhNotFoundError):
            c.get_agent_info("001")

    def test_not_found_is_a_wazuh_client_error(self):
        from app.services.wazuh_client import WazuhClientError

        assert issubclass(WazuhNotFoundError, WazuhClientError)

    def test_mock_mode_unchanged(self, monkeypatch):
        """use_mock_data=True 的行为不因 5.0 适配而改变。"""
        import app.services.mock_scap_data as mock_mod

        fake = [{"id": "001", "name": "mock-a"}, {"id": "002", "name": "mock-b"}]
        monkeypatch.setattr(mock_mod.MockSCAPDataGenerator, "get_all_agents", staticmethod(lambda: fake))
        import app.services.data_source_resolver as dsr

        monkeypatch.setattr(dsr, "get_config", lambda *_a, **_k: {})
        monkeypatch.setattr(WazuhClient, "_resolve_config", staticmethod(lambda db: None))
        c = WazuhClient(use_mock_data=True)
        assert c.get_agent_info("002") == {"id": "002", "name": "mock-b"}
        assert c.get_agent_info("nope") == {}


# ────────────────────────── WazuhClient 索引器查询 ──────────────────────────

@pytest.mark.unit
class TestIndexerBackedMethods:
    def test_get_processes_query_and_mapping(self, monkeypatch):
        def os_impl(index, body):
            assert index == "wazuh-states-inventory-processes-*"
            # agent 过滤必须是 5.0 的 wazuh.agent.id
            assert body["query"] == {"term": {"wazuh.agent.id": "003"}}
            assert body["size"] <= 5000 and "process.name" in body["_source"]
            return {"hits": {"hits": [PROCESS_HIT]}}

        c = _client(monkeypatch, os_impl=os_impl)
        out = c.get_processes("003")
        assert out == [{"name": "nginx", "pid": 812, "ppid": 1, "cmd": "nginx: master process",
                        "state": "R", "start": 1734000000, "euser": None}]
        # 调用方 builders.py 的聚合方式：p.get("name") / (p.get("euser") or "")
        agg = {}
        for p in out:
            agg.setdefault(p.get("name"), set()).add(p.get("euser") or "")
        assert agg == {"nginx": {""}}

    def test_get_processes_does_not_hit_manager_api(self, monkeypatch):
        """不得再调用已移除的 /syscollector/{id}/processes。"""
        calls = []

        def req(method, endpoint, params=None, data=None):
            calls.append(endpoint)
            return {}

        c = _client(monkeypatch, request_impl=req, os_impl=lambda i, b: {"hits": {"hits": []}})
        c.get_processes("003")
        assert calls == []

    def test_get_ports_query_and_mapping(self, monkeypatch):
        def os_impl(index, body):
            assert index == "wazuh-states-inventory-ports-*"
            assert body["query"]["bool"]["filter"][0] == {"term": {"wazuh.agent.id": "003"}}
            return {"hits": {"hits": [PORT_HIT]}}

        c = _client(monkeypatch, os_impl=os_impl)
        out = c.get_ports("003")
        # 5.0 的 ip 是数组，返回值要压成 4.x 的标量形状
        assert out == [{"local_ip": "0.0.0.0", "local_port": 443, "remote_ip": "0.0.0.0", "remote_port": 0,
                        "protocol": "tcp", "state": "listening", "proc_name": "nginx", "pid": 812}]
        assert not isinstance(out[0]["local_ip"], list)

    def test_get_ports_only_returns_listening(self, monkeypatch):
        """实测 interface.state 还有 established / close_wait / time_wait（外联状态）。
        只返回 listening，与 docstring「本地监听，非外联连接」及 4.x 端点语义一致。"""
        def os_impl(index, body):
            flt = body["query"]["bool"]["filter"]
            assert {"term": {"interface.state": "listening"}} in flt
            assert {"term": {"wazuh.agent.id": "003"}} in flt
            return {"hits": {"hits": [PORT_HIT]}}

        c = _client(monkeypatch, os_impl=os_impl)
        assert [p["state"] for p in c.get_ports("003")] == ["listening"]

    def test_get_agent_sysinfo_merges_hardware_and_system(self, monkeypatch):
        def os_impl(index, body):
            if index == INVENTORY_INDEX["hardware"]:
                return {"hits": {"hits": [HARDWARE_HIT]}}
            assert index == INVENTORY_INDEX["system"]
            return {"hits": {"hits": [SYSTEM_HIT]}}

        c = _client(monkeypatch, os_impl=os_impl)
        info = c.get_agent_sysinfo("003")
        assert info["hostname"] == "pve-kail-linux" and info["architecture"] == "x86_64"
        assert info["cpu"] == {"cores": 4, "name": "Intel(R) Xeon(R)", "speed": 2400}
        assert info["ram"] == {"total": 8000000, "free": 2000000}
        assert info["os"]["full"] == "Ubuntu 22.04.3 LTS"
        # 快照时间在 state.modified_at（实测）；_source 必须带上 state 才取得到
        assert info["scan_time"] == "2026-12-27T07:40:11Z"

    def test_get_agent_sysinfo_requests_state_field(self, monkeypatch):
        requested = []

        def os_impl(index, body):
            requested.append((index, tuple(body["_source"])))
            return {"hits": {"hits": [HARDWARE_HIT if index == INVENTORY_INDEX["hardware"] else SYSTEM_HIT]}}

        c = _client(monkeypatch, os_impl=os_impl)
        c.get_agent_sysinfo("003")
        hw = next(src for idx, src in requested if idx == INVENTORY_INDEX["hardware"])
        assert "state.modified_at" in hw

    def test_get_agent_sysinfo_failure_returns_empty(self, monkeypatch):
        """保持 4.x 行为：sysinfo 失败不阻断调用方（返回 {}）。"""

        def os_impl(index, body):
            raise RuntimeError("boom")

        c = _client(monkeypatch, os_impl=os_impl)
        assert c.get_agent_sysinfo("003") == {}

    def test_indexer_403_raises_forbidden(self, monkeypatch):
        import httpx

        c = _client(monkeypatch)
        resp = _Resp(403, {"error": {"reason": "no permissions for [indices:data/read/search]"}})
        monkeypatch.setattr(c, "_os_client", httpx.Client())
        monkeypatch.setattr(c._os_client, "post", lambda *a, **k: resp)
        with pytest.raises(WazuhIndexerForbiddenError) as ei:
            c.get_processes("003")
        assert "读权限" in str(ei.value) and "wazuh-states-inventory-processes-*" in str(ei.value)

    def test_limit_is_capped(self, monkeypatch):
        seen = {}

        def os_impl(index, body):
            seen["size"] = body["size"]
            return {"hits": {"hits": []}}

        c = _client(monkeypatch, os_impl=os_impl)
        c.get_processes("003", limit=999999)
        assert seen["size"] == 5000
        c.get_processes("003", limit=10)
        assert seen["size"] == 10


# ────────────────────────── 已移除端点：明确报错 ──────────────────────────

@pytest.mark.unit
class TestRemovedEndpointsFailLoudly:
    """5.0 已移除、且 app/ 内无调用方的方法：必须抛错，不能静默返回空。"""

    @pytest.mark.parametrize("call", [
        lambda c: c.get_alerts(),
        lambda c: c.get_alert("abc"),
        lambda c: c.get_alerts_by_agent("003"),
        lambda c: c.get_syscheck("003"),
    ])
    def test_raise_endpoint_removed(self, monkeypatch, call):
        c = _client(monkeypatch)
        with pytest.raises(WazuhEndpointRemovedError) as ei:
            call(c)
        # 错误消息要指出替代方案，而不是让人去查网络/凭据
        assert "已被移除" in str(ei.value)

    def test_removed_methods_do_not_call_manager_api(self, monkeypatch):
        calls = []
        c = _client(monkeypatch, request_impl=lambda m, e, params=None, data=None: calls.append(e) or {})
        for call in (c.get_alerts, lambda: c.get_alert("x"), lambda: c.get_alerts_by_agent("003"), lambda: c.get_syscheck("003")):
            with pytest.raises(WazuhEndpointRemovedError):
                call()
        assert calls == []

    def test_removed_error_is_not_retryable_confusion(self):
        from app.services.wazuh_client import WazuhClientError, WazuhNetworkError, WazuhAuthError

        assert issubclass(WazuhEndpointRemovedError, WazuhClientError)
        # 不是网络/认证错误的子类：上游按 WazuhNetworkError / WazuhAuthError 分流时不会误判
        assert not issubclass(WazuhEndpointRemovedError, WazuhNetworkError)
        assert not issubclass(WazuhEndpointRemovedError, WazuhAuthError)
        assert not issubclass(WazuhIndexerForbiddenError, WazuhNetworkError)

    def test_alert_callers_use_alert_query_service_not_wazuh_client(self):
        """盘点结论的持久化断言：告警类调用方用的是 AlertQueryService，
        WazuhClient 的告警方法确实没有调用方（否则上面让它们报错会破坏功能）。"""
        import pathlib
        import re

        root = pathlib.Path(__file__).resolve().parents[2] / "app"
        offenders = []
        for f in root.rglob("*.py"):
            if f.name == "wazuh_client.py":
                continue
            src = f.read_text(encoding="utf-8")
            for m in re.finditer(r"(?<![\w.])(wazuh_client|client)\.(get_alerts|get_alert|get_alerts_by_agent|get_syscheck)\(", src):
                offenders.append("%s:%d" % (f.relative_to(root), src[:m.start()].count("\n") + 1))
        assert offenders == [], "WazuhClient 的告警/FIM 方法出现了调用方:\n" + "\n".join(offenders)


# ────────────────────────── WazuhInventoryService ──────────────────────────

@pytest.mark.unit
class TestInventoryServiceAgentField:
    def _svc(self, monkeypatch, responder):
        """构造不连网的 WazuhInventoryService；记录每次 POST 的 (url, body)。"""
        import app.services.data_source_resolver as dsr
        from app.services.wazuh_inventory_service import WazuhInventoryService

        monkeypatch.setattr(dsr, "get_config", lambda *_a, **_k: {"endpoint": "https://os.invalid:9200", "username": "u", "password": "p"})
        svc = WazuhInventoryService()
        seen = []

        def post(url, json=None):          # patch 在实例上：第一个参数就是 url
            seen.append((url, json))
            return responder(url, json)

        monkeypatch.setattr(svc._os, "post", post)
        svc._test_seen = seen
        return svc

    def test_get_applications_filters_on_wazuh_agent_id(self, monkeypatch):
        def responder(url, json):
            return _Resp(200, {"hits": {"total": {"value": 1}, "hits": [
                {"_source": {"package": {"name": "curl", "version": "7.81.0", "type": "deb", "size": 400, "path": "/"}}}]}})

        svc = self._svc(monkeypatch, responder)
        out = svc.get_applications("010")
        url, body = svc._test_seen[0]
        assert url == "/wazuh-states-inventory-packages-*/_search"
        assert body["query"]["bool"]["must"][0] == {"term": {"wazuh.agent.id": "010"}}
        # 数据字段在 5.0 上未变
        assert out == {"items": [{"name": "curl", "version": "7.81.0", "type": "deb", "size": 400, "path": "/"}], "total": 1}

    def test_count_and_ports_filter_on_wazuh_agent_id(self, monkeypatch):
        def responder(url, json):
            if url.endswith("_count"):
                return _Resp(200, {"count": 3322})
            return _Resp(200, {"hits": {"hits": [
                {"_source": {"source": {"ip": ["0.0.0.0"], "port": 22}, "network": {"transport": "tcp"},
                               "interface": {"state": "listening"}, "process": {"name": "sshd", "pid": 900}}}]}})

        svc = self._svc(monkeypatch, responder)
        assert svc.count_applications("010", use_cache=False) == 3322
        assert svc._test_seen[0][1] == {"query": {"term": {"wazuh.agent.id": "010"}}}
        ports = svc.get_ports("010")
        must = svc._test_seen[1][1]["query"]["bool"]["must"]
        assert must == [{"term": {"wazuh.agent.id": "010"}}, {"term": {"interface.state": "listening"}}]
        # 5.0 的 source.ip 是数组，压成标量（下游 asset_summary 按字符串拼 key）
        assert ports == [{"port": 22, "protocol": "tcp", "state": "listening", "local_ip": "0.0.0.0", "process": "sshd", "pid": 900}]
        assert not isinstance(ports[0]["local_ip"], list)

    def test_old_agent_id_field_is_gone_from_source(self):
        """实测 agent.id 在 5.0 的 states 索引里 0 条——写死它会让查询永远返回空。"""
        import pathlib

        src = (pathlib.Path(__file__).resolve().parents[2] / "app" / "services" / "wazuh_inventory_service.py").read_text(encoding="utf-8")
        assert '"agent.id"' not in src and '"agent.id":' not in src
