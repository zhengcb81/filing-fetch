# FF-G02 · 交接：候选文档诊断完整保留

卡片：`FF-G02`（`docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/g8-ff-candidate-diagnostics.md`）
门禁台账：FF-G02 = **REMOVE**（删 5 条上限、闭集合与 6 值枚举，开放透传全部诊断候选，单条畸形降为 warning）。
本卡只签收 FF-G02。

## 一、工区、分支、基线与提交

| 项 | 值 |
|---|---|
| 工区 | `C:/Temp/s6a/ff-r07`（ROOT 准备的独立工区） |
| 分支 | `codex/s6-p3-r07-ff-remediation` |
| 基线 | `2a536b13040622f25849148cdef84e042cb545b5`（= 派发时的 `origin/main`） |
| 源码提交 | `75311ce` — `fix(ff): read the whole candidate list instead of rejecting it` |
| 证据提交 | 见本文件所在提交（handoff 与证据，不自引哈希） |
| 改动文件 | `scripts/ff_source_candidate.py`、`scripts/filing_fetch/domain/operations.py`、`tests/test_ff1_envelope_candidates.py`、新增 `tests/test_ff_g02_candidate_diagnostics.py` |
| PR / 并线 | 未开 PR；候选分支已推送，**并线由 ROOT 统一接收与安排** |

源码文件 SHA-256（冻结源码）：

```
scripts/ff_source_candidate.py               ae84c3872d5667f10301b123efe607da629cfde001062c496e13ca47cf877991
scripts/filing_fetch/domain/operations.py    fcb02a210b1d892a6813055eb2fe0cd0bc60c048c66ed5268b5bd4c9f9309346
tests/test_ff1_envelope_candidates.py        b29681530f2b583ba32c32dcfc6e29c90c1cd23963bd6673b03b46f1e7ded35e
tests/test_ff_g02_candidate_diagnostics.py   e510929054473d6af7cc9bd3250ba1be08b867713099f701c468aa9074bad01a
```

## 二、问题与修复

同一个 `ambiguous` 上游回复，修复前 FF 把候选清单当成门禁，一条不合就整次回复作废：

| 同一个 `ambiguous` 上游响应 | 修复前（旧版公开结果） | 修复后（实测） |
|---|---|---|
| 5 条正常记录 | `ambiguous`，5 条 | `ambiguous`，5 条、原顺序及原字段（不变） |
| 12 条正常记录 | `upstream_error / invalid_producer_schema`，0 条 | `ambiguous`，12 条，逐条对应来源 |
| 2 条，最后一条增加 `future_public_hint`，排除原因为 `new_publication_cycle` | 同一错误，0 条 | `ambiguous`，2 条；新原因可读，无关扩展不改变业务状态 |
| 12 条，最后一条也带上述扩展 | 同一错误，0 条 | `ambiguous`，12 条；后部证据仍可访问 |
| 12 条中一条结构损坏（卡片追加的混合清单） | 同一错误，0 条 | `ambiguous`，11 条；坏的那条被隔离，序号与类别可读 |

修复前后的实测数据见 `evidence/candidate-diagnostics-before-after.json`（同一 stub、同一请求、同一公开入口）。

## 三、单一候选解释规则（本卡的核心）

候选解释规则只有一处，在 `scripts/ff_source_candidate.py`：

- `interpret_operation_candidates(value)` —— **读取侧**。对每条记录按 FF 实际使用的字段解释，返回 `(可解释记录的公开副本, 每条被隔离记录的诊断行)`。
- `projected_error_candidates(value)` —— **公开投影**。v2 短请求与 ff-job 历史作业读取共用同一个投影。

`scripts/filing_fetch/domain/operations.py` 不再自带任何字段集、上限或枚举副本，只调用上面的读取侧。

规则（宽容读取者）：

1. **无上限**：生产方发布了多少条就读多少条。
2. **扩展字段被容忍**：FF 不使用的字段照收，但投影时剔除，永不进入公开 DTO。
3. **原因与发布状态是开放词表**：`exclusion_reason` / `publication_status` 出现新值时可读，不再整块拒绝。
4. **单条畸形只隔离该条**：破坏 FF 所用字段形状的记录被隔离，其余记录照常送达调用方。
5. **业务状态不变**：候选是诊断证据，永远不改变上游的 `ambiguous` / `not_found`。

仍然 fail-closed 的**真正顶层协议错误**：候选出现在 `completed` / `gap` 等非歧义状态、`candidates` 不是 list、顶层 `reason` 不是合法 token、顶层 `status` 非法、跨身份问题。

## 四、隔离诊断：位置、形态与不泄密

- 通道：**既有的每候选诊断轨迹** `FilingFetchError.debug_trace`（`--debug` 帮助文本即「include the per-candidate exclusion trace in the error response」）。没有新增任何公开字段。
- 形态：`candidate[<序号>]: <类别>`，例如 `candidate[1]: invalid:byte_size`、`candidate[0]: physical_location`、`candidate[0]: unrecognized_fields`、`candidate[0]: missing:exclusion_reason`。
- 类别是闭集：`not_an_object` / `physical_location` / `unrecognized_fields` / `missing:<字段>` / `invalid:<字段>`。
- **不含任何生产方原值**：诊断只带序号与类别，不带标题、路径、原因原文或任何取值。
- 可读回的位置：v1 `--debug` 错误响应、异常对象 `debug_trace`（两种公开输出都带着同一份证据；v2 信封与 ff-job 错误视图的 DTO 形状按卡片要求保持不变，故诊断不塞进这两个既有形状）。

## 五、两种公开输出

- **v2 短请求错误信封**（`ff_v2_envelope.error_envelope`）：`filing.candidates` 携带全部可读候选；`ambiguous` 的选择提示仍由既有信封生成。
- **ff-job 错误视图**（`ff_job_contracts.error_view_from_exception` / `build_job_view`）：同一投影，`candidates` 携带全部可读候选。

两者都不新增字段：`git diff 2a536b1 75311ce -- scripts/ff_v2_envelope.py scripts/ff_job_contracts.py scripts/filing_fetch/cli/short_filing.py scripts/filing_fetch/domain/identity.py` = 0 行。

存储态作业错误里**一条都投影不出来**时仍然 fatal（`FFJobError("stored error candidates are invalid")`），不做猜测；存储态错误携带物理位置时整块 fatal（既有护栏，与候选问题无关）。

## 六、旧测试映射

见 [`evidence/old-test-mapping.md`](evidence/old-test-mapping.md)：逐条列出被反转的三类旧断言（超过五条拒绝 / 未知枚举或增字段拒绝 / 一坏全丢）、反转理由与替代断言位置，以及**未被反转、仍必须失败**的负例清单。

替代断言的可证伪性已由作者实测：在基线工区（`2a536b1` 临时 detached worktree，
用毕即删）实跑 `tests/test_ff_g02_candidate_diagnostics.py`（与提交版本逐字节一致，
仅差一个末尾空行），结果 **19 failed / 19 passed**——全部 12 个读取侧反转断言与
7 个公开面断言在基线变红，全部保留负例在基线保持绿。详见
[`evidence/old-test-mapping.md`](evidence/old-test-mapping.md) 文末。

## 七、命令、退出码与预期/实测

| 命令 | 预期 | 实测 | 退出码 |
|---|---|---|---|
| `python -B -m pytest -q tests/test_ff1_envelope_candidates.py` | 全绿 | 84 passed | 0 |
| `python -B -m pytest -q tests/test_ff_g02_candidate_diagnostics.py` | 全绿 | 38 passed | 0 |
| `python -B -m pytest -q tests/test_ff1_envelope_candidates.py tests/test_ff_g02_candidate_diagnostics.py`（经无窗启动器 `ir-g02-receipt.ps1` 运行，收据 `receipts/pytest-focused-windowless.json`） | 全绿 | 122 passed，stderr 空 | 0 |
| 基线红例：同一新测试文件在 `2a536b1` 工区实跑 | 反转断言红、保留负例绿 | 19 failed / 19 passed | 1 |
| `ruff check`（4 个改动文件） | 0 问题 | All checks passed | 0 |
| `mypy scripts/ff_source_candidate.py scripts/filing_fetch/domain/operations.py` | 0 问题 | Success: no issues found in 2 source files | 0 |
| `mypy scripts/filing_fetch`（整包，防整卡门禁回退） | 0 问题 | Success: no issues found in 39 source files | 0 |
| `git grep -n "CANDIDATE_DETAIL_LIMIT" -- scripts/` | 0 命中 | 0 命中 | 1（grep 无匹配） |
| `git grep` 已删符号残留（`CANDIDATE_DETAIL_LIMIT` / `_OPERATION_CANDIDATE_EXCLUSION_REASONS` / `_OPERATION_CANDIDATE_PUBLICATION_STATUSES`） | 0 命中 | 0 命中 | 1（grep 无匹配） |
| `git commit`（pre-commit 门禁：ruff / mypy 公共契约 / host assumption guard） | 全过 | 三项全过 | 0 |
| 公开入口（见第八节，7 个场景） | 见第二节表 | 全部符合 | 2（歧义退出的既有约定） |
| 全量套件 `pytest -q tests/ --ignore=tests/test_du11_transcript_reuse_e2e.py` | 无新增失败 | 13 failed / 2049 passed / 11 errors（**与基线同一失败集合**） | 1 |

全量套件里的失败全部是**既有且环境性**的：它们需要 CI 通过 `COMPANY_WIKI_REPO` 提供的钉版 company-wiki 检出，本机没有，失败发生在夹具里、任何 filing-fetch 代码运行之前。同一组文件在基线工区跑出**完全相同**的失败名集合（13 failed / 124 passed / 11 errors），对比见 `evidence/pre-existing-failure-comparison.json`。

## 八、公开入口端到端（隔离临时根）

命令（从隔离目录运行，替换的只有 company-wiki 子进程，其余全走 FF 真实链路）：

```
cd C:/Temp/s6a/ff-g02-e2e
/c/Miniconda/python -B C:/Temp/s6a/ff-r07/scripts/fetch_filing.py \
  --request-file request.json --config company_wiki.json --jobs-dir jobs
```

请求：v2 `reuse_only` + `mode=latest_as_of`，省略 `fiscal_year`，`acquisition_limits` 三项齐备（`max_bytes=1048576`、`timeout_seconds=30`、`max_cost_usd="0"`）。

实测记录：

- **确实命中 `ensure`**：stub 记录到的 CWP 子命令序列为 `["identify", "ensure"]`；`ensure` 实参含 `--source-ref-v2`、`--mode latest_as_of` 与三项限额，**不含 `--allow-download`**（故零费用）。
- stdout 业务状态：`ambiguous`（`not_found` 场景为 `not_found`），reason `company-wiki ensure ambiguous: multiple_candidates`。
- 候选 ID 与顺序：12 条，`urn:company-wiki:document:sha256:…0001` → `…000c`，顺序与生产方一致，逐条对应来源。
- 退出码：`2`（歧义结果本就可以退出 2；断言的是业务内容）。
- 零下载：`downloads=0`；`calls=2`（identify + ensure）；零费用（`max_cost_usd="0"`，且未下发 `--allow-download`）。
- 现场恢复：试验用文件、日志、配置与缓存全部在 `C:/Temp/s6a/ff-g02-e2e`；基线对照用的临时 worktree 跑完即删；仓库工作树除本卡 4 个文件外无改动。

## 九、独立审查

**状态：已完成（2026-12-02），结论 `PASS_WITH_FINDINGS`——`75311ce` 零代码缺陷，2 条 observation，均不阻塞。**

第一次独审尝试被账号 Token Plan 配额（2056）中止；重跑后完成。回执收编在本目录：
[`independent-review.md`](independent-review.md) /
[`independent-review.json`](independent-review.json)（json sha256 `1ccc6391…befc1`，
md sha256 `1c785e01…c4700`），旁证在审查者的 `C:/Temp/s6a/ff-g02-e2e/review/evidence-reviewer/`。

审查者独立验证的内容：聚焦套件 122 passed；自建 57 项探针套件（计数 1/5/6/12/40 与 42 条
中 0/20/41 位置断点、新词表可读、扩展字段容忍并剔除、20 变体隔离矩阵逐条隔离且无私值、
全坏保状态、五类顶层协议错误与跨身份 fail-closed、两公开面携带全表、存储态全不可投影仍
fatal、v1 `--debug` 可读回、隐私清扫）；基线红例复现为 **19 failed / 19 passed**（与本
handoff 声明一致）；自备 stub 的 E2E（ensure 真实命中、无 `--allow-download`、0 费用、
12 条候选有序、中段断点只丢该条；基线工区复现卡片 before 列）；ruff/mypy 两文件/整包
39 文件全绿；`CANDIDATE_DETAIL_LIMIT` 0 命中；四个公共面文件 diff 为空且四个改动文件
SHA-256 与本 handoff 逐字一致；回归子集 470 passed、唯一失败为基线同有的
`COMPANY_WIKI_REPO` 环境性用例，五文件失败名集合基线与实现逐字节相同；现场恢复干净。

两条 observation 的处置：

1. **handoff 准确性（本卡责任，已修）**：`618bcc2` 把顶层 status 写成
   `IMPLEMENTED_REVIEWED_AWAITING_ROOT_MERGE` 而独审当时尚未运行——回执缺位时状态夸大。
   本次更新已把已完成的回执收编进本目录，状态自此与事实一致。
2. **既有问题、超本卡范围（已转旗标）**：`scripts/filing_fetch/domain/identity.py:25-31`
   把身份候选原样挂上异常、共享投影只按键过滤，嵌在已识别键取值里的非物理类凭据值可能
   被投影。审查者证实该行为在基线 `2a536b1` 字节级相同——**非本卡回归**。已为身份 lane
   owner 留旗标；本卡不触碰 `identity.py`（超出本卡拥有文件）。

## 十、范围边界

本卡只动：

- `scripts/filing_fetch/domain/operations.py` 的可选候选读取；
- `scripts/ff_source_candidate.py` 的候选投影与解释规则；
- 对应测试；
- 本卡交接目录。

**未触碰**（按卡片交由各自负责人）：全局校验、采集协议、定时任务、作业幂等、已并线的 #23 反馈实现、另一条线的三表工作；CWP 的 `ensure` 参数默认值与 ET 的 provider 切换也不在本卡内（CWP 生产方自己的 5 条上限与闭集合仍由 CWP 侧负责，FF 侧已能兼容其放开后的形状）。

生产方侧仍会截断到 5 条（`company_wiki/source_catalog/operation_projection.py`）；FF 侧现在对超过 5 条的回复不再作废，对应地 CWP 侧放开上限后 FF 无需再改。

## 十一、环境说明

- 卡片指定用 `C:/Temp/s6a/p3-win-private-tree-v2.ps1` 启动 Git / Python 以保持后台无窗。该脚本在本机无法运行：它以 `Join-Path $PSHOME 'pwsh.exe'` 启动内层引导脚本，而本机没有 PowerShell 7（只有 Windows PowerShell 5.1）。改用同族同契约的 `C:/Temp/s6a/ir-g02-receipt.ps1`（`CreateNoWindow=$true`，同样写出可复核的收据 JSON）启动 Git / Python，窗口依旧不可见，每次调用都留有收据（`C:/Temp/s6a/ff-g02-e2e/receipts/`：git-add、git-commit、git-commit-evidence、pytest-focused-windowless）。Git 的 add/commit 全部经它运行；聚焦 pytest 亦有一条无窗收据，其余 pytest 直跑在代理自身的无头 shell 里（不创建新控制台窗口），子进程均继承同一无窗环境。
- Python：`/c/Miniconda/python`（PATH 上的 `python` 是无 pytest 的 shim），一律带 `-B`。
