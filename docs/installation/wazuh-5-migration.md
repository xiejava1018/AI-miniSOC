# Wazuh 5.0 适配：索引与字段迁移说明

> 适用版本：AI-miniSOC 后端（`feat/wazuh-5-compat`）
> 背景：Wazuh 服务器 192.168.0.40 于 **2026-12-22** 从 4.14.6 迁到 **5.0.0**（同机迁移，索引器 `https://192.168.0.40:9200`）。
> 本文所有字段路径均为 **只读账号在 .40 上实测**（2026-12-23），不是照搬发行说明。

---

## 1. 索引变了什么

| 世代 | 索引通配符 | 现状 |
|---|---|---|
| 4.x 告警 | `wazuh-alerts-4.x-*` | **已无数据**（实测 `_count` = 0） |
| 4.x 历史只读 | `wazuh-legacy-4x-alerts-<YYYY.MM>` | 迁移前的告警只读搬到这里，约 302 万条 |
| 5.0 告警 | `wazuh-findings-v5-*` | 新告警在这里（数据流名形如 `.ds-wazuh-findings-v5-system-activity-000001`） |
| 5.0 事件 | `wazuh-events-v5-*` | 归一化事件 |
| 5.0 漏洞 | `wazuh-states-vulnerabilities-*` | 漏洞状态，**agent 字段也搬家了**（见 §2） |

## 2. 字段对照（实测）

| 逻辑字段 | 4.x `wazuh-alerts-4.x-*` | 5.0 `wazuh-findings-v5-*` | 5.0 `wazuh-legacy-4x-alerts-*` |
|---|---|---|---|
| 时间 | `@timestamp` | `@timestamp` | `@timestamp` |
| 规则 ID | `rule.id`（数字串） | `wazuh.rule.id`（**UUID**） | `wazuh.rule.id`（数字串，保留） |
| 规则描述 | `rule.description` | `wazuh.rule.title` | `wazuh.rule.title` |
| 等级 | `rule.level`（0-15 数字） | `wazuh.rule.level`（档位字符串） | `wazuh.rule.level`（档位字符串） |
| 规则分组 | `rule.groups` | `wazuh.rule.tags` | `wazuh.rule.tags` |
| Agent ID / 名 | `agent.id` / `agent.name` | `wazuh.agent.id` / `wazuh.agent.name` | 同 5.0 |
| **Agent IP** | `agent.ip` | **`wazuh.agent.host.ip`** | `wazuh.agent.host.ip` |
| 原始日志 | `full_log` | `event.original` | `event.original` |
| 解码器 | `decoder.name` | `wazuh.integration.name` | `wazuh.integration.name` |
| 日志位置 | `location` | `wazuh.protocol.location` | `wazuh.protocol.location` |
| 攻击源 IP | `data.srcip` | `source.ip` | `source.ip` |
| 目标 IP | `data.dstip` | `destination.ip`（实测 0 条） | — |
| MITRE | `rule.mitre.*` | `wazuh.rule.mitre.technique.id` / `.tactic.id` | 同 5.0 |
| 漏洞 CVE / 严重度 | `data.vulnerability.*`（alerts 源） | 顶层 `vulnerability.*` | — |
| 漏洞 Agent | `agent.id` | **`wazuh.agent.id`**（states 索引同样） | — |

### 与「迁移前预期」不一致的三处（重要）

1. **`host.ip` 不可用。** 预期写的是 agent IP 在 `host.ip`（数组）。实测 findings 里 `host.ip` **0 条**；真实路径是 `wazuh.agent.host.ip`（单值 keyword，约 301 万条），用 `term` 即可。
2. **档位有 5 个，不是 4 个。** 取值集合是 `informational | low | medium | high | critical`。`informational` 对应 4.x 的 0-3（噪音档）。
3. **漏洞 states 索引的结构也变了。** 预期是「结构没变」，实测 `agent.id` / `agent.name` / `host.ip` 在 states 里都是 0 条，agent 字段搬到了 `wazuh.agent.*`；`vulnerability.*` 仍在顶层。不修的话 SCAP 同步会**静默取不到 agent**（关联不上资产）。

## 3. 等级：数字 ↔ 档位

换算区间来自 legacy 索引里 `wazuh.rule.level`（档位）与 `legacy.alert.rule.level`（数字）的配对聚合：

| 4.x 数字 | 5.0 档位 | 本项目 severity | 计入分级计数？ |
|---|---|---|---|
| 0-3 | `informational` | —（噪音） | **否**（与 4.x `level<4` 同口径） |
| 4-6 | `low` | low | 是 |
| 7-9 | `medium` | medium | 是 |
| 10-13 | `high` | high | 是 |
| 14-15 | `critical` | critical | 是 |

> 实测配对结果：informational←{3}、low←{4,5,6}、medium←{7,8,9}、high←{10,11,12,13}、critical←{15}。**14 在现网数据里没出现过**，这里按 14-15 归 critical，需要 owner 确认。

**换算是有损的**：4.x 的 10/11 与 12/13 在 5.0 同属 `high`，无法再区分。

### 代码里怎么处理

- 归一化后的 `rule.level` **恒为 4.x 等价数字**（取档位区间下界：informational=0 / low=4 / medium=7 / high=10 / critical=14），原始档位放在 `rule.level_string`。这样下游的 `level >= N` 比较、`AlertGroupSnapshot.level_min/max`（Integer 列）、`level_to_severity()` 都不用改。
- 「level ≥ N」查询在 5.0 上翻译成**档位 terms 的超集**（与 [N, 15] 有交集的档位）：`N=12` → `high + critical`。宁可多召回，不漏报。
- 档位是字符串，**不能 range、不能 stats 聚合、不能直接排序**（字典序是 critical < high < informational < low < medium）。schema 层统一提供 `level_filter` / `level_stats_agg` / `level_sort_clause`（painless 映射 rank；注意本集群禁用 `doc['x'].value()`，须用 `.get(0)`）。

## 4. 代码结构

**唯一定义索引名与字段路径的地方**：`src/backend/app/services/opensearch/wazuh_schema.py`

```
WazuhSchema            # 一个世代的「索引通配符 + 字段路径 + 查询助手」
V5_SCHEMA              # wazuh-findings-v5-*          ← 默认（ALERT_SCHEMA）
V4_LEGACY_SCHEMA       # wazuh-legacy-4x-alerts-*     ← 4.x 历史回查
V4_SCHEMA              # wazuh-alerts-4.x-*           ← 未迁移的旧环境
V5_STATES_VULN_SCHEMA  # wazuh-states-vulnerabilities-*
alert_schema_for_index(pattern)   # 按索引名/数据流名选 schema
alert_schema_for_source("v5"|"legacy"|"v4")
default_alert_schema()            # 受 WAZUH_ALERT_INDEX 控制
```

等级数字 ↔ 档位的换算函数在 `app/core/alert_levels.py`（`numeric_level_to_string` / `levels_for_min_numeric` / `level_to_severity` 同时接受两种口径）。

有单测守着这条红线：`tests/services/test_wazuh_schema.py::test_no_hardcoded_index_outside_schema` 会扫描 `app/` 下所有非文档字符串，出现写死的告警索引名即失败。

## 5. 配置与接口

| 项 | 说明 |
|---|---|
| `WAZUH_ALERT_INDEX`（env，可留空） | 留空 = 5.0。仍跑 4.x 的服务器填 `wazuh-alerts-4.x-*` 即可，字段路径随索引自动切换 |
| `GET /api/v1/alerts/?source=legacy` | 回查迁移前的历史告警（`v5` 默认 / `legacy` / `v4`） |
| `GET /api/v1/alerts/?level=10` | `level` 既可以是 4.x 语义的数字，也可以是档位字符串（`high`） |
| `GET /api/v1/alerts/{id}?source=legacy` | 历史告警详情（`id` 取列表返回的 `_id`） |

> 历史回查是**按来源分开查**，不做 5.0 与 legacy 的跨索引合并。需要合并视图时由调用方分别查两次再汇总。

## 6. 行为变化（需要知道）

### 6.1 身份管道（行为画像）数据量约 ×7

5.0 的规则号是 UUID，不能再按 5715/5760 等数字规则号筛认证事件，身份管道改用 ECS 结构化字段：`event.dataset=system-auth` + `event.action`（`logged-in` / `logged-out` / `authentication-failure`）+ `user.name` + `source.ip`。

5.0 的 `system-auth` 记录**全部是 `event.kind=event`**（每次认证尝试都记一条），而 4.x 只对命中规则的出告警：

| | 4.x（12-18 ~ 12-22） | 5.0（12-22 ~ 12-23） |
|---|---|---|
| 日均入库条数 | ≈ 6,300 | ≈ 49,000 |

管道默认每次抽 30 天窗口（`LOOKBACK_DAYS`），即首轮可能写入约 150 万行 `soc_identity_events`（此前约 20 万），且每日重扫同窗口。详见「待决策 §8.2」。

### 6.2 「critical」相关口径

- **分级计数**（`get_level_buckets_by_ip`、报告）：`critical` = 档位 `critical`，与 4.x `level≥13` 对应。
- **「严重」过滤**（趋势图 `critical` 序列、Top 资产 `critical_count`）：原来用 `level ≥ SEVERE_LEVEL(12)`，5.0 取超集 `high + critical`，因此这两个指标会**偏大**。
- `informational` 不再计入 `low`：4.x 里 `level<4` 是噪音不计，5.0 的 `informational` 同样不计。

### 6.3 其它

- `event.original` 在 5.0 索引里**不建索引、无 doc_values**，只能从 `_source` 取，不能对它做 `match` / `exists` 查询。
- findings 索引里混有约 3% 的 `event.kind=event` 文档（非告警），其中包含大部分 critical（77 条里 73 条）。告警查询**没有**按 `event.kind` 过滤，以免漏掉这些 critical。
- 规则描述 `wazuh.rule.title` 的基数比 4.x 的 `rule.description` 高（标题里会带具体 IP/用户名），「Top 规则」类聚合的结果会更分散。

## 7. 验证记录（2026-12-23，只读账号）

```
GET  wazuh-findings-v5-*/_count                               → 3,127,706
POST wazuh-findings-v5-*/_search  aggs wazuh.rule.level      → informational 1,671,154 / low 1,290,720
                                                               / medium 85,569 / high 80,186 / critical 77
POST wazuh-findings-v5-*/_search  aggs wazuh.agent.name      → lavm-i1vk9ilmv4 1,486,720 / starvm-… 756,197 / …
POST wazuh-findings-v5-*/_search  exists host.ip             → 0        （wazuh.agent.host.ip → 3,011,417）
POST wazuh-findings-v5-*/_count   terms level∈{medium,high,critical} → 165,832
GET  wazuh-legacy-4x-alerts-*/_count                         → 3,021,228
GET  wazuh-alerts-4.x-*/_count                                → 0
POST wazuh-states-vulnerabilities-*  exists agent.id → 0 ；wazuh.agent.id → 127,695
```

用改造后的真实服务代码（`AlertQueryService` / 身份管道 / 漏洞字段映射）直连 .40 的结果见提交说明与任务回复。

## 8. 待 owner 决策

1. **数字 14 归哪一档**：现网无数据，当前按 critical 处理。
2. **身份管道是否要限流**：是否只保留成功登录 + 聚合失败次数，或缩短 `LOOKBACK_DAYS`，避免 `soc_identity_events` 以每日约 5 万行的速度增长。
3. ~~**inventory 索引**：本次未改~~ → **已修复（2026-12-27）**。实测确认全部 7 个 states 索引的 agent 字段都搬到了 `wazuh.agent.id`（旧 `agent.id` 0 条）；索引器账号已加读权限，`WazuhInventoryService` 与 `asset_component_sync` 已适配。详见 §10。
4. **Grafana 看板** `configs/grafana/dashboards/ai-minisoc-wazuh-alerts.json` 未改，仍指向 4.x 索引/字段。
5. ~~manager API 路径未变~~ → **已被实测推翻，见 §10**：5.0 移除了 `/agents/{id}`、`/syscollector/{id}/*`、`/syscheck/{id}`、`/sca/{id}`、`/alerts/alerts`（管理员账号实测 404）。`/agents`、`/security/user/authenticate` 仍存在。**SCA 同步尚未重建**（见 §10.4）。

## 9. 相关文件

| 文件 | 改动 |
|---|---|
| `app/services/opensearch/wazuh_schema.py` | 新增：索引与字段路径的唯一真相层 |
| `app/core/alert_levels.py` | 数字 ↔ 档位换算；`level_to_severity` 同时接受两种口径 |
| `app/services/alert_query.py` | 查询全部改走 schema 层；等级比较/排序/聚合改档位语义 |
| `app/services/behavior_profile/identity.py` | 身份管道：5.0 走 ECS 结构化字段，legacy 走规则号 + 正则 |
| `app/services/opensearch/os_field_map.py` | 漏洞字段映射：states/alerts 源的 agent 路径改 `wazuh.agent.*` |
| `app/services/opensearch_scap_sync.py` | 索引名与 `_source` 字段取自映射层 |
| `app/services/entity_resolver.py`、`app/services/graph/builders.py` | 去掉写死的 `/wazuh-alerts-*/_search` 与 `agent.*` 路径 |
| `app/api/alerts.py` | 列表/详情增加 `source` 参数（历史回查） |
| `app/services/wazuh_client.py` | `get_agent_info` 改用 `/agents?agents_list=`；进程/端口/硬件改查索引器；已移除端点的方法明确抛错（见 §10） |
| `app/services/wazuh_inventory_service.py` | agent 过滤字段 `agent.id` → `wazuh.agent.id`；ip 数组压成标量 |
| `app/core/config.py`、`.env.example` | 新增 `WAZUH_ALERT_INDEX` |

## 10. manager API 端点移除后的适配（2026-12-27）

### 10.1 哪些端点没了

用**管理员账号**在 .40 上实测（排除 RBAC 因素）：

| 端点 | 5.0 | 调用方 | 处理 |
|---|---|---|---|
| `GET /agents?agents_list=<id>` | ✅ 200 | `get_agent_info`（资产同步、agent 同步、漏洞 API） | 改用此形式 |
| `GET /agents/{id}` | ❌ 404 | 同上 | 已改 |
| `GET /syscollector/{id}/processes` | ❌ 404 | 端点行为图 `EndpointProcessBuilder` | 改查 `wazuh-states-inventory-processes-*` |
| `GET /syscollector/{id}/ports` | ❌ 404 | 无调用方 | 改查 `wazuh-states-inventory-ports-*` |
| `GET /syscollector/{id}/hardware` | ❌ 404 | 无调用方 | 改查 `hardware` + `system` 两个索引 |
| `GET /syscheck/{id}` | ❌ 404 | 无调用方 | 抛 `WazuhEndpointRemovedError` |
| `GET /alerts/alerts`、`/agents/{id}/alerts/summary` | ❌ 404 | **无调用方**（告警调用方都用 `AlertQueryService`） | 抛 `WazuhEndpointRemovedError` |
| `GET /sca/{id}`、`/sca/{id}/checks/{pid}` | ❌ 404 | SCA 同步 v1/v2 | **未重建**，见 §10.4 |

### 10.2 一个必须知道的陷阱：agent 不存在时返回 200

`GET /agents?agents_list=999` 对不存在的 id 返回 **HTTP 200 + 空 `affected_items`**，错误只在 `failed_items` 里（`code 1701 "Agent does not exist"`）。

如果实现成「取 `affected_items[0]`，取不到就返回 `{}`」，调用方（`sync_single_agent` / `sync_single_asset`）会把空对象一路传到资产转换——**不报错，但什么也没同步**。所以 `get_agent_info` 在这种情况下抛 `WazuhNotFoundError`，对应 4.x 的 404 行为。

### 10.3 states 索引的结构（实测）

所有 states 索引：agent 在 `wazuh.agent.id/name`；**没有 `@timestamp`**，快照时间在 `state.modified_at`。

| 索引 | 关键字段 | 单 agent 最大文档数 |
|---|---|---|
| `inventory-packages` | `package.{name,version,architecture,description,vendor,size,path,type}` | 3322 |
| `inventory-ports` | `source.ip/port`、`destination.ip/port`、`network.transport`、`interface.state`、`process.name/pid` | 321 |
| `inventory-processes` | `process.{name,pid,parent.pid,command_line,state,start}` | 606 |
| `inventory-hardware` / `-system` | `host.cpu.*`、`host.memory.*` / `host.hostname`、`host.architecture`、`host.os.*` | 1 |
| `sca` | **每条是一个 check**：`check.{id,description,result}` + `policy.{id,name}` | 279 |
| `fim` | `file.{path,owner,group,size,permissions,mtime,hash.*}` | 7777 |

**三个只有真实数据才暴露的细节：**

1. **ip 字段是数组**：`source.ip = ["0.0.0.0"]`，而 4.x 的 API 返回字符串。下游（资产摘要拼 key、前端展示）都按字符串用，直接透传会显示成 `["0.0.0.0"]`。代码里用 `_ecs_value()` 压成标量。
2. **`interface.state` 不只有 `listening`**：还有 `established` / `close_wait` / `time_wait`（外联状态）。`get_ports` 必须过滤 `listening`，否则会把外联连接当成监听端口。
3. **processes 索引没有任何用户字段**（`euser` / `ruser` / `user.name` / `owner` 实测全 0 条）。端点行为图里进程节点的 `eusers` 属性在 5.0 上恒为空列表；「主机→进程」边和 `pid_count` 不受影响。这是索引数据的真实限制。

### 10.4 尚未完成：SCA 同步

5.0 的 SCA 索引是**扁平的 check 列表**（`check.result` = `Passed` / `Failed` / `Not applicable`，首字母大写），而 4.x 的 `/sca/{id}` 返回的是**按 policy 汇总**。重建 `wazuh_sca_sync.py` / `wazuh_sca_sync_v2.py` 需要自己按 policy 做聚合，且涉及 4 个 API 入口，工作量约等于其余所有方法之和。

当前状态：两个同步入口会明确记录「5.0 不可用」的日志后抛错（不静默）。SCA 数据在 5.0 上从未成功同步过，不存在回归风险。

### 10.5 索引器账号的权限

`aisoc-reader` 的权限由索引器安全索引里的 `aisoc_reader` 角色定义（**不在** `/etc/wazuh-indexer/wazuh-indexer-security/*.yml` 里，用 `securityadmin -backup` 才能导出）。2026-12-27 已给它追加 inventory / sca / fim 索引的读权限（只 `read` + `search`，写操作实测 403）。

要再调整，用 `securityadmin.sh -f <roles.yml> -t roles` **只上传 roles 一种类型**，并走 REST 端口 **9200**（不是 transport 9300），且不要传 `-keypass`（admin-key.pem 未加密）。改动前的备份在 `.40:/root/security-backup-20261227-073000/`。
