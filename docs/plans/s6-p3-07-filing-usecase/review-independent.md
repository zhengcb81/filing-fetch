# P3-07A 独立复审报告（review-independent）

- 复审人：独立复审 agent（与施工者无关，未复用施工方任何验证进程）
- 日期：2026-11-29
- 对象：候选 tree `fb5d640ea7afa4253306df9160e127b087e984b2`（基线 `a2c2fc5` + 本卡改动）
- 工区：`C:/Temp/s6a/ff37` · 分支 `codex/s6-p3-07-filing-usecase`
- 结论：**PASS**（无 critical / major 问题；3 条 minor 观察见 §8）

---

## 0. 冻结一致性核对

命令与输出：

```
$ cd /c/Temp/s6a/ff37 && git write-tree
fb5d640ea7afa4253306df9160e127b087e984b2
```

与候选冻结 tree 一致。**注意**：复审期间工作区除未跟踪 `docs/plans/` 外，另发现两个
**未暂存**改动：`scripts/ff_job_feedback.py`、`tests/test_ff_job_feedback_lookup.py`
（属并行 feedback-routing lane 的既有 high 修复，见 handoff §0/§8）。它们只存在于
工作树、不在索引内，`git write-tree`（索引树）仍精确等于候选 tree。经 grep 核实
`ff_job_feedback` 仅被 `ff_refresh_runner.py` / `ff_scheduled_refresh.py` 导入，
本复审运行的全部测试与场景（fetch_filing / filing_fetch / ff_short_feedback 路径）
均未执行该文件，复审证据不受污染。见 §8 观察 O-1。

---

## 1. 真实调用图（必查项 1）— PASS

**静态核对**（基于候选源码）：

- 转发面 `scripts/fetch_filing.py`（160 行）：从 `filing_fetch` 包导入全部 101 个名字，
  另从 `filing_fetch.adapters.transport` / `filing_fetch.domain.operations` 转发常量与异常类。
- 包内调用链：`filing_fetch.cli.short_filing.main` → `resolve_filing`
  （`usecases/resolve.py`）→ `identify_company`（同文件）→
  `WikiCatalogAdapter.run_json_retry`（`adapters/catalog.py:109`）→
  `transport._run_company_wiki_json_retry`（`adapters/transport.py:198`）→
  `_run_bounded_json`（= `ff_process_transport.run_bounded_json`，transport.py:25）→
  domain 解释（`domain/*`）。source_query 路线：`_source_query_candidate` →
  `WikiCatalogAdapter.source_query`（catalog.py:121，同样只经 `transport._run_bounded_json`，
  catalog.py:143）。
- **无绕过 adapter 的 spawn 路径**：`grep -rn "subprocess|Popen|create_subprocess|os.system|os.spawn|start_new_session"`
  在 `scripts/filing_fetch/**` 零命中；包内唯一的进程启动点是
  `ff_process_transport.run_bounded_json` 的两个调用位（transport.py:77、catalog.py:143）。
  companion 阶段（usecases/complete.py）委托给仓库级 `transcript_tool_transport`
  （与基线相同，不属于包）。

**运行时同一性核对**（新进程，脚本存于 `C:/Temp/s6a/p307a-review/api_identity.py`）：

```
__all__ identity check: 7 names, failures=[]
  resolve_filing: id_same=True module=filing_fetch.usecases.resolve
  complete_filing_v2: id_same=True module=filing_fetch.usecases.complete
  identify_company: id_same=True module=filing_fetch.usecases.resolve
  filing_operation_deadline: id_same=True module=filing_fetch.domain.deadlines
  main: id_same=True module=filing_fetch.cli.short_filing
  load_company_wiki_root: id_same=True module=filing_fetch.adapters.catalog
underscore forwarding failures: []
  seam _run_bounded_json / _run_company_wiki_json_retry / _run_company_wiki_json /
  _classify_wiki_error / _run_source_query / _run_legacy_filing_command /
  _validate_company_wiki_root: 全部 same=True
```

转发器上每个公开名与包内对象 `is` 同一，`__module__` 均指向包内定义模块。

---

## 2. 存储/传输所有权（必查项 2）— PASS

- **不 import company_wiki**：对 `scripts/filing_fetch/**/*.py`（19 文件）grep
  `import company_wiki|from company_wiki|sqlite3|catalog.sqlite` →
  `OWNERSHIP-VIOLATIONS: []`（含 `-I` 纯净解释器复核）。
- **不查 SQLite / 不含部署位置知识**：包内命令一律由
  `ff_company_wiki_connection` 的连接对象构建（`command_for(root,...)` /
  `acquisition_arguments(root)` / `connection_cwd` / `connection_environment`），
  唯一使用位在 adapter（catalog.py、transport.py）与 domain/resolutions.py 的
  `connection_cwd(root)`（legacy handle 的根策略 fence 参数，与基线 L101 同位同义）。
- **物理路径外泄读取（ff_pathless_payload 使用点）**：恰 2 处，均与基线一致——
  `domain/operations.py:220`（`_validated_operation` 对 producer payload 的
  `contains_physical_field` 泄漏检查，`acquisition_failure` 键除外）与
  `adapters/catalog.py:291`（`prepare_existing_local_source(physical_fields=...)`）。
- 身份/范围/原字节/hash 所有权：FF 只解释 CWP 已发布的 identity payload
  （domain/identity.py 校验 verified+active+market∈{CN,HK,US}、issuer_link 形状），
  存储完全留在 CWP 侧；`_source_query_candidate` docstring 与实现一致——
  "No source bytes or root paths cross this boundary"。

---

## 3. 旧公开入口兼容（必查项 3）— PASS

- **ff_job_runner / ff_transcript_entrypoint 延迟导入名字**：
  `ff_job_runner.py:239,613`（`resolve_filing, complete_filing_v2, filing_operation_deadline`）、
  `ff_transcript_entrypoint.py:15`（`DEFAULT_COMPANY_WIKI_CONFIG, filing_operation_deadline,
  identify_company, load_company_wiki_root`）。新解释器实测：
  `import ff_job_runner, ff_transcript_entrypoint` + 全部六个名字 `from fetch_filing import ...`
  → `lazy-import names OK`，`resolve_filing.__module__ == filing_fetch.usecases.resolve`、
  `main.__module__ == filing_fetch.cli.short_filing`。
- **`scripts/fetch_filing.py --help` 直接运行**（工区外 cwd）→ 正常打印完整 usage，
  prog=`filing-fetch`，参数与基线一致（含三个 inert 兼容参数）。
  注：`python -I scripts/fetch_filing.py` 会因 `-I` 不把脚本目录加入 sys.path 而报
  `ModuleNotFoundError: filing_contracts`——这是隔离模式的语义而非本卡回归
  （基线单体同样依赖平铺同层模块），生产/测试入口均不带 `-I` 跑文件 CLI。

---

## 4. 冷读（必查项 4）— PASS

方法：不采信施工方"逐字搬迁"声称，自建 AST 全量对比脚本
（`C:/Temp/s6a/p307a-review/ast_compare.py` / `ast_classify.py`），把基线
`a2c2fc5:scripts/fetch_filing.py` 的 38 个相关函数逐一与包内版本比对。

结果：
- **18 个函数 AST 完全一致**（与施工方声称的 18 相符）：`_limit_arguments`、
  `_command_arguments`、`_identity_arguments`、`_source_query_request`、
  `_has_acquisition_identity`、`_use_source_query`、`_download_intent`、
  `_resolved_company_identity`、`_resolved_source_identity`、`_same_issuer_identity`、
  `_candidate_company_identity`、`_local_preparation_observation_from_operation`、
  `_source_candidate`、`_resolution_trace`、`_handle_from_resolution`、
  `_normalize_stats`、`_record_download_events`、`complete_filing_v2`、
  `_raise_operation_business_failure`、`load_company_wiki_root`、
  `_validate_company_wiki_root`。
- 其余 20 个的差异**全部落在三类已接受改写**：`ff_provider_cause.X` → 按名导入；
  `time.X` → `_clock.time.X`；模块级调用 → port/adapter 方法
  （`_run_source_query`/`_run_legacy_filing_command` 成为 catalog.py 的兼容包装，
  真身移入 `WikiCatalogAdapter.source_query` / `.legacy_operation`，真身与基线逐行一致）。
- `main` 单独文本 diff（`baseline_main.txt` vs `package_main.txt`）：除
  `time.monotonic()` → `_clock.time.monotonic()` 与
  `ff_provider_cause.validated_request_diagnostic` → 按名导入外逐字相同。

**任务点名的四处**（均确认与基线行为一致）：
- `_download_intent` v2 矛盾检测（requests.py:156-173）：AST 与基线一致——
  非 v2 直接 `bool(explicit)`；v2 以 `filing_intent=="fetch_if_missing"` 为权威，
  explicit 与之矛盾时抛 `request_error`。
- `_use_source_query` 路由条件（requests.py:148-153）：AST 一致——
  `source_ref_v2 and not allow_download and mode != "latest_as_of"`，布尔型检查保留。
- `resolve_filing` normalized_request 构造（resolve.py:340-364）：与基线 L1547-1568
  逐行一致——剔除 5 个组合键、`entity/market` 用 source_identity 回填、
  security_id/issuer_link_id/identity_scope 仅从 CWP 已验证身份重算。
- `_resolve_source_ref_v2` gap 分支（resolve.py:183-200）：与基线 L1320-1345 一致——
  status != gap 走 `_pathless_operation_handle`；gap 走 `_pathless_operation_gap` 且
  `stats["downloads"] = 0`，绝不二次下载。

其他冷读确认：`SKILL_ROOT`（_host.py parents[2]）与基线（fetch_filing.py parents[1]）
同指仓库根；`_QUERY_REQUEST_FIELDS`、退避常量、`_SOURCE_OPERATION_FIELDS` 等常量与
基线逐字一致；`cli/__init__.py` 的 `console_main` 在模块顶层导入 `cli_exit`
（施工方声称的"函数内导入 cli_exit 已改掉"属实）。

未发现逻辑错误或与单体行为不一致处。

---

## 5. 正反例复验（工区外新进程，复审人自跑）— PASS

环境：`COMPANY_WIKI_REPO=C:/Temp/s6a/ff37-cwp`（钉定 CWP `1a62edf1d0d89567a5a552709d7027880ea3b857`，
`git rev-parse HEAD` 实测一致）。自建 runner（`C:/Temp/s6a/p307a-review/run_scenarios.py`），
IsolatedWiki 仅用于种子/扫描，被测 CLI 一律以独立子进程启动；每次场景使用全新
临时 wiki 根。请求取自 `evidence/capture_entry_contracts.py` 的冻结场景定义
（v2_reuse_cn = 宁德时代 CN annual_report exact FY2024 as_of 2026-07-31 reuse_only）。

| # | 场景 | 入口 | 结果 | 判定 |
|---|---|---|---|---|
| 1 | v2_reuse_cn 正例 | 旧文件入口 `python scripts/fetch_filing.py` | exit 0，`status=source_candidate`，`filing.source_ref` 存在，`download_events=0`，`downloads=0`，`calls=2`，`resolution_outcome=reused_existing` | PASS |
| 2 | v2_reuse_cn 正例 | wheel 控制台 `/c/Temp/s6a/ff37-venv-cwp/Scripts/filing-fetch.exe` | exit 0，同上；**与 #1 的 stdout JSON 完全相等** | PASS |
| 3 | v2_scope_mismatch_year 反例（fiscal_year 1999） | 旧文件入口 | exit 2，`status=source_blocked`，`filing` 无 `source_ref`，`downloads=0` | PASS |
| 4 | 同正例 | 干净 venv wheel `/c/Temp/s6a/ff37-venv/Scripts/filing-fetch.exe` | `status=fatal`（"company-wiki identify exited 1"，stage=identify），零下载 | 符合 handoff §5 部署约束 |

对 #4 的补充核对：exit code 为 **2** 且 `status=fatal`，与冻结证据
`evidence/entry-contracts-wheel-console-bare-venv/v2_reuse_cn.json` 逐字段一致
（exit 2 / fatal / 同 reason / 同 upstream_cause）。这符合 findings.md 公开合同的
退出码表："v2 错误一律 2（非 FilingFetchError 意外→1）"，fatal 语义体现在
envelope status 而非退出码——非缺陷（见 §8 观察 O-2）。

---

## 6. 测试复跑（统一环境）— PASS

```
COMPANY_WIKI_REPO=C:/Temp/s6a/ff37-cwp PYTHONPYCACHEPREFIX=C:/Temp/s6a/ff37-pyc \
PYTHONDONTWRITEBYTECODE=1 /c/Miniconda/python -m pytest
```

| 测试文件 | 结果 |
|---|---|
| `tests/test_fetch_filing.py`（全量） | **117 passed, 38 subtests passed** in 24.54s（与 handoff 基线一致） |
| `tests/test_ff_v2_contract.py` | **12 passed** in 1.53s |
| 附加（卡点名）：`tests/test_ff_job_cross_process.py` + `tests/test_du11_transcript_reuse_e2e.py` + `tests/test_p5_process_transport.py` | **31 passed** in 313.62s |

---

## 7. seam 迁移复核（findings.md 映射表抽 4 条）— PASS

逐条在测试源码确认"补丁目标是调用时读取该名字的模块"，并核对包内读取位：

1. **`fetch_filing.resolve_filing` → `filing_fetch.cli.short_filing.resolve_filing`**。
   读取者：`main()`（short_filing.py:160，模块全局调用时查找）。测试：
   `test_ff_v2_contract.py:143` `monkeypatch.setattr(short_filing, "resolve_filing", ...)`、
   `test_fetch_filing.py:992/1063/1896` `patch("filing_fetch.cli.short_filing.resolve_filing")`。
   同时 `fetch_filing.resolve_filing` 有意保留在转发器上供 ff_job 引擎的
   调用时 `from fetch_filing import resolve_filing` 使用（test_ff_job_facade.py 仍 patch
   `fetch_filing.resolve_filing`，与 findings.md"有意保留"清单一致）。
2. **`fetch_filing._resolve_v2_companion` → `filing_fetch.usecases.complete._resolve_v2_companion`**。
   读取者：`complete_filing_v2`（complete.py:85，模块全局）。测试：
   `test_ff_v2_contract.py:144/199` `monkeypatch.setattr(ff_complete, "_resolve_v2_companion", ...)`。
3. **`fetch_filing._run_bounded_json` → `filing_fetch.adapters.transport._run_bounded_json`**。
   读取者：transport.py:77（模块全局）与 catalog.py:143/290（`transport._run_bounded_json`
   经模块引用调用时读取）。测试：`test_fetch_filing.py:461/572/937/1149/1441/1453/1631/1940`、
   `test_source_ref_v2_db_query.py:339/643` 均 patch
   `filing_fetch.adapters.transport._run_bounded_json`。
4. **`patch_filing_clock` → `filing_fetch._clock.time`**（tests/support/__init__.py:38-44）。
   读取者：deadlines.py:21、transport.py:224/280、short_filing.py:153、catalog.py:126
   全部经 `filing_fetch._clock.time` 属性调用时读取；`_clock.time` 即 stdlib time
   模块对象（`import time; __all__=["time"]`），与基线 `fetch_filing.time` 同语义。

附加确认：`test_scripts_never_import_a_sibling_implementation` 的扩展
（test_public_operation_isolation.py:794-798，`SCRIPTS.glob("*.py")` +
`(SCRIPTS/"filing_fetch").rglob("*.py")`）只是把同一边界规则覆盖到包，规则本体未变；
`test_s6_p2_runtime_observability.py` 的 `OWNER_ENTRY_FILE = {"fetch_filing": "short_filing.py"}`
保持"诊断栈帧含实现入口文件"同一条规则在新入口上检验。

---

## 8. 发现的问题

### Critical
无。

### Major
无。

### Minor / 观察（不阻塞，无需本卡修复）

- **O-1 工作区存在并行 lane 的未暂存改动**：`scripts/ff_job_feedback.py`、
  `tests/test_ff_job_feedback_lookup.py`（feedback-routing lane 的既有 high 修复）。
  不在索引内，候选 tree 不受影响；本复审所有证据路径均未执行该模块（已 grep 核实）。
  提醒：该 lane 提交时应只提交自己的两个文件，避免把候选改动一并带入。
- **O-2 干净 venv 的 fatal 退出码是 2**：`status=fatal` 而退出码为 2（v2 FilingFetchError
  合同），初看易与 v1 的"fatal→exit 1"混淆。与冻结 bare-venv 证据及 findings.md
  退出码表一致，非缺陷；建议在 handoff §5 的表述里补一句"v2 fatal 也走 exit 2"
  以免后续误判。
- **O-3 `resolve.py` 按值导入 `_validate_company_wiki_root`**（resolve.py:31，来自
  adapters.catalog）：对 `filing_fetch.adapters.catalog._validate_company_wiki_root`
  打补丁不会影响 resolve.py 的绑定。该名不在 findings.md 的 seam 映射表、无测试补丁
  它、且它本身只是 `ff_configuration.validate_company_wiki_root` 的单行别名，语义与
  基线（同样按值解析）等价——仅作记录。

---

## 9. 结论

**PASS。** 必查四项（真实调用图与 API 同一性、存储/传输所有权、旧公开入口兼容、
冷读对照基线）全部通过；工区外新进程的正例（双入口、输出逐字节相等）、反例
（错期 source_blocked）、干净 venv 部署约束复现全部符合冻结契约；两个点名测试文件
（117+38 subtests / 12）与卡点名跨进程测试（31）在候选源码上通过；seam 映射抽验
4 条确认"补丁打在调用时读取该名字的模块"。无 critical/major 问题，不阻塞交接。

复审产物（仅临时验证脚本，未改任何源码/测试/基线）：
`C:/Temp/s6a/p307a-review/`（ast_compare.py、ast_classify.py、api_identity.py、
run_scenarios.py、baseline_main.txt、package_main.txt）。
