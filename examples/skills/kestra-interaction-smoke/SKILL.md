---
name: kestra-interaction-smoke
description: 验证 Skill 内部多轮人工交互，生成草案并等待用户回复。
---

# 多轮交互冒烟测试

1. 在当前工作目录生成 draft.md，写入 `KESTRA_INTERACTION_DRAFT`。
2. 向用户询问是否确认草案；必须在此停止本轮，不得生成 final.md，等待真实用户回复；使用调用方要求的等待状态封装。
3. 若用户要求修改，则根据意见更新 draft.md，再询问确认；每次均等待真实回复。
4. 用户明确确认后，生成 final.md，写入 `KESTRA_INTERACTION_OK`，业务结果为 `KESTRA_INTERACTION_OK`，遵循调用方的完成状态封装。
