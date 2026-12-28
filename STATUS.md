# filing-fetch 当前状态（PWF）

> 最后更新：2026-12-28
> 归档基线 Tag：`archive/pre-simplification-2026-12-28`（commit `75a1298`）
> 本文件与 `AGENTS.md`、`docs/ACTIVE_PLAN.md` 共同构成最小三文件 PWF；不再维护 `docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 等历史堆叠目录。

## 1. 2026-12-28 业务基线验收

- **生产目录 MDB 历史 pin 复核（✅ 已闭环）**：2026-11-15 记录的「生产 catalog 4 个 MDB 行被未知断言 pin 住」已在现行 `company-wiki` 目录中自然清零。通过 `scripts/fetch_filing.py`（Schema 2.0, `reuse_only`）实测 **MDB FY2022–FY2026 全部 5 年 10-K 均返回 `rc=0 / status=source_candidate`**（`FY2022: 28599d4ac1c3`、`FY2023: d645c408e02c`、`FY2024: 2f997be5494e`、`FY2025: b37880685db6`、`FY2026: 84dcd298ff9c`），无需对生产库做人工解 pin 写操作。
- **P3/P0 真实跨市场采集验收（✅ 通过）**：Schema 2.0 `fetch_filing.py` 与 `fetch_statements.py`（`$0.00` 免费 CN/HK/US 官方源）实测完成 `00700.HK`（2026 Q3 50 页 PDF 复用）、`TME` / `TLX`（FY2025 20-F 与 XBRL）、`RDDT`（FY2025 10-K 与 XBRL）及 P0 核心标的官方年报采集与复用，全程零费用、原件不可变入库。

## 2. 架构瘦身与去过度门禁收官（Wave 0–1，✅ 已完成）

| 指标 | 基线（`75a1298`） | 瘦身后（Wave 0–1） | 变化 |
|---|---:|---:|---:|
| 追踪文件数 | `1,597` | **`555`** | **`-1,042` (`-65.2%`)** |
| 追踪体积 | `13.26 MB` | **`4.04 MB`** | **`-9.22 MB` (`-69.5%`)** |
| 生产代码（`src/` + `scripts/`） | `118` 文件 / `19,914` LOC | **`118` 文件 / `19,921` LOC** | `+7` LOC（100% 保留活跃核心与 7 CLI 包装 + Facade，含 Linux CI 跨平台修复） |
| 工具代码（`tools/`） | `43` 文件 / `14,404` LOC | **`30` 文件 / `8,548` LOC** | **`-13` 文件 / `-5,856` LOC (`-40.7%`)** |
| Tarjan 静态环依赖（`src/`+`scripts/`+`tools/`） | `1`（3 文件环） | **`0`** | **`-1`（清零）** |

| Wave | 内容 | Commit | 状态 |
|---|---|---|---|
| Archive | 创建并推送归档基线 Tag `archive/pre-simplification-2026-12-28` | `75a1298` | 已完成 |
| Wave 0 | 迁移 3 个 stdlib 合规辅助至 `tests/support/`（补充 Win32 创建时间窗口防 PID 复用误报）与 DU8 中断恢复夹具至 `tests/fixtures/du8_matrix/`；退役 `anti_trick_gate_spec`、`verify_plan_claims`、`complexity_diagnostics`、`ci_contract.json`、`ratchet_baseline.json`、`t3-workspace-contract.md`；清理全部追踪历史目录（`docs/plans/`、`docs/handoffs/`、`docs/implementation/`、`.planning/`、`delivery/`、`assurance/` 及旧根 PWF）；建立三文件 PWF | `b93b516` | 已完成 |
| Wave 1 | 将 `CliDiagnostics` 移入叶模块 `ff_feedback_context.py`（在 `ff_feedback_cli.py` 保持重导出）彻底打破 3 文件 Tarjan 环依赖；清除 `domain/identity.py` 死函数 `_candidate_company_identity` 及逆层导入；清理 `test_p5_d7_clean_wheel_install.py` 残留的退役 `ff-t3-receipt` 断言 | `e628902` | 已完成 |
| CI 收口 | `60aa14a` 使用 `_is_windows()` 替代跨测试修改全局 `os.name`；`edd951e` 在 Linux 运行下保护 Windows `oem` 控制台编解码器回退；钉扎 `.github/workflows/quality.yml` 全部离线测试依赖版本并同步 `.gitignore` | `60aa14a` / `edd951e` | 已完成 |

### 验收快照（2026-12-28，Windows 本机离线验证）
- **`tools/pre_push_gate.py --skip-install-sync`**：`ruff`、`compileall`、import smoke、`mypy --warn-unused-ignores src scripts tools`、唯一测试符号、`host_assumption_guard`、UTF-8 无 BOM **全部 GREEN**。
- **`tools/pre_push_gate.py --push-checks`**：`ruff` + 11/11 固定本地纯单测烟雾 **GREEN**。
- **`.github/scripts/test_policy.py`**：**4/4 passed**。
- **Tarjan SCC 环依赖校验**：`src/` + `scripts/`（118 模块）= **`0` 环**；`src/` + `scripts/` + `tools/`（148 模块）= **`0` 环**。
- **公开入口向后兼容**：7/7 `scripts/*.py` CLI 入口 + `FilingFetchReadClient`（`src/filing_fetch/public_read.py`）+ clean wheel 6/6 console scripts + 4 根目录 skill sync 全部 **PASS**。
- **全量离线测试套件（3 分片 `tools/ci_tests.py --shard 0..2/3` + clean wheel 复验）**：**2,227 passed + 58 subtests passed，0 非对端失败**（含 `tests/contract/test_redaction_compliance.py` 32 向量 + 4 良性对照、`tests/contract/test_rollover_durability.py` R01–R05 + B-04 Win32 零弹窗、`tests/contract/test_private_import_boundary.py`、`tests/test_public_read_facade.py`；其余 84 项跨仓对端用例按设计依赖 CI 固定 `COMPANY_WIKI_REPO` / `FF_G08_CWP_SOURCE` / `FF_G08_ET_SOURCE` 检出）。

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
