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
| `order` | `id, station, lines`，以行号为键，每行含 `model, component, mode, (pair), (hours), (certification)`。模式为 `loan` 或 `consume` |
| `reserve` | `order, assignments`，以行号为键，值为零件编号。可在分批到货后继续为待定行预留 |
| `confirm` | `order` |
| `cancel` | `order, lines`，释放待定或已预留行 |
| `issue` | `order, station, lines`，逐行输出已交付与拒绝原因 |
| `approve_substitute` | `id, order, line, item, reason`，关联已登记且符合该行机型、组件及配对要求的替代编号 |
| `return_items` | `order, station, location, received, (missing)`，按行填写 `received`，值含 `disposition` 和可选 `approval`。处理为 `stored` 或 `repair`，`missing` 为欠件行号列表 |
| `close` | `order`，借件已归还且申请各行已处理后结案 |
| `register_life_limit` | `id, item, hours`，按实物编号登记寿命上限（运行小时） |
| `register_service_period` | `id, host, start, end`，登记宿主一段已结束的服役时段，整日记、半开区间，同宿主时段不得重叠 |
| `register_meter_reading` | `id, host, start, end, hours, (supersedes)`，累计读数凭证，给出区间内整数运行小时；可迟到，或凭 `supersedes` 替换仍有效的旧凭证 |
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

### 限寿组件与运行小时

消耗型工单行可填 `hours`（正整数运行小时）和 `certification`（`segment` 逐段核证，默认；或 `joint` 联合核证）。未填 `hours` 的旧工单完全按原规则办理。寿命按实物编号登记，用量随组件编号跨装机时段累计；发料时只核对当前装在所预留机组上的直接安装限寿件，嵌套组件与未登记寿命上限的件不参与。

库房按宿主登记整日记的服役时段（换件作用日当天计给新件）和累计读数凭证。每个宿主、每个服役日只有一个 0–24 的整数日用量；凭证可以迟到或经 `supersedes` 替换旧凭证。提交时若全部仍有效凭证无法由同一组日用量同时解释（含跨凭证的隐式冲突），整笔入账被拒绝，原凭证与可发料结果保持有效。登记了服役日但缺抄表时，该日按未知用量处理，极值取 0–24。

逐段核证只累加各装机时段各自能证明的用量上界，无法由本时段凭证作证的部分在 `service_life` 中标为缺证；联合核证允许把同一组件不同装机时段放在同一份证明里，取全部相关日的联合可证上界。两种核证都先校验全部有效凭证相容，再要求申请小时数落在可证余量内。寿命不足的行在 `issue` 中以 `service_life` 原因拒绝并附上逐段证据，预留保留且不生成交付；已交付记录永久保存签单时采用的证据快照，配合 `--known` 可查更正前的核算结果。

## 工作查询

| 查询 | 参数和结果 |
| --- | --- |
| `available` | `station`，可对下一工单承诺的库存 |
| `inventory` | `station`，实物、装车暂存、安装组件、当前承诺和可用性 |
| `work_status` | `order`，申请行、预留承诺、实物交付和欠件 |
| `transfer_status` | `transfer`，各行原预留流水、装车、发运、签收及下一步 |
| `shift` | `station`，未结质量、在途交接、追缴、盘点差异和已报告欠件 |
| `trace` | `kind, id`，从业务记录查看关联记录及对应原始指令和结果 |
| `responsibility` | `item, effective`，在指定作用日期的安装、责任站及保修。日期格式 `YYYY-MM-DD` |
| `service_life` | `host`，服役时段、仍有效抄表凭证，以及当前装配的限寿组件按装机时段给出的可证用量区间、核证缺口和可发料余量 |

`--known` 接受业务流水号、UTC 日期（含当天）或带时区的 ISO 时间戳。历史交接日盘点通过 `inventory --known` 重建。`responsibility` 的 `effective` 是业务凭证确认的作用日期，`--known` 则限制当时能够看到的凭证及更正。已安装件的当下实物位置可由宿主追查。

数据库初始化和升级使用 `PRAGMA user_version`。成功写入同时追加请求凭证和实体版本。预留、交接和其他写操作都在 `BEGIN IMMEDIATE` 内重新核对记录。SQLite 文件包含全部业务数据和历史版本。
