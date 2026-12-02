# Handoff: s6-p3-07-feedback-publication-owner (P3-07C)

**总控接收（2026-12-02）**　作者最终交付 `2abee83d`，总控合成产品 `0edb96c7`。本页第 1–7 节为作者交接快照。实际 wheel、独立原因、跨平台与发布以本文末尾总控记录和 [进度](progress.md) 为准。

Lane card: `C:/Temp/s6a/cwp-s6-state/docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/p3-07c-ff-feedback-publication-owner.md`
工作区 `C:/Temp/s6a/ff-fb3` · 分支 `codex/s6-p3-ff-feedback-contract-owners` · 开工基线 `36671df2f07235f40ed200b772e0e0c18d3d7654`
交付 HEAD `0591dd16f25c1782fc555ff07c59253f7a0c8d46`（复审所验冻结源码 + Minor
顺序修复后的工作树 == 提交树；Minor 修复后复验批次 postfix-*.log 全绿）。
分支 tip 见 §7 清查补充提交（内容提交为 0591dd1，tip 为其后的文档/清查提交）。

## 1. 交付内容

### 第一步结论（探针证据 `docs/plans/s6-p3-07-feedback-publication-owner/evidence/`）
- `old-code-observations.json`：旧码五例真实写故障的观察与原终态。
- `new-code-observations.json`：新码同探针重放，A1/A5 双告警按故障顺序、
  A4 仍零告警零重投。
- 裁决表见 `task_plan.md`；机制分析见 `findings.md`。

### 代码（写入范围严格按卡）
| 文件 | 变化 |
|---|---|
| `scripts/ff_runtime_feedback.py` | 527 → 94 行：已发布协议壳。内联定义 `OUT_ENV/DIR_ENV/RUN_ENV/ATTEMPT_ENV/RULE_CODES/owner_child_environment/DEFAULT_JOBS_DIR`；其余旧公开名经 `_RUNTIME_API`+`__getattr__` 懒转发到 owner（表即转发清单）。 |
| `scripts/ff_feedback_cli.py` | 新 owner（182 行）：进程入口观察（OwnerArgumentParser/CliDiagnostics/observed_cli/cli_exit/cli_failure/implementation_version/source_package_hashes）。 |
| `scripts/ff_feedback_delivery.py` | 新 owner（267 行）：日志与原生包投递（publish/record_runtime_failure/_publish_native/_write_runtime_issue/FeedbackRouting/identity/retained_identity/observation_directories/start_was_offered/terminal_was_offered）。 |
| `scripts/ff_feedback_diagnostic.py` | 新 owner（148 行）：诊断协调（warn_diagnostic_unavailable 去重键=组件×坐标×原因类；DiagnosticNotice 多失败收集，按故障顺序出告警、同类去重；cause_details）。 |
| `tests/test_ff_feedback_publication_owner.py` | 新 8 用例（真实文件故障，零 mock）。 |
| `tests/test_feedback_ordinary_failures.py` | `test_unavailable_feedback_outboxes_warn_without_changing_job_protocol` 告警断言 1 条 → 2 条（detail + publication），其余断言保留。 |

### 行为契约（新）
1. 同一调用多组件同时失败 → 各组件一条告警，按故障顺序，各带真实异常类
   （旧码单槽覆盖吞第一条）。
2. 去重 = (组件， 坐标 facts， 原因类) 三元组：同一失败一次；新组件/新类可见
   （无告警风暴、不吞异类；单测+边界扫描覆盖）。
3. 组件最终失败 → 每失败腿真实原因可见（first-cause-per-class）；组件经备用
   目的地最终成功 → stderr 静默（既有 E1/without_wire_noise 契约保留）。
4. detail 槽占用：frozen 失败 → publication+detail 两条；非 frozen 重试成功 →
   仅 detail 一条。
5. 保持：.ready/.sent/.cause.json 原子写与 immutable occurrence identity、
   零重投、脱敏、F4 只读、业务 stdout/退出码/费用/请求次数沿原作业。

## 2. 关键决定与偏离（需总控知晓）

1. **owner 选址偏离卡面**：卡面点名 `scripts/filing_fetch/adapters/feedback_*.py`；
   实测两个既有约束否决该选址：
   - `filing_fetch/adapters/__init__.py` 急加载 catalog adapter，链
     `catalog → ff_company_wiki_connection → ff_runtime_feedback(模块级
     owner_child_environment)` 构成既有环；静态转发闭合该环（实测 ImportError）。
   - `tests/test_refresh_runner.py::
     test_scheduler_can_run_durable_tick_without_transport_or_job_runtime`
     禁入集含 `ff_company_wiki_connection`；任何 `filing_fetch.adapters.*`
     子模块导入触发包 `__init__`（实测 RUNTIME_IMPORTED 失败）。
   故三个 owner 平铺于 `scripts/ff_feedback_*.py`；壳内联协议词表断环。
   **未来分层接口**（总控懒化 adapters/__init__ 后启用）：owner 原样移入
   adapters 包，壳转发表三个键改为 `filing_fetch.adapters.*`，owner 内部
   互导同步改。
2. **pyproject.toml 3 行补丁待总控**（wheel 缺口已实证）：
   ```toml
        "ff_et_process",
   +    "ff_feedback_cli",
   +    "ff_feedback_delivery",
   +    "ff_feedback_diagnostic",
        "ff_feedback_packets",
   ```
   补丁后实证见 `evidence/wheel-verification.md`（仓外副本构建 + 全新 venv
   空目录冒烟 + 日志冷读，全部通过）。**未补丁的 wheel 不含三个新模块**——
   总控发布前必须先补丁。
3. `ff_runtime_log.append_runtime_issue` 未改（不在写入范围）；delivery 逐根
   单根调用收集每根真实原因，落点语义（首可达根一条记录）不变；失败腿重建
   记录使 `observed_at` 有微秒级漂移（内容等价，测试未钉时间戳）。

## 3. 命令与结果（本机实测）

测试前缀：`COMPANY_WIKI_REPO=C:/Temp/s6a/ff-fb3-cwp PYTHONPYCACHEPREFIX=C:/Temp/s6a/ffb-pyc PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider`

| 批次 | 结果 | 日志/XML |
|---|---|---|
| RED（冻结码断言新契约） | 3 failed / 5 passed | `C:/Temp/s6a/ff-fb3-p3c/red.xml` |
| 本卡（新码） | 8 passed | `flat-test_ff_feedback_publication_owner.log`；XML `green-owner.xml` |
| 回馈回归 11 文件 | 185 passed, 0 failed（含 refresh 纯导入钉住、ordinary 35、observation 32、p2 26、t3 19、p5 27、refresh 31、lifecycle 21、ports 2、retry 3） | `flat-*.log` |
| 边界扫描 | architecture 39 / isolation 28 / ci 15 / complexity 9 / usage-continuity 19 / acquisition-consumer 77 | `boundary-*.log` |
| wheel | 仓内构建缺口确认；仓外补丁构建 + venv 冒烟 PASS | `evidence/wheel-verification.md` |
| 静态 | ruff（6 文件）0 错；mypy（4 owner 文件）0 错 | — |

（中间过程证据：首轮 33 失败 = 环 + 纯导入两约束的实测复现，见
`regress-*.log` 与 `batch-ordinary.log`；修复后 flat 重跑全绿。）

## 4. 独立复审

**结论：PASS-with-findings**（复审 agent 只读 + 仓内全量指定测试 + 仓外独立
重放探针与告警实验；结束时工作树与复审所验一致）。

实测通过：本卡 8、ordinary 35、p2 26、refresh 纯导入钉住 1；ruff/mypy 0 错；
行数 94/182/267/148 与卡一致；旧码对照 JSON 与裁决表逐条一致；新契约 1–6
逐项含运行时实验（S1–S4：同键去重、异类可见、跨调用去重、零重投增量）。

发现与处置：
| 级 | 发现 | 处置 |
|---|---|---|
| Major | wheel 缺口：py-modules 未含三新模块（未补丁 wheel 在已安装环境经懒转发将 ModuleNotFoundError） | 系卡面总控范围；精确 3 行补丁 + 仓外补丁实证 + 冒烟步骤已备（§2.2/§6.1/evidence/wheel-verification.md）；总控发布前必须落实 |
| Minor | 非 frozen 重试整体失败时 detail 告警晚于重试腿（与故障时序倒置，双因仍可见，角落级） | **已修**：进入重试前先记 detail（ff_feedback_delivery.py `_publish_native`），修复后 publication_owner 8 / ordinary 35 / runtime_lifecycle 21 / s6_p2 26 全绿，ruff/mypy 过 |
| Obs | SCRIPTS 不在转发表（全仓无消费者，grep 实证）；observed_at 微秒漂移（已披露）；同类多腿一条（契约内，测试钉住）；warned_steps 先登记后写 stderr（旧码同形）；COMPANY_WIKI_REPO 路径注记；build/ 与 egg-info 未提交产物 | 记录在案；总控清理 build/ 与 egg-info |

## 5. 临时目录恢复情况

- `C:/Temp/s6a/ff-fb3-probe/`：探针目录保留 probe.py/probe_child.py/
  old-code-observations.json（最后为新码重放内容）；cases/ 已清理。
- `C:/Temp/s6a/ff-fb3-p3c/`：全部证据（red/green XML、flat/boundary/regress
  日志、wheel/、wheel-proof/ 含 venv 与 dist）保留待总控复核；可整目录删除，
  关键结论已归档仓内。
- 仓内 `build/` 与 `scripts/filing_fetch.egg-info/` 为本机构建产物，未提交，
  建议总控删除或忽略。

## 6. 仍待总控执行

1. pyproject.toml 3 行 py-modules 补丁（见 §2.2），补丁后重建同版 wheel 并
   复跑 `evidence/wheel-verification.md` 的冒烟三步。
2. 决定是否懒化 `filing_fetch/adapters/__init__.py`（接口见 §2.1）；
   懒化后可把三个 owner 移入包内并改壳转发表。
3. 合成与正式发布、Phase 3 最终汇总（卡面总控范围）。

## 7. 卡面清查补充（逐项对照后的修复，2026-12-01）

对照卡面清查发现两处验收覆盖缺口，已补（同工作树，随后提交）：
- **独立目的地内容**：新增
  `test_each_destination_holds_its_own_independent_content`——主根健康时
  包+日志落主根、native 零串写；无主根配置时 native 自立投递；两目的地
  内容按原坐标互不混淆。
- **原公开命令下的双组件同时失败**：新增
  `test_public_command_reports_both_sink_failures_at_the_public_entry`
  （ff_job CLI + 三个真实阻断根 → 两条告警按故障顺序、业务 envelope 不变、
  脱敏、零 F4 工作）。
- 本卡测试 8 → 10 例全绿；ordinary 35 / packet_owner 1 / p2 26 复验全绿
  （audit-*.log）。
- 其余逐项对照（写入范围、35 个旧公开名转发、三情形裁决、F4 边界、保持
  项、RED/GREEN、边界扫描、独审、提交、交接六要素）均已有交付物对应；
  "确认被拆出模块在同版 wheel"按 §2.2 由总控补丁后闭环（仓内 pyproject
  不可写，缺口已实证 + 仓外补丁副本已实证包含）。

## 2026-12-02　总控接收与发布候选

作者交接实现为 `0591dd16`，最终卡头为 `2abee83d`。本次合成基于已经双平台通过并合入 main 的 [#22](https://github.com/zhengcb81/filing-fetch/pull/22)，主线基线为 `70fed2be`。前面各节保留作者当时的试验、差异和移交记录。

真实投递复查补足两个边界。两个诊断目标分别遇到操作系统读错与已有不同历史时，交接版只报告末条原因。显式 sidecar 在备用目标完整保留详情后，交接版仍警告详情丢失。两条真实文件故障均先在交接版本复现。最终投递者按实际发生的顺序留存各类失败，只报告最终降级的内容。已有作业、回执、不可变详情和已确认的计数沿原坐标读取。

发布配置列入三个反馈所有者与独立的调用环境模块。原公开名称静态转发，各所有者直接依赖环境模块。原作业、直接与定时运行能够标明产生新记录的实际反馈源码。已保存的旧记录遵照原坐标冷读。安装与验收结果见本卡 [进度](progress.md)。
