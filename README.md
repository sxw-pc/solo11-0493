# 市政公共设施备件周转库

离线命令行服务，使用 Python 3.11+ 标准库和 SQLite。站点、来源整机、零件、工单及业务凭证使用工作人员录入的编号。示例为虚构数据。

```sh
python3 -B -m unittest
python3 -B -m depot --db example.sqlite3 demo
python3 -B -m depot --db example.sqlite3 demo
python3 -B -m depot --db example.sqlite3 show shift '{"station":"云砾站"}'
python3 -B -m depot --db example.sqlite3 show trace '{"kind":"difference","id":"DEMO-D1"}'
```

`do 动作 请求号 JSON对象` 提交一笔事务，`show 查询 JSON对象 [--known 时点]` 查询。成功在标准输出返回 JSON，业务拒绝在标准错误输出 JSON 并以状态码 1 退出。请求号在一个数据库内唯一。同请求号、动作及参数重试返回原响应。参数变更需要新请求号。演示在独立数据库中可重复执行，已提交的演示步骤会重放原结果。

```sh
python3 -B -m depot --db local.sqlite3 do station req-01 '{"id":"银苇站"}'
python3 -B -m depot --db local.sqlite3 show inventory '{"station":"银苇站"}'
```

## 写入入口

表内列出 JSON 参数。括号内为可省略字段。编号为字符串，编号列表内不得重复。

| 操作 | 参数 |
| --- | --- |
| `station` | `id` |
| `source` | `id, model, owner`，整机及其已承诺归属 |
| `receive` | `id, source, batch, component, station, location, (pair)` |
| `locate` | `item, station, location` |
| `inspect` | `id, item, outcome, observation`，结论 `pass`、`fail` 或 `withdrawn` |
| `split` | `item, inspection, children`，子件列表各含 `id, component, (pair)`，子件须独立检验 |
| `incident` | `id, batch, evidence, targets`，已确认编号列表及追溯证据，范围包括这些编号的拆分后代 |
| `review` | `id, incident, item, observation, outcome`，结论 `clear` 或 `hold`，仅作用于本次复验编号 |
| `resolve_recall` | `id, station, resolution, (review)`，实物已恢复本地保管，或提供匹配的复验凭证 |
| `order` | `id, station, lines`，以行号为键，每行含 `model, component, mode, (pair)`。模式为 `loan` 或 `consume` |
| `reserve` | `order, assignments`，以行号为键，值为零件编号。可在分批到货后继续为待定行预留 |
| `confirm` | `order` |
| `cancel` | `order, lines`，释放待定或已预留行 |
| `issue` | `order, station, lines`，逐行输出已交付与拒绝原因 |
| `approve_substitute` | `id, order, line, item, reason`，关联已登记且符合该行机型、组件及配对要求的替代编号 |
| `return_items` | `order, station, location, received, (missing)`，按行填写 `received`，值含 `disposition` 和可选 `approval`。处理为 `stored` 或 `repair`，`missing` 为欠件行号列表 |
| `close` | `order`，借件已归还且申请各行已处理后结案 |
| `begin_repair` | `id, item, station, responsible, observation` |
| `install` | `id, repair, slot, component, effective, supply`，来源为同归属的 `recovered` 或库存 `stock` |
| `finish_repair` | `repair, inspection`，须通过放行检验 |
| `correct_installation` | `id, effective, responsible, reason`，校正作用日期和返修责任 |
| `warranty` | `id, item, station, start, end, (installation)`，可绑定具体安装凭证 |
| `correct_warranty` | `id, station, start, end, reason` |
| `transfer` | `id, origin, destination, items`，生成起站预留 |
| `load` / `dispatch` | `transfer, station, items`，起站分别登记装车和发运 |
| `withdraw_acceptance` | `id, transfer, station, item, observation`，起站撤回仍在交接过程中的检验 |
| `sign` | `transfer, station, location, items`，到站逐件签收 |
| `difference` | `id, transfer, station, item, observation`，到站登记未到件或保管中的盘点差异 |
| `resolve_difference` | `id, station, outcome, observation, (location)`，结论 `received` 时填写库位，或确认 `lost` |
| `cancel_transfer` | `transfer, station, items`，起站释放尚未装车的预留 |

配对字段参与精确比较，省略表示该编号或申请行未登记配对。实物入库、检验与业务可分配状态独立。退回已登记的替代件时须在归还站实际持有该替代件，原借件编号及处理凭证继续保留。归还后需重新检验才能分配。未收到的借件继续计入原交付责任，归还站记录在欠件申报中。可在质量追缴继续处理期间关闭已经履行归还义务的工单。

## 工作查询

| 查询 | 参数和结果 |
| --- | --- |
| `available` | `station`，可对下一工单承诺的库存。默认返回零件记录列表（原格式、原语义，含 `--known` 历史流水）；可选 `fast_only: true`（CLI 另有 `--fast-only`）返回快速答复信封 |
| `inventory` | `station`，实物、装车暂存、安装组件、当前承诺和可用性 |
| `work_status` | `order`，申请行、预留承诺、实物交付和欠件 |
| `transfer_status` | `transfer`，各行原预留流水、装车、发运、签收及下一步 |
| `shift` | `station`，未结质量、在途交接、追缴、盘点差异和已报告欠件 |
| `trace` | `kind, id`，从业务记录查看关联记录及对应原始指令和结果 |
| `responsibility` | `item, effective`，在指定作用日期的安装、责任站及保修。日期格式 `YYYY-MM-DD` |

`--known` 接受业务流水号、UTC 日期（含当天）或带时区的 ISO 时间戳。历史交接日盘点通过 `inventory --known` 重建。`responsibility` 的 `effective` 是业务凭证确认的作用日期，`--known` 则限制当时能够看到的凭证及更正。已安装件的当下实物位置可由宿主追查。

数据库初始化和升级使用 `PRAGMA user_version`。成功写入同时追加请求凭证和实体版本。预留、交接和其他写操作都在 `BEGIN IMMEDIATE` 内重新核对记录。SQLite 文件包含全部业务数据和历史版本。

## `available` 快速路径（交班终端）

`available` 仍是唯一的可用性语义来源：状态、站点、工单/调拨预留、验收结论、拆分父链质量事件与安装后代检查都与原来逐件一致；领料、预留、调拨等写入口继续调用原有 `usable`/`reserved` 业务检查，快速路径不参与写入判定。

- 省略 `fast_only`（或传 `false`）时返回原来的零件记录列表；旧库升级后、以及任意 `--known` 历史流水都按原语义普通查询。普通查询在当前流水计算出名单后，会把该流水的完整名单作为派生快照持久化（历史 `--known` 查询不覆盖当前快照）。
- `fast_only: true` 返回信封：`{fast:true, ready, station, seq, ids, items, ...}`。`seq` 是实际选中的流水；`ready:true` 时 `items`/`list`/`available` 给出与普通查询逐项相同的完整名单。没有可直接复用的完整名单时 `ready:false`、`needs_query:true` 并给出 `reason`（如 `fast_path_not_built`、`historical_sequence_not_retained`），此时绝不把未就绪报成空库存，交班终端应回退普通查询。
- 派生数据存于 `fast_snapshot`（按站点+流水的完整名单）以及 `fast_lineage`（拆分父边）、`fast_install`（当前安装边）、`fast_promise`（预留承诺）三张关系索引，随 `PRAGMA user_version=3` 迁移建表，跨进程复用、关闭重开后结果不变。快查命中快照时不解码任何业务实体修订；当前流水缺少快照而存在旧基准时，只应用基准之后的增量修订并对受影响闭包做定向重估（不做站点全量回扫；首次建立的完整读取只发生在普通查询建库时）。快照与索引在单个 `BEGIN IMMEDIATE` 事务内发布，失败或中途退出只会回滚到上一份完整名单，其他进程读不到半更新名单。
- 容量策略固定为**每站点只保留最新的 `capacity` 份完整名单**（默认 `capacity=1`，即把名额让给新名单）。`capacity` 为正整数，可随 `available` 参数或 CLI `--capacity` 持久化到站点；保留策略只有“最新 N 份”一种，不提供值班员临时切换的两种模式。容量为 1 时每站点 `fast_snapshot` 恰有一行可直接返回名单，关系索引只是增量维护元数据，不构成第二份可独立恢复的名单副本。交班场景因此保证接班人在复验提交后可立即快查当前名单确认 H 可领；白班核对已用过的旧流水 K 时若 K 已被淘汰，快查会明确要求普通查询，而 `available --known K` 的普通历史查询始终准确排除 H。
- 按原请求号重放取消（不产生新流水/修订）或提交被业务拒绝的预留（事务回滚、不留流水）都不会使已可复用的快照失效。

`test_fastpath.py` 用标准库 `unittest` 从公开作业/查询入口核对 H→M→C 装配与拆分质量事件的传播、历史流水、关闭重开与 CLI 跨进程答复、预留前/中/后名单、重放与拒绝预留、容量策略、旧库升级、失败原子性，以及 200 件独立散件下每个变更到下一次准确快查的实体修订解码数（仪表按 `revisions` 行计数，每周期 ≤40）并与普通查询逐项比对。
