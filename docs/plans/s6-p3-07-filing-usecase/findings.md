# Findings: s6-p3-07-filing-usecase

## 2026-11-29 依赖与合同事实

### fetch_filing.py 结构（2098 行，a2c2fc5）
- **传输/重试**（adapter 候选）：`_run_company_wiki_json`(L218) 有界传输+错误分类；
  `_run_company_wiki_json_retry`(L360) catalog_locked/busy/db_timeout 抖动指数退避
  (5s×2 cap60s ±20%)，deadline 有界；`_classify_wiki_error`→ff_provider_cause.classify_stderr。
- **领域解释**（domain 候选，纯函数零 I/O）：
  - 身份：`_resolved_company_identity`(L450) strict 字段校验 verified+active+market∈{CN,HK,US}；
    `_resolved_source_identity`(L508) issuer 语义折叠（全部 exact+同 issuer_link_id+同 market）；
    `_same_issuer_identity`(L593)；`_candidate_company_identity`(L646) 投影。
  - 请求：`_command_arguments`(L155) `_identity_arguments`(L204) `_limit_arguments`(L130)；
    `_download_intent`(L1367) v2 filing_intent 为准、--allow-download 只能确认不能矛盾；
    `_use_source_query`(L1359) source_ref_v2&&!download&&mode!=latest_as_of；
    `_has_acquisition_identity`(L1234) listing/issuer 判定；
    `_source_query_request`(L650) 投影 _QUERY_REQUEST_FIELDS + schema 1.1/1.0 + allow_download=False。
  - CWP 结果解释：`_validated_operation`(L975) + `_validated_operation_candidates`(L897)
    （FF-1 候选细节：仅 ambiguous/not_found，≤5，closed 字段集）；
    `_pathless_operation_gap`(L1103)；`_pathless_operation_handle`(L1150) outcome↔download_events
    一致性；`_handle_from_resolution`(L1683) legacy handle+policy fence；
    `_resolution_trace`(L1668)；`_local_preparation_observation_from_operation`(L1060)。
  - 预算：`filing_operation_deadline`(L1387) min(global, timeout, acquisition_limits)。
- **编排**（usecase 候选）：`resolve_filing`(L1409) 全流程；`identify_company`(L568)；
  `_resolve_source_ref_v2`(L1247)；`_run_legacy_filing_command`(L1315)；
  `_source_query_candidate`(L778)（not_found+reuse_only+prepare_missing→ff_local_source_prepare）；
  `complete_filing_v2`(L1827)+`_resolve_v2_companion`(L1772)（电话会，gap→not_applicable）。
- **CLI**：`main`(L1846) @observed_cli("short-filing")；v2→ff_v2_envelope，v1→error_response；
  退出码 0/1/2（capture_ready/fatal/not reusable）。

### 公开合同（必须逐字保持）
- v1 成功：{schema_version:"1.1", status:"capture_ready", handle:{...}, calls, downloads}
- v1 gap（FC-802）：ensure payload status=="gap" → {status:"gap", gap_plan, resolution, ...} 原样透传
- v1 错误：{schema_version:"1.1", status:<code>, error, error_code, retryable, [candidates+hint],
  [debug_trace(--debug)], [stage], [attempts], [resolution_trace], [upstream_cause],
  [acquisition_failure], [request_diagnostic], calls, downloads}
- v2 成功/失败：ff_v2_envelope.success_envelope/error_envelope（filing/transcript 分块）
- 退出码：0 成功；1 fatal；2 request/not_found/…（v2 错误一律 2，非 FilingFetchError 意外→1）
- stats 口径：calls=每次真实 CWP 子进程调用（含重试）；downloads=最终 envelope download_events。

### 约束
- B34 `filing_contracts.py`/`ff_source_candidate.py` 只读公开调用（卡写入范围明确保护）。
- ff_process_transport 是共享有界层（stdout/stderr 读取期截断、共享 deadline、进程树收割）——
  adapter 复用，不复制。
- ff_job_runner 等经 `from fetch_filing import ...`（函数内延迟导入）——转发器保持模块级名字。
- CWP 所有权：身份/范围/原字节/hash 归 CWP；FF 只经命令边界消费；不查 SQLite/内部实现。
- MIME 陷阱：stdout 必须严 UTF-8 解码失败→invalid_producer_schema；物理字段泄漏→upstream_error
  （ff_pathless_payload.contains_physical_field，acquisition_failure 键除外）。

### 测试基线
- 需 COMPANY_WIKI_REPO=C:/Temp/s6a/ff37-cwp（钉定 1a62edf1d worktree，临时区，未动主仓）。
- test_fetch_filing.py 全绿：117 passed, 38 subtests, 41.04s（PYTHONPYCACHEPREFIX=工区内 .pycache）。
- 补丁 seam：_run_bounded_json/random.uniform/time.sleep/resolve_filing/_source_query_candidate/
  time(经 patch_filing_clock)。

## 2026-11-29 分层实施事实

### 包位置：`scripts/filing_fetch/`，不是卡片写的 `src/filing_fetch/`（偏离，需总控确认）
先按卡片放到了 `src/filing_fetch/`，并在转发器里用 `sys.path.insert(0, <repo>/src)` 让旧文件入口找到包。
全量套件随即暴露四个同源问题，证明这个布局与仓库既有约束不兼容：

1. **AT-08 `path-injection-shim`**（`tests/contract/test_anti_trick_gates.py`）：仓库无条件禁止生产源码调用
   `sys.path.insert`。换成 `append` 只是绕门禁。
2. **该门禁只扫 `scripts/**`**：放 `src/` 等于让搬走的用例代码整体退出静态门禁的覆盖。
3. **`tools/sync_installs_b3.py` 只同步 `scripts/` 与 `references/`**：安装出的 skill 启动即 `ModuleNotFoundError`
   （`test_literal_cli_three_temporary_targets_preserves_state_and_works_on_repeat` 红）。
4. **T3 原生工作区只拷贝 `scripts/`**（`ff_t3_native`）：`test_native_short_probe_uses_explicit_jobs_dir` 红。

把包移到 `scripts/filing_fetch/` 后：不需要任何路径垫片；上述四个失败全部消失；安装器、`ff_t3_native`、
`config_doctor`、`MBFF_RUNTIME_ROOT` 式"已安装运行时"测试都不需要改；ruff/compileall/mypy/coverage 的既有目标
（`scripts`）自动覆盖包。代价：反欺诈基线需要随代码位置迁移（见下）。
若总控坚持 `src/`，需要另做"导入根"决定（安装包，或处处配置路径），并改动安装器、CI 工作流、`config_doctor`、T3。

### 包结构（scripts/filing_fetch，19 个文件）
- `_host.py`（SKILL_ROOT / 默认配置路径）、`_clock.py`（唯一时钟 seam）。
- `domain/`：`requests`（意图、argv、查询投影）、`identity`、`operations`（CWP operation 解释）、
  `resolutions`（legacy handle / SourceRef）、`deadlines`、`stats`。零 I/O。
- `adapters/`：`transport`（有界进程传输、抖动退避、诊断分类）、`catalog`
  （`CatalogPort` Protocol + `WikiCatalogAdapter` + 模块级兼容入口 `_run_source_query` /
  `_run_legacy_filing_command`）。
- `usecases/`：`resolve`（`resolve_filing`、`identify_company`）、`complete`（`complete_filing_v2`）。
- `cli/`：`short_filing.main`、`console_main`；`__main__.py`。
- 26 个搬迁函数逐个与原单体做行级对比：18 个 AST 完全一致；其余差异只有三类——
  `ff_provider_cause.X` 改为按名导入、`time.monotonic/sleep` 改走 `_clock.time`、
  adapter 方法通过 `self.root` 与 `transport.<name>` 属性访问。`main` 与 `resolve_filing` 函数体为
  逐字搬迁（未单独做行级 diff，由 11 束冻结契约与 117 个单测约束）。

### 测试 seam 迁移（22 个测试文件 + tests/support）
真实转发后，补丁必须打在"调用时读取该名字的模块"上。迁移映射：

| 旧目标 | 新目标 | 读取者 |
|---|---|---|
| `fetch_filing._run_bounded_json` | `filing_fetch.adapters.transport._run_bounded_json` | transport / catalog |
| `fetch_filing._run_company_wiki_json_retry` | `filing_fetch.adapters.transport._run_company_wiki_json_retry` | `WikiCatalogAdapter.run_json_retry` |
| `fetch_filing.time.sleep` / `random.uniform` | `filing_fetch._clock.time.sleep` / `...transport.random.uniform` | 重试环 |
| `patch_filing_clock` → `fetch_filing.time` | `filing_fetch._clock.time` | 同上 |
| `fetch_filing.resolve_filing`（包着 `main`） | `filing_fetch.cli.short_filing.resolve_filing` | CLI 组合 |
| `fetch_filing._resolve_v2_companion` | `filing_fetch.usecases.complete._resolve_v2_companion` | `complete_filing_v2` |
| `fetch_filing._source_query_candidate` / `_pathless_operation_gap` / `_resolved_company_identity` | `filing_fetch.usecases.resolve.<同名>` | resolve 用例 |
| `fetch_filing._run_source_query` | `filing_fetch.adapters.catalog.WikiCatalogAdapter.source_query` | catalog port |
| `fetch_filing.load_company_wiki_root` / `load_connection_root` | `filing_fetch.adapters.catalog.<同名>` | 配置加载 |

有意保留在转发器上的：ff_job 测试里的 `patch("fetch_filing.resolve_filing")`（`ff_job_runner` 调用时
`from fetch_filing import resolve_filing`，仍有效）和电话会作业测试的两个名字（同理）。
`test_scripts_never_import_a_sibling_implementation` 原本只扫 `scripts/*.py`（顶层），扩展为同时扫描
`scripts/filing_fetch/**/*.py`，规则本身不变。

### 一条规则两个入口
`test_job_and_v2_cli_share_one_effective_deadline` 原来一个桩同时挡住作业引擎和 CLI；分层后两个真实入口
各自读名字，测试把同一个桩同时打到两处，断言不变。

### 反欺诈基线迁移（tests/contract/ratchet_baseline.json）
`evidence/relocate_ratchet_baseline.py` 做三方对照（保存的基线 / 基线提交 a2c2fc5 的实际扫描 / 工作区扫描），
只有"本次改动造成的差异全是已接受条目的路径迁移"时才写入。实测：
- 迁移的发现：AT-06 延迟导入 5 个信号（`ff_local_source_prepare` → adapters/catalog；`ff_v2_envelope` 3 处 →
  cli/short_filing ×2、usecases/complete ×1；`transcript_companion`、`transcript_tool_transport` → usecases/complete）。
- 迁移的常量形状 9 个，摘要不变；清单 46 → 65（19 个包文件）。
- 干跑曾报出一条真正新增的发现（`console_main` 里的函数内导入 `cli_exit`）——改代码修掉，而不是接受。
- 写入采用最小改动：只改被移动条目的路径，清单加包文件。
- 既有漂移（不是本次造成，未处理）：保存的基线相对 a2c2fc5 有 18 条过期发现、6 个常量形状落后。

### 入口文件名断言迁移
`tests/test_s6_p2_runtime_observability.py::test_cli_argument_failure_is_a_single_safe_owner_occurrence`
断言诊断栈帧含实现参数解析的入口文件。fetch_filing 的入口实现移到 `short_filing.py`，
测试用 `OWNER_ENTRY_FILE` 映射保持同一条规则在新入口上检验；其他命令不变。

### wheel 部署约束（需报总控）
既有"路径式"部署配置（`company_wiki_root`）用 **FF 自己的解释器** 启动 CWP
（`sys.executable -m company_wiki.source_catalog.cli`，见 `scripts/ff_company_wiki_connection.command_for`）。
装进干净 venv 的 wheel 因此无法服务这条路由：CWP 子进程因缺少自身依赖退出，FF 报 `fatal`、零下载。
证据：`evidence/entry-contracts-wheel-console-bare-venv/`（9/11 DIFF）；直接复现：
`<venv>/Scripts/python.exe -c "import sys; sys.path.insert(0, '<cwp>/src'); import company_wiki.source_catalog.cli"`
→ `ModuleNotFoundError: No module named 'yaml'`。装进能运行 company-wiki 的解释器
（本机为 `--system-site-packages` venv）后 11/11 相等。显式 `connection.commands` 部署不受影响
（回环夹具 7 场景全过）。这不是分层造成的；旧文件入口用同一解释器跑结果相同。

### 副作用计数（如实）
重构中曾三次因补丁点未迁完而让桩失效、走了真实代码，对默认配置指向的生产 company-wiki 目录发起过
只读目录库调用（`identify` / `resolve`，均无 `--allow-download`）：
1. Phase 2 探针 B 的第一版（未传沙箱配置）——1 次 identify，退出 1；
2. `test_fetch_filing.py` 迁移后首跑的 3 个用例（≤5 次调用）；
3. `test_ff1_envelope_candidates.py` 的 3 个 `test_main_v2_*`（各 1 次 identify）。
下载 0、外部供应商请求 0、费用 0。事后检查生产根：2 小时内只有 `.source_catalog/catalog.sqlite3-shm`
的修改时间变化（SQLite 读连接），无 WAL、日志、配置变动。此后改为"全部迁完再运行"。
另：`test_s3_single_request_limits.py` 的 3 个子进程用例在与另一 pytest 进程并发时失败过一次，
不并发重跑两次均通过；机制未隔离。

### CI 门禁实测（本机，ruff 0.15.18 / mypy 1.19.0 与 CI 同版）
ruff（CI 目标，含 `scripts/filing_fetch`）、compileall、CI 式导入、测试符号唯一性、mypy 均通过；
`pyproject.toml` 的 pytest/mypy/coverage 配置保持原样（包在 `scripts` 根下，既有配置已覆盖）。
mypy 汇总的"N source files"只数命令行文件；用临时样例实验证实它会报告经由搜索路径到达的模块内的错误，
所以 CI 的 `mypy scripts/filing_contracts.py scripts/fetch_filing.py` 确实检查了包代码。

## ROOT 验收补强 · 请求编排依赖语义 CatalogPort（2026-11-29）

作者冻结树 fb5d640e 的 usecases/resolve.py 直接实例化 WikiCatalogAdapter，并拼接 CWP 的 identify/ensure 命令、加载部署连接。接口已声明却没有约束应用调用。脱离宿主的真实复用调用缺少入口，RED 见 C:/Temp/s6a/ff-catalog-port-red.xml。

将验证/时限和持有语义 CatalogPort 的查询拆到 usecases。适配器按相同参数构造已发布的 CWP 命令，并保留 v1 物理路径校验。composition.py 按原顺序验证请求、解析连接和保存 RequestContext，再调编排。旧文件 CLI、已安装 CLI 和包的公共 Python 入口静态转发到同一编排。应用层无需取得命令前缀、程序目录或连接对象。

包顶层已有的公共兼容出口仍会加载其组合和适配模块。应用检查针对直接依赖图和脱离宿主的实际执行，未用延迟导入或动态入口声明整包已通过导入白名单隔离。


### ET tool configuration crossed the catalog boundary

A nonexistent explicit ET tool caused the initial check to reject before CWP had completed its local lookup. This applied even to reuse-only. One public CLI test replays both intents with a missing optional tool and verifies the exact catalog commands. The same configured key source and write-free transport remained under native regression.


### 定时编排被无关依赖拖入执行宿主

普通工作槽编排曾经载入作业总 CLI。新冷进程测试阻断七个执行模块，实际运行持久化时槽两次只查一次。


### 采集被目录配置拖入和诊断受 CWD 影响

之前 ET 的配置文件读取与 CWP 连接构造同模块，采集进程加载了无关的目录 owner。另一次检查发现调度代码身份按运行工作目录寻找子模块，找不到时只写入通用版本。回归分别固定真实 ET 子进程和空目录中的源码 SHA。

### 原生进程提前退出与业务回执

在 74f3aae 的 Windows 隔离工区用仅消费一个请求字节的真实子进程复现五个错误。查询与本地准备能把断管后的 found 或 ready 当作成功，也能把未完成请求的 not_found 当作可触发后续准备的权威缺失。三表曾把断管后退出 0 的拒绝正文作为已接收的业务响应。

进程层保留真实管道异常，并显式区分可消费的非零回复。查询和本地准备共用本地响应解码；非零 blocked 或 unavailable 仍由原协议验真，未绑定的成功和查无结果按原有传输错误词表回告。三表保留合法提前拒绝的命名状态及用量，实际半请求只记录退出，并保持未知费用。未改配额、传输截止、强停处理或历史回执格式。

## 定时起步和回告之间的持久性缺口

在 `f1ed9e8` 的独立 Windows 进程中，原定时入口先触发回告写入，再将失败原因写入时槽，强停在两者之间会留下能定位的运行号，但从原账本无法还原刚发生的失败。真实进程退出码 39，原因列表为空，产生失败的 roster 只调用一次。另一个冷进程验证了旧调度逻辑无法脱离宿主加载。

调度流程迁入本仓现有 wheel 的 `filing_fetch.usecases`，由显式接口持有采集和阅读、持久状态及回告能力。数据先进入原时槽的 durable checkpoint，回告仍走既有 F4 outbox，冷读仍走 `ff-job-feedback`。命令和旧 Python 入口保持。重新发布历史时槽沿用记录的原号、原因和费用，当前版本指纹包含实际包内源码。

## 已付摘要跨时槽的查回

同一摘要在公司资料 owner 内已完成时，首次响应和当次状态查询都可能暂时失败。原调度只对旧的 local 阅读先查回。以前时槽遗留的 summary 同范围请求在新时槽直接提交一次相同执行请求，即使原收据已经可以冷读。

本次将原阅读组选择、状态查回、作用范围和每次阅读预算留给独立读取阶段。跨时槽先查原阅读号，已完成则沿用原明细。状态暂不可用时仍沿用完全相同的冻结请求和原编号做幂等继续，保留原范围，沿用原费用口径。公司名、市场和文种不参与恢复特判。

## CWP 读原编号时必须同属原账本

实际两套隔离 CWP 目录证明，相同请求和运行号在另一 AUTO 库可以各自触发一次模拟支付。只绑定运行号、FF 配置路径、执行文件或工作目录均不够。旧目录失去回包，第二目录状态为缺失时，旧 FF 会复送普通执行请求。

恢复前先查原号。已可能开始的付费组只在 CWP 的原子查回入口续跑。该入口只消费已存在且范围和原 AUTO 一致的原冻结请求。旧部署无该入口时保留原 pending 及状态可用时的冷读。新组仍按原常规调用。曾已入场的事实随原组跨时槽和 scope 保留。

两个独立的 FF 根在相同日历、配置修订和来源下可生成相同的历史阅读号。新组分配一次 96 位随机编号并在首个可能请求之前冻结。旧组原编号延续，旧日志若在不同独立账本已经碰撞，现有状态契约仍无法额外确定历史身份。已可能付费但原用量缺失的阅读号按未知记账，真实原用量可替换该标记，已经核实的记录保留。

### 同一传输实例能把旧查询当作后续下载依据

FF 原来保存整份可变调用参数和任意 CWP 查询的编号，采集时既不核对上次结果是不是原件确实缺失，也不消费旧查询。首次入库后，下一次采集可跳过 CWP 并重跑 ET；连明确返回 blocked 的查询也可被接受。调用方原地修改嵌套证券身份后，旧查询和新请求仍比较相等。固定 CWP 公开 CLI 与隔离 ET 进程的 RED 测到第二次实际 ET 调用，另外三个用例分别复现未消费、身份变动与错误授权。

FF 界面仍先查 CWP。传输适配器消费一份同范围的缺失结果，后续采集重新查 CWP；已找到、相互矛盾和日期排除仍保留原诊断。纯域负责冻结范围和投影可验证的来源元数据，传输适配器负责有界子进程和费用回执，原文字节仍由 CWP 核验入库。正常首次采集仍只用原有的一次查询、一次导入和一次开原文。两个独立 FF 进程在原文入库前同时遇到真实缺失属于跨进程采集协调，当前回归没有覆盖该场景。

## 本地计量不应被候选数量字段拦截

CWP 可通过 `max_candidates=null` 表示实际限额没有候选数量这一维。旧 FF 误删整条可公开的本地观察。FF 保留上游完整计量和路径安全，兼容既有显式限额以及空数量限额。真实失败原因、provider 启动状态、时限、费用和字节观察均沿原入口。

## 旧版采集约束不应改变已有文件（2026-12-03）

固定发布版 CWP 实际打开了 44 字节的美国年报。请求预算为 8192 字节、45 秒、0 美元，旧版传统输出在相同本地文件上因归档供应商报缺件，因失效的旧字节字段报请求错误。切换成 SourceRef 后，旧的 512 字节上限和指定 accession 在缺件时没有进入采集命令。CWP 的实际预算为 8192 字节，而且接受了其他 accession。1.1 携带归档字段也会在读原件前报未知字段。原始独审收据保存在 `C:/Temp/s6a/fgr95t1ehmi/independent-ff.json`、`independent-ff-cap.json` 和 `independent-ff-target.json`。

FF 现在为带旧范围的精确查询先读取 CWP。传统输出调用 resolve，SourceRef 调用只读 query。未找到时两种输出沿用同一个 ensure 参数构造。CWP 将完整旧绑定用于采集候选，按原语义区分操作预算与绑定上限，没有绑定可承载旧字节上限时 FF 直接传两个上限中的较小值。归档收据不参与现代作业身份，真实业务参数仍参与幂等校验。

在查新对照中，CWP 曾同时返回顶层 missing、本地准备 blocked 和嵌套的 FY2025 历史原件。传统输出过去返回了该原件。现在它保留所有者的明确拒绝、可验证的本地读取和操作计量。CWP 返回正常缺口计划时，两种输出继续携带原计划。

## 托管平台的查新结果（2026-12-03）

同一个 FY2025 原件按 2030-12-31 查新。Linux 上，CWP 的传统格式给出 `metadata_only_gap_plan_provider_unavailable`，两种格式都返回 `gap`；FF 保留各自的缺口计划。Windows 上，传统格式顶层为 `missing`，本地准备报告 `local_metadata_incomplete`，SourceRef 格式为 `blocked`；FF 在两种格式均返回 `source_blocked`。两平台的供应商启动标记均为 false，实体响应和下载均为零。两种回执都避免把嵌套的历史原件交付为最新材料。[Linux 原生回执](https://github.com/zhengcb81/filing-fetch/actions/runs/47195823389/job/144573505779) · [Windows 原生回执](https://github.com/zhengcb81/filing-fetch/actions/runs/47195823389/job/144573505734)
