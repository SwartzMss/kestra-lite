---
name: kestra-multistage-smoke
description: 运行三步只读测试，验证可选子步骤事件和最终结果。
---

# Kestra Lite 子步骤测试

使用终端运行此 Skill 附带的脚本。项目根目录是工作目录时，运行：

```text
python .trae/skills/kestra-multistage-smoke/run.py
```

如果工作目录不同，使用与本 SKILL.md 同目录的 `run.py` 绝对路径。脚本依次读取、校验样例并生成摘要，尝试上报子步骤事件；事件工具不可用时仍完成业务测试。

脚本成功后，把它打印的最后一行作为最终回答；失败时报告真实错误。无需任务输入，不修改工作区，不访问外部服务。
