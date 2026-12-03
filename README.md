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
| `open_exchange` | `id, station, hosts, trays, duty, start, (spares, observation)`。一次为两台宿主泵对调槽位模块；`hosts` 各含 `host, slot, component, target`，`duty` 为本站应急值守整机，`spares` 为允许临时装用的本站合格备件（含 `item, slot`） |
| `exchange_step` | `id, (step, effective, observation, inspection)`，按单据计划逐笔现场签认；放行步须带当前放行检验号 |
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

### 模块互换

一个站点同时只能有一张未结互换单。开单时按实物初态校验：两台宿主为本站未预留保管件、各自槽内当前模块编号属实且同归属，临时件为本站合格未预留库存且类型匹配单据声明的槽位，至少一台非宿主整机当前能值守，并给出两个编号托位。开单会生成一条从初态到完工的可行计划（无临时件时由值守整机顶班、两台宿主轮流上台；有临时件时先把一台宿主用备件装好放行再开修另一台），但计划上的动作只有逐笔 `exchange_step` 现场签认才改动实物。

每步签认按实物核对：拆卸把模块置于托位并清空宿主槽位、原安装凭证保留可追溯且标记拆卸来源；模块须复验合格才能装到对方槽位，转装更新实际槽位与保管位置并生成新安装凭证（回收件须同归属，临时件记为 `temporary` 且来源为库存）；宿主须凭当前放行检验才能结束维修恢复值守。整机维修中、指定槽位为空或当前组件验收不合格都不算值守。普通 `begin_repair`、`install`、`finish_repair`、`locate` 不能作用于互换占用的编号。

互换期间 `issue` 在原有逐行条件之外，按每一行真正出库后的状态再判两道：本站仍有合格值守泵，且用剩余实物与托位仍能把互换做完（对提交计划做状态化可完工推演）。待发泵出库前可以值守、出库后即剔除；同一笔发料的后续行看得到前面已实际交付的结果。不满足的行被拒绝并保留预留，同单合格的无关行照常交付。班中重开数据库时以已签认的实物状态续办，已借走的应急泵不会在剩余安排中重新出现。


## 工作查询

| 查询 | 参数和结果 |
| --- | --- |
| `available` | `station`，可对下一工单承诺的库存 |
| `inventory` | `station`，实物、装车暂存、安装组件、当前承诺和可用性 |
| `work_status` | `order`，申请行、预留承诺、实物交付和欠件 |
| `transfer_status` | `transfer`，各行原预留流水、装车、发运、签收及下一步 |
| `shift` | `station`，未结质量、在途交接、追缴、盘点差异、已报告欠件和本站未结互换单 |
| `exchange_status` | `id` 或 `station`，两台宿主的实装/空槽与值守状态、托位占用、临时件位置、应急泵值守、每步签认进度与下一步 |
| `trace` | `kind, id`，从业务记录查看关联记录及对应原始指令和结果 |
| `responsibility` | `item, effective`，在指定作用日期的安装、责任站及保修。日期格式 `YYYY-MM-DD` |

`--known` 接受业务流水号、UTC 日期（含当天）或带时区的 ISO 时间戳。历史交接日盘点通过 `inventory --known` 重建。`responsibility` 的 `effective` 是业务凭证确认的作用日期，`--known` 则限制当时能够看到的凭证及更正。已安装件的当下实物位置可由宿主追查。

数据库初始化和升级使用 `PRAGMA user_version`。成功写入同时追加请求凭证和实体版本。预留、交接和其他写操作都在 `BEGIN IMMEDIATE` 内重新核对记录。SQLite 文件包含全部业务数据和历史版本。
