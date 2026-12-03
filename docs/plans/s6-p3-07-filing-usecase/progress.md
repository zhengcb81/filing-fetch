# Progress: s6-p3-07-filing-usecase (P3-07A filing-fetch 财报查找与缺失处理分层)

PLAN_ID=s6-p3-07-filing-usecase · PWF_PLAN_ROOT=docs/plans
工区 `C:/Temp/s6a/ff37` · 分支 `codex/s6-p3-07-filing-usecase` · 基线 `a2c2fc5cb70d40f95cbd563f57efe74521d6bf50`

所有数字都是本机实测；测试命令统一前缀：
`COMPANY_WIKI_REPO=C:/Temp/s6a/ff37-cwp PYTHONPYCACHEPREFIX=C:/Temp/s6a/ff37-pyc PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider`

## 2026-11-29

### Phase 1 依赖链与基线测试 — 完成
- `git rev-parse HEAD` = a2c2fc5…，`git rev-parse origin/main` = a2c2fc5…（发布线未前进），`git status --porcelain` 为空。
- 基线 `python -m pytest tests/test_fetch_filing.py -q`：**117 passed, 38 subtests passed**（41.04s）。
  首跑 1 failed 是缺 `COMPANY_WIKI_REPO`（需钉定 1a62edf1d 的 CWP checkout），在 `C:/Temp/s6a/ff37-cwp`
  建独立 worktree 后重跑即绿，非代码失败。

### Phase 2 合同冻结与无宿主隔离证明 — 完成
- `python -I docs/plans/s6-p3-07-filing-usecase/evidence/capture_entry_contracts.py`：
  11 个场景（v1/v2 的 reuse / miss / error）冻结到 `evidence/entry-contracts/`，含退出码与归因。
- `python -I .../evidence/hostless_isolation.py --output .../hostless-isolation-pre.json`：PASS
  （旧单体无宿主不可导入；无部署配置时在配置加载处失败，零子进程）。

### Phase 3 分层实现与 seam 迁移 — 完成
- 新增 `src/filing_fetch/` 19 个文件；`scripts/fetch_filing.py` 变为静态转发器（101 个名字全部可解析）；
  `pyproject.toml` 增加 PEP 621 构建声明、`pythonpath`/`mypy_path`/coverage 的 `src`。
- CI 式导入 `python -c "import sys; sys.path.insert(0,'scripts'); import fetch_filing, filing_contracts"` 通过。
- 迁移后 `python -m pytest tests/test_fetch_filing.py -q`：**117 passed, 38 subtests passed**（与基线一致）。
- 受影响测试文件分三批（不并发）：**591 passed**（当时 11 failed，均为尚未迁移的补丁点与安装器项）、
  重跑原批次 **390 passed, 8 subtests**、新迁移批次 **315 passed** + 修夹具后 **46 passed**。

### Phase 4 wheel 与本机回环验证 — 完成
- `python -m build --wheel --no-isolation` → `filing_fetch-1.2.0-py3-none-any.whl`；44 个代码文件与工区逐字节一致。
- 装入全新 venv，空目录、最小环境：控制台命令与 `python -I -m filing_fetch` 均可启动；无生产配置 → `config_error`（退出 2）。
- `python -I .../evidence/verify_wheel.py`：**7 场景全部 ok**；wheel 控制台命令 == wheel 模块入口 == 仓库旧文件入口（EQUAL）。
- 真实钉定 CWP 夹具重跑冻结契约：旧文件入口 `--post` **11/11 EQUAL**（`--compare-only` PASS）；
  wheel 控制台 / 模块入口（可运行 company-wiki 的 venv）各 **11/11 EQUAL**。
  干净 venv 下 9/11 DIFF，原因是路径式部署用 FF 自身解释器启动 CWP（见 findings"wheel 部署约束"），
  失败样本保留在 `evidence/entry-contracts-wheel-console-bare-venv/`。
- 分层后无宿主证明：仓库内形态（`--package-path src --package-path scripts`）与已安装 wheel 均 PASS，
  探针在禁止子进程与套接字的约束下运行纯规则。

### Phase 5 卡片点名测试与 CI 门禁 — 完成
- `python -m pytest tests/test_ff_job_cross_process.py tests/test_du11_transcript_reuse_e2e.py -q`：**19 passed**（216.55s）。
- `tests/test_p5_process_transport.py` 在 16 文件批次中通过（该批 315 passed）。
- CI 门禁（ruff 0.15.18 / mypy 1.19.0，与 CI 同版）：`ruff check scripts tests tools e2e` 通过、`ruff check src` 通过、
  `compileall -q scripts tests tools e2e src` 通过、测试符号唯一 ok、
  `mypy scripts/filing_contracts.py scripts/fetch_filing.py` 无问题（显式加入包文件时 21 个源文件无问题）。
- 全量离线套件 `python tools/ci_tests.py --shard {0,1,2}/3`：待记录。

### Phase 5b src 布局全量套件暴露的问题与包位置调整 — 完成
- src 布局全量套件（3 分片）：1953 passed / 4 failed。AT-08 `path-injection-shim`（转发器的 `sys.path.insert`）、
  安装器端到端与 T3 原生短探针（scripts/ 被单独拷贝/安装）、可观测性入口文件名断言。详见 findings.md。
- 包移到 `scripts/filing_fetch/`：转发器去垫片、pyproject 回到 scripts 单根、基线三方对照最小迁移、
  `cli/__init__` 修掉函数内导入。`_host.py` 的 parents 一度少一层导致默认配置指向 scripts/config，
  定向批次抓住后修正（parents[2]）。
- 迁移后定向批次：**237 passed + 2 passed**；CI 门禁全过（ruff/compileall/导入/唯一符号/complexity/mypy/计划声明）。
- 迁移后布局全量套件（3 分片，`/c/Temp/s6a/ff37-full-suite-2.log`）：**1957 passed / 0 failed**（674+653+630）。
  分片 0 的运行器退出码 1 是收尾清理的 `WinError 145`（长路径+非 ASCII 用户名），在基线提交
  a2c2fc5 的干净 worktree 上复现同路径同报错（`/c/Temp/s6a/ff37-base-shard0.log`）——既有现象。

### Phase 6 最终 wheel 与证据链刷新、候选冻结 — 完成
- 修正 `_host` 后源码冻结，重建 wheel（sha256 `26dffcc5…`）：`evidence/wheel_inputs.py` 确认 44 个代码条目
  与暂存 blob 逐字节一致（该脚本初版把 wheel 条目名与带 scripts/ 前缀的输入名直接比，簿记错误导致假 FAIL，
  修正映射后 0 差异）；`evidence/installed_digest.py` 确认两个 venv 的已安装包与候选源码一致（包摘要 `07a945e4…`）。
- 最终 wheel 上重跑：回环夹具 7 场景 ok + 三入口 EQUAL；真实 CWP 契约 file/wheel-console/wheel-module 各 11/11 EQUAL；
  干净 venv 失败样本刷新保留；无宿主证明两种形态 PASS。
- `git commit` 被 Mimosa 门禁拦截（9 个既有 high：ff_job_feedback ×7、scheduled_refresh e2e ×2，
  均非本卡引入，归并行 lane）。**候选以 tree `fb5d640ea7afa4253306df9160e127b087e984b2` 冻结**（暂存区可重放）。
- handoff.md 完成：偏离决定、基线/tree、改动路径、基线迁移、合同、证据索引、重放命令、副作用、剩余范围。

### Phase 7 独立复审与提交落地 — 完成（2026-11-29）
- 独立复审 **PASS**（无 critical/major；3 minor：O-1 并行 lane 未暂存文件、O-2 v2 fatal 退出码 2 补记、O-3 按值导入记录），
  报告 `review-independent.md`；复审者自跑正反例（文件入口与 wheel 输出逐字节相等；错期 exit 2/source_blocked）。
- `git commit` 首次被 Mimosa 门禁拦截（9 个既有 high，均非本卡引入）。经用户授权在主仓检出修复：
  `ff_job_feedback.py` 新增 `_outbound_sidecar()`（RESEARCH_FEEDBACK_OUT 仅接受绝对/无穿越/父目录存在的目标），
  `test_scheduled_refresh_public_e2e.py` 新增 `_task_definition_element()`（解析前拒绝 DOCTYPE/ENTITY）；
  行为保持证据 20 passed（`test_ff_slot_feedback_lookup.py` + `test_scheduled_refresh_public_e2e.py`）。
- 提交落地：**`a5545fe`**（候选，树 == 复审所验 `fb5d640e`）+ **`1816a99`**（计划文档与证据）。
- 定向补强批次：强停/对账/取消/传输 **27 passed** + `test_flush_recovers_unoffered_start_after_hard_stop_without_inventing_outcome` **1 passed**。
- 复扫余留 4 medium + 6 low（均在本卡未触碰文件），不拦截，已向用户披露。

## ROOT 验收分片 · 语义 CatalogPort

- 工区 C:/Temp/s6a/ffa，基线 c14c8a54a1213aedbe0299c8205d8f3a0b7c0750。RED 收据 C:/Temp/s6a/ff-catalog-port-red.xml。应用独立语义入口缺失，来源解释还直接依赖生产适配器。
- Windows 定向 208 通过、38 个 subtests 通过，0 跳过。见 C:/Temp/s6a/ff-catalog-port-exact-win.xml。包括离线语义查询、单次确保与诚实缺口、真实 UTF-8 文件 CLI、v1 物理路径、v2 路由和进程有界传输。真实 CWP 入口读取 1a62edf1d0d89567a5a552709d7027880ea3b857 的独立源码克隆，数据与连接均由测试临时建立。
- 第一轮唯一红项是预设 CWP 夹具路径不存在。用已存在的 Git 对象建立精确克隆后同一项通过。Ruff 与现有公开 mypy 检查通过，临时进程全经已验证无窗私有启动器。

- 干净 wheel 重建、安装并在隔离目录运行。7 个真实命令回环场景通过，已安装 console、python -m module 与旧文件入口的公开结果逐项一致。wheel SHA-256 6F5AE7E2079E049418D93C50A7B804897E67521FF094075213329D9483666FBA。收据 C:/Temp/s6a/ff-catalog-port-wheel.json。

## P3-07A 正式发布

精确源码 `7d70f63cf43bd3f0e266773d04a269d6f9c21c78` 已独立复核并推入远端 main。[PR #6](https://github.com/zhengcb81/filing-fetch/pull/6) 已显示合并，[同版全七项 Windows、Linux 及聚合 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/46285902273)通过。Windows 本机 208 项和 38 个子用例含固定 CWP 真实端口。空目录安装验证三入口在 7 个本机回环场景一致。本次正式同步限于 Git 源码。

后续 P3-07 继续完整 PEP 621 命令、生产 T3 工具归属、诊断代码身份与根包导入边界。原作者工区的并行反馈更改独立保留。

## 2026-11-29 · 安装后的公开入口与既有部署

- 原独立安装先复现两个失效点。wheel 未携带 T3 实际启动的旧文件入口，额外公开命令也未打包。Windows 的 `-I` 子进程用 locale 编码输出帮助，原生作业命令的非 ASCII 语法表示报 UnicodeEncodeError。源码与安装入口现在都走同一 owner，CLI 统一 UTF-8。
- 原生 46 项覆盖七个安装入口、同作业冷读、T3 合同与禁用定时任务的实际子进程。不存在的 T3 收据查询不创建目录。仅使用隔离夹具，不调用供应商。
- `8e23fea` 使短请求按实际安装的源代码和包内逻辑生成指纹。修改包内语义模块时，新请求收据的指纹更新，原回执原字节保留。Windows 定向 101 通过、1 项按原条件跳过。精确 `d56238d` [七项托管作业](https://github.com/zhengcb81/filing-fetch/actions/runs/46289325178)通过。
- 独审核对安装命令时发现可变状态会落到 Python 安装目录。曾从无配置 wheel 实际执行 `ff-job list_jobs` 并得到貌似正常的空列表。统一区分程序文件和业务目录。旧文件入口沿原默认目录。安装入口以 `FILING_FETCH_OWNER_ROOT` 选择既有部署，也保留现有 `--jobs-dir`、`--receipts-dir`、`--config` 的显式优先级；真实读写入口在缺目标时回报缺配置。历史回执仍按原号读取，无安装目录试探，无新增权限签收。最终同版验证和整卡仍开放。
- 独审补验还覆盖安装到名为 scripts 的目录、干净进程解析原计划 XML、只读状态时保留单独调度配置、无效默认值被显式路径覆盖，以及没有作业库时按独立发件目录补投原收据。80 项通过，1 项按原条件跳过。补投后原件字节不变，第二次补投为零。测试未启用、删除或注册任何系统任务。
- 精确 bd79f92 的双平台完整 CI 复现三项既有生命周期失败。目录识别误把历史 scripts 副本当成未绑定安装。更根本的问题是把可选的诊断目录当成了直接请求的许可。修后用 wheel 元数据区分真正安装，保留旧副本默认，取消直接调用额外要求。作业和 T3 的原账本仍由明确目标负责。原三项（投递损坏补送、双发件目录不可写、强停后单次恢复）与安装态直接三表原回执通过。 [此前精确 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/46291342911)
- 三表协议与具体 CWP 传输解耦。新的用例能在禁止加载具体传输、配置读取和旧门面的进程中处理请求与 JSON 合同。作业提交只依赖纯验证。原可执行入口、回执、CWP 业务状态、费用证据与接口语义保留。Windows 原生发布入口、三表、生命周期和静态边界最终组 63 项通过。此前三表与既有作业组合 102 项和 8 个子测试通过。

## 2026-11-29 · 生产依赖显式化

- 从已发布的 90364df 复查 69 个生产脚本。将 38 处运行期才观察到的本仓导入移到显式依赖，作业调用直接进入现有财报组合和用例入口。原文件 CLI、旧消费路径、作业和历史收据协议继续保留。
- 实际生产图原为 0 个循环，调整后仍为 0。现有静态扫描的生产延迟导入归零，删除 26 条确实不再命中的历史基线条目，未增加豁免。
- Windows 精确回归 33 项通过，1 项沿原平台条件跳过。覆盖三条历史投递/强停路径、调度反馈冷读、三表纯端口、拒绝详情及静态扫描。见 C:/Temp/s6a/ff-static-owner-final.xml。远端构建优先使用与测试解释器匹配的依赖 wheel。
- 该分片仍需同版正式 CI。整卡继续核对根包的安装隔离与遗留大文件职责。

## CI 回归复验

首次候选正式 CI 捕获两个因果。Job 切到组合 owner 后，测试还在旧文件门面注入故障。部分按值预绑的调用又使原测试没到达实际传输、发信和回执 owner。显式依赖处改用所属模块的原调用接口，作业和电话会测试移到实际组合端口，保留原断言。Windows 140 项与 8 个子例通过，其中包含原范围解析、同一配置对象、费用、强停和并发补投。收据 C:/Temp/s6a/ff-owner-links-exact.xml。完整双平台 CI 仍需按修复后的准确版本复验。 [首轮失败](https://github.com/zhengcb81/filing-fetch/actions/runs/46295277935)

## 根包启动边界

干净 Python 进程先禁止加载配置、子进程传输、CLI、SQLite 和实际供应商模块。原根包导入就触发 ff_process_transport，语义 CatalogPort 无法独立运行。将根包收敛为合同和协议导入，既有文件门面直接引用各真实 owner，七个 console 命令及历史文件/Python 模块入口保留。配置函数直接使用配置/组合入口，旧临时根包的运行式再导出不再使用。

Windows 135 项和 38 个子例通过，包括真实空目录 wheel，首组一项中文入口用例因缺已知 CWP 夹具失败。用 CI 钉定的 1a62edf1d 夹具复跑时中文入口、同一连接与纯应用测试共 6 项通过。B01 子进程以最小只读端口运行真实 resolve。运行恢复职责拆分和同版正式双平台待验。

## 作业运行与只读恢复

Windows 冷进程先禁止加载整个 JobStore、配置、供应入口和 SQLite。新增恢复用例只需要三种本仓只读功能，由真实查询端口执行。作业运行仍保留原锁和单次执行，通过组合 adapter 注入目录、三表和原语言通话查询；恢复继续使用原作业 ID、期次、未知费用，保留现有 retry/reconcile 的行为。新运行的源码身份包括实际分拆的决策和传输文件，已留存记录不改。

首次定向发现测试仍断言旧配置入参外形，现继续断言同一配置、超时、原请求与原号，经显式恢复才允许调用。最终 Windows 85 项、8 子例、1 个原平台跳过。真实离线 wheel 七公开命令、进程强停按原号冷读、跨进程同键幂等三项通过。更宽初始本机组合超时，不计作通过。见 C:/Temp/s6a/ff-recovery-held-green.xml 和 C:/Temp/s6a/ff-recovery-final-public-selected.xml。同版正式 CI 与独审待办。

三表同一纯端口补测时间预算。旧验证允许 NaN、无穷及不能转换为计时器表示的整数进入源 adapter。现按有效的正有限时间校验，不改变正常费用/大小契约。扩展类型检查也明确作业事件和失败记录的可选结构。最终定向 94 项、8 子例、1 原平台跳过。C:/Temp/s6a/ff-finite-budget-and-recovery-green.xml。

独审确认旧 package-root 运行动作属于已公开名称。保留精确名称映射，只有显式访问一个旧运行接口才交给其实际 owner，业务和纯包结构均不调用兼容路径。冷进程 B01 仍拒绝加载宿主。同对象兼容、七命令真实 wheel、正常读取一次配置和安全恢复共 9 项通过。C:/Temp/s6a/ff-api-recovery-final-wire.xml。

## 原生反馈包所有权

从原 CLI 真发布出的原生包作 RED，独立进程以前无法不加载 CLI/作业和传输模块而读回。反馈包的文件解析、原子写、已有 ready 标记、详情匹配及侧路写归同一明确 owner。CLI 仍决定警告和回退顺序。保留原行、原阶段、重试名称及可选详情策略，历史回执原字节未动。早期短命令与三表 receipt 的实现指纹包含新持久层实际字节。

定向 12 条真实故障路径通过，另 3 条安装、并发补投与原范围指纹通过。C:/Temp/s6a/ff-native-packet-owner-red.xml、ff-packet-owner-green.xml、ff-packet-installed-final.xml。此片独立等待审查与正式 CI。


### Local catalog before optional ET launch

On the exact isolated candidate the four public operation, transcript launch, transport and budget suites passed 129/129 on Windows, including two new real subprocess cases. Existing mutable configuration fields retain their original owner and continue to reach only the launched ET child. No provider or network was invoked outside offline fixtures. Native feedback packet storage is separately isolated in c94a5f9. Both slices still require exact independent scope review and hosted release checks.


### 定时运行边界候选

真实冷进程 RED 已留档。定时运行和 F4 原时槽合计 33 项通过。Windows 使用隐藏原生控制台单跑旧预览通过。首组 CLI 并发曾返回 schedule_state_unavailable，原生定向在指定隔离回告目录后通过。首次故障缺可绑定堆栈，保留记录。当前仍待独审、wheel 和正式 CI。


### ET 进程职责分层

定时端口 90708d8 已发布到远端 main，同版七项、独审和空目录命令通过。下一片将 ET 的受限子进程、凭据检测及标准用量输出和 CWP 查询入库分开。原公开组合 136 项通过，指纹修订和定时复验 53 项通过。旧时槽记录仍按原号恢复，新时槽的真实源码哈希已经从空目录验证。独审和精确 CI 七项已通过，远端 main 198dfa5。见 https://github.com/zhengcb81/filing-fetch/actions/runs/46309883474。

### CWP 旧根目录兼容边界

正式 PR #13 第一版暴露两类已证实回归。旧配置调用方仍消费 Path，强行返回 WikiConnection 破坏配置医生和兼容入口。对已安装的 CWP 使用 Python 隔离模式会静默切到另一个系统安装，独审通过用户级安装原生子进程复现。公司目录下的旧平铺 checkout 同样是已用的公开接线。

新版只在子进程适配器区分 checkout 和数据根，保留原 Path API、显式公开命令与数据根的配置解释器环境。checkout 只在所选源码位置启动，数据根保留用户 site，且只作为工作目录而不从那里隐式导入代码。原路径句柄仍以数据根验证。新增原生测试覆盖两种来源。旧三表、公开拒绝、配置医生、冷读、用户 site 合计 70 项过，见 ff-file-config-owner-process-compatibility.xml。本轮两次后续洁净安装和更宽三市场组合的宿主运行器超时，没有新的准确收据，现冻结本地候选。恢复后按同一源码送正式 PR，再核对独审、双平台与洁净安装。

### 进程请求完成与冷读（2026-11-30）

从 74f3aae 建立 C:/Temp/s6a/ff-prt。真实断管复现五项红，三个合法提前拒绝对照保持通过。收据 C:/Temp/s6a/ff-process-request-completion-red.xml，SHA-256 2808C62D9F4D22779AA69ED86568A7CC8280497AC635D42D1A5555EF54252F20。

Windows 隔离组合 116 项通过，覆盖 stdout 和 stderr 额度、DB 查询、本地准备、三表协议和基本回执。收据 C:/Temp/s6a/ff-process-request-completion-green.xml，SHA-256 7280794B29EDD97F3D61758CA1B956AAE1CF274D99B3653EEFB4D3BF7FEAEF9B。独立运行最终新增回归 10 项，直接读取原三表 run 和 attempt，真实管道异常保留到冷回执，合法拒绝保留已知用量。收据 C:/Temp/s6a/ff-process-request-completion-cold.xml，SHA-256 15E998F1A96A3C936D70AF7FEF4710F757841651AD5E57FAE8DA6F436D90D42C。另运行进程树、共享期限和跨进程恢复 48 项。收据 C:/Temp/s6a/ff-process-request-completion-lifetime.xml，SHA-256 8154AE355A488FE0CA0553C14E1D482DCF283B438454008624FEDECB00DA69E3。

所有原生执行使用核验无窗宿主、独立合成资料与回执目录。Ruff 和 mypy 公共合同通过。未运行真实采集、产生付款或部署。候选待 ROOT 检查同版本并送双平台 CI。

### 2026-11-30　总控补验提前断管

独审复现两种未收全请求的非法拒绝，分别缺 schema_version 和 matches。原查询错误没有保留 ChildFailed 的原生管道原因。将解码、schema 与拒绝载荷的校验统一在原因绑定范围中，既有拒绝分类与退出码保持。两个原生红例见 C:/Temp/s6a/fr1130.xml，最终真实子进程、三表冷读和本地查询组合 66 项绿，见 C:/Temp/s6a/ffd1130.xml。

### 2026-11-30　定时刷新宿主边界和时槽故障持久化

基线 `f1ed9e8d6658ee28c1d3fdd810d02867080cf348`。隔离工区 `C:/Temp/s6a/ff-own`。独立进程在首次回告时强停，原时槽没有保留真实原因。纯调度也无法去除宿主依赖。两条原生 RED 见 `C:/Temp/s6a/ff-scheduler-owner-red.xml`。

本切面保持定时状态、旧时槽及 F4 导出合同。调度只使用端口，异常和业务进度一并落盘后尝试发送。Windows 定向 `C:/Temp/s6a/ff-scheduler-owner-green.xml` 先通过 42 项，包括本机强停、F4 冷读、期限、同号和原费用口径；收口验证由对应的本地测试收据与独审另记。


同版正式基线 [`f1ed9e8` 的 GitHub CI](https://github.com/zhengcb81/filing-fetch/actions/runs/46496054565) 已通过。本轮初验另有 architecture、日志与历史标签 64 项、洁净 wheel 与旧公开任务入口 11 项均过，见 `C:/Temp/s6a/ff-scheduler-owner-contract.xml` 和 `C:/Temp/s6a/ff-scheduler-owner-release.xml`。将 mypy 从两个常规入口扩到实际调度和 CLI 后，修正配置正数、来源范围及固定公司列表三处类型收窄，六文件组合通过，既有输入与拒绝规则保持。见 `C:/Temp/s6a/ff-scheduler-owner-type.runner.json`。

### 2026-11-30　定时阅读分层和已付摘要同号查回

独立工区 `C:/Temp/s6a/ff-read` 从 `30f03209b85e5f77c314b57fd273616e5d0c235f` 开工。真实调度状态和离线作者返回的已付费摘要收据复现旧流程在跨时槽时只在原时槽查过一次状态，新的时槽直接再次触发旧执行入口。回归收据 `C:/Temp/s6a/ff-refresh-reading-owner-red.xml`。

调度协调文件减到约 420 行。读状态、恢复原阅读组和预算分配由独立读阶段完成，调度仍负责发现和采集，本时槽的持久状态与费用由共享进度层处理。只依赖状态查询和状态检查点的阶段测试可单独运行。原发布入口和存量时槽保留。Windows 54 项定向与 3 项新增定向用例通过，见 `C:/Temp/s6a/ff-refresh-reading-owner-green.xml` 和 `C:/Temp/s6a/ff-refresh-reading-owner-bounds.xml`。阅读和调度五份实际源码的 mypy 与 Ruff 通过。零外部调用或费用，待 ROOT 独审和正式 CI。

### 2026-11-30　独审发现同号换账本可多付一次

独立工区 `C:/Temp/s6a/ff-rpin` 从 `f1e3cc684edc2edbe589f16186b60dbb6b4577c8` 开工。实际 CWP 状态协议不返回稳定 AUTO 账本身份，FF 的相同启动配置不能证明账本未换。第二账本缺失时，旧 FF 实际派发普通 read，见 `C:/Temp/s6a/ff-read-owner-pin-red.xml`。CWP 真入口隔离双账本的独立复现见 `C:/Temp/s6a/ff-cwp-ordinary-summary-owner-repoint-44ad84b.xml`。

实现保留当前目录中新文档的第一次阅读，未被允许执行的冻结组用原有公开状态，真正可能已入场的旧组只通过已配置的 CWP 精确原账本查回续跑。任何有名拒绝不冒充原费用。账本标记和原编号在强停、超时、时槽及配置切换下不改写。FF 不读取 CWP 底层文件。CWP 新公共能力由其 owner 在单独工区改造，组合验收及版本由总控协调。

Windows 定向组合 60 项通过，见 C:/Temp/s6a/ff-read-owner-pin-green.xml。含同一 FF 启动配置后的两账本、已配置/未配置恢复口、拒绝零费用不覆盖旧支出、新工作和强停跨 scope。五份实际 owner 文件的 mypy 和 Ruff 通过。

独立根碰撞 RED 见 C:/Temp/s6a/ff-read-identity-red.xml。改造后 Windows 61 项通过，C:/Temp/s6a/ff-read-identity-green.xml。含同钟、同来源双原始组各自查回、未知金额跨新账本、原状态暂不可用时的旧号保持和既有公开入口。

### P3-07 · 电话会复用和采集切面

- RED 4 项失败。真实 CWP 固定发布源上的重复 ET 调用与三种短路径都可复现。
- 本机 266 项通过。覆盖原文和发布日校验、ET 超时/限额、导入失败时费用回执、协议兼容和包职责。
- 固定 CWP 公开端口与隔离 ET 进程的四个样本通过。原件已有与日期未知均零下载；显式 FMP 仍按 provider 约束；同一实例只产生一次 ET 调用，之后回查同一来源。未使用外部 API。
- 洁净 wheel 安装后，七种现有公开命令、历史模块入口和回告冷读测试通过。
- 根目录电话会适配器为 451 非空行，查询范围和来源投影归入包内纯域。集成前余下两个超过 500 非空行的根模块为 `filing_contracts.py`（619）与 `ff_job_feedback.py`（559，ROOT 正在单独处理冷读归属）。完整 Phase 3 还须组合独审与并线。

## Phase 3 owner integration

- The released scheduler 30f0320 passed all seven hosted jobs. The source integration combines original scheduled receipt and usage, one scoped transcript miss, pure filing validation, optional companion ports and the bounded catalog process owner. The composed Windows 35-case contract and installed seven-command wheel passed. One broader local group exceeded wall time and was replaced by targeted runtime evidence and the hosted full suite.
- The actual CWP 3c171499 process answers resume-only against two independent native ledgers. The original response was lost, a later different ledger did not launch a model call, and the original ledger resolved its same ID, receipt and usage. The local model fixture observed one POST for the original dispatch. No vendor call, charge or original filing mutation occurred.
- Current package and file CLIs retain public contracts. Job diagnostics record installed owner source hashes. Independent review checked true resume-only and compatible legacy wire. Remaining whole-card work covers legacy private aliases, the lasting store/execution seam and final boundary exit. Full production T3 handoff belongs to its own phase.
- [Composed runtime](C:/Temp/s6a/ffphase3-af0477-contract.xml) · [Original CWP process](C:/Temp/s6a/ffphase3-original.xml) · [Wheel](C:/Temp/s6a/ffphase3-wheel.xml)

- First hosted combination found an obsolete test patch target and contention in a real repeated Windows tick. The exact former config snapshot assertion now traces the real composition constructor. Actual Windows file sharing causes PermissionError when the otherwise valid state is read during publication; a native file-handle RED reproduced the public unavailability. The shared atomic record reader retries only that sharing class, preserving the original complete state and error out on persistent denial. Sixteen local cases including the original concurrent three-market tick and lookup pass, with exactly one read per source.
- [Hosted first run](https://github.com/zhengcb81/filing-fetch/actions/runs/46518772322) · [Actual Windows RED](C:/Temp/s6a/ff-scheduled-sharing-red.xml) · [Combined native recheck](C:/Temp/s6a/ff-scheduled-sharing-green.xml)

### P3-07 同一目录重试策略和最终验收复核

从 `4a11d15` 的实际边界出发，替换一处纯策略时，原实现仍有两个独立判断告诉调用者可以重试。RED 2 项。自动重试、公开诊断和异常属性现共用一处判定。请求诊断与上游用量分开。现有 Python 和命令入口保留，新增文件纳入轮包及作业、直接调用的运行指纹。定向 139 项通过。Windows 收据 `C:/Temp/s6a/ff-cr-red.xml` 和 `C:/Temp/s6a/ff-cr-green.xml`。整卡未关闭，见[六项验收地图](review-phase3-exit.md)。

### 作业冷读保留旧格式的原用量

旧 `acquisition-failure/1` 以 `acquisition_usage.cost_usd` 记录原金额。短请求已有正确投影，durable 作业却读取顶层字段。复现的输入原金额 `0.35`，原输出为 `[null, "unknown"]`。用一个纯读取函数统一两处处理。现代 observation 明确未知保持未知，旧不完整用量仍是下界。原已落盘而没有原金额的历史回执保持其真实状态，不做猜测或重跑。

四个本地受控案例通过，分别对比短请求回告、作业原状态和正式冷读。冷读按原 occurrence 查回，原文件逐字节不变，新的供应商请求、下载与成本为零。RED `C:/Temp/s6a/ff-us-red-projection.json`，GREEN `C:/Temp/s6a/ff-us-green.xml` SHA-256 `b880cf21a0042e0ebef09d402deb0e23e52849fd2655e420012bfd550a8ced23`。仍待同版正式组合 CI。
## 2026-12-01 请求准备与结果解释

短请求合并重复准备，使用同一绝对期限。CWP 公开结果只解释一次；独审的畸形枚举和小数计数已修。Windows 测试回滚整幅环境丢失 Git 空配置的串扰已在最小两例中重现并修复。组合及安装结论见 [本节点回归](review-single-request-ownership.md)。外派回馈为单独工区，当前候选不触碰其文件。等待正式 CI 与合成验收。

## 2026-12-02　P3-07C 接收

原作业结果投影失败的 [#22](https://github.com/zhengcb81/filing-fetch/pull/22) 精确源码 `96ba14da` 通过 Windows、Ubuntu 各三个分片及聚合，合入 main `70fed2be`。运行回馈作者交接和总控补验在 [P3-07C](../s6-p3-07-feedback-publication-owner/handoff.md)。P3-R07 的全仓业务门禁清理、Phase 1/2 补验和 P3-07 其余架构出口继续分别记录。


P3-07C 已由 [#23](https://github.com/zhengcb81/filing-fetch/pull/23) 合入主线 `f939ff55`。最终候选 `cf0724e1` 的 Windows 和 Ubuntu 三分片及覆盖率七项均通过。回馈投递、原诊断、正式 wheel 及证据归属的同版独审和恢复记录见[子卡进度](../s6-p3-07-feedback-publication-owner/progress.md)。整卡其余边界、Phase 1/2 补验及 P3-R07 分别按所属计划推进。

## 2026-12-02 FF-G02 候选文档诊断

FF 可读回所有可用候选，保留原业务状态。新增源端文种、身份或核心摘要的错误仍按原边界处理。独审后由 [PR #24](https://github.com/zhengcb81/filing-fetch/pull/24) 并入 `main@7156288246a97504963ffe3d250a04ada6250430`，见[正式验收](review/p3-r07/ff-g02/root-acceptance.md)。

## CWP 本地预算观察

[PR #25](https://github.com/zhengcb81/filing-fetch/pull/25) 已并入 `6f58bde`。冻结源码 `6f3e8fa` 本仓 79 项、独立 87 项，正常推送 11 项及 [双平台与覆盖 CI 7/7](https://github.com/zhengcb81/filing-fetch/actions/runs/47024240241) 通过。RF、CWP 的版本和组合验收由总控台账维护。

## 2026-12-03 · FF-G03 来源与旧许可

同一公开请求在旧版有三项误判。指定免费电话会会被拒，通过配置选择它仍会读取 FMP 密钥，错误来源的上游返回也无法得到真实调用数。两代财报接口另有七项可重现的误拒，原因是本地已有的原件仍被要求验证历史许可。总控用独立工区和可计数的传输替身复现。

新版本在新采集前选择来源，原件检索沿用查询自身的来源范围。子进程凭据与实际源一致，入库使用生产者真实归属，并区分 HTML 的披露日与 FMP 的会议日。旧版明确指定的下载范围及资源上限继续用于实际采集，现代请求的作业身份、读取、费用取自当前请求。正式 ET 发布去掉旧布尔字段之后，总控再移除兼容写入并在实际 CWP 原件接口验收。已发现 ET 主体摘录与 CWP 整页摘要的范围不一致，由 CWP 所属工区复验。独立审查、托管 CI 与跨仓发布分开记录。 同一候选的 253 项定向回归通过（25.54 秒），包括旧收据跨进程复提得到原作业号。

首轮托管 CI 证明旧版绑定的操作总预算和绑定自身的真实上限各由一层决定。已去除重复收紧，保留 CWP 的目标约束。计划检查失败缘于新增日志标题占用了历史共享命令前缀，已修正位置，34 份计划通过原验证。独审另在真实进程接口复现 3 个故障。其他作业/来源的错误响应不能发起重试，无法绑定的旧错误仍可留下具体诊断；独立计量若已观察 HTTP 请求，不可依据“供应商关闭”字样报零。当前候选 271 项相关回归通过（51.92 秒），涵盖原失败和保留真实限额及错误诊断的对照。

## 旧版原件、限额与查询结果的公开复验（2026-12-03）

独立红例在候选 `3716268` 的同一 CWP 原件上得到 6 项失败、2 项原有阳性，JUnit 为 `C:/Temp/s6a/ffgph0li7wp/legacy-red.xml`。另一次查新实测在两个截止日收到 CWP 的外层 missing 与本地阻断，传统格式却交付了上年原件。新增的两格式查新回归修复前为 1 红、1 绿，JUnit 为 `C:/Temp/s6a/ffgsf4px2k_/latest-contradiction-red.xml`。

固定 CWP `1a62edf1d0d89567a5a552709d7027880ea3b857` 重新打开原件，SHA-256 为 `1badfe897596187aef9f4aa3b36408e621143b2d0f8ca6d252dd89bbefd72065`。1.1 与 1.2 的两种输出取得相同文件。实际缺件时 CWP 只允许匹配的 provider 和 accession，512 字节的有效上限拒绝第 513 字节。旧上限 16384 而当前上限 8192 时，第 8193 字节被拒。独立进程以同键重提和重跑 succeeded 作业后执行数仍为 1，真实预算改变会报键冲突。原件字节、mtime 一致，外网与实付均为零。验收记录 `C:/Temp/s6a/fgrd_l5v2e_/ff-scope-acceptance.json`，SHA-256 为 `16e0141afbbd0ec8ba5c8ed9782504e542d6346ddf3815b2af8916c14a951c2d`。

2030-12-31 的旧年报对照在两种公开入口都得到 `source_blocked`，均保留 `local_metadata_incomplete` 与供应商未启动的实际观测。红票为 `C:/Temp/s6a/fgr_ubyvr3u/ff-scope-latest-result.json`，绿票为同目录的 `ff-scope-latest-green.json`。

最终同版 126 项定向测试通过（204.76 秒），包含两种输出、真实精确原件与真正缺件、旧格式、混合预算、CWP 的查新拒绝、现代请求、跨进程作业、历史 CI 的范围参数用例和 AT 静态基线。JUnit 为 `C:/Temp/s6a/ffgm9tf6le_/ff-final-scope-and-owner.xml`，SHA-256 为 `d42b3dfa46a6f733b10fee4fdfa6caa91ca6f0b4b0b5a43a9e7f073a705ac43d`。全仓 Ruff、公开类型及 34 份计划检查通过。独立复核、托管 CI 和正式分支由 ROOT 接收。

托管运行 `47193715969` 的 Linux 两个分片均只在同一原生查新用例失败。该用例要求所有主机复现 Windows 的本地准备阻断，未对照本机 CWP 的真实结果。新增确定性矛盾回归保留外层 missing、内层旧原件这一红例；原生测试在真实调用中比对 CWP 缺口计划、明确阻断或新 accession 与原件摘要，同时核对调用次数、下载数与 512 字节/零美元上限。新用例在 Windows 的两种格式均保留原生阻断，5 项定向测试通过，JUnit 为 `C:/Temp/s6a/ffgqt2kxicx/ff-both-hosts-native.xml`。Linux 的真实回执随 CI 打印为 `FF latest owner observation`。

## FF 原件复用与来源路由正式发布（2026-12-03）

[FF #27](https://github.com/zhengcb81/filing-fetch/pull/27) 已并入 `main`，合并提交为 `f271fb4363620d301bd3fb94b661ae2069fe291e`。候选 `78216ff06d11cd923fd2b2b4122cda1b9fb7f663` 与合并提交的树均为 `1720846a087589d48971e3d0c265bf1a837b9e47`。Linux 2,137 项、Windows 2,154 项通过，六个执行分片与跨分片覆盖检查共 7 项全绿。两个平台的真实查新回执见本包 findings。[正式 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/47195823389)

ET 同期交付仍待切换。FF 正式适配器目前对已选定的采集请求保留旧 ET 接收的 `download_authorized` 字段。待 ET 的正式入口移除该要求后，总控用正式 FF、ET、CWP 做一次组合验收，核对显式来源（含 `motley_fool`）、本地原件复用、真正缺件时的费用和下载次数，以及 CWP 来源归属和原件哈希回读。该项保留在现有 ET/FF/CWP 分组。
