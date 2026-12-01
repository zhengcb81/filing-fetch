# Wheel 同版验证（P3-07C，2026-12-01）

## 仓内现状（pyproject 未动，总控范围）

`python -m build --wheel --no-isolation`（工区原样构建）→
`C:/Temp/s6a/ff-fb3-p3c/wheel/filing_fetch-1.2.0-py3-none-any.whl`
只含 `ff_feedback_packets.py` + `ff_runtime_feedback.py`——三个新平铺模块
不在 `py-modules` 显式清单内，**wheel 缺口确认**。

## 总控 3 行补丁（pyproject.toml py-modules，按字母序插入）

```toml
     "ff_et_process",
+    "ff_feedback_cli",
+    "ff_feedback_delivery",
+    "ff_feedback_diagnostic",
     "ff_feedback_packets",
```

## 补丁后实证（仓外副本 C:/Temp/s6a/ff-fb3-p3c/wheel-proof/）

- 构建：`python -m build --wheel --no-isolation` →
  `wheel-proof/dist/filing_fetch-1.2.0-py3-none-any.whl`。
- 文件清单核验：`ff_feedback_cli.py`、`ff_feedback_delivery.py`、
  `ff_feedback_diagnostic.py`、`ff_feedback_packets.py`、
  `ff_runtime_feedback.py` 全部在 wheel 内；adapters 无 feedback 残留。
- 安装全新 venv（wheel-proof/venv），空目录冒烟（wheel-proof/smoke/）：
  - `ff-job --jobs-dir state submit`（stdin `[]`）→ exit 2，stdout envelope
    `request_error`（与工区对照一致），stderr 空。
  - `ff-job-feedback get-diagnostic ff-diagnostic/1/feedback-<32*0>
    --observations-dir state/observations` → exit 1，`{"status":
    "unavailable"}`，stderr 空。
  - 冷读 `state/logs/runtime-errors.jsonl`：一条 warning，run_id 为
    occurrence 十六进制，event=submit，checks=[execution-outcome/
    request_error]，code_version 64 位、input_ref 64 位——原回执身份沿原作业。
- 懒转发在已安装 wheel 中工作正常（命令入口经 `ff_runtime_feedback.__getattr__`）。
