# 根因核对

- 首轮发布 CI 的六个分片正常，但覆盖聚合指出两个跨仓原生用例在双平台均未执行。测试依赖 CWP 和 ET 的准确源码，CI 原有检出只设置旧版 CWP，并且隔离运行器没有传递两个新增源码路径。修复后正式 CI 在两个平台检出已发布的准确 owner 版本，并把路径传给原有隔离运行器。测试输入缺失时报告配置错误，覆盖聚合继续校验实际执行记录。

- FF 基线只有 legacy 精确期 transcript 接口。共同的 companion 验证、standalone 请求、run 输入观测和两个成功出口都尚未保留明确的记录选取，因此 CWP 即使能发布选中视图，实际 FF caller 也拿不到其可保存引用。
- CWP 已公开的 `company-wiki-transcript-view-read/1` 在 `fmp-transcript-view/1` 上只有父 SourceRef、ticker、年份、季度、FMP 记录、提取版本及公开时间资格。它没有发行主体、挂牌市场和注册 provider。原阶段的共享原件还绕开了旧的挂牌/原件关联，真实端到端证实旧 provider-scoped query 无法证明必需 scope。CWP 单独修正后把挂牌证明编入 `fmp-transcript-view/2`，并提供按挂牌、期次、成员的本地公开查找。FF 消费紧凑引用，不读原件、不走第二次 catalog 探测来证明已知视图、不维护身份表。
- 既有 job renderer 把 `ambiguous` 视为本地未派发。在新增的 paid 选取路径中，可能已计费、但没有可认定成员的结果保持 `selection_unresolved` 或 `provider_outcome_unknown`，真实请求和响应字节分别传递，不能让恢复阶段误用 legacy 本地歧义的零请求语义。
- CWP 的 scope 查找已能从同一 owner 找现有 key，并标记父捕获已见但视图未发布；这类 pending 不产生新的下载。已取得 ET 响应可以在 CWP 重放；若 ET 进程已执行但响应与原件都未耐久，FF 同一原作业保留未知，无法证明完成或放行自动重跑。
