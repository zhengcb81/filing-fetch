# Progress: s6-p3-07-feedback-publication-owner (P3-07C)

PLAN_ID=s6-p3-07-feedback-publication-owner · PWF_PLAN_ROOT=docs/plans
工区 `C:/Temp/s6a/ff-fb3` · 分支 `codex/s6-p3-ff-feedback-contract-owners` · 基线 `36671df2f07235f40ed200b772e0e0c18d3d7654`

测试命令前缀：
`COMPANY_WIKI_REPO=C:/Temp/s6a/ff-fb3-cwp PYTHONPYCACHEPREFIX=C:/Temp/s6a/ffb-pyc PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider`

## 2026-12-01

### Phase 1 · 旧代码隔离故障注入 — 完成
- 探针（evidence/probe.py + probe_child.py，-I 子进程逐例隔离，真实文件故障零 mock）：
  - A1 双组件同时失败：旧码仅 1 条 `feedback publication` 告警，`runtime log`
    被单槽 note 覆盖；offered=False；两目的地文件原样未动。
  - A2 仅日志失败 / A3 仅投递失败：旧码各 1 条、组件正确（保持）。
  - A4 备用成功+重复投递：旧码 0 告警、第二次调用零文件增量（保持）。
  - A5 frozen 包两类原因（PermissionError + FileExistsError）：旧码仅报
    `feedback detail`，投递腿 FileExistsError 与"未送达"事实被丢弃。
- 证据：`evidence/old-code-observations.json`（含每例真实异常类、告警顺序、
  终态清单）。

### Phase 2 · RED 旧版故障用例 — 完成
- `tests/test_ff_feedback_publication_owner.py`：3 failed（A1 双组件可见、
  A5 两类原因可见、按坐标去重吞异类）/ 5 passed（保持性）。
- XML `C:/Temp/s6a/ff-fb3-p3c/red.xml`。

### Phase 3 · 拆分与多失败可见改造 — 完成（形态：平铺 owner）
- 首选 adapters 包内选址被两个实测约束否决（详见 findings 拆分与循环导入）：
  既有环 + 纯导入钉住用例；33 例回归批复现后改为平铺。
- `ff_runtime_feedback.py` 527 → 94 行；`ff_feedback_diagnostic.py` 148、
  `ff_feedback_delivery.py` 267、`ff_feedback_cli.py` 182。
- 行为变化（新契约）：组件 × 坐标 × 原因类三元组去重；故障顺序出告警；
  日志逐根收集真实原因（落点语义不变）；投递腿在组件最终失败时各原因可见、
  备用成功保持静默；publish 外层异常路径不再吞掉已收集告警。
- ruff（6 文件）与 mypy（4 owner 文件）全部通过。

### Phase 4 · 首轮 GREEN 回归
- 本卡 8/8 + packet_owner 1/1 通过；flat 后全量回馈回归批跑批中
  （C:/Temp/s6a/ff-fb3-p3c/flat-*.log）。

### Phase 4 · 边界与作者版本 wheel — 完成
- 已更新既有断言：`test_unavailable_feedback_outboxes_warn_without_changing_job_protocol`
  （1 条 → detail+publication 各一条；主目的保留）。
- 边界扫描：architecture 39 / isolation 28 / ci 15 / complexity 9 /
  usage-continuity 19 / acquisition-consumer 77 全过。
- wheel：见 `evidence/wheel-verification.md`（仓外补丁副本实证含齐；
  仓内 pyproject 补丁待总控）。
- 新码探针重放（`evidence/new-code-observations.json`）：A1 双告警按故障
  顺序、A5 双告警（publication→detail）、A4 仍零告警零重投——与 RED 对照
  逐例成立。

### Phase 5 · 作者版独立复审 — 完成（PASS-with-findings）
- Major 1 条（wheel pyproject 缺口）→ 总控待办（补丁+实证已备）；
  Minor 1 条（非 frozen 重试角落告警顺序）→ 已修并复验
  （postfix-*.log：publication_owner 8 / ordinary 35 / runtime_lifecycle 21 /
  s6_p2 26 全绿，ruff/mypy 过）。

### Phase 6 · 作者版提交与交接 — 完成
- 逐项对照发现两处验收覆盖缺口并补齐：独立目的地内容专测 +
  原公开命令双组件同时失败用例（本卡测试 8 → 10 例全绿）。
- 复验 audit-*.log：ordinary 35 / packet_owner 1 / p2 26 全绿。
- 交接 §7 记录清查结论；构建产物 build/ 与 egg-info 已删除。

## 2026-12-02　总控合成

原卡最终提交 `2abee83d` 及其作者独审已收，`70fed2be` 是 [#22](https://github.com/zhengcb81/filing-fetch/pull/22) 七项 CI 全绿后合入的主线。隔离候选补齐原 wheel 的三个反馈模块以及独立环境模块，两处真实投递损失或误报先 RED，再通过同一调用。持久作业与回馈定向测试 14 项通过。离线洁净 wheel 安装七个正式命令，测试通过。Ruff 通过。后续正式远端结果和整卡剩余范围按最终提交记录。

独立复核又通过真实目录分别制造显式 sidecar 的打开失败与 native 回馈目的地失效。冻结前一版丢失前因，同一用例红 1、备用成功对照绿 1。原生显式写入现在保留实际 I/O 异常，公开布尔接口维持兼容。只有最后没有送达才报告该失败，来自不同目的地的原因按原顺序分别可见。合成初轮亦发现永久详情故障被当成暂态压下，原回归已恢复。首次提交的类型检查拦下过窄的容器推断，按异构异常类型标注修正。两次真实安装测试均从空目录工作，复核包括原回执重复读取和零重投。

同版产品 `0edb96c7` 在正式推送前的本机 Ubuntu 出现三条旧测试固定了 Windows 的告警条数。Windows 较宽组合 115 绿、1 条同类旧断言失败。把期望绑定到同一目录真实的 mkdir、追加和读取错误类型，保留全部去重、原顺序、无重复投递与正常业务断言。调整后的 15 条精确回归在 Windows 和 Ubuntu 各自独立通过。更宽覆盖以正式双平台 CI 为准。

在正式 CI 的 Ubuntu 0 分片，旧 PWF 验证器按“Phase N”字面查进度。作者表格已有证据，进度里的中文阶段标题与配套施工计划的英文编号没有对应，正式验证报四处证据缺失。现给已有六个阶段的实证直接附上原卡编号，完整保留旧版真实红例。最终独审在两个隔离 Git 归档复验了 [真实故障、wheel 与冷读](independent-integration-review-20261202.md)。生产提交为 `0edb96c7`。测试修订为 `687cb638`。九个由总控创建的 Windows pytest 临时根已删除，原测试现场恢复。

FF 本仓工具 `tools/verify_plan_claims.py` 已直接修正。带日期的实跑命令和结果可来自中文或无编号的正常进度记录，未分阶段的证据在 JSON 标为 `evidence_scope=plan`。有明确阶段结果才标为 `phase`，数字按完整编号比较。未记录观察和自相矛盾的完成声明继续报出。实跑 `python tools/verify_plan_claims.py --plan-dir .` 检查了 33 份计划。另在完全未改的作者版 PWF 上运行同一工具，原来的四个误拒均放行，并明确仅为整卡证据。开发工具 12 项正反例通过。原报告的故障场景、源码、安装和实际发布 CI 各自保存独立证据。


### 2026-12-02　证据归属的独立反例

两位独审分别复现了旧版检查器把“尚未通过”或“0 passed”当作实跑成功，以及让某阶段借用另一阶段的命令、日期。补入复现后，旧版定向结果为 2 failed、1 passed。当前工具在每段 Markdown 运行记录里关联日期、命令、实际通过结果；子段可继承共同的测试命令、日期，阶段间各自保留结果。单独的整卡集成回归能与有编号的阶段并存，在报告里各有归属。未改动的原作者 PWF 仍有四项整卡证据。验收使用 `python -m pytest -q tests/test_verify_plan_claims.py` 和 `python tools/verify_plan_claims.py --plan-dir .`，完整发布记录以本卡 PR 为准。


## 2026-12-02　P3-07C 验收并线

两位独审在最终候选 `cf0724e1317fee66dcecd4b7a089c42553786c70` 通过。独立的运行探针分别复验了六组和七组输入，覆盖中文原稿、零通过、否定、失败后实测成功、跨阶段隔离及共享运行。工具专项 15/15，本仓 33/33 份计划通过。交付侧已复验七个正式 wheel 入口、强停后原作业恢复、历史费用、备用投递及错误原因保存。临时试验目录已还原，没有供应商下载或付费。

[#23](https://github.com/zhengcb81/filing-fetch/pull/23) 的 [Windows、Ubuntu 六分片和覆盖率](https://github.com/zhengcb81/filing-fetch/actions/runs/46967058825) 七项全部通过，正式主线合并提交为 `f939ff55af6d288c8e1553bfc1656cf9d30ce59d`。P3-07C 已结案。P3-07 其余职责和边界工作的后续验收见[本仓整卡地图](../s6-p3-07-filing-usecase/review-phase3-exit.md)。
