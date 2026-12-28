# filing-fetch — Schema（维护规范）

> 本文件与 `STATUS.md`、`docs/ACTIVE_PLAN.md` 共同构成最小三文件 PWF；不再维护 `docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 或追加式历史日记。

## 初心与职责边界（最高优先级）

`filing-fetch`（FF）是面向 A 股 / 港股 / 美股的按需公司公告、财报原文、结构化财务三表与伴随电话会调度层，构建在 `company-wiki`（CWP）之上：

- **核心职责**：市场与期间路由、复用优先（`reuse_only` / `fetch_if_missing`）、限额透传（字节 / 时间 / 费用预算）、短请求（`fetch_filing`）、结构化三表透传（`fetch_statements`）、持久化作业协调（`ff-job/1`）、定时刷新调度（`ff-scheduled-refresh` / `ff-scheduled-windows`）、以及面向 `investment-dashboard` 的只读进程内门面（`FilingFetchReadClient`）。
- **单一事实归属**：
  - `company-wiki`（CWP）独占原件存储、SHA-256 字节验真、目录索引、安全主数据与财报原文入库；`filing-fetch` 不自建第二份文档库或复制原件字节。
  - `earnings-transcripts`（ET）独占电话会供应商检索与费用回执；`filing-fetch` 只消费公开结果与明确用量。
  - 下游消费者（`revenue-forecast`、`investment-dashboard`、`invest-*`）通过稳定 CLI 入口或 `FilingFetchReadClient` 只读消费，不写跨仓可变状态。

## 稳定公开入口（100% 向后兼容）

- **8 个薄 CLI 入口（`scripts/`）** 与对应 `pyproject.toml` console scripts：
  - `scripts/fetch_filing.py` (`filing-fetch`)
  - `scripts/fetch_statements.py` (`ff-statements`)
  - `scripts/fetch_transcript.py` (`ff-transcript`)
  - `scripts/ff_financial_statements.py`（兼容模块入口）
  - `scripts/ff_job.py` (`ff-job`)
  - `scripts/ff_job_feedback.py` (`ff-job-feedback`)
  - `scripts/ff_scheduled_refresh.py` (`ff-scheduled-refresh`)
  - `scripts/ff_scheduled_windows.py` (`ff-scheduled-windows`)
- **只读进程内 Facade**：`src/filing_fetch/public_read.py`（`FilingFetchReadClient`，供 `investment-dashboard` `inproc` 读取作业、定时状态与 `reuse_only` 三表）。

## 四条硬底线（不可妥协）

1. **成本硬顶与免费源锁定**：CN/HK/US 官方财报与三表默认走 `$0` 免费源；任何有费请求必须显式携带字节 / 时间 / 费用预算上限，未知在途费用保持 `unknown`（`null`），绝不记为 `0` 或盲目重发付费请求。
2. **原件不可变与 SHA-256 验真**：原件字节归 CWP 不可变管理，损坏原件在 provider 启动前拒绝，禁止静默覆盖或伪造校验。
3. **零凭据泄漏**：`config/FMP_API_KEY.txt` 为本机未跟踪凭据，严禁读取、打印、写入日志或提交；32 向量脱敏契约（`tests/contract/test_redaction_compliance.py`）、物理日志轮转 R01–R05 与 Win32 零弹窗检查（`tests/contract/test_rollover_durability.py`）保持常绿。
4. **发行人身份硬对齐**：按 `market` / `security_id` / `company_id` 精确对齐，杜绝跨市场、跨公司或跨期次错配。

## 反过度门禁原则

- 不建立静态 `anti_trick_gate_spec` 扫描器、AST 复杂度阈值锁、历史计划声明文本校验器（`verify_plan_claims`）或逐文档人工签收链。
- 可选诊断、日志、feedback sidecar 与观测元数据失败不得改变核心业务结果或阻断正常采集与读取。
- `.ff_jobs/` 与 `config/FMP_API_KEY.txt` 为本机运行状态/凭据，测试必须使用独立临时目录夹具。

## CI 卫生与推送前预检

- `.github/workflows/quality.yml` 中的静态检查工具（`ruff`、`mypy`、`types-PyYAML`）须锁定版本。
- 删除或重命名模块、脚本、契约或测试夹具时，必须在同一提交同步清理 `tests/`、`tools/` 与 `.github/` 引用。
- `git push` 前本地可运行 `python tools/pre_push_gate.py` 验证 `ruff`、`compileall`、import smoke、`mypy`、唯一测试符号、host assumption guard 与 UTF-8 无 BOM；完整离线回归通过 `python tools/ci_tests.py` 执行。
