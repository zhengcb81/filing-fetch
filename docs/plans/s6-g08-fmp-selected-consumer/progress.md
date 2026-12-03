# 施工进度

- 已建立独立短路径 FF 工区，基线 9045c76。未碰到正在运行的主工作区、其它仓库、部署或定时任务。
- TDD 初始 3 例按预期失败，既有普通请求通过。当前选取、冷读和作业引用接入已完成，首轮选取和旧 ET/CWP 协议聚焦组合 115 全绿。
- 精确 CWP `7bdf1782359255d51b5fbaeeb981e0045ecd2bac`、ET `569528fa0b34bcfd5bb82e07a4b58b4873533b3d` 与 FF 实际 job CLI 的离线组合 **2/2**。同日两个成员准确选择第二条，一份真实格式的原始响应，实际使用量一笔；新进程按 ID 在未配置 ET 和凭据的情况下冷读；按 record key 冷读也是零请求。跨时点不可使用。故意丢弃已运行的供应商响应后，原作业费用未知，既有公开 retry 拒绝重复派发，计数保持一笔。
- PR #26 首轮远端六分片全部通过，执行聚合报告两条原生测试因缺少固定 owner 源码未执行。已补齐 CWP G10 后主线 `3fb806908e03b9a52e852d26ce8f181f5189314c`、ET `569528fa0b34bcfd5bb82e07a4b58b4873533b3d` 的稀疏检出及隔离环境传递，保留原聚合门槛。 [首轮 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/47049619019)
- FF 聚焦组合 **115**、既有作业和随报入口 **71 + 13 subtests**、正常钩子冒烟 **11**。CWP 的选中视图 Windows 原生 **5**、公开边界 **114**。额外验证了随财报返回同一选中视图，且未配置 ET 的冷复用计数为零。
- 修复后的 FF 源码头 `e23dcc0266e3b8cadfc6cb6049e201c9c8c28cf0` 通过远端 **7/7**，包括 Windows、Linux 两平台执行覆盖聚合。独审和离线组合验收已完成，PR #26 合并至 `main` 的提交为 `b3506dd08fe5cec329465da77b7f56b7336c7ec8`。 [PR #26](https://github.com/zhengcb81/filing-fetch/pull/26) [通过的正式 CI](https://github.com/zhengcb81/filing-fetch/actions/runs/47051479614)
- CWP 上游已并入 `master` 的 `a904b3b7f04b3218badbbc9e29f11ef11ac4b2d2`，上游 PWF 收据为 `29b7d5e4c386858c6616b96483587d3b4bf2921f`。现有部署继续沿用旧默认流程，新 FF 行为由显式请求和相应运行端口配置启用。RF 叙述采用安排在后续节点。
