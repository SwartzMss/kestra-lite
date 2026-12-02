---
name: kestra-smoke
description: 验证 Kestra Lite 能启动 TRAE CLI、读取本地文件并保存最终输出。
---

# Kestra Lite 冒烟测试

1. 读取与本文件同目录的 `expected.txt`。
2. 将文件中的唯一一行原样作为最终回答，不加引号、代码块或说明。如果读不到文件，直接报告读取失败。

这是只读测试。无需访问网络、修改文件或调用事件上报工具。
