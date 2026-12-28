# filing-fetch 当前状态（PWF）

> 最后更新：2026-12-28
> 归档基线 Tag：`archive/pre-simplification-2026-12-28`（commit `75a1298`）
> 本文件与 `AGENTS.md`、`docs/ACTIVE_PLAN.md` 共同构成最小三文件 PWF；不再维护 `docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 等历史堆叠目录。

## 1. 2026-12-28 业务基线验收

- **生产目录 MDB 历史 pin 复核（✅ 已闭环）**：2026-11-15 记录的「生产 catalog 4 个 MDB 行被未知断言 pin 住」已在现行 `company-wiki` 目录中自然清零。通过 `scripts/fetch_filing.py`（Schema 2.0, `reuse_only`）实测 **MDB FY2022–FY2026 全部 5 年 10-K 均返回 `rc=0 / status=source_candidate`**（`FY2022: 28599d4ac1c3`、`FY2023: d645c408e02c`、`FY2024: 2f997be5494e`、`FY2025: b37880685db6`、`FY2026: 84dcd298ff9c`），无需对生产库做人工解 pin 写操作。
- **P3/P0 真实跨市场采集验收（✅ 通过）**：Schema 2.0 `fetch_filing.py` 与 `fetch_statements.py`（`$0.00` 免费 CN/HK/US 官方源）实测完成 `00700.HK`（2026 Q3 50 页 PDF 复用）、`TME` / `TLX`（FY2025 20-F 与 XBRL）、`RDDT`（FY2025 10-K 与 XBRL）及 P0 核心标的官方年报采集与复用，全程零费用、原件不可变入库。

## 2. 架构瘦身与去过度门禁进展（Wave 0–1）

- **审查基线（`75a1298` / `archive/pre-simplification-2026-12-28`）**：
  - 追踪文件：`1,597` 文件 / `13.26 MB`
  - 生产代码：`19,914` LOC（`src/` `111` 文件 `19,820` LOC + `scripts/` `7` 文件 `94` LOC）
  - Tarjan 静态环依赖：`1`（3 文件环：`ff_feedback_cli` ↔ `ff_feedback_delivery` ↔ `ff_feedback_diagnostic`）
- **Wave 0（进行中，见提交记录）**：
  - 建立归档 Tag `archive/pre-simplification-2026-12-28` 并推送至 `origin`。
  - 将 3 个纯 stdlib 测试辅助模块（`compliance_redaction.py`、`compliance_rollover.py`、`fixtures.py`，后者补充 Win32 进程创建时间窗口过滤以防 PID 复用误报）从 `tools/anti_trick_gate_spec/` 迁入 `tests/support/`。
  - 将仍在运行的 DU8 中断恢复测试夹具迁入 `tests/fixtures/du8_matrix/interruption_recovery_e2e.py`。
  - 退役 `tools/anti_trick_gate_spec/`、`tests/contract/test_anti_trick_gates.py`、`tests/contract/ratchet_baseline.json`、`ci_contract.json`、`tools/verify_plan_claims.py`、`tests/test_verify_plan_claims.py`、`tools/complexity_diagnostics.py`、`tests/test_complexity_diagnostics.py`、`references/t3-workspace-contract.md`，并同步清理 `pyproject.toml`、`tools/ci_tests.py`、`tools/pre_push_gate.py`、`.github/workflows/quality.yml`、`.github/scripts/ci_scope.py`、`.github/scripts/test_policy.py` 与 `tests/test_ci_tests.py`。
  - 清理全部追踪历史文档堆叠：`docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 及旧根 `task_plan.md`、`progress.md`、`findings.md`、`TERMINAL_NOTICE.json`。
  - 建立最小三文件 PWF：`AGENTS.md`、`STATUS.md`、`docs/ACTIVE_PLAN.md`。
- **Wave 1（随后提交）**：
  - 将 `CliDiagnostics` 迁入叶模块 `filing_fetch.transport.ff_feedback_context`（在 `ff_feedback_cli` 保持重导出），彻底打破 3 文件 Tarjan 环依赖，使 `src/` + `scripts/` Tarjan 环依赖降为 `0`。

## 3. 不可妥协的四条底线

1. **成本硬顶**：免费官方源 `$0` 锁定；有费请求显式限额，未知费用保留 `unknown`（`null`），绝不写 `0` 或盲目重发。
2. **原件不可变与 SHA-256 验真**：原件归 `company-wiki` 不可变保存，损坏原件在 provider 前拒绝。
3. **零凭据泄漏**：保留 32 向量脱敏契约、R01–R05 物理日志轮转与 B-04 Win32 零弹窗测试；`config/FMP_API_KEY.txt` 保持未跟踪。
4. **发行人身份硬对齐**：按 `market` / `security_id` / `company_id` 精确匹配，杜绝错配。

## 4. 保留的公开契约与活跃文档

- **7 个薄 CLI 入口**：`scripts/fetch_filing.py`、`scripts/fetch_statements.py`、`scripts/ff_financial_statements.py`、`scripts/ff_job.py`、`scripts/ff_job_feedback.py`、`scripts/ff_scheduled_refresh.py`、`scripts/ff_scheduled_windows.py`（100% 向后兼容）。
- **进程内只读门面**：`src/filing_fetch/public_read.py`（`FilingFetchReadClient`，供 `investment-dashboard` `inproc` 消费）。
- **现役协议文档**：`SKILL.md`、`CHANGELOG.md`、`docs/ff-job-protocol.md`、`docs/scheduled-refresh.md`、`references/`。
- **离线跨仓矩阵工具**：`tools/offline_contract_matrix/`（被 16+ 离线契约与调度测试持续消费，保持完整可用）。
