# filing-fetch 架构瘦身与维护计划

> 归档基线：`archive/pre-simplification-2026-12-28`（`75a1298`）
> 维护规范：`AGENTS.md`
> 详细状态与验收指标：根目录 `STATUS.md`

## 目标与原则

1. **内外分离、零破坏**：100% 保持 `scripts/` 7 个 CLI 入口、`pyproject.toml` 6 个 console scripts 与 `FilingFetchReadClient`（供 `investment-dashboard` `inproc` 使用）的对外契约不变。
2. **去过度门禁、守四条底线**：坚决保留 `$0` 免费源与预算硬顶、原件不可变 SHA-256 验真、零凭据泄漏（32 向量脱敏 + R01–R05 物理轮转 + B-04 Win32 零弹窗）、发行人身份硬对齐；退役自研静态门禁框架（`anti_trick_gate_spec`）、旧计划声明校验（`verify_plan_claims`）与历史 AST 复杂度阈值（`complexity_diagnostics`）。
3. **精简仓库与最小三文件 PWF**：清除历史计划、交接、审计与演示产物堆叠，以 `AGENTS.md` + `STATUS.md` + `docs/ACTIVE_PLAN.md` 取代旧规划目录。

## 分波执行记录

### Wave 0：基线归档 + 清理历史堆叠 + 退役 `anti_trick_gate_spec` + 建立三文件 PWF（✅ 已完成 — `b93b516`）
- 创建并推送 Annotated Tag `archive/pre-simplification-2026-12-28`（指向 `75a1298`）。
- 将 `compliance_redaction.py`、`compliance_rollover.py`、`fixtures.py`（补充 Win32 创建时间窗口 PID 复用过滤）迁入 `tests/support/`，更新全部合约与 E2E 测试导入。
- 将 `interruption_recovery_e2e.py` 迁入 `tests/fixtures/du8_matrix/`，保留全部真实运行时测试，退役仅校验已删除历史文档的纯文书测试。
- 删除 `tools/anti_trick_gate_spec/`、`tests/contract/test_anti_trick_gates.py`、`tests/contract/ratchet_baseline.json`、`ci_contract.json`、`tools/verify_plan_claims.py`、`tests/test_verify_plan_claims.py`、`tools/complexity_diagnostics.py`、`tests/test_complexity_diagnostics.py`、`references/t3-workspace-contract.md`。
- 同步清理 `pyproject.toml`、`tools/ci_tests.py`、`tools/pre_push_gate.py`、`.github/workflows/quality.yml`、`.github/scripts/ci_scope.py`、`.github/scripts/test_policy.py`、`tests/test_ci_tests.py`、`.gitattributes`、`.gitignore`，保留 `tools/offline_contract_matrix/`（16+ 活跃测试依赖）。
- 清除全部追踪历史文档目录：`docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 及旧根 `task_plan.md`、`progress.md`、`findings.md`、`TERMINAL_NOTICE.json`（严格保留 `.ff_jobs/`、`config/FMP_API_KEY.txt`、`SKILL.md`、`docs/ff-job-protocol.md`、`docs/scheduled-refresh.md`）。
- 建立 `AGENTS.md`、`STATUS.md`、`docs/ACTIVE_PLAN.md`，并将 `PLANNING_STATUS.md` 收敛为指向 `STATUS.md` 的简明指针。

### Wave 1：打破 Tarjan 环依赖 + 死代码清理 + 双平台 CI 收口（✅ 已完成 — `e628902` / `60aa14a` / `edd951e`）
- 将 `CliDiagnostics` 移至叶模块 `src/filing_fetch/transport/ff_feedback_context.py`，在 `ff_feedback_cli.py` 重导出以保持向后兼容，令 `ff_feedback_diagnostic.py` 与 `ff_runtime_feedback.py` 直接引用叶模块，彻底消除 3 文件 Tarjan 环依赖（`src/` + `scripts/` + `tools/` Tarjan 环 = `0`）。
- 删除 `src/filing_fetch/domain/identity.py` 零调用死函数 `_candidate_company_identity` 及其 `domain -> jobs` 逆层导入。
- 修复 `tests/e2e/test_p5_d7_clean_wheel_install.py` 残留的已退役 `ff-t3-receipt` 控制台脚本调用。
- 补齐 Linux CI 跨平台修复（`60aa14a` `_is_windows()` 辅助、`edd951e` `oem` 编解码器保护）并钉扎 `.github/workflows/quality.yml` 全部测试依赖版本。
- 完成全量离线验收（2,227 passed + 58 subtests passed，0 非对端失败；`pre_push_gate.py`、`test_policy.py`、7 CLI wrappers + `FilingFetchReadClient` 全绿）。

## 后续维护纪律

- 新增或修改需求直接更新 `STATUS.md` 与本文件，不再新建 `docs/plans/` 或 `docs/handoffs/` 目录。
- 所有测试不得触碰本机 `.ff_jobs/` 或读取 `config/FMP_API_KEY.txt`。
