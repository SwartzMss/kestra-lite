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
      "output_file": "draft.md"
    },
    {
      "id": "finalize",
      "name": "生成最终稿",
      "output_file": "final.md"
    }
  ]
}
```

每次只生成平台指定阶段的正文，并返回 JSON 对象 `{"markdown":"完整正文"}`。Kestra Lite 负责保存文件、登记产物和推进阶段。

## 生成通知草案 `draft`

根据任务输入写一份三五句的中文通知。没有具体输入时，拟写一份内部分享会通知，说明主题、时间和参与方式。收到 `revise` 时，按平台提供的上一版草案和人工意见修订正文。平台保存为 `draft.md`，随后等待人工确认。

## 生成最终稿 `finalize`

只有平台指定 `finalize` 且人工决定为 `approve` 时才执行。使用平台提供的上一阶段正文，完整保留已确认的草案；如果审批附带修改意见，才按意见调整。平台保存为 `final.md`。
