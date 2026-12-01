---
name: kestra-multistage-smoke
description: 运行三阶段只读测试，并在 Kestra Lite 中展示各阶段的状态、结果和耗时。
---

# Kestra Lite 多阶段测试

## Kestra Lite Workflow

```json
{
  "phases": [
    {"id": "read", "name": "读取样例", "require_report": true},
    {"id": "validate", "name": "校验样例", "require_report": true},
    {"id": "summarize", "name": "生成摘要", "require_report": true}
  ]
}
```

使用终端运行此 Skill 附带的脚本。项目根目录是工作目录时，运行：

```text
python .trae/skills/kestra-multistage-smoke/run.py
```

如果工作目录不同，使用与本 SKILL.md 同目录的 `run.py` 的绝对路径。脚本会读取同目录样例，执行全部三个阶段，并通过平台的本地事件工具上报进度。只运行一次，无需另外调用阶段命令。只读取样例或在对话里复述步骤无法完成上报。

脚本成功后，把它打印的最后一行作为最终回答。如果脚本执行失败，报告实际错误，不要声称阶段已完成。此测试不需要任务输入，不修改工作区，也不访问外部服务。
