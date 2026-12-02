# Task Plan: s6-p3-07-feedback-publication-owner (P3-07C 运行回馈投递与原诊断归属)

**当前交接（2026-12-02）**　作者版 `2abee83d` 已收。总控在 `70fed2be` 上合成，产品提交 `0edb96c7`。正式 wheel 已纳入反馈 CLI、投递、诊断和独立环境，原门面改为静态转发。Windows、Ubuntu 的 15 条定向复验均通过。最终候选 `cf0724e1` 经两位独审和七项 CI 验证，[#23](https://github.com/zhengcb81/filing-fetch/pull/23) 已合入主线 `f939ff55`。本卡已完成，详见 [进度](progress.md) 和 [独审](independent-integration-review-20261202.md)。

PLAN_ID=s6-p3-07-feedback-publication-owner · PWF_PLAN_ROOT=docs/plans
Lane card: C:/Temp/s6a/cwp-s6-state/docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/p3-07c-ff-feedback-publication-owner.md

## Goal

把 `scripts/ff_runtime_feedback.py`（527 物理行）的运行回馈职责按实际调用拆给
`scripts/filing_fetch/adapters/feedback_*.py` 所有者，`ff_runtime_feedback.py`
保留既有公开名字做显式转发。修复三个已证实的吞错点：

1. `_SinkNotice.note` 单槽覆盖：同一 `publish()` 调用里运行日志与回馈投递
   同时真实写失败时只报最后一条。
2. `warn_diagnostic_unavailable` 只按 run/attempt/step 坐标去重：同坐标的
   不同组件失败被吞。
3. `_publish_native` 单组件内多目的地失败只保留最后一类原因（如 detail 失败
   覆盖原生投递失败）。

新契约：每类真正不同的失败可见（按组件 × 原因类 × 坐标，按故障顺序），
同一失败去重；备用目的地成功时业务静默（既有 E1 契约保留）、零重投；
原就绪标记、原回执身份、费用状态、脱敏、原子写入、原价格与请求次数全部沿原作业。

## Entry State（2026-12-01 核对）

| 项 | 值 |
|---|---|
| 工区 | C:/Temp/s6a/ff-fb3（worktree，开工时干净） |
| 基线 | 36671df2f07235f40ed200b772e0e0c18d3d7654 = 工区 HEAD，未前进 |
| 分支 | codex/s6-p3-ff-feedback-contract-owners |
| 写入范围 | scripts/ff_runtime_feedback.py、scripts/filing_fetch/adapters/feedback_*.py、相关回馈测试、本卡验收文档 |
| 总控范围（不动） | ff_job_contracts.py、pyproject.toml、ff_feedback_packets.py 现行公开合同、发布与 Phase 3 汇总 |

## Phases

### Phase 1: 调用面与边界调查 — 状态：completed
- 全部 19 个消费模块与 10 个测试文件的 import 面已盘点（findings.md）。
- 第一步探针：5 例真实写故障（A1–A5）在冻结代码上复现旧观察与原终态，
  证据 `evidence/old-code-observations.json`（探针 `evidence/probe.py` + `probe_child.py`）。

### Phase 2: RED 旧版故障用例失败证据 — 状态：completed
- `tests/test_ff_feedback_publication_owner.py` 3 failed / 5 passed（RED XML
  `C:/Temp/s6a/ff-fb3-p3c/red.xml`）。

### Phase 3: 按职责拆分与多失败可见改造 — 状态：completed
- 平铺 owner（见 findings 拆分与循环导入：adapters 选址被既有环 + 纯导入
  钉住用例否决）；壳 94 行显式转发表 + 内联协议词表。

### Phase 4: GREEN 定向回馈与恢复用例、边界扫描、wheel 同版确认 — 状态：completed
- 回馈相关 11 文件 185 例全绿；边界扫描 architecture 39 / isolation 28 /
  ci 15 / complexity 9 / usage-continuity 19 / acquisition-consumer 77 全过。
- wheel：仓外副本打 3 行 py-modules 补丁后构建，四个回馈模块齐含；
  空目录 + 全新 venv 冒烟通过（ff-job / ff-job-feedback 公开命令、日志冷读）。
  作者阶段留下的仓内 pyproject 安装缺口已由总控修复。正式 wheel 已从空目录验证七个入口。

### Phase 5: 独立 agent 复审并修复 — 状态：completed
- 作者独审和总控冻结代码冷复验见 [独审报告](independent-integration-review-20261202.md)。
### Phase 6: 提交本卡分支与交接 — 状态：completed
- 作者分支交接 2abee83d 已完整并入正式主线，合并提交和远端 CI 见 [进度](progress.md)。

## 裁决记录（第一步结论，与探针证据对应）

| 情形 | 旧代码观察 | 应保留的原始原因 |
|---|---|---|
| 故障发生顺序（双组件同时失败，A1） | 1 条 alarm（publication），runtime log 被单槽覆盖 | 每个组件各一条、按故障先后排序，原因类为真实 OSError 类 |
| 单目的地故障（A2/A3） | 1 条 alarm，组件正确 | 该目的地的真实原因（FileExistsError），业务终态照旧 |
| 单组件内两类原因（A5） | 1 条 alarm（detail），原生投递 FileExistsError 丢弃 | detail 与 publication 各一条，两类原因都可见 |
| 其他目的地最终成功（A4） | 0 条 alarm，业务经备用目的地交付，重复投递零增量 | 备用成功属业务成功：按既有 E1 契约保持 stderr 静默；原就绪标记、.sent、独立目的地内容与零重投即原终态的持久表达 |

F4 边界：F4 原作业与费用证据只读（可选回馈不得新建 F4 工作、不改作业文件）；
可选回馈的持久边界是运行日志（logs/runtime-errors.jsonl）与 observations 包
（.jsonl/.ready/.sent/.cause.json），它们的失败不得反向改变业务结果。
