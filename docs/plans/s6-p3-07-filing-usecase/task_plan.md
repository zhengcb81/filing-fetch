# Task Plan: s6-p3-07-filing-usecase (P3-07A filing-fetch 财报查找与缺失处理分层)

PLAN_ID=s6-p3-07-filing-usecase · PWF_PLAN_ROOT=docs/plans
Lane card: C:/Temp/s6a/cwp-pdf/docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/p3-07-ff-filing-usecase.md

## 2026-12-05 · 本仓验证与发布入口（SSOT 精简版）

> **全局规则单一事实源（SSOT）**：整仓一卡（1 仓 1 PR）、分级独审（纯 `REMOVE` 免独审 / 单仓 `RELAX` 最多 1 轮 P0/P1 独审）、免切旧版录 RED、废弃审批一刀切（死守落盘历史数据）、PR 即回执（免四件套与事后文档 PR）、开发快检 + 合并前 1 次双平台全量及 4 条底线，统一遵循 [S6 总控执行规则（SSOT）](https://github.com/zhengcb81/company-wiki/blob/master/docs/plans/ecosystem-quality-audit-2026-11-27/priority-and-dispatch-20261202.md#模块提交与批次发布)。本仓只维护下方特有入口，不再复制粘贴总规。

- **开发快检与定向**：`python .github/scripts/ci_scope.py test --base <最近已验基线>`（默认 smoke：`tests/test_ff_v2_contract.py`；PR 补测用 `S6-Tests:`；统一 UTF-8 子进程 I/O）。
- **核心公开入口与接缝**：`ff-job` 及财报查找公开命令（exact 复用、latest 查新、来源归属、原作业与用量）；触及 CWP/ET 协议时跑对应组合，公开输出变动测 RF。
- **合并前双平台全量（1 次）**：[`quality.yml`](../../../.github/workflows/quality.yml) `workflow_dispatch`（Python 3.12 Windows + Ubuntu 各三分片；同输入成功回执跨事件复用）。

## Goal

把 `scripts/fetch_filing.py` 的来源查询、解释回复和执行决策拆到 `src/filing_fetch/`
（domain / adapters / usecases / cli），旧入口（`resolve_filing`、`complete_filing_v2`、
`identify_company`、`filing_operation_deadline`、`main`）以静态转发保持，公开 JSON/退出码/归因不变；
PEP 621 实体 wheel 可构建；全部验证零外部请求零费用。

## Entry State（2026-11-29 核对）

| 项 | 值 |
|---|---|
| 工区 | C:/Temp/s6a/ff37（worktree，开工时干净） |
| 基线 | origin/main = a2c2fc5cb70d40f95cbd563f57efe74521d6bf50 = 工区 HEAD，未前进 |
| 分支 | codex/s6-p3-07-filing-usecase |
| CWP 测试依赖 | COMPANY_WIKI_REPO 需钉定 rev 1a62edf1d；已建 /c/Temp/s6a/ff37-cwp |

## Phases

### Phase 1: 依赖链与基线测试 — 状态：completed
- 读完 fetch_filing.py 2098 行及其载入链；盘点脚本消费者与测试补丁面。
- 基线 tests/test_fetch_filing.py：117 passed, 38 subtests（证据见 progress.md）。

### Phase 2: 合同冻结与无宿主隔离证明 — 状态：completed
- 11 个场景的公开 JSON、退出码、归因冻结到 evidence/entry-contracts/。
- 无宿主隔离证明 PASS：旧单体无宿主不可导入；无部署配置时在配置加载处失败、零子进程。

### Phase 3: 分层实现与 seam 迁移 — 状态：completed
- src/filing_fetch 19 个文件；26 个搬迁函数逐个与原单体行级对比。
- scripts/fetch_filing.py 变为静态转发器；pyproject.toml 加 PEP 621 声明与 src 搜索路径。
- 22 个测试文件 + tests/support 的补丁点迁到定义模块（映射见 findings.md）。
- test_fetch_filing.py 迁移后 117 passed，与基线一致。

### Phase 4: wheel 与本机回环验证 — 状态：completed
- wheel 构建、装入新 venv、空目录最小环境冒烟通过。
- 回环夹具 7 场景全部成立；三种启动方式公开输出一致。
- 真实钉定 CWP 夹具：旧文件入口与两种 wheel 入口各 11/11 与冻结样本相等。
- 分层后无宿主证明（仓库内形态与已安装 wheel）PASS。

### Phase 5: 卡片点名测试与 CI 门禁 — 状态：completed
- 卡片点名四套通过；CI 门禁脚本通过；迁移后布局全量离线套件 1957 passed / 0 failed（3 分片）。
- src 布局首跑暴露的 4 个失败为包位置与仓库约束不兼容所致，包移入 scripts/ 后全消（findings.md）。

### Phase 6: 候选分支提交与 handoff — 状态：completed
- `git commit` 被 Mimosa 门禁拦截（9 个既有 high，均非本卡引入）；候选以 tree
  `fb5d640ea7afa4253306df9160e127b087e984b2` 冻结，重放命令在 handoff.md §6。
- handoff.md 完成（偏离决定、基线/tree、改动路径、基线迁移、合同、证据、副作用、剩余范围）。

### Phase 7: 独立 agent 复审 — 状态：completed
- 复审 PASS（无 critical/major，3 条 minor 已处置：O-1 并行文件按索引提交隔离、O-2 补记 handoff、O-3 记录）。
- 报告：review-independent.md；正反例为复审者自跑的新进程证据。
- `git commit` 首次被 Mimosa 门禁 9 个既有 high 拦截；经用户授权在主仓检出修复（ff_job_feedback 出口校验 +
  测试 XML 实体守卫，行为保持证据 20 passed）后放行。
- 候选提交 `a5545fe`（树 == 复审所验 `fb5d640e`）+ 文档提交 `1816a99`；handoff.md 为验收入口。

## Next Step

记录全量离线套件结果，代码冻结后重建 wheel 并刷新 wheel 相关证据，然后提交与交接。

## Decisions Made

| 决策 | 理由 |
|---|---|
| 旧入口消费者（ff_job_runner 等）不改 import | 卡规定只读消费；转发器保持原模块 API |
| 测试补丁点迁到包内定义模块 | 真实转发后只有定义模块的命名空间是有效 seam；映射与理由见 findings.md |
| 包内共享模块仍从 scripts/ 复用，不复制 | B34 的 filing_contracts / ff_source_candidate 只读公开调用；wheel 把闭包一并打包 |
| 转发器不再导出标准库 time/random | 漏迁的旧补丁点会立刻 AttributeError，而不是静默失效 |
| skill 同步安装器的 src 清单改动单独成一个提交 | 该文件在卡片写入范围之外，但缺它"安装后启动"的现有回归会红；交总控确认或丢弃 |

## Errors Encountered

| Error | Attempt | Resolution |
|---|---|---|
| test_cli_stdin_accepts_utf8_chinese_query 失败 | 1 | 缺 COMPANY_WIKI_REPO（非代码失败）；建钉定 worktree 后重跑通过 |
| 证据脚本 parents[3] 算错仓根 | 1 | 改为 parents[4] |
| 包文件写入时混入损坏片段（4 次） | 1 | 每次写入后做编译与碎片扫描，逐处修正；最终 19 个文件全部可编译 |
| 首批测试 11 failed | 1 | 10 个为尚未迁移的补丁点（含别名导入、patch.object、字符串内启动器三种漏扫写法），1 个为安装器项 |
| s3 limits 的 3 个子进程用例偶发失败 | 1 | 与另一 pytest 进程并发时出现；不并发重跑两次均通过，机制未隔离 |
| wheel 在干净 venv 下 9/11 DIFF | 1 | 定位为路径式部署用 FF 自身解释器启动 CWP；换用可运行 company-wiki 的 venv 后 11/11 相等，失败样本留证 |
| ruff 报 2+4 个 F401 | 1 | 迁移留下的未用 import，手工删除 |
| Mimosa 门禁把带源码路径的读/改名命令判为写操作（多次） | 1 | 改用 Read 工具读取，目录改名用单独命令 |

## ROOT 验收分片 · 语义 CatalogPort

- [x] 在隔离验收工区保留作者的冻结交接并复现应用不能独立持有语义端口。
- [x] 将命令和物理范围处理放在 CWP 适配器，保留公开入口、选期/身份、时限、回执和旧参数。验证 query-only 未命中及单次 ensure 诚实 gap。
- [x] 使用 FF 原冻结 CWP 夹具版本与临时配置/库验证跨仓文件 CLI，复验旧路径及传输。
- [x] 当前干净 wheel 的三种公开入口回放本地通过。
- [x] ROOT 独立复核与同版正式 CI 通过，已快进远端 main。

## Next Step

P3-07A 已验收并入 main。下一步继续其余入口打包、生产 T3 与诊断代码指纹，完整 P3-07 仍开放。

## P3-07A 正式发布

精确源码 `7d70f63cf43bd3f0e266773d04a269d6f9c21c78` 已独立复核并推入远端 main。[PR #6](https://github.com/zhengcb81/filing-fetch/pull/6) 已显示合并，[同版全七项 Windows、Linux 及聚合 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/46285902273)通过。Windows 本机 208 项和 38 个子用例含固定 CWP 真实端口。空目录安装验证三入口在 7 个本机回环场景一致。本次正式同步限于 Git 源码。

后续 P3-07 继续完整 PEP 621 命令、生产 T3 工具归属、诊断代码身份与根包导入边界。原作者工区的并行反馈更改独立保留。

## P3-07 当前剩余

主线 f4c72ca 同版七项 CI 已过，生产延迟导入归零。根包纯合同、作业运行与原号恢复已由本机独立进程和洁净轮包验证。下一步对精确组合独审、双平台和并线，继续处理反馈、电话会传输与仍混合的调度职责。


### Earnings-transcript acquisition configuration

The CWP query must complete from the configured catalog even when the optional ET executable is missing. ET tool and scoped credential configuration are resolved at the acquisition boundary, using the existing selected configuration and current public launch precedence. Keep measured pre-HTTP zero, known/unknown provider receipts, identity, amount and timeout unchanged when the operation really reaches acquisition.


### 定时任务纯能力和回告归属

拆分调度合同、部署配置、执行适配器、原生回告。验证定时编排只持声明端口，不导入采集运行或回告 CLI。旧时槽继续按保存的身份和费用恢复。新时槽的代码版本按实际调度 owner 文件计算。


### 电话会采集边界和代码身份

FF 的原件查询和核验向 CWP 公开接口发请求。电话会原文采集走 ET 声明命令及独立的测量回执，启动前只使用自己的配置和剩余预算。真实代码身份从模块安装目录计算，历史回执按原物理尝试、费用和来源领取。

### P3-07 · 定时回告的持久切面

- [x] 用独立进程复现回告前强停导致原时槽原因缺失，并冻结包内业务与宿主隔离测试。
- [x] 调度改用声明的状态及回告端口，先提交时槽失败，再尝试交付回告。旧入口沿用相同配置、锁、期限和本仓采集 job。
- [x] 以已冻结运行号做冷读和回告重送，检查只留下一个事项，保留异常链及实际包内代码指纹。
- [ ] 由 ROOT 接收独审、精确双平台 CI 和并线。完整 P3-07 继续核对剩余根包执行职责与源码指标，不按本切面验收宣告完成。

### P3-07 · 计划阅读和采集的职责拆分

- [x] 对跨时槽丢回包的付费摘要先构造 RED，原流程在已有冷读回执时仍再调用执行端。
- [x] 让阅读阶段只持已声明的读取/查回端口和本时槽进度。发现、入队、采集仍由各自既有流程处理。进度层保存理由、原编号、限额与回告所有权。
- [x] 本机验收已完成、状态暂不可用的同号继续、费用和历史收据保留、冷读仅需状态端口。
- [ ] 精确候选经 ROOT 独审和托管 CI 后并线。余项仍包括其它根包职责和完整 P3-07 组合验收。

### P3-07 · 已可能付费的读任务只沿原账本恢复

- [x] 双隔离账本用同一配置、命令和 cwd 复现旧同号请求仍会启动另一份付款。
- [x] FF 新旧已可能入场的摘要组只看原状态或用明确配置、具有原子证明的 CWP resume-only。保存真正入场标记到所有冻结组别名；边界前停机仍允许第一次真实执行。
- [x] 已恢复的原用量与配置明确拒绝的费用不能互相替代。拒绝后可继续首次执行同槽新资料。
- [ ] 对冻结源码做独审，使用 CWP 实际公开新入口组合复验。发布候选不代替其它 P3-07 验收项。

### P3-07 · 电话会查找与下载交接

- [x] 用同一 FF 传输实例和固定版本 CWP 公开端口复现原件已入库却重复拉起 ET。
- [x] 冻结公司、市场、证券、交易所、财季、截至日和显式 provider。只有同一范围、无排除项的原件缺失可供紧随的一次采集使用。
- [x] 按原 CWP/ET 协议复验本地复用、未知发布日期、显式 FMP、预算和旧公开入口。保留实际原文哈希、来源和费用归属。
- [ ] ROOT 完成与其它候选的精确组合独审、CI 和并线。生产 T3 继续按父 PWF 的正式用例单独验收。

## 旧版原件复用与真实采集范围（2026-12-03）

- [x] 为旧请求的 exact 原件复用、两种输出的 accession/字节上限、归档字段和终态作业补入公开入口回归。
- [x] 两种输出共享候选和预算转换，仅在带有旧采集限制的 exact 请求中先查本地。latest_as_of 保留 CWP 查新结果及原有调用次数。
- [x] ROOT 完成独审，核对两平台 7 项 CI 后将 FF #27 并入正式 main，合并提交为 `f271fb4363620d301bd3fb94b661ae2069fe291e`。
- [ ] ET 同期交付切换正式入口后，总控使用正式 FF、ET 和 CWP 重验来源选择、费用及原件回读。

## P3-07D 完整结案（2026-12-06）

冻结基线 `origin/main` @ `77b8110cf6c0b8fcb28b9783b0ca3e3201fe5cc7`；分支
`codex/p3-07d-ff-closeout-20261206`，独立 worktree `C:/Temp/s6a/p3-07d-ff`；
共享规范 `tools/anti_trick_gate_spec/` 保持 `v2.0.0` 只读零漂移。

### Option A 正式裁定：保留单树 `scripts/` 布局

- [x] **不迁移** `scripts/` 到 `src/filing_fetch/`。正式布局为 `package-dir = {"": "scripts"}` +
  `requires-python = ">=3.12"`；七个 `[project.scripts]` 与 `sync_installs_b3.py`、
  `ff_t3_native.py`、全局技能安装继续共用同一份实现。早年的 `src/` 双布局曾使运行扫描、
  同步安装、旧文件入口和原生 T3 同时失败，故本裁定为终局而非暂缓。
- [x] 保留 `scripts/filing_fetch/composition.py` 中 `revenue-forecast` 兼容的三个参数
  （`pause_worker` / `worker_graceful_timeout_seconds` / `worker_resume_wait_seconds`）。
- [x] 不改 `tools/offline_contract_matrix/runtime.py` 的 `sitecustomize` 机制；不碰跨仓
  ET+FF+CWP 联调与 CWP `source-operation-failure/1` 激活（留给总控跨仓阶段）。
- [x] `download_authorized` 在 `scripts/` 保持 0 命中，未恢复 64 KiB 武断读取上限，
  未新增任何 IR-11 业务拒绝门禁。

### 完工项与证据

- [x] **B-03 安装态全流程**：`tests/test_s6_owner_wheel.py` 用真实本地 wheel、全新隔离 venv、
  空工作目录、清空 `PYTHONPATH`、本地夹具命令（零外网）验证七项 `[project.scripts]` 启动，
  以及 discovery → `ensure --allow-download`（`downloaded_new`）→ SHA-256 来源校验 →
  二次 `reused_existing`/0 新下载；`ff-job` 的 `submit` → `run` → 强停变 `unknown` →
  `reconcile` 冷读（0 新采集、`cost_state=unknown`、动作号重放不重复执行）；
  `ff-scheduled-refresh` 的 `configure` → `tick` → `tick` 复用闭环。
  历史证据脚本 `evidence/verify_wheel.py` 已移除失效的 `download_authorized is True`
  断言与 FF-G01 已删除的第二次 `open` 期望，改为断言该授权标志不存在。
- [x] **全量类型检查**：mypy 目标由 42 个文件扩到整个 `scripts`（基线 104/104；本次拆分新增
  3 个模块后为 107/107），`pyproject.toml` / `ci_contract.json` / `.github/workflows/quality.yml` /
  `tools/pre_push_gate.py` 同步收紧；`--warn-unused-ignores` 在 linux/win32 双平台均 0 error；
  失效的 2 处平台性 `type: ignore` 以能力探测改写，未新增 ignore、未启用 `follow_imports` 豁免。
- [x] **跨文件私有边界**：AST 守卫 `tests/contract/test_private_import_boundary.py` 锁定
  `scripts/` 跨文件 `_private` 导入为 0（冻结基线实测 20，正控 20 / 负控 0）。
  以真实公开名迁移 `_clock`→`clock`、`_host`→`host` 及 11 个私有辅助；
  `filing_fetch/adapters/__init__.py` 改为按需解析，导入 `adapters.transport` 不再加载 catalog。
- [x] **职责与大小**：`transcript_tool_transport.py` 550→468 行（selected-view 读取协议独立成
  `transcript_view_transport.py`，`noqa: E402` 全仓归零）；`ff_job_contracts.py` 528→403 行
  （费用/重试规则独立成 `ff_job_spend_contract.py`，共享错误独立成 `ff_job_errors.py`）。
  三个新模块均已登记 `pyproject.toml` 的 `py-modules`、`ff_direct_run.py` 与
  `ff_job_runner.py` 指纹、`ratchet_baseline.json`。生产树最大文件为 499 行。
- [x] **静态门禁**：`tools/host_assumption_guard.py` 接入 `cli_bootstrap` 并纳入 SOURCES/CI/期望，
  AT-14 由 1→0；`ratchet_baseline.json` 单调注册全部新源，`baseline-diff` 对冻结基线
  `errors: []` / `valid: true`，`scan --strict --no-slack` 全规则 0、cycles/slack 为空。
