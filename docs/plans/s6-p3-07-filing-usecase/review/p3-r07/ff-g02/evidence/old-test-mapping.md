# FF-G02 · 旧门禁断言 → 新正反例映射

FF-G02 把候选清单从「门禁」改成「诊断证据」。下表逐条列出被反转的旧断言、
反转理由和替代断言的位置。替代断言的可证伪性由作者在基线工区实测
（见文末；独立审查复核待账号配额恢复后进行）。

| # | 旧断言（基线 `2a536b1`） | 旧文件 / 旧用例 | 反转理由（卡片与门禁台账） | 新断言 |
|---|---|---|---|---|
| 1 | 「超过五条候选 → 整次回复 `upstream_error / invalid_producer_schema`，0 条候选」 | `tests/test_ff1_envelope_candidates.py::TestC1OperationContract::test_more_than_five_candidates_fail_closed` | 台账 FF-G02「删 5 条上限」；卡片基线表第 2 行：12 条正常记录期望 `ambiguous` / 12 条 | `test_more_than_five_candidates_are_all_read`（同文件，断言 12 条全部可读、顺序不变）＋ `tests/test_ff_g02_candidate_diagnostics.py::TestG02ReadSide::test_twelve_records_are_read_instead_of_rejecting_the_reply`、`test_behaviour_does_not_depend_on_a_fixed_limit`（1/2/5/6/12/40 条） |
| 2 | 「未知枚举或增字段 → 整次回复 `upstream_error`，0 条候选」 | 同文件 `test_bad_candidate_shapes_fail_closed`（`exclusion_reason: published_date_mismatch`、`publication_status: pending`）与 `test_extra_or_missing_candidate_fields_fail_closed`（`extra` 键） | 台账 FF-G02「删闭集合与 6 值枚举，开放透传全部诊断候选」；卡片基线表第 3 行：新原因可读、无关扩展不改变业务状态 | `test_new_reason_and_status_values_are_readable`（新枚举值可读）＋ `test_producer_extension_fields_are_tolerated_and_projected_out`（扩展字段被容忍且不进入公开 DTO）＋ 新文件 `test_new_reason_and_extension_field_keep_the_business_status` |
| 3 | 「一坏全丢」：任一条候选不可投影 → 整块候选被丢弃 | 同文件 `TestC2V2ErrorEnvelope::test_unsafe_candidates_are_dropped_not_leaked` 第 4 个用例 `[{"ticker": "GOOGL"}, {"bundle": "originals.bundle"}]`；以及 `ff_source_candidate.projected_error_candidates` 遇一坏项即 `return None` | 卡片第 2 步「`ff_source_candidate.py:projected_error_candidates` 当前遇一坏项即丢整表的行为」；同卡片：「不会泄露或清空无关项」 | 同文件 `test_one_unsafe_candidate_does_not_clear_the_others`（保留可读的一条、丢弃不安全的一条）＋ 新文件 `test_one_unprojectable_record_does_not_empty_the_public_block`、`test_a_stored_job_error_keeps_its_readable_candidates` |
| 4 | 「坏记录（字段形状不对）→ 整次回复 `upstream_error`」 | 同文件 `test_bad_candidate_shapes_fail_closed` 其余 19 个用例 | 卡片：「单条格式损坏时隔离到该条，留下可由既有诊断读回的序号及类别」 | 同文件 `test_bad_candidate_shapes_are_isolated_not_fatal`（逐字段形状 → 只隔离该条，其余可读）＋ `test_unsafe_or_incomplete_candidate_records_are_isolated`（物理位置键 / 缺字段）＋ 新文件 `test_a_broken_record_is_isolated_and_the_rest_survives`、`test_the_isolation_diagnostic_names_the_ordinal_and_the_category` |
| 5 | 「缺字段 / 多字段 → 整次回复 `upstream_error`」 | 同文件 `test_extra_or_missing_candidate_fields_fail_closed`（`pop("exclusion_reason")`） | 同 #4 | 同文件 `test_unsafe_or_incomplete_candidate_records_are_isolated`（`missing:exclusion_reason`） |

## 未被反转、仍然必须失败的负例（保留原断言）

| 旧断言 | 位置 | 状态 |
|---|---|---|
| 候选出现在 `completed` / `gap` / `unavailable` / `blocked` 状态 → `upstream_error` | `test_candidates_on_non_ambiguous_status_fail_closed` | 保留（真正损坏的顶层 operation） |
| `candidates` 不是 list → `upstream_error` | `test_candidates_not_a_list_fails_closed` | 保留 |
| 顶层 `reason` 不是合法 token → `upstream_error` | `test_bad_reason_token_fails_closed` | 保留 |
| 顶层 `status` 非法 → `upstream_error` | 新文件 `test_a_broken_top_level_operation_still_fails_closed` | 保留 |
| 跨身份候选仍按身份错误失败 | 新文件 `test_a_cross_identity_candidate_list_still_fails_closed` | 保留 |
| 物理位置键 / 凭据标记不外泄 | `test_a_record_carrying_a_path_is_never_published`、`test_a_record_carrying_a_credential_marker_is_never_published`、`test_the_isolation_diagnostic_carries_no_producer_value` | 保留并加强 |
| 存储态作业错误里完全没有可投影候选 → 仍然 fatal（不做猜测） | `tests/test_ff1_envelope_candidates.py::TestC3JobErrorView::test_build_job_view_fatals_on_all_unknown_stored_candidate` | 保留 |
| 存储态错误带物理位置 → 整块 fatal（既有护栏，不是候选问题） | `test_build_job_view_rejects_physical_leak_inside_error` | 保留 |

## 替代断言的可证伪性

作者在基线工区（`2a536b1`，临时 detached worktree，用毕即删）实跑
`tests/test_ff_g02_candidate_diagnostics.py`（与提交版本逐字节一致，仅差一个末尾空行）：

**19 failed / 19 passed**。

- 全部 12 个读取侧反转断言变红：12 条记录、6/12/40 条计数、新原因+扩展字段、
  尾部证据可达、坏记录隔离、序号诊断、无识别字段隔离、诊断无私值、逐条序号、
  全坏仍保状态、公开面 12 条（信封与作业视图）。
- 全部 7 个公开面断言变红：信封/作业视图携带全表、存储态错误保留可读候选、
  信封剔除坏条保留其余、单条不可投影不清空整块、路径/凭据标记不外泄、
  CLI 打印全表。
- 全部保留负例在基线保持绿：顶层协议错误 5 类、跨身份、旧合法候选、
  无候选负载——这些测的是两侧都不变的行为。

即：每个替代断言的输入在基线上都产生旧拒绝（`upstream_error /
invalid_producer_schema` 或整表丢弃），替代断言因此在基线必然失败——
不是恒真断言。独立审查复核此表与该红例分布待账号配额恢复后进行。
