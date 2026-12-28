# filing-fetch 当前规划状态

## 2026-12-28 · 生产目录 MDB 历史 pin 复核闭环与 P0/P3 一手原件验证

- **MDB 历史 pin 复核（✅ 已闭环）**：2026-11-15 记录的「生产 catalog 4 个 MDB 行被未知断言 pin 住」已在现行 `company-wiki` 目录中自然清零。通过 `scripts/fetch_filing.py`（Schema 2.0, `reuse_only`）实测 **MDB FY2022–FY2026 全部 5 年 10-K 均返回 `rc=0 / status=source_candidate`**（`FY2022: 28599d4ac1c3`、`FY2023: d645c408e02c`、`FY2024: 2f997be5494e`、`FY2025: b37880685db6`、`FY2026: 84dcd298ff9c`），无需对生产库做人工解 pin 写操作。
- **P3/P0 真实跨市场采集验收（✅ 通过）**：Schema 2.0 `fetch_filing.py` 与 `fetch_statements.py`（`$0.00` 免费 CN/HK/US 官方源）实测完成 `00700.HK`（2026 Q3 50 页 PDF 复用）、`TME` / `TLX`（FY2025 20-F 与 XBRL）、`RDDT`（FY2025 10-K 与 XBRL）及 P0 核心标的官方年报采集与复用，全程零费用、原件不可变入库。

## 2026-12-03 · S6 G08 指定 FMP 电话会视图

[本仓接线与验收](docs/plans/s6-g08-fmp-selected-consumer/task_plan.md)通过独审和正式 CI 后已并入 `main`。独立或随财报请求可显式使用既有视图或指定 FMP 记录；冷读可以在不配置 ET 的宿主运行。真缺失离线引入、按 ID 或记录复用、未知费用拒绝重复下载均已在准确跨仓版本复验。现有部署沿用原来的默认入口。 [PR #26](https://github.com/zhengcb81/filing-fetch/pull/26)

## 2026-11-25 · S3 T3 周跑的 FF owner 收据

[T3 owner 收据](docs/plans/mb11-ff-2026-11-11/S3-t3-assurance-owner.md)交付可冷查的原运行 id、四项测试状态和实跑/离线口径，供 RF 后续通过公开入口消费。离线回归及独审已通过。实跑、RF 采用和现有 Windows 调度状态另行验收。

## 2026-11-24 · F4 定时 slot 原批次冷查

[FB-FF](docs/plans/feedback-loop-2026-11-17/FB-FF.md) 的 [F4-FF-SLOT-LOOKUP 子计划](docs/plans/f2-ff-short/f4-slot-lookup.md)已交付：`reconcile` 只读查回 `ff-scheduled-refresh/1/<run_id>` 的原尝试、派发与用量，不建第二账本、不启动新采集；`partial` 按已证实子项投影，`unknown` 与未知费用保留。两个真实历史 slot 与 `ff-job/1` 对照均通过，独立审查发现已修复。短请求 ET 用量归属和旧包停止重复扫描由 ROOT 单独确认。

## 2026-11-21 · 公司文档定期更新

FF 已新增日／周到期、原生作业协调、独立精确期电话会、读取批次恢复与 Windows 当前用户入口。已验收的发布包仍需与 CWP 和 Dashboard 的独立施工交付组合复验。正式 Windows 任务需在真实小批验收阶段登记。入口、部署样例与停用方法见 [定期更新](docs/scheduled-refresh.md)。总控 PWF 入口为 `company-wiki/docs/plans/scheduled-filing-refresh-2026-11-21/task_plan.md`。

## 2026-11-18 · F4 原生作业恢复

[本仓反馈计划](docs/plans/feedback-loop-2026-11-17/FB-FF.md) 的持久作业部分已实现：可选观察绑定原作业和尝试；中断恢复保持原 scope，仅查 CWP 已索引记录。latest 的外部元数据可能计费，即使没取文档；旧账的错误零证据不能授权重试。回告由 FF 公开入口按动作 ID 落盘，独立复验附实际采用版本。短请求扩展与其他 owner 的自动路由仍按各自工作。

## 2026-11-17 · FF 自反馈接线

[FB-FF 本仓实施细则](docs/plans/feedback-loop-2026-11-17/FB-FF.md) 已进入计划，由 ROOT 接续 FF 的短请求、持久作业、未知用量和只读恢复，再做原运行回告。ET 与 SID 的独立施工在各自仓库执行。M3 四例验收沿用原收据。

## M3 有限下载 T3 — 2026-11-16

- 已补齐三个市场首轮及复用请求、损坏件重试的 1.1 限额。各请求上限 50 MiB、180 秒、零 provider 费用。T3 的独立临时库沿用 CWP 当前配置的 SDK 入口和版本。
- 正式四项 **4 passed / 0 skipped**，72.57 秒。三市场均完成首轮导入、原文 SHA 验真及零下载复用。损坏原件在 provider 启动前被拒绝。临时目录无残留。RF 历史周跑状态由 RF owner 单独维护。
- 验收版本、SID 归属字段修复、Dayu Low 临时目录复现及 102 项聚焦回归见 [M3 T3 收尾](docs/plans/mb11-ff-2026-11-11/m3-t3-download-closeout-20261116.md)。

## FF-1 checkpoint — 2026-11-15

### FF-1/CWP-1 修复（三 lane 模块化并行）——FF 侧已并线

- 依据：Dashboard `handoffs/owner-requests/filing-fetch/IMPROVEMENTS.md` FF-1实测补充节（2026-11-14 四场 drill）+ 用户批准的三 lane 并行方案（A=CWP 身份 / B=CWP 目录四件套 / C=FF 信封贯通，契约先行、互不依赖）。
- **已并线**：`codex/ff1-envelope-candidates-20261115`（Lane C，5 commits，base `1dfd818`）经 merge commit `f6ca0b8` 并入 `main`。独立重审 PASS（首轮 2 OPEN P2：F1 存储 error 形状子集放宽、F2 candidates 校验/输出对象分离 → 修复 `fb688b6` → delta 复核全 RESOLVED，0 OPEN P1/P2）。合并后聚焦验证：ff1/job facade/cross-process 136 passed + 6 subtests、ruff clean。lane PWF 在 `docs/plans/ff1-envelope-candidates-20261115/`。
- **CWP 侧候选**（均独立重审 PASS、0 OPEN P1/P2，未并 CWP master）：Lane A `codex/cwp1-identity-suffix-20261115`@`8cdff1e5e`（后缀归一化 + 双上市具名 reason，三探针达标）；Lane B `codex/ff1-catalog-repair-20261115`@`b9852186a`（具名分类 / ensure 一次性自愈 / 写侧 published_date / 候选投影；F-R3 title-trim 修复 commit 待落）。跨仓契约对拍已由 Lane B 重审实载验证（B4 投影负载喂 FF 校验器全过）。
- **待办**：① CWP master 被在途 docs 工作推进（`9bcdd402a`），A/B 并线需干净合并或按 §8-3 明示交接；② 生产 catalog 4 个 MDB 行被 2026-11-08 显式未知断言 pin 住（重审已三重核实），自愈对其不生效，需用户授权一次 facts 修正 pass；③ push 前按仓规跑 `python tools/pre_push_gate.py` 并盯 CI；④ FF-2（G-m8-FF-DRILL 真实下载）为自然发生项，待上述解除后由首个真实采集任务触发。

## 历史 checkpoint — 2026-11-14（已被上方 2026-11-15 checkpoint 取代，仅作时间线证据）

### 2026-11-14 仓库收尾与工区清理对账

- 收尾前核对的本地 `main` 与 `origin/main` 均为 `c2aec910b7b2dc210f60c687390b4da220decbbc`；本轮无产品代码等待并线。三条非祖先 ref（`codex/ff-job-facade-01`、`codex/dashboard-ff-b34-candidate`、`codex/transcript-companion`）均按本文件上文继续作为 `EVIDENCE_KEEP` 保留，没有合并或删除它们。
- 清理并移除 12 个已完成、源码已在 `main` 历史中的 FF 注册工区：`filing-fetch-du10-41-matrix`、`filing-fetch-du11-local-transcript-reuse`、`filing-fetch-du6-portable`、`filing-fetch-du67-integration`、`filing-fetch-du8-integration`、`filing-fetch-du8-matrix`、`filing-fetch-r1-boundary`、`filing-fetch-r1-local-observation`、`filing-fetch-s3-limits`、`filing-fetch-source-ref-v2-20261004`、`filing-fetch-w19-sina-statements`、`filing-fetch-w20-replay`。逐个确认其 HEAD 是 `main` 祖先、无 tracked/untracked 修改、无 reparse point；仅含已识别的 Python/test 缓存、coverage、benchmark 或 CodeGraph 派生索引。使用普通 `git worktree remove`，未使用 force；保留全部 branch refs 与共享 Git 对象。
- 上述 12 个工区共移除 9,902 个常规文件，工作目录文件长度合计 138,465,789 bytes（约 138.5 MB 十进制；包含各工区源码/PWF工作副本及生成缓存，不代表 Git 对象库空间）。清理后 FF 共 23 个注册工区。
- 剩余工区按活动/证据/所有权保留：Dashboard F-08 活动工区；W06/W07 活动或审查证据；三条 `EVIDENCE_KEEP` ref 对应工区；Codex app 管理的工区、`.fcap-review` 快照、CMRF/P5 联合工作区，以及不属于本次精确 FF 临时目录范围的其他工区。没有对它们做清理。
- 主工区仍有未跟踪内容：`.ff_jobs/`（作业运行数据）、`.mimosa/`（工具状态）、`.workbuddy-ai/`（用户/工具记忆）、`config/FMP_API_KEY.txt`（凭据）。均按本计划保留；凭据未读取、未暂存。清理后现场复核这些目录仍在。
- 本轮没有代码改动，因此未跑产品测试；PWF 文档检查与最终 Git/远端状态在本次提交前后记录。下一产品动作仍是 Dashboard owner 完成 F-08 修复后按正常流程并线。
- 唯一主线：`main`（= `origin/main`，remote `https://github.com/zhengcb81/filing-fetch.git`）。收尾交付内容 tip 为 `cc6f55b`，其后的 docs-only 修正提交随收尾链经同链 delta 复核推进（链条见 closeout handoff §9）。仓 owner 为 FF owner，计划/代码/Git 操作都在本仓完成。
- **当前活动计划：无未结产品 lane。** 规划/worktree 收尾卡 FF-PLAN-WORKTREE-CLOSEOUT（卡位于 company-wiki `docs/plans/module-pwf-reconciliation-2026-11-14/owner_cards/ff_closeout.md`）**已交付**：独立审查 PASS（绑定 `27babce`，delta 复核延伸至推送 tip），交付固定位于本仓 `docs/plans/module-pwf-reconciliation-2026-11-14/review/`（`ff-closeout-handoff.md`、`ff-closeout-handoff.json`、独立审查 `ff-closeout-review.md`）。
- **已完成 lane 索引**（代码均已在 `main` 历史中，逐项 disposition 见 closeout `handoff.json`）：MB-FF（2026-11-13 并线，完整 CI 1012 passed / 2 skipped / 44 subtests）、DU10-FF41（41/41 PASS，`ff2ba40`）、DU11 接收（`e874074`）、DU6/DU67/DU8/DU8-matrix、R1 boundary/observation、S3 limits（`1d0c73c`）、SourceRef v2（`e1eda60`）、M3 acceptance/usage、P5 main-integration/runtime-cleanup、W06/W07 矩阵、W19 sina statements（`d396fe7`）、W20 replay（`2b61088`）、ff-job/1 job facade（经 `57351d0`/`7d8392e` 重落主线后由 MB-FF `c870ab7` 继续演化）。
- **FF 产品面唯一未决项**：ff-job/1 的 P3 F-08（idempotency 指针 O_EXCL 后、内容写前的空指针文件硬崩溃窗口，报告为命名 busy 错误、无数据损伤）。dashboard lane 已在 `_harness_worktrees/dashboard-ff-job-20261109` 留有未提交的修复设计草案（owner-local OS lock 替代 O_EXCL pointer-first，`docs/ff-job-protocol.md` dirty 原样保留）；该修复按正常并线流程落地后需跑 job 相关回归与一次完整 CI。
- **三个未并入 ref 均为证据保留（EVIDENCE_KEEP），不再适配**：`codex/ff-job-facade-01@154c292`（唯一 lane 收据含 F-08 记录；特性代码已被主线吸收：`scripts/ff_job.py` 与主线逐字节一致，其余经主线版本继续演化）、`codex/dashboard-ff-b34-candidate@9be5587`（唯一 B34 收据；修复由主线 `d563b63` 超集吸收、`5ec54e0` 本身已在主线）、`codex/transcript-companion@29085f7`（旧 schema/路径假设原型，已被主线 v2 三模块 `transcript_companion.py`/`transcript_reuse_selection.py`/`transcript_tool_transport.py` 取代）。
- **下一步（唯一）**：等待 dashboard F-08 修复 lane 完成并按正常流程并线 FF `main`（依赖：dashboard lane 交付修复 + FF job 受影响回归 + 一次完整 CI 绿）。除此之外 FF 无待开工任务；worktree/目录清理按 closeout handoff 的 disposition 执行。
- **保留原样**：`.ff_jobs/`、`.mimosa/`、`.workbuddy-ai/`、`config/FMP_API_KEY.txt`（用户凭据，未读取、未暂存）。
- 2026-11-10 曾发生 `reset: moving to origin/main`（f65e6ca）：本地 11-07 快进到 `154c292` 的未推送历史被丢弃，origin/main 上的独立等价实现（`57351d0`/`7d8392e`）成为 job facade 的主线形态。相关 lane 收据（含 F-08）仅在分支 `codex/ff-job-facade-01` 上，按证据保留。

## 历史快照入口（2026-10-04 checkpoint 及更早）

> 下方全部内容为历史观测，不再驱动执行。10-04 checkpoint 所指 `fcap@eb0af13` 主线已被 11 月重建的 `main` 取代（2026-11-10 reset 到 origin/main，经 MB-FF 等 lane 并线推进，至 2026-11-14 收尾交付 tip `cc6f55b`）；根 `task_plan.md`/`progress.md`/`findings.md` 为 2026-08 历史档案（`TERMINAL_NOTICE.json`，closed_superseded_incomplete），均已链接回本入口。

### 2026-10-04 checkpoint 原文（历史，当时标"当前有效"）

- 当时 FF 主线记录为 `fcap@eb0af13`，与当时 live `origin/main` 同步；本地名为 `main` 的旧 ref 落后，不作为工作线。唯一未跟踪的 `config/FMP_API_KEY.txt` 是用户凭据，保持原地、未读取、未暂存。
- FF-S3 的实现提交序列已进入远端 `main`。FF→ET→CWP 的 transcript companion 主线也已交付，旧分支 `codex/transcript-companion@29085f7` 是旧 schema/路径假设原型，与现行 v2 契约冲突，保留作历史材料，不整体合并。
- S3 跨仓 bounded-provider 缺口已由 CWP 接入 StockInfoDLSimple CNINFO 1.2.0 并通过真实 BYD FY2024 年报链路：10,092,140 B，原 PDF、SourceRef SHA/size 一致；reuse-only 和无预算 fail-closed 也有记录。权威记录见 company-wiki `docs/plans/narrative-evidence-pilot-2026-09-26/task_plan.md` 与 `progress.md`。
- 当前没有待从 FF 支线并入主线的有效产品改动。N4C 真实多类型样本、并发吞吐与空间测量归 company-wiki 总计划，不在 FF-S3 局部卡内重开。
- 本轮只同步 PWF：FF targeted 回归/SourceRef CLI E2E/ET-CWP 离线联调的既有收据保持原样；本次另外跑的 CWP acquisition 合同测试为 20 passed。远端 GitHub Actions 状态不由本地收据推断。

> 下方 2026-09-08 协议及其后旧快照保留为历史；若与本 checkpoint 冲突，以本 checkpoint 与当前活动 PWF 为准。旧“每次 push 全量门禁”的文字不再构成新门禁。

> **CI 推送协议（2026-09-08）**：本仓任何推送都必须走 revenue-forecast 的
> [CI 反复失败根因与根治协议](../revenue-forecast/assurance/runs/2026-09-02_remaining-gap-closure/ci_root_fix.md)：
> 先跑本仓 `python tools/pre_push_gate.py`（CI 等价面 + 安装一致性，绿才推），推送后立即自盯
> GitHub Actions 至绿；若失败面是本门漏掉的，必须同时扩展本页矩阵与该 gate，再推。

> **2026-09-08 当前规划覆盖：R4**。按用户要求，整改的唯一活动编排现为[虚拟数据湖收敛计划](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/simplified-execution-plan.md)，配套[真实测试/审计矩阵](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/simplified-test-matrix.md)与[旧WP迁移表](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/r4-transition.md)。四个增量A/B/C/D及独立收入M取代旧15包/95门执行顺序；原117项、GP和原始负例保留。下方较早“15包/旧总计划为准”仅指当时交付，不再驱动执行。v5继续独占worker正式合同，仅约束对应后台能力，不阻普通本地读取。本次仅文档，没有复验源码/运行状态或授权实施；下方HEAD和daily均为历史观测，未来实施重新锁定输入。

> **2026-09-07最新覆盖**：其他任务继续推进，wiki HEAD=d92f8bf、revenue=6682ecf、filing=89c8bdb。最新daily为20260906T210001Z、ok=false/空triplet；默认观察账本已改到wiki路径，revenue旧ledger的green不可替代。revenue旧closure工具/测试及CI step已实际删除，wiki批3延后，不能再按下方旧快照重复删除或称“只等时间”。详见[并发状态差异与未验证边界](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/current-delta-2026-09-07.md)；下方9/6事实保留为当时观测，相关原反证在新HEAD须独立重验。本轮仅同步文档，没有执行这些代码/删除/运行。

核对日期：2026-09-06。当前效果判定及未实施整改以[三仓原痛点审计与计划](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/README.md)为准。本次用户只批准文档同步/计划细化，未重新运行真实E2E、下载或CI。
代码基线：`89c8bdb2cfba4d88720d005d0558f422957e8ade`；审计前工作区干净。

> **2026-09-08 最新观测修正（本地只读核对）**：调度已连续触发成功（09-06、09-07 22:00），最新 daily=`20260907T210001Z`、period=7；`--run-daily` 参数错误与 manifest `cat-file` 的 `safe.directory` 缺失均已修复（revenue `2ff20d9` / `56ba0eb`）。**FC-705 门仍 close_allowed=false**（权威账本在 wiki `.source_catalog/legacy_periods.json`，待 09-08 22:00 P7 完成）。本仓相关缺口（policy 传递、eligible 副本选择、期间修订、补缺授权/deadline/失败计数、完整 E2E、FC-903 收据不匹配）仍归 WP02/03/04/06/13，未实施。

## 活动计划全量索引（2026-09-08，防遗漏路由）

> 本表是**全部活动计划与审计入口的唯一路由**：任何新计划必须先登记在此，再进入执行讨论。当前**全部整改均为 NOT_IMPLEMENTATION_AUTHORIZED**。

| # | 计划/文档 | 入口 | 状态 | 边界 |
|---|---|---|---|---|
| 1 | **R4 虚拟数据湖收敛计划**（唯一活动编排，44 步：A8/B10/C10/D10/M6+） | [simplified-execution-plan.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/simplified-execution-plan.md) | PLAN_ONLY / NOT_IMPLEMENTATION_AUTHORIZED | 每步需精确授权；DR/VR/AR 独立审查 |
| 2 | R4 真实测试矩阵（36 组：L/P/O/M） | [simplified-test-matrix.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/simplified-test-matrix.md) | 全 pending | 真实 CN/HK/US 与真实修订需 C 授权 |
| 3 | R4 旧 WP 迁移表（WP00-14） | [r4-transition.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/r4-transition.md) | PLANNING_ONLY | 只调归属 |
| 4 | **架构减法诊断**（R4 依据） | [data-lake-simplification/README.md](../company-wiki/docs/plans/data-lake-simplification-2026-09-07/README.md) | 只读诊断已交付 | 未运行真实业务/性能 |
| 5 | R4 接班手册 | [execution-handbook.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/execution-handbook.md) | 待授权 | 15 包/逐步检查点 |
| 6-8 | 分面手册（控制面、数据面、模型面） | [control](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/execution-control-plane.md) / [data](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/execution-data-plane.md) / [model](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/execution-model-plane.md) | 待授权 | G0–G5 独立审查；真实动作各自批准 |
| 9 | R2/R3 总计划（15 包，被 R4 取代） | [remediation-plan.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/remediation-plan.md) | 历史领域细节 | 不作执行编排 |
| 10 | R4 计划独立审查 | [r4-independent-review.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/r4-independent-review.md) | accepted_for_planning_delta | 不授实施 |
| 11 | R4 文档验证 | [r4-document-validation.json](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/r4-document-validation.json) | 文档核验通过 | 非产品测试 |
| 12 | 原目标索引 117 项 | [unit-ledger.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/unit-ledger.md) | 53 CONTRADICTED + 58 PARTIAL + 6 HISTORICAL_ONLY | 非生产重跑 |
| 13 | 机器门展开 95 门 | [gate-dag.json](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/gate-dag.json) | 全 pending | 只验计划结构 |
| 14 | 审计报告群 | [filing-audit](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/filing-audit.md) / [assurance-audit](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/assurance-audit.md) / [upstream-asset-audit](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/upstream-asset-audit.md) / [legacy-inheritance](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/legacy-inheritance.md) | 只读审计已交付 | 需独立复核 |
| 15 | 独立审查群 | [assurance](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/assurance-independent-review.md) / [retention](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/retention-independent-review.md) / [plan](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/remediation-plan-independent-review.md) / [consistency](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/document-consistency-review.md) | 历史/计划级 | 不绑定 R4 当前版本 |
| 16 | 并发差异覆盖（9/7） | [current-delta-2026-09-07.md](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/current-delta-2026-09-07.md) | 覆盖 9/6 观测 | 旧反证须新 HEAD 复验 |
| 17 | **Worker v5 独立计划**（V5-1/2/3 pending） | [v5 README](../company-wiki/docs/plans/source-catalog-worker-recovery-v5-2026-09-03/README.md) / [task_plan](../company-wiki/docs/plans/source-catalog-worker-recovery-v5-2026-09-03/task_plan.md) | V5_BASELINE_READY / VERSION_CONTRACT_PENDING / NOT_IMPLEMENTATION_AUTHORIZED | 与主线不合并；H01 为恢复前置 |
| 18 | GP 组（历史执行/批准 + 部署尾项） | [remaining-gap-closure](../revenue-forecast/assurance/runs/2026-09-02_remaining-gap-closure/task_plan.md) | 历史 + 部署尾项 | 不并行领取；旧批准不扩为新许可 |
| 19 | 文档同步（9/4，历史） | [planning-sync-2026-09-04](../company-wiki/docs/plans/planning-sync-2026-09-04/task_plan.md) | 历史交付 | 历史 hash 库存非当前合同 |

**登记纪律**：新增计划/审计目录必须先在上表登记入口与边界，再进入任何执行讨论；未登记的计划视为未授权。

## 状态入口与全部规划文件处置

- 根 `task_plan.md`、`findings.md`、`progress.md` 由 [TERMINAL_NOTICE](TERMINAL_NOTICE.json) 标为 `closed_superseded_incomplete`，原文保留，不是活动队列。旧8/9 FCAP是中间接管入口。
- [统一机器账本](../revenue-forecast/assurance/unified_completion/state.json) 当前记录 `plan_status=completed`、`implementation_status=completed`、117/117 units accepted；只是账本读取，不是本次复跑117项及全部依赖收据验收。
- [GP计划](../revenue-forecast/assurance/runs/2026-09-02_remaining-gap-closure/task_plan.md)保留历史执行和批准记录；新的效果缺口统一路由到[15包修复计划](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/remediation-plan.md)，不重复领取。GP-008参数已在2ff20d9修复，但实际部署证据/真实roots CI/生产语义尚未全面关闭。
- [E2E设计](e2e/E2E_DESIGN.md) 已按当前 companies-root reuse-only 实现收窄；它不是完整三仓全链路保证。
- `assurance/fc/FC-903/03_change_contract.md`、`REVIEWER_REPORT.md`及两个receipt为历史审查证据，保持原字节；其范围不覆盖当前HEAD所有后续变更。
- 递归源码目录与Git清单仅发现一组三件套；缓存/运行生成物不是活动规划。完整9份732行阅读覆盖和支持代码证据见 [独立审计](../company-wiki/docs/plans/planning-sync-2026-09-04/filing-fetch-audit.md)。

## 历史矛盾的当前解释

9/6[逐项filing审计](../company-wiki/docs/plans/painpoint-outcome-audit-2026-09-05/filing-audit.md)确认policy传递、eligible副本选择、期间修订、补缺授权/deadline/失败计数及完整E2E仍有缺口，对应WP02/03/04/06/13。117 accepted只作历史登记，不能再解释为原完整目标全部解决。现有synthetic harness保留为T1，真实文件、真实生产入口和真实provider的E2E另列，不以改golden或合成fallback关闭。

根文档的66/113 tests、96% coverage、未提交、无pyproject、当前基线及D1–D15缺陷清单均属历史。HK早期阻断已在后文追记FY2025修正后跑通；不重复记为当前阻断，也不把旧成功当今天已通过。

FC-903存在 `receipt_binding_mismatch`：reviewer所指implementer SHA256为 `010d0b9e9f4547ef2a71d9e7b47a90eb768744c8dca4825fe6b32ea157bdb3df`，当前文件为 `010699cab407eb20aafd7f985ed494e262d84f2fd0c3c479e83c2c1ed96f089d`。CRLF转LF后仍不匹配；原因与原始签署字节需后续独立核对。本次不改收据、重签或撤销旧verdict，不能声称当前两文件形成完整互证链。

## 校验与限制

- 只读 `python -B tools/verify_plan_claims.py --plan task_plan.md --progress progress.md --json` 返回exit 0、ok=true，但只识别Phase 1/2/3/5/6，漏掉带HK环境阻断后缀的Phase 4；不是全面闭环证明。
- 本地pre-commit现用ruff/mypy轻量检查，旧`.githooks`全量脚本未被core.hooksPath选用；完整测试另行执行。
- 本次不修改代码、安装镜像、生产配置或机器任务，不启动worker，不更改Git全局设置。源项目下一步修复需另外授权；本页不是重开旧计划的指令。
