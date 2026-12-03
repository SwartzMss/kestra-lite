---
name: kestra-smoke
description: 验证 Kestra Lite 能通过 TRAE ACP 执行 Skill、读取本地文件并保存最终输出。
---

# Kestra Lite 冒烟测试

1. 读取与本文件同目录的 `expected.txt`。
2. 将文件中的唯一一行原样作为业务结果，不增加说明。如果读不到文件，报告读取失败。由调用方要求的结果封装只改变外层格式，不改变该行内容。

这是只读测试。无需访问网络、修改文件或调用事件上报工具。
