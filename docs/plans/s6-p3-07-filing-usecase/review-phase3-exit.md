# P3-07 整体验收地图

冻结比较基线为 `4a11d156312f9c7f24521a39cc12637f3c02a52a`。本节点只调整 FF 的错误诊断、重试规则和运行指纹。整卡状态根据下列六项记录。Phase 4 类型与配置全面收敛、Phase 5 正式付费验收沿父计划执行。

| 验收项 | 现有证据 | 结案条件 |
|---|---|---|
| 可安装与兼容 | PEP 621、setuptools、七个已安装命令、原文件入口和同一份 `scripts/filing_fetch` 源；较早 `src/` 双布局使运行扫描、同步安装、旧文件入口及原生 T3 失败。保留 `scripts/` 单份实现。 | 父 Wave 3C 记录 FF 的布局决定，并在最终同版验证空目录安装、旧文件入口和用户技能副本。运行和声明均为 Python 3.12+，蓝图提及的 3.11 未验。 |
| 运行依赖 | `4a11d15` 的检查未发现运行期 SCC、`sys.path.insert`、`spec_from_file_location` 或生产引用 tests。`ff-t3-receipt` 使用本仓打包的运行者，CWP 命令由公开连接负责。开发工具的路径调整另有存量。 | 最终完整运行树继续用正式检查器和离线安装验证。开发工具继续按其真正职责处理，勿用扫描豁免掩盖运行入口。 |
| 公共与内部边界 | `fetch_filing.py` 保留已公开文件入口。根包十一项兼容延迟访问只在显式点名旧公开接口时加载真实 owner。纯导入不加载具体适配器。独立 AST 在 `4a11d15` 仍见 23 处以下划线开头的跨文件名字，由适配器、CLI、组合和解析用例引用。 | 在最终 commit 上逐项分辨真实穿透与相同领域内部调用，再决定明确采用兼容例外或在版本迁移时退役。当前不可把这两类数字报成零。 |
| 业务与词表 | B01 纯校验、B02 原请求和最小状态端口覆盖。自动重试、调用方 `retryable` 和对外 `retry_scope` 现使用同一纯策略。CWP 与 FF 的 `acquisition-failure/1` 现有 33 个机器码一致。保持超时、成本、原作业、原结果和禁止盲重试。 | 真实使用证据继续绑定可验证的公开请求与原回执。CWP 公开失败结果与可选错误长文本走同一旧 stderr 的迁移另见下节。 |
| 职责与大小 | 根 `fetch_filing.py` 65 行，durable job 组合根 78 行。`4a11d15` 四个超过 500 物理行，分别为 `ff_runtime_feedback.py` 527、`ff_job_contracts.py` 518、`ff_short_feedback.py` 507、`ff_provider_cause.py` 504。本节点从最后一项分出了调用者请求诊断合同。 | 仍有三个大文件的职责需要独立核对。若阈值保持严格，先按运行反馈、作业协议和短请求回告的实际职责切分，再看当前最大物理行数。 |
| 同版验证与接收 | 已有 B01 纯调用的冷进程、B02 跨工具真实端口、B03 空目录轮包、B04 强停原号与不重投记录等分层证据。 | 以最终发布 HEAD 绑定完整 Windows、Ubuntu CI，七个 wheel 命令、原文件入口、CWP/ET 真子进程和分支拒绝、作业恢复与复查。独审只按真实变更范围，不把不同提交的结果拼成同版绿。 |

## CWP 失败回执与可选 stderr

`catalog_command._report_error` 现在把 `error_taxonomy`、`acquisition-failure/1` 和错误文字写入同一个 stderr JSON。投影失败发生在原件和费用都已归档之后时，也会走同一分支。FF 的统一进程层留 64 KiB stderr 尾段，旧诊断解析再以同样上限接收。这与 stdout 已有的完整且绑定原请求的业务结果不同。正常错误文本目前一般较短，限制一旦击中，会从 FF 终端投影丢掉原本可信的 usage，保留 `unknown`。这时候没有证据允许自动重发。既有错误原因归类仍由已知机器码和原版本定义。

修复需要两个公开 owner 配合。CWP 在新增的公开能力下把基于原请求 ID、版本和原计量的失败 DTO 写入 stdout 或返回原作业的稳定收据引用。可选文字、栈和脱敏细节进入本仓可冷读日志。FF 优先读取并验证原绑定结果，继续读旧 stderr 合同，没有完整历史值时保持 unknown。验收用原公开 `ensure` 或 `close-gap` 命令，触发一次模拟提供者完成及一次原件提交后的结果投影失败，配置短、长诊断和损坏绑定各一例。重新冷读时检验完整原用量和原件哈希，重试和提供者请求计数不增加。把结果改成新的授权闸门、抬大 64 KiB 或从半段字符串拼造回执都不会完成这项验收。

已用当前公开 CWP `cd7ec043` 命令做隔离故障注入。`ensure --source-ref-v2` 实际从本地替身发现和获取各一次，原件按哈希入库，再在投影处抛出同类异常。794 字节 stderr 时，两仓保留证据相同，92 字节和模拟成本 0.02。72,770 字节 stderr 时，CWP 仍给出原有完整记录，但 FF 变成 `unknown` 且无用量。每例 FF 只调用一次 CWP，无自动重试或真实付费。证据 `C:/Temp/s6a/ff-cr-long/evidence.json` SHA-256 `8c6831a8115e855ca11639ee0a2df8b7d8bb54260e3dc74913da5150db2929c3`，探针 `C:/Temp/s6a/ff-cr-long/probe.py`。

### FF 回执消费端

在原 `ensure` / `close-gap` 新格式连接上，识别退出码 `1` 或 `2`、stdout `source-operation-failure/1`、`operation` 与 `request_id`。错误标识沿原机器码，原 `acquisition-failure/1` 和 `acquisition-observation/1` 各自验明后保留。未绑定或矛盾的资料不会为重新获取提供证明。强停仍使用既有原作业和费用证据。旧 stdout 业务拒绝和现有 stderr-only 调用保持原协议。配置不主动向未声明能力的 CWP 传递新 flag。必须等 CWP 生产端和跨仓验收方确认同版后，才启用新通道。

FF 公共适配器通过真实本地子进程覆盖长诊断、绑定错误、目录忙且实际已启动、明确未启动的有限重试、证据缺失和相互矛盾。RED 五例已证实旧解释形态误将异请求用量带入错误。GREEN 组合 139 项通过，包含旧业务失败和费用诊断。XML `C:/Temp/s6a/ff-er-red.xml` 和 `C:/Temp/s6a/ff-er-green.xml`。新通道仍需 CWP 支持和组合运行，旧接口继续独立可用。

### 双仓公开接口组合验收

FF `5fb32b53c54cf7769b26a708aef5855780a2b4c6` 与 CWP `b95ab76416ccdeb5a9e2bb6997f122fd2faa4c31` 通过本机真实进程组合。公开 `ensure --source-ref-v2` 的失败结果绑定相同 `SourceRequest.request_id`。短诊断 794 字节和长诊断 72,770 字节都保留原 code、92 字节已验证用量、模拟费用 0.02 和 `usage_complete=true`。每路只有一次 FF owner 调用，模拟供应商发现和获取各一次，原件先入库再触发同一投影错误。无真实网络、付费或部署。组合证据 `C:/Temp/s6a/ff-cr-long/bound-evidence.json`，SHA-256 `a4641c3aef006ad582a2aa7ab2565726a6709599dd5dcc6dd3ddbfabd7a58ff1`。正式同版 CI 和部署启用仍未验收。

以 FF `5fb32b5` 为准，物理行数超过 500 的运行文件还有 `ff_runtime_feedback.py` 527 行、`ff_job_contracts.py` 518 行。`ff_short_feedback.py` 499 行、`ff_provider_cause.py` 486 行。上述闭环解决已复现的原始计费丢失，整卡剩余边界和布局决定仍按表验收。

## P3-07D 结案裁定（2026-12-06）

冻结基线 `77b8110cf6c0b8fcb28b9783b0ca3e3201fe5cc7`。上表三项未决边界在本节点按 **Option A** 一次性裁定：

| 验收项 | Before | After | P3-07D 证据 |
|---|---|---|---|
| 可安装与兼容 | 早期 `src/` 双布局使运行扫描、同步安装、旧文件入口、原生 T3 失败 | `scripts/` 单树正式保留 | `package-dir = {"": "scripts"}`、`requires-python = ">=3.12"` 不变；七个 `[project.scripts]` 在真实 wheel + 隔离 venv + 空目录中实测启动；`composition.py` 三个 `revenue-forecast` 兼容参数保留 |
| 公共与内部边界 | 独立 AST 见 20 处跨文件下划线名字（适配器/CLI/组合/解析用例） | **0** | 私有模块与私有辅助以真实公开名迁移，不以别名洗白；`tests/contract/test_private_import_boundary.py` 对冻结基线正控 20、对当前树负控 0；`adapters/__init__.py` 不再急切导入 catalog |
| 职责与大小 | 2 个生产文件 >500 行（550 / 528） | **0**，最大 499 | `transcript_tool_transport.py` 550→468（view 读协议拆出，E402 归零）；`ff_job_contracts.py` 528→403（费用/重试规则与共享错误拆出）；三新模块登记 py-modules、双指纹表与 ratchet 基线 |
| 类型覆盖 | 42/104 `scripts/*.py` | 107/107（基线口径 42→104） | 双平台 `mypy --warn-unused-ignores` 0 error；四类配置同步；`type: ignore` 4→2 且无新增 |
| 静态纳管 | `host_assumption_guard.py` 漏出 SOURCES，AT-14 = 1 | AT-14 = 0 | `__main__` 走 `cli_bootstrap`，SOURCES/CI/测试期望三处同步；严格扫描全规则 0、cycles/slack 空、baseline-diff `errors: []` |
| B-03 安装态 | 只测 `--help`/错 JSON/空列表/ambiguous；历史证据仍断言已删除的 `download_authorized` | 全流程闭环 | `tests/test_s6_owner_wheel.py`：七入口、discovery→ensure→SHA-256→复用、ff-job 强停/冷恢复、定时 tick 复用；`verify_wheel.py` 断言已修正 |

四条底线零退化：费用上限与 `uncertain` 单次尝试防重发、不可变原件与 SHA-256/脱敏、`ff-job` 与定时刷新冷恢复、双平台离线测试与联合 coverage。跨仓 ET+FF+CWP 联调与 CWP `source-operation-failure/1` 激活仍按总控跨仓阶段执行，本卡不越界。
