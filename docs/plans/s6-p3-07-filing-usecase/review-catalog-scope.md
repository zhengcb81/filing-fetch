# P3-07 · 目录查询和本地准备共用来源范围

## 原问题与设计

财报应用通过 `CatalogPort.source_query` 提交绑定到 CWP 验证身份的语义请求。遇到精确复用缺失，它却自己生成 CWP 的 1.0/1.1 JSON 给 `prepare_local_source`。同一个读取范围在实际“查询 → 本地准备 → 查询”路径上有两种输入，对纯端口替身暴露了 CWP 协议版本和 `allow_download` 字段。RED 明确捕捉到两个字段差异，见 `C:/Temp/s6a/ff-catalog-scope-red.xml`。

- 领域侧绑定已验证的 source market、证券或 issuer link，清除来路不明的 scope。应用在三步上使用同一份归一请求及期限。
- CWP 适配器统一产生命令行参数，以及本地查询和准备公用的 JSON。原发布 1.0/1.1、预算小数、原身份字段以及禁止本地准备触发下载的边界保持。
- 原 `prepare_local_source(source_request=...)` 方法签名、旧文件和正常 CLI 保留。命令/期限测试在实际适配器观察，不通过旧领域符号。

## 当前退出清单

1. 以总控正式合成源码复跑 B-01/B-02、七条 wheel 命令和双平台 CI。合成移动合同 owner 时，CWP 参数适配器经纯 `filing_fetch.domain.filing_protocol` 导入 `require_text`，避免从 legacy 合同回到 adapter package 造成循环。
2. 仍有真正需拆的域边界。财报用例用私有字段访问来源身份、候选投影、旧响应追踪；旧适配器包也仍显式暴露部分私有 helper。应按验证 listing/issuer、选择路径化结果、外部 CWP response 的职责归属收敛成实际操作。原结果形态与后验需保持。新端口的最小替身和失败路径为验收。
3. 包根层动态加载 legacy 显式调用仍在，旧文件入口的 44 处私有出口已在独立切面收掉。之后先核实原公开调用及安装依赖，再收敛旧包根，保留必要的真实调用价值。
4. 持久 JobStore、调度、电话会补充、原费用查回分别已有隔离切面。无需为 P3-07 将全库配置、类型或七维正式运行同时施工，后者分别由 Phase 4/5 owner 实施。

## 本机验收

- `C:/Temp/s6a/ff-catalog-scope-final.xml`，27 项全部通过。包括同一语义的三步调用、适配器收到同一精确 wire、准备端的局部字段修改不影响重查、1.0/1.1 版本及现有命令行黄金样本。固定 CWP 真实 CLI 在 A/H/US 三个市场均找回已登记原件和精确哈希。
- 更宽的一轮中，238 项与 38 个子例通过，命令断言的两处导入随后由精确组复验。剩余已知 `test_one_request_resolves_one_connection_snapshot` 的旧测试挂点由总控在 #16 单独修复。较宽的原生组合达到墙钟上限后，改以实际受影响的真 CLI 和已证条件复验。
- Ruff 全树检查与五个新旧端口文件的 mypy 通过。所有运行使用隔离状态与已核实无窗宿主。
