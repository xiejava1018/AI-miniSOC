"""OH-6.6 EDR 事件入图（NetworkConnectionBuilder + WazuhClient 扩展）单测。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models.asset import Asset
from app.models.graph import GraphEdge
from app.services.graph.builders import NetworkConnectionBuilder


class TestNetworkConnectionBuilder:
    def test_no_telemetry_degrades(self, db_session, monkeypatch):
        """现网现状：无 data.dstip 遥测 → 诚实降级，不建边。"""
        def empty_fetch(self):
            return []
        monkeypatch.setattr(
            NetworkConnectionBuilder, "_fetch_connections", empty_fetch)
        out = NetworkConnectionBuilder(db_session).rebuild_all()
        assert out["degraded"] is True
        assert out["connects_to_built"] == 0
        assert "无含 data.dstip" in out["error"]
        assert db_session.query(GraphEdge).filter_by(
            rel_type="connects_to").count() == 0

    def test_builds_edge_to_ip(self, db_session, monkeypatch):
        """有外联事件：主机 → ip:外联目标（未纳管 IP）。"""
        a = Asset(name="h1", asset_ip="10.2.0.1", wazuh_agent_id="001")
        db_session.add(a)
        db_session.commit()

        def fake_fetch(self):
            return [(("001", "8.8.8.8"), 42)]
        monkeypatch.setattr(
            NetworkConnectionBuilder, "_fetch_connections", fake_fetch)

        out = NetworkConnectionBuilder(db_session).rebuild_all()
        assert out["degraded"] is False
        assert out["connects_to_built"] == 1
        e = db_session.query(GraphEdge).filter_by(
            rel_type="connects_to").one()
        assert e.src_key == f"asset:{a.id}"
        assert e.dst_key == "ip:8.8.8.8"
        assert float(e.confidence) == 0.7
        assert e.evidence["event_count"] == 42
        assert "无进程归因" in e.evidence["attribution"]

    def test_builds_edge_to_managed_asset(self, db_session, monkeypatch):
        """外联目标是纳管资产 → 边指向 asset 节点（resolve_asset_or_ip_node）。"""
        src = Asset(name="src", asset_ip="10.2.0.5", wazuh_agent_id="001")
        dst = Asset(name="dst", asset_ip="10.2.0.9")
        db_session.add_all([src, dst])
        db_session.commit()

        def fake_fetch(self):
            return [(("001", "10.2.0.9"), 5)]
        monkeypatch.setattr(
            NetworkConnectionBuilder, "_fetch_connections", fake_fetch)

        out = NetworkConnectionBuilder(db_session).rebuild_all()
        assert out["connects_to_built"] == 1
        e = db_session.query(GraphEdge).filter_by(
            rel_type="connects_to").one()
        assert e.dst_key == f"asset:{dst.id}"

    def test_unknown_agent_skipped(self, db_session, monkeypatch):
        """事件的 agent 不在资产库 → 跳过不建边。"""
        def fake_fetch(self):
            return [(("999", "8.8.8.8"), 3)]
        monkeypatch.setattr(
            NetworkConnectionBuilder, "_fetch_connections", fake_fetch)
        out = NetworkConnectionBuilder(db_session).rebuild_all()
        assert out["connects_to_built"] == 0
        assert out["degraded"] is False  # 有数据但无映射，不算降级


class TestWazuhClientExtension:
    """WazuhClient 的进程/端口方法。

    Wazuh 5.0（2026-12-27）：manager API 的 /syscollector/{id}/* 已移除（实测 404），
    改查索引器 wazuh-states-inventory-*，agent 字段是 wazuh.agent.id。
    原先这两个用例断言的 ``/syscollector/001/processes`` / ``/ports`` 端点已不存在。
    """

    @staticmethod
    def _client(monkeypatch, os_impl):
        from app.services.wazuh_client import WazuhClient

        wc = WazuhClient.__new__(WazuhClient)
        wc.__dict__["use_mock_data"] = False
        wc.__dict__["_os_client"] = None
        calls = []

        def fake_os(index, body):
            calls.append((index, body))
            return os_impl(index, body)

        def fake_req(method, path, params=None, **kw):
            raise AssertionError("不应再调用 manager API: %s %s" % (method, path))

        wc._os_search = fake_os
        wc._request = fake_req
        wc._calls = calls
        return wc

    def test_get_processes_queries_indexer(self, monkeypatch):
        """进程数据来自索引器；返回项保留 4.x 键名，euser 在 5.0 上为 None。"""
        def os_impl(index, body):
            assert index == "wazuh-states-inventory-processes-*"
            assert body["query"] == {"term": {"wazuh.agent.id": "001"}}
            return {"hits": {"hits": [{"_source": {"process": {"name": "sshd", "pid": 42, "parent": {"pid": 1}}}}]}}

        wc = self._client(monkeypatch, os_impl)
        out = wc.get_processes("001")
        assert out[0]["name"] == "sshd" and out[0]["pid"] == 42 and out[0]["ppid"] == 1
        # 索引器没有有效用户字段：euser 恒为 None（调用方用 `p.get("euser") or ""`）
        assert out[0]["euser"] is None

    def test_get_ports_queries_indexer(self, monkeypatch):
        def os_impl(index, body):
            assert index == "wazuh-states-inventory-ports-*"
            # 只取 listening（索引里还有 established / close_wait 等外联状态）
            assert body["query"] == {"bool": {"filter": [
                {"term": {"wazuh.agent.id": "001"}},
                {"term": {"interface.state": "listening"}},
            ]}}
            return {"hits": {"hits": [{"_source": {
                "source": {"ip": ["0.0.0.0"], "port": 22}, "destination": {"ip": ["0.0.0.0"], "port": 0},
                "network": {"transport": "tcp"}, "interface": {"state": "listening"},
                "process": {"name": "sshd", "pid": 42},
            }}]}}

        wc = self._client(monkeypatch, os_impl)
        out = wc.get_ports("001")
        # 实测 ip 是数组 ["0.0.0.0"]，返回值压成 4.x 的标量形状
        assert out == [{"local_ip": "0.0.0.0", "local_port": 22, "remote_ip": "0.0.0.0", "remote_port": 0,
                        "protocol": "tcp", "state": "listening", "proc_name": "sshd", "pid": 42}]
        assert not isinstance(out[0]["local_ip"], list)
