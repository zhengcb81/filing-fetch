# Findings: s6-p3-07-feedback-publication-owner

**当前设计（2026-12-02）**　以下“平铺懒转发”和“仓外补 wheel”描述的是作者提交。总控已在 `0edb96c7` 抽出无反向依赖的调用环境，公开门面静态引入所有者，并把实际模块装入正式 wheel。真实故障发现的三类原因和跨平台复验见 [进度](progress.md)。

## 旧代码三个吞错点（第一步探针证实，见 evidence/old-code-observations.json）

1. **`_SinkNotice.note` 单槽覆盖**：`publish()` 同一调用里运行日志与回馈投递
   同时真实写失败（A1：override 与 native 两目的地均为文件），旧代码只报
   `feedback publication unavailable (FileExistsError)` 一条；`runtime log`
   的失败被后写的 note 覆盖。
2. **`warn_diagnostic_unavailable` 按坐标去重**：dedup key 只有
   (run_id, attempt_id, step_id) facts，不含组件与原因类；同坐标不同组件
   （或同组件不同原因类）的第二条告警被吞（去重单测旧码 1 条，新契约 2 条）。
3. **`_publish_native` 单组件内原因丢弃**：A5（frozen 包，override 文件 +
   native 诊断槽被目录占用）旧码只报 `feedback detail unavailable
   (PermissionError)`，override 腿的 `FileExistsError` 与"包根本没送达任何
   目的地"的事实都被丢弃；`append_runtime_issue` 首成功即 return None，
   丢弃先失败腿的原因（E1 场景，属备用成功，见下）。

## 三情形裁决（与 task_plan.md 裁决表一致）

- **故障顺序**：运行日志先于包投递尝试；告警按故障先后出。新契约按
  (组件 × 坐标 × 原因类) 三元组去重，同类合并、异类各一条。
- **单目的地故障**：保持旧行为（A2/A3 旧码已正确），新码逐根收集原因。
- **其他目的地最终成功（A4）**：业务成功 → stderr 静默（既有公开契约
  `test_runtime_log_fallback_keeps_the_original_job_json_and_stderr` 与
  "without_wire_noise" 家族钉住）；原终态由 .jsonl/.ready/.sent/.cause.json
  与零重投承载；重复投递第二次调用零文件增量、零告警。
- **包投递最终失败但诊断槽占用（A5，frozen）**：publication 腿原因 +
  detail 原因各一条，按故障顺序（publication 先，detail 后）。
- **投递经重试成功但丢了 detail（非 frozen）**：仅报 `feedback detail`，
  publication 腿保持静默（组件最终成功；与 E1 一致，旧码同形）。

## F4 边界

F4 原作业与费用证据只读；可选回馈不得新建 F4 工作。可选回馈持久边界 =
logs/runtime-errors.jsonl（首次可达根一条记录）与 observations 包族
（.jsonl/.ready/.sent/.cause.json，原子写 + immutable occurrence identity）。
回馈层任何失败不得反向改变业务结果（探针各例 offered 与原终态已记录）。

## 拆分与循环导入

- 新 owner（**平铺**于 scripts/，非 adapters 包内）：
  `ff_feedback_diagnostic.py`(148)、`ff_feedback_delivery.py`(267)、
  `ff_feedback_cli.py`(182)；`ff_runtime_feedback.py` 527 → 94 行
  （协议词表内联 + 显式转发表）。
- **关键约束 1（循环）**：`filing_fetch/adapters/__init__.py` 急加载
  catalog adapter，链 `catalog → ff_company_wiki_connection →
  ff_runtime_feedback (owner_child_environment, 模块级)` 构成既有环；
  静态转发（`import x as x`）在壳内闭合该环（实测 ImportError）。
- **关键约束 2（纯导入钉住）**：
  `tests/test_refresh_runner.py::
  test_scheduler_can_run_durable_tick_without_transport_or_job_runtime`
  的 meta-path 禁入集含 `ff_company_wiki_connection`；任何
  `filing_fetch.adapters.*` 子模块导入都触发包 `__init__` 急加载 catalog
  → connection（实测 RUNTIME_IMPORTED 失败）。故 owner 不能放
  adapters 包内，平铺后链上无禁入模块。
- **处置**：壳内联定义已发布协议词表（OUT_ENV/DIR_ENV/RUN_ENV/ATTEMPT_ENV/
  RULE_CODES/owner_child_environment，在 __getattr__ 机制之前），delivery/
  cli 从壳导入；其余名字走 `_RUNTIME_API` + `__getattr__` 懒转发（根包既有
  先例）。纯导入 ff_runtime_feedback 的导入面与旧版一致。
- **给总控的分层接口**（未来若懒化 adapters/__init__）：三个 owner 可原样
  移入 `filing_fetch/adapters/feedback_*.py`，仅需把壳转发表中
  `ff_feedback_cli/ff_feedback_delivery/ff_feedback_diagnostic` 三个键改为
  `filing_fetch.adapters.*` 路径；owner 内部互导同步改。pyproject 的
  `filing_fetch.adapters` 包整包收录，wheel 自动包含。
- `ff_runtime_log.append_runtime_issue` 未改（不在本卡写入范围）；delivery
  逐根单根调用以收集每根真实原因，记录落点语义（首可达根一次）不变；
  代价是失败腿重建记录时 `observed_at` 时间戳可能晚数微秒（内容等价）。

## 已更新的既有测试断言（本卡范围）

- `tests/test_feedback_ordinary_failures.py::
  test_unavailable_feedback_outboxes_warn_without_changing_job_protocol`：
  旧断言恰好 1 条告警是"明细暂存失败被投递失败覆盖"的吞错形态（与 A5
  同构）；新契约下 `feedback detail` 与 `feedback publication` 各一条、
  按故障顺序。业务不变、脱敏、文件不动等断言保留。
- `tests/test_s6_p2_runtime_observability.py::
  test_late_control_refusal_survives_two_unwritable_native_locations`
  **不需要改**：get-diagnostic 入口 `local_only=True`，失败路径只写日志
  不发包，旧新契约同为 1 条 `runtime log` 告警（实测 26 passed）。
