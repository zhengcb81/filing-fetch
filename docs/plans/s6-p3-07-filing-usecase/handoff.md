# Handoff: s6-p3-07-filing-usecase（P3-07A · filing-fetch 财报查找与缺失处理分层）

日期：2026-11-29 · 工区 `C:/Temp/s6a/ff37` · 分支 `codex/s6-p3-07-filing-usecase`
施工卡：`C:/Temp/s6a/cwp-pdf/docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/p3-07-ff-filing-usecase.md`

## 0. 给总控的第一件事：两项偏离卡片的决定

1. **包在 `scripts/filing_fetch/`，不是卡片写的 `src/filing_fetch/`。**
   先按卡片放到 `src/` 并在转发器里注入路径，全量套件随即暴露四个同源问题，证明该布局与仓库既有约束不兼容：
   - 仓库无条件禁止生产源码调用 `sys.path.insert`（反欺诈门禁 AT-08 `path-injection-shim`，实测拦截）；
   - 该门禁只扫 `scripts/**`——放 `src/` 等于让搬走的用例代码整体退出静态门禁覆盖；
   - skill 同步安装器只同步 `scripts/` 与 `references/`（`tools/sync_installs_b3.py`），安装出的 skill 启动即 `ModuleNotFoundError`；
   - T3 原生工作区只拷贝 `scripts/`（`scripts/ff_t3_native.py`），同错。
   移到 `scripts/` 后四个失败全消、无需垫片、安装器/`ff_t3_native`/`config_doctor`/CI 门禁目标零改动；
   代价是反欺诈基线随代码迁移（见 §3，逐条核对只有路径迁移）。
   **若总控坚持 `src/`**：需要另做"导入根"决定（安装包或处处配路径），并改安装器、CI 工作流、`config_doctor`、T3——都在本卡范围之外。
2. **提交已完成：`a5545fe4c4f3efd660cb98ae3538644e6560dae8`（树 == 冻结候选 `fb5d640e…`，即独立复审所验源码）。**
   首次 commit 被 Mimosa 门禁拦截（9 个既有 high：`scripts/ff_job_feedback.py` 路径遍历 ×7、
   `tests/test_scheduled_refresh_public_e2e.py` XML 实体扩展 ×2，均非本卡引入）。**经用户明确授权（选项 2）**，
   在**主仓检出**（门禁的扫描范围）修复后放行，修复不属于本候选提交（候选树与复审所见逐字节一致）：
   - `scripts/ff_job_feedback.py`：新增 `_outbound_sidecar()`——`RESEARCH_FEEDBACK_OUT` 仅接受绝对路径、
     无 `..`、父目录存在，否则回落到已登记 owner 状态（与不可写 sidecar 同语义）；两处 env 读取改走该出口。
   - `tests/test_scheduled_refresh_public_e2e.py`：新增 `_task_definition_element()`——解析前拒绝 DOCTYPE/ENTITY，
     实体扩展无解析路径。
   - 行为保持证据：`tests/test_ff_slot_feedback_lookup.py` + `tests/test_scheduled_refresh_public_e2e.py` 共 **20 passed**（主仓）；
     ruff 通过。修复留待 feedback lane 采纳并提交（主仓工作副本未提交改动）。
   - 复扫仍报 4 medium + 6 low（均在本卡未触碰的文件：`test_du6_portable_matrix_evidence.py` ×2、
     `test_ff_runtime_lifecycle.py:69`、`ff_short_feedback.py:80` 的疑似跨文件污点，及 6 个 low），
     不拦截提交，归各文件负责人。ff37 工作树另有并行 lane 的两个未暂存文件
     （`scripts/ff_job_feedback.py`、`tests/test_ff_job_feedback_lookup.py`），按索引提交已隔离在候选之外（复审观察 O-1）。

## 1. 基线与验收版本

| 项 | 值 |
|---|---|
| 发布基线（卡） | `origin/main` = `a2c2fc5cb70d40f95cbd563f57efe74521d6bf50`（开工时核对未前进） |
| 候选提交 | **`a5545fe4c4f3efd660cb98ae3538644e6560dae8`**（分支 `codex/s6-p3-07-filing-usecase`，树 = 冻结候选） |
| 冻结候选 tree（= 提交树，复审所验） | `fb5d640ea7afa4253306df9160e127b087e984b2`（1392 个文件，含 19 个包文件） |
| 包源码摘要 | `scripts/filing_fetch` 19 文件 SHA 合计 `07a945e453c67ed3…` |
| wheel | `C:/Temp/s6a/ff37-dist/filing_fetch-1.2.0-py3-none-any.whl`，sha256 `26dffcc5dd3b2c0b…`，44 个代码条目与提交源码逐字节一致（`evidence/wheel_inputs.py` 全 0 差异） |

## 2. 实际改动路径

- **新增** `scripts/filing_fetch/`（19 文件）：`_host`、`_clock`、`domain/{requests,identity,operations,resolutions,deadlines,stats}`、
  `adapters/{transport,catalog}`（typed `CatalogPort` + `WikiCatalogAdapter` + 模块级兼容入口）、
  `usecases/{resolve,complete}`、`cli/short_filing`、`cli/__init__`（`console_main`）、`__main__`。
- **改** `scripts/fetch_filing.py`：2098 行单体 → 160 行静态转发器（101 个名字全部指向包内对象；不再导出标准库 time/random——漏迁的旧补丁点会立刻 AttributeError）。
- **改** `pyproject.toml`：PEP 621 `[project]`/`[build-system]`/`[project.scripts]` + setuptools 声明（包 + 25 个平铺模块，全部来自 scripts/ 根）；pytest/mypy/coverage 配置保持原样。
- **改** `tests/contract/ratchet_baseline.json`：反欺诈基线随代码迁移（§3）。
- **改 24 个测试文件**：补丁点迁到定义模块（映射表见 `findings.md`）+ 2 处断言适配（入口文件名、`__init__` 延迟导入修复）。
- **保护路径零改动**（`git status` 实测）：`fetch_statements.py`、`ff_financial_statements.py`、`filing_contracts.py`、`ff_source_candidate.py`、`ff_job*`、`ff_company_wiki_connection.py`、`ff_runtime_feedback.py`、`ff_direct_run.py`、`ff_t3_native.py`、`tools/`、`.github/`、`tests/financial_statements/`。

## 3. 反欺诈基线迁移（`evidence/relocate_ratchet_baseline.py`）

三方对照（保存的基线 / 基线提交 a2c2fc5 实扫 / 工作区实扫），仅当"本次改动造成的差异全是已接受条目的路径迁移"才写入：
- 迁移发现：AT-06 延迟导入 5 信号（ff_local_source_prepare→adapters/catalog；ff_v2_envelope→cli ×2 + usecases/complete ×1；transcript_companion、transcript_tool_transport→usecases/complete）。
- 迁移常量形状 9 个（摘要不变）；清单 46→65（+19 包文件）。
- 干跑曾抓到一条真正新增发现（`console_main` 函数内导入 cli_exit）——**改代码修掉**而非接受。
- 最小写入：只改被移动条目；**既有漂移未动**（保存的基线相对 a2c2fc5 有 18 条过期发现、6 个常量形状落后，属他人所有）。

## 4. 公开合同

无变化。逐束证明：11 个真实 CWP 场景在重构前从单体冻结（`evidence/entry-contracts/`），
重构后经**三种入口**（旧文件 CLI、wheel 控制台命令、`python -I -m filing_fetch`）重放，各 **11/11 EQUAL**
（7 束逐字节相同，4 束仅时间戳/随机目录/剩余秒数各 3 个字段按形状校验后屏蔽）。退出码、归因（upstream_cause/stage/attempts）、
stats 口径、v1/v2 envelope 形状全部不变。新增 `filing-fetch` 控制台命令与 `python -m filing_fetch` 为纯增量。

## 5. 测试与验证证据（全部原始输出在 `docs/plans/s6-p3-07-filing-usecase/`）

| 项 | 结果 | 证据 |
|---|---|---|
| 卡片点名 `test_fetch_filing.py` | 117 passed, 38 subtests（= 基线） | progress.md |
| 卡片点名 `test_ff_job_cross_process.py` + `test_du11_transcript_reuse_e2e.py` | 19 passed | progress.md |
| `test_p5_process_transport.py` | 所在批次通过 | progress.md |
| 全量离线套件（CI 运行器 3 分片，迁移后布局） | **1957 passed / 0 failed**（674+653+630） | `/c/Temp/s6a/ff37-full-suite-2.log` |
| CI 门禁脚本（ruff 0.15.18 / compileall / CI 式导入 / 唯一测试符号 / complexity / mypy 1.19.0 / verify_plan_claims） | 全部通过（本机与 CI 同版工具） | progress.md |
| wheel：构建→装入新 venv→空目录最小环境 | 启动、`config_error`、`python -I` 纯规则全过 | `evidence/wheel-verification.json` |
| 回环夹具 7 场景（复用零下载/缺失下载一次后复用/错期不误认/截断与超限机器错误/电话会 bounded+同 SHA） | 全 ok；三种启动方式公开输出 EQUAL | 同上 |
| 无宿主隔离证明（禁止子进程+套接字约束下运行纯规则） | 仓库内形态与已安装 wheel 均 PASS | `evidence/hostless-isolation-post*.json` |
| 已安装包 == 候选源码 | 两个 venv 逐字节一致（`evidence/installed_digest.py`） | 同上 |
| 原作业强停后按原作业号查询/attach，新增外部请求与费用为零 | 定向批次 **27 passed**（`test_ff_job_facade.py` 5 个 reconcile 用例：不重采、错 attempt 不查询不改写、幂等重放、缺失落地 failed、latest 仅一次 catalog query 且保留旧成本；`test_ff_job_cross_process.py` 的 `test_abrupt_submit_exit_releases_publication_lock`、`test_fetch_intent_cancel_projects_known_zero_cost`；p5 transport 批次）＋ `test_ff_runtime_lifecycle.py::test_flush_recovers_unoffered_start_after_hard_stop_without_inventing_outcome`（强停后恢复未投递的 start，job_status=interrupted、cost_state=unknown，不虚构结果）**1 passed** | `/c/Temp/s6a/ff37-full-suite-2.log` |
| 独立复审 | **PASS**（无 critical/major，3 条 minor：O-1 并行 lane 未暂存文件已按索引提交隔离；O-2 见下行；O-3 `resolve.py` 按值导入 `_validate_company_wiki_root`——无补丁 seam 依赖，语义与基线等价，仅记录）。报告 `review-independent.md`；正反例为复审者自跑的新进程证据 | `review-independent.md` |

### 5.1 失败复现命令（诊断用）

```bash
# 环境（所有测试/验证共用）
export COMPANY_WIKI_REPO="C:/Temp/s6a/ff37-cwp" PYTHONPYCACHEPREFIX="C:/Temp/s6a/ff37-pyc" PYTHONDONTWRITEBYTECODE=1
PY=/c/Miniconda/python   # PATH 里的 python 是无 pytest 的 shim

# (a) wheel 装进干净 venv 时，"路径式"部署配置失败（部署约束，非分层回归）
/c/Temp/s6a/ff37-venv/Scripts/python.exe -c "import sys; sys.path.insert(0, 'C:/Temp/s6a/ff37-cwp/src'); import company_wiki.source_catalog.cli"
#   → ModuleNotFoundError: No module named 'yaml'（CWP 子进程因此退出，FF 报 fatal 零下载）
#   对照样本：docs/plans/s6-p3-07-filing-usecase/evidence/entry-contracts-wheel-console-bare-venv/（9/11 DIFF）
#   放行条件：解释器能运行 company-wiki（如 --system-site-packages venv）或显式 connection.commands 部署。

# (b) CI 运行器收尾清理报 WinError 145、分片退出码 1（既有环境现象，与基线提交对照确认）
cd /c/Temp/s6a/ff37-base && $PY tools/ci_tests.py --shard 0/3   # 日志 /c/Temp/s6a/ff37-base-shard0.log
#   → 674 passed 且无测试失败，但 TemporaryDirectory 清理在对 T3 长路径（native#%path/aaa…/bbb…）时报
#     OSError: [WinError 145] 目录不是空的。基线 a2c2fc5 与候选行为一致。

# (c) 反欺诈契约门禁（若基线迁移被质疑，可整链复核）
$PY docs/plans/s6-p3-07-filing-usecase/evidence/relocate_ratchet_baseline.py --baseline-root C:/Temp/s6a/ff37-base
#   → 干跑：本次改动造成的差异全部是路径迁移；既有漂移单独列出（NOT WRITTEN 为预期）

# (d) 提交曾被 Mimosa 门禁拦截（9 个既有 high）——已按 §0.2 修复放行；提交 a5545fe 已落地
git commit -m "test"   # 修复前报："Mimosa L3 在 commit 前发现 9 个高危…"（ff_job_feedback.py ×7、test_scheduled_refresh_public_e2e.py ×2）
```

其他已知一次性与环境事实：`test_s3_single_request_limits.py` 3 个子进程用例曾与另一 pytest 进程并发时失败一次，
不并发重跑两次均通过（机制未隔离，CI 为分主机串行不受影响）；本仓不存在 `AGENTS.md`
（卡片称"本仓 AGENTS.md 是施工入口"，实查仓根/docs/ 均无，以卡片本身为入口执行）；
PWF 计划文件按 `PLAN_ID=s6-p3-07-filing-usecase`、`PWF_PLAN_ROOT=docs/plans` 落在
`docs/plans/s6-p3-07-filing-usecase/`（task_plan/findings/progress/handoff 齐备）。

已知环境事实（非本卡引入，均在基线提交上复现确认）：
- CI 运行器收尾清理临时目录的 `WinError 145`（长路径+非 ASCII 用户名）导致分片退出码 1——基线提交上同路径同报错；
- `test_s3_single_request_limits.py` 3 个子进程用例曾与另一 pytest 进程并发时失败一次，不并发重跑两次均通过，机制未隔离；
- wheel 装进**干净 venv**跑不了"路径式"部署配置（`company_wiki_root`）：该路由用 FF 自身解释器启动 CWP，
  venv 缺 CWP 依赖（`yaml`）→ 子进程退出 → FF 报 `fatal` 零下载。装进能运行 company-wiki 的解释器后 11/11 相等。
  失败样本保留在 `evidence/entry-contracts-wheel-console-bare-venv/`。显式 `connection.commands` 部署不受影响。
  复审观察 O-2 补记：该约束下的 v2 失败退出码为 2（"v2 错误一律 2"合同对 fatal 同样成立），与冻结样本逐字段一致。

## 6. 隔离恢复与工区保留（工区保留给验收）

- 候选已提交：分支 `codex/s6-p3-07-filing-usecase` 上 `a5545fe`（树 == 复审所验 `fb5d640e`），基线仍为 `a2c2fc5`，
  未推送（发布由总控协调快进）。
- 工作区状态：ff37 工作树仅剩未跟踪的 `docs/plans/s6-p3-07-filing-usecase/`（本 handoff 与证据，随文档提交入库）
  和并行 lane 的两个未暂存文件（`scripts/ff_job_feedback.py`、`tests/test_ff_job_feedback_lookup.py`，保持原样不碰）。
- 主仓检出的门禁解锁修复（`scripts/ff_job_feedback.py`、`tests/test_scheduled_refresh_public_e2e.py`）为未提交改动，
  归 feedback lane 采纳提交；采纳前其 git status 会持续显示这两个文件被修改。
- 临时状态（本卡创建，验收后可清）：`/c/Temp/s6a/ff37-cwp`（CWP 钉定 worktree）、`/c/Temp/s6a/ff37-base`（基线对照 worktree）、
  `ff37-venv`、`ff37-venv-cwp`、`ff37-dist`、`ff37-empty`、`ff37-pyc`、`ff37-full-suite*.log`、`ff37-base-shard0.log`。

## 7. 副作用计数（如实）

迁移补丁点过程中三次因桩未全部迁完而走了真实代码，对默认配置指向的生产 company-wiki 目录发起过**只读**目录库调用
（identify/resolve，均无 --allow-download）：Phase 2 探针第一版 1 次；`test_fetch_filing.py` 迁移首跑 ≤5 次；
`test_ff1_envelope_candidates.py` 3 用例各 1 次。**下载 0、外部供应商请求 0、费用 0**。
事后检查生产根：2 小时内仅 `.source_catalog/catalog.sqlite3-shm` mtime 变化（SQLite 读连接），无 WAL/日志/配置变动。
教训已吸收：之后全部补丁点迁完才运行测试。

## 8. 仍属 Phase 3 的其他范围（本卡未做）

- 其余命令的 PEP 621 迁移、T3 移出测试目录（卡片原文留给后续 P3-07 收尾）。
- `scripts/ff_direct_run.py` 的 `implementation_version` 与 CLI `code_version` 只哈希 `scripts/` 顶层文件，
  分层后不覆盖 `scripts/filing_fetch/**` 的实现变化——诊断字段，非公开契约，建议后续 lane 处理。
- 保存的反欺诈基线相对 a2c2fc5 的既有漂移（18 条过期发现、6 个常量形状），归其负责人。
- Mimosa 门禁的 9 个既有 high（ff_job_feedback ×7、scheduled_refresh e2e ×2）——归 feedback-routing lane。

## 9. P3-07D 完整结案交接（2026-12-06）

本节是 P3-07D 的 RT-07 交接清单。P3-07A 的 §0–§8 保持原状，本节只追加结案事实。

### 9.1 版本与位置

| 项 | 值 |
|---|---|
| 分支 | `codex/p3-07d-ff-closeout-20261206`（独立 worktree `C:/Temp/s6a/p3-07d-ff`） |
| 冻结基线 | `77b8110cf6c0b8fcb28b9783b0ca3e3201fe5cc7`（`origin/main`） |
| 冻结源码 | `63435195db12710b0c9ec591e62431d048699305`（被审源码，绑定收据） |
| 回执提交 | `08ccb56c441851d7511c381bc1c40815812939a4`（收据单独 commit） |
| 收据 | `docs/plans/s6-p3-07-filing-usecase/review/p3-07d/review_receipt.json` |
| PR | https://github.com/zhengcb81/filing-fetch/pull/33 |
| CI run | dispatch `47687672815`、PR `47687675034`、收据 PR `47688891886`（均 success） |

### 9.2 量化 Before → After

| 项 | Before | After |
|---|---|---|
| mypy 覆盖 | 42 / 104 `scripts/*.py` | 107 / 107（104 基线 + 3 新模块），双平台 0 error |
| 跨文件私有导入 | 20 | 0（真实公开名，无 `pub = _priv` 洗白） |
| >500 LOC 生产文件 | 2（550 / 528） | 0，最大 499 |
| `noqa: E402` | 1 | 0 |
| AT-14 入口未走 bootstrap | 1 | 0 |
| `type: ignore` | 4 | 2（无新增、无未使用） |
| AT-00..AT-14 | — | 全部 0 |

### 9.3 Option A 裁定（终局，非暂缓）

保留单树 `scripts/` 布局，不迁移 `src/`；保留 `composition.py` 的三个
`revenue-forecast` 兼容参数；不改 `offline_contract_matrix` 的 `sitecustomize`；
不碰跨仓 ET+FF+CWP 联调与 CWP `source-operation-failure/1` 激活。

### 9.4 审查拦截并已修复

1. 六个测试函数名被私有符号改名全局替换误伤（`withoutdownload_intent`、
   `testresolution_trace` 等）——已逐一还原，并以 AST 对比确认 `def test_*` 集合无丢失。
2. `evidence/hostless_isolation.py` 仍导入已删除的私有助手——改公开名与
   `catalog_wire.source_arguments`，探针实测通过。
3. CI 拦下 `test_fc1307a_host_assumption_gate.py` 的 vendored 字节等价断言被
   `cli_bootstrap` 包装改坏——改为 scanner 主体对 pin 版本逐字节等同、wrapper 文本单独精确 pin。

### 9.5 逐项对照原始 P3-07D 清单

| 项 | 判定 | 核验依据 |
|---|---|---|
| 1 / B-03 安装态 wheel | 完成 | `tests/test_s6_owner_wheel.py` 4/4 passed：真实 wheel + 新隔离 venv + 空 cwd + 无 `PYTHONPATH`，7 个入口启动；本地夹具 discovery→`ensure --allow-download`→来源 SHA-256→二次 reuse；job crash→unknown→reconcile 不重采集；scheduled-refresh 两次 tick 复用。历史 `evidence/verify_wheel.py` 已修正失效断言。 |
| 2 / 整树 mypy | 完成 | `pyproject.toml`、`ci_contract.json`、`quality.yml`、`pre_push_gate.py` 均以 `scripts` 为目标；本机 linux、win32 各 `Success: no issues found in 107 source files`，`--warn-unused-ignores` 开启；ruff 全绿。 |
| 3 / 私有边界 | 完成 | 独立 AST 测试锁住 `scripts/` 跨文件 `_private` 导入为 0；冻结基线正控 20，当前负控 0；公共名迁移不是别名洗白；contract suite 10 passed。 |
| 4 / 拆分与导入职责 | 完成 | `transcript_tool_transport.py` 550→468 行，`ff_job_contracts.py` 528→403 行；三个新模块登记 py-modules、运行指纹与 ratchet；生产 Python 树最大 499 行，E402 / `noqa: E402` 归零。 |
| 5 / host-assumption guard | 完成 | `__main__` 走 `cli_bootstrap`；SOURCES、CI scan 参数及测试期望同步；AT-14 1→0；严格 scan 的 issues、cycles、slack、stale/unregistered、zero-rule violations 均为 0。 |
| 6 / 文档与独立审查回执 | 完成 | `task_plan.md` 与 `review-phase3-exit.md` 已有 Option A 终局裁定和量化 Before→After；review receipt 单独 commit `08ccb56c…`，绑定源码 `63435195…`，23 项文件 SHA；审计附录只追加在未被收据哈希覆盖的 handoff 中，源码冻结 SHA 未变。 |
| 7 / RT-01~RT-07 Harness 红队门禁 | 完成 | 逐项结果见 §9.6；RT-05 的 workflow_dispatch 全量双平台结果与 PR scope/module 结果分开记载。 |

### 9.6 RT-01~RT-07 核验

| 门禁 | 结果与证据 |
|---|---|
| RT-01 规范零漂移 / 棘轮 | `verify-manifest` valid；`baseline-diff` `errors: []` / `valid: true`；`scan --strict --no-slack --zero-rule AT-11,AT-13,AT-14`：issues、new_issues、cycles、slack、stale/unregistered、zero-rule violations 全为 0。 |
| RT-02 七个入口模块导入 | wheel 测试 4/4 passed；7 个已安装 console scripts 均可启动，且配对模块 `-m ... --help` 通过。 |
| RT-03 lint / 类型 / 行数 / 私有导入 | ruff 全绿；mypy linux + win32 各 107/107，无 unused-ignore；跨文件私有导入 0；最大生产文件 499 行；E402 0。 |
| RT-04 脱敏 / 日志轮转 / ReDoS | `tests/contract/test_redaction_compliance.py` + `test_rollover_durability.py`：4 passed；完整 contract suite 10 passed；本次变更未增加正则。 |
| RT-05 推送 / PR / 双平台 | workflow_dispatch `47687672815`（Windows、Ubuntu shards 0/1/2 与 coverage 全 success）；PR `47687675034`（module 双平台 success）；receipt PR `47688891886`（module 双平台 success）。 |
| RT-06 独立只读对抗审查 | 两轮审查 `77b8110..63435195`：首轮无 P0/P1、两项 P2 已修；复审无 P0/P1/P2。 |
| RT-07 交接清单 | 本节列明分支、冻结基线/源码、回执提交/路径、PR、CI runs、Before→After 与审计边界。 |

### 9.7 本地全量测试与 CI 结果（分开记载）

本机清洁环境全量命令：`env -u CODEBUDDY_SAFE_DELETE_SANDBOX PYTHONPATH="" python -m pytest tests -q -p no:randomly --tb=no`，结果为 **2126 passed、13 failed、36 errors、1 skipped、14 deselected、51 subtests passed**。逐项复跑 13 个 failed，全部因缺 `COMPANY_WIKI_REPO` 指向 CI 钉定 CWP checkout 而在夹具初始化处失败；逐项复跑 36 个 errors，其中 34 个同因缺 `COMPANY_WIKI_REPO`，另 2 个因缺 `FF_G08_CWP_SOURCE` 与 `FF_G08_ET_SOURCE`。因此这 49 项是本机跨仓依赖未钉定，不能记作代码回归，也不能写成本机全量通过。

全量 CI 另行验证：workflow_dispatch `47687672815` 在冻结源码 `63435195db12710b0c9ec591e62431d048699305` 上 Windows / Ubuntu 六个 shard 与 coverage 全 success；PR runs `47687675034` 和 `47688891886` 是 module 双平台检查，不与全量 dispatch 混称。

### 9.8 审计收尾注意

- `.ff_jobs/` 是测试产物，保持未跟踪，不入库。
- review receipt 校验 `commit_sha` 仍为冻结源码 `63435195…`；本次恢复了 receipt 覆盖的两个文件原始内容，`handoff.md` 与 `.pre-commit-config.yaml` 的审计说明不在原 23 项 `file_sha256` 内。冻结源码一旦变化，必须重新冻结、审查、签收并校验。
- `.pre-commit-config.yaml` 的 mypy hook 仍有意只做 `filing_contracts.py` / `fetch_filing.py` 快速检查；已修正其标题与注释，不再声称覆盖 CI 全树。完整 `scripts/` mypy 由 CI 和 `tools/pre_push_gate.py` 执行，未扩大每次本地提交的耗时门禁。
