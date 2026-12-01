---
name: kestra-approval-smoke
description: 先生成通知草案，等待 Kestra Lite 人工确认，再生成可下载的最终稿。用于验证确认、退回修改和恢复流程。
---

# 通知草案人工确认测试

## Kestra Lite Workflow

```json
{
  "phases": [
    {
      "id": "draft",
      "name": "生成通知草案",
      "confirm_after": true,
      "confirmation_message": "请查看通知草案。满意就确认并继续，需要调整就填写意见并退回修改。",
      "require_report": true
    },
    {
      "id": "finalize",
      "name": "生成最终稿",
      "require_report": true
    }
  ]
}
```

使用 Kestra Lite 提供的本地事件工具实际调用 `phase-start`、`phase-complete` 和 `artifact`。文件都写到本次执行的工作目录。

## 生成通知草案 `draft`

1. 首次执行，或平台传入 `revise` 时，调用 `phase-start --id draft`。
2. 根据任务输入写一份三五句的中文通知，保存为 UTF-8 的 `draft.md`。没有具体输入时，默认拟写一份内部分享会通知，说明主题、时间和参与方式。收到 `revise` 时，读取现有草案和人工修改意见，更新 `draft.md`。
3. 调用 `phase-complete --id draft --output-json`，输出 JSON 包含 `summary`（一句话摘要）、`draft`（草案全文）和 `file`（`draft.md`）。上报后立即结束当前调用，等待平台上的人工操作。

## 生成最终稿 `finalize`

只有平台恢复上下文明示当前 `draft` 阶段的人工处理方式为 `approve` 时，才调用 `phase-start --id finalize`。读取 `draft.md`，将已确认内容原样写入 `final.md`，调用 `artifact --path final.md` 登记下载文件，再调用 `phase-complete --id finalize --output-json`，输出 `summary` 和 `file`。结束时说明最终稿已生成，文件为 `final.md`。
