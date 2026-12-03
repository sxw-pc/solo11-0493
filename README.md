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
| `handover` | `id, station, host, keep, (positions), (observation)`，交废交接：登记站点、整机编号、必须留下的编号与现场确认拆开的安装位置。`positions` 每项含 `host, slot, component`（可附 `installation` 由系统核对）；省略或为空时按 `keep` 做最小拆卸默认方案 |
| `receipt` | `id, handover, items, (observation)`，销毁回执；`items` 必须与交接实际交出范围 `scope` 完全一致（编号集合），结案后范围编号永久 `destroyed` |

配对字段参与精确比较，省略表示该编号或申请行未登记配对。实物入库、检验与业务可分配状态独立。退回已登记的替代件时须在归还站实际持有该替代件，原借件编号及处理凭证继续保留。归还后需重新检验才能分配。未收到的借件继续计入原交付责任，归还站记录在欠件申报中。可在质量追缴继续处理期间关闭已经履行归还义务的工单。

## 工作查询

| 查询 | 参数和结果 |
| --- | --- |
| `available` | `station`，可对下一工单承诺的库存 |
| `inventory` | `station`，实物、装车暂存、待销毁（`disposing`）、安装组件、当前承诺和可用性 |
| `work_status` | `order`，申请行、预留承诺、实物交付和欠件 |
| `transfer_status` | `transfer`，各行原预留流水、装车、发运、签收及下一步 |
| `shift` | `station`，未结质量、在途交接、待回执交废单、追缴、盘点差异和已报告欠件 |
| `trace` | `kind, id`，从业务记录查看关联记录及对应原始指令和结果 |
| `responsibility` | `item, effective`，在指定作用日期的安装、责任站及保修。日期格式 `YYYY-MM-DD` |
| `handover_status` | `handover`（或 `id`），交接单、回执与涉及编号的当前/时点实物状态 |
| `disposals` | `station`，本站全部交废交接单 |

`--known` 接受业务流水号、UTC 日期（含当天）或带时区的 ISO 时间戳。历史交接日盘点通过 `inventory --known` 重建。`responsibility` 的 `effective` 是业务凭证确认的作用日期，`--known` 则限制当时能够看到的凭证及更正。已安装件的当下实物位置可由宿主追查。

## 交废交接与销毁回执

`handover` 沿用同一套实物与承诺账：整机必须是本站 `stored` 实物、不在 `reserved` 合并池（工单预留与调拨预留）中、且没有未结维修；划分只依据 `install` 形成的当前安装关系（`item.host` 与 `installation` 凭证），`split` 产生的 `parent` 父件关系仅用于追溯来源。每处申报位置都要核对到当前槽位凭证的原宿主、槽位和组件编号；位置已变动，或任一 `keep` 编号在划分后仍落在 `scope` 待销毁范围，整笔交接拒绝且不写入任何状态。

提交后，被拆开的顶件变为本站独立 `stored` 实物并清空当前验收，必须重新 `inspect` 通过后才能 `reserve` 或 `install`；它仍带着的下级安装件随它留在本站。整机及未拆开分支上仍装着的编号转为 `disposing`，退出 `available`、`inventory.physical` 与维修流转，但仍出现在 `inventory.disposing` 和 `shift.disposals` 中等待回执。回执 `receipt` 指向交接单，所列编号与 `scope` 完全一致才结案，范围编号转为 `destroyed` 永久销账；错列（如把已拆走并装机的编号列入）整笔拒绝。同一请求号重试返回原结果；交接结案后另一份回执不能再次销账。

未指定 `positions` 时采用**最小拆卸默认方案**：为每个 `keep` 编号切断它在当前直接宿主槽位上的安装边，不多拆。对旧机 H 装模块 M、M 内装必须留下的泵 P 的输入（`keep=['P']`），默认即“只拆 P”：P 重验后可独立领用或装入另一台整机，M 仍装在 H 上，回执范围为 `['H','M']`，回收商按 H、M 两个编号签收。操作员也可提交现场实际拆开的位置（如只拆 H/M 整块留下 M 与其中的 P，或 H/M 与 M/P 两处同拆），系统按同一套核对与销账条件处理。交接时被拆开的槽位凭证会标记 `detached_by`；之后对留下的顶件开维修并在原槽位用 `install` 装入新件时，系统识别槽位已由交废拆空，不再按换件流程把旧件取走，旧安装凭证与交接单仍可经 `trace` 追查；交接前的 `--known` 查询仍能重建当时的安装关系。

数据库初始化和升级使用 `PRAGMA user_version`。成功写入同时追加请求凭证和实体版本。预留、交接和其他写操作都在 `BEGIN IMMEDIATE` 内重新核对记录。SQLite 文件包含全部业务数据和历史版本。
