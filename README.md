# Kestra Lite

受 [Kestra 开源版的执行界面与模型](https://kestra.io/docs/ui/executions)启发，用 TRAE CLI 从 Git 代码和 Wiki 生成文档。执行列表可按状态和主题筛选，运行详情在拓扑、日志、输入 / 输出和审查页面展示执行记录。审查人可以批准具体版本或退回修改。

## 本地启动

需要 Python 3.10 或更新版本。从仓库根目录执行：

\`\`\`powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn orchestrator.api.web:app --host 127.0.0.1
\`\`\`

在另一个终端，从同一个目录启动 worker：

\`\`\`powershell
.\.venv\Scripts\python.exe -m orchestrator.worker
\`\`\`

Linux 或 macOS 将 Python 路径替换为 \`.venv/bin/python\`。打开 [localhost:8000](http://localhost:8000)，创建样例运行。生成后填一条意见并退回，再批准 v2 并下载 Markdown。主题输入 \`demo:retry\` 可以演示生成步骤首次失败、手动重试后成功。

## 项目结构

\`\`\`text
kestra-lite/
├── src/
│   └── orchestrator/
│       ├── api/          # FastAPI 应用和 HTTP 路由
│       ├── adapters/     # Git、Wiki 等外部系统适配
│       ├── storage/      # SQLite 持久化
│       ├── worker.py     # 后台任务执行进程
│       └── ui/           # 页面模板和静态资源
├── tests/                # 自动化测试
├── README.md
├── DESIGN.md
└── pyproject.toml
\`\`\`

仓库和 Python 发行包名为 \`kestra-lite\`，代码导入包名为 \`orchestrator\`，不再在仓库根目录下嵌套同名源码目录。当前只保留已经有实际职责的目录，不预建空的 engine、workflows 或插件目录。

## 连接真实资料

- 在 worker 侧安装 Git 和 TRAE CLI 2.0，运行 \`traecli login status\` 确认已登录。
- 在启动 Web 服务的终端设置 \`KESTRA_LITE_REPO\`（worker 可读的本地仓库绝对路径）以及 \`KESTRA_LITE_WIKI_API\`（启用搜索及 TextExtracts 的 HTTPS MediaWiki API 地址，例如 \`https://wiki.example/api.php\`）。页面会出现「TRAE + Wiki」。
- Wiki 需要 Bearer token 时，在 worker 的环境设 \`DOCFLOW_WIKI_TOKEN\`。主题同时作为 Wiki 的搜索词。
- Web 与 worker 默认在同一目录使用 \`.kestra-lite/\`。也可以在两个进程环境设置相同的绝对路径 \`KESTRA_LITE_DATA\`。其中保存 SQLite、草稿、审查历史和 TRAE 日志。

当前用于本机单用户试用。审查人字段是自己填写的记录，局域网团队部署和身份认证属于下一里程碑。代码快照基于 Git 提交，未提交修改不会进入草稿。

运行目录与入口测试：

\`\`\`bash
python -m unittest discover -s tests
\`\`\`

查看 [MVP 设计与路线图](DESIGN.md)。
