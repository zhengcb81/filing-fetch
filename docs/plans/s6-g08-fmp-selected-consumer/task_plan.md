# S6 G08 · filing-fetch 选中电话会消费

范围：FF owner。基线为发布后的 `9045c76a69b485ec42aabbd5c443d357ddb290cc`。CWP 和 ET 是供验收用的公开运行端口，RF 的叙述采用由总控另外安排。

## A · 入口与兼容

`ff-transcript-request/1` 和现有 v2 `companion_transcript` 接受可选 `transcript_view`，并明确使用 `provider: "fmp"`。两个 opt-in 路径以已存在的 FF job 或伴随作业记账：

- `{"projection_id":"urn:company-wiki:transcript-view:sha256:<sha256>"}` 指向既有版本。FF 通过受配置的 CWP 端口按 ID 取已经验真的紧凑引用，并核对该视图的挂牌证明。可以再给 `record_key` 交叉确定所选版本。缺失、损坏、名单或 period 对不上时不找替代版本、不启动 ET。
- `{"record_key":"fmp-record/1:<sha256>"}` 明确选择真缺失时要取哪条记录。需要 `fetch_if_missing` 和原有资源限额。在本地已有 carrier 但没有 projection ID 时，状态为 `transcript_view_id_needed_for_local_parent`。该条件可由 CWP 后续的本地视图选取接口解决。
- 省略 `transcript_view` 保持原先的发现、获取和 /3 导入。输入日志和作业终态保留这次真正提交的选择；成功输出新增轻量 `selected_view`，该对象由 `ff-transcript-view-ref/1` 标记，持有 projection ID、ET 记录 key 及 JSON record pointer。父来源 SHA 继续放于现有 `source_ref`。

## B · 部署接口

FF connection 命令表新增两项可选映射，绝不为旧 checkout 自动拼新命令：

- `transcript_view_read` 指向 CWP 原生 transcript import CLI 基础命令，含 deployment 自己的 `--wiki-root`。FF 添加 `--read-view <projection_id> --reference-only`，CWP 在同一次冷读验实际字节并回给对应 `fmp-transcript-view/2` 的挂牌范围。known-key 请求先经同端口 `--lookup-view` 查 CWP 的精确挂牌/期次索引。旧 /1 视图没有挂牌证明，消费端仅报告该视图不可确认。
- `transcript_view_import` 指向同一原生 CWP CLI，部署命令包含 `--selected-view`。FF 添加相对应的既有字节上限，经标准 stdin 导入并消费 /4。
- `earnings_transcripts_selected_tool` 指向经过组合验证的新版 ET 命令文件，FF 添加既有 `--request-stdin --include-source-payload --report-usage`，新模式才带明确 `fmp_record_selection.key`。部署缺少新能力时给出 `contract_pending`，不动旧入口，也没有理由发送一次真实请求探测能力。
- 这三项绑定属于部署配置，不需要另发签收或对公司名单开许可。CWP scope 已随 PR #43 发布，ET `569528fa0` 为已验版本，本仓显式接线已随 PR #26 并入主线。现有部署和定时任务沿用原默认流程。

## C · 验收与保持

1. 旧输入实际请求没有新增字段；旧 host 不启动新端口；新 opt-in 到不兼容配置在获取前返回。
2. 隔离端到端使用 FF 真实作业 CLI、CWP 冻结原生端口和 ET 冻结业务实现，唯一供应商网络用本地计数夹具。在同一期次/日期的两个文件成员中选中第二条，只写一份不变 FMP 原件。新进程按原作业拿 ID 后冷复用，0 provider 请求和 0 新原件。生成物仅在短独立目录。
3. 强制丢掉 ET 回执，原状态不能宣称零请求/零费用，不对同一个作业自动重跑，显式 retry 也由既有真实用量条件拒绝。有效视图仍可入库，同时费用状态为未知；缺失诊断无权抹掉有效证据。
4. 聚焦测试通过后做独立 exact 源码与实际入口复验、用量和清理证据。正式合并已完成；运行部署由总控统一协调。
