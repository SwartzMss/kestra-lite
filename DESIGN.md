# MVP 设计与路线图

实现一条文档生成和审查流程。运行中的每步都能点开看来源、日志或草稿，人审期间可以关掉进程，回来后继续审。

## 代码布局

采用 Python `src` 布局。仓库 / 发行包名称是 `kestra-lite`，Python 导入包名称是 `orchestrator`。

- `src/orchestrator/api/`：FastAPI 应用和 HTTP 路由。
- `src/orchestrator/worker.py`：后台任务领取、执行、失败处理和恢复。
- `src/orchestrator/storage/`：SQLite 数据访问与运行状态持久化。
- `src/orchestrator/adapters/`：Git、MediaWiki 等外部系统适配。
- `src/orchestrator/ui/`：Jinja 页面模板和静态资源。
- `tests/`：应用入口和目录布局测试。

当前只有一条文档审查流程，因此不创建空的通用 `engine/`、`workflows/` 或插件目录。等出现第二条真实流程，再根据重复的执行语义抽取公共工作流模型。

## 从 Kestra 借用的设计

| 参考 | Lite 实现 |
| --- | --- |
| [执行和 Task Run](https://kestra.io/docs/workflow-components/execution) | 每次运行有独立记录，步骤保留各次尝试及状态。UI 按记录渲染步骤。 |
| [Executor 与 Worker](https://kestra.io/docs/architecture/server-components/executor) | Web 接收操作，worker 跑外部任务。SQLite 事务串行化状态修改，单 worker 领取任务。 |
| [流程修订](https://kestra.io/docs/concepts/revision) | 每个运行保存流程版本及源码提交。MVP 只有一份代码定义。 |
| [人工审批](https://kestra.io/docs/use-cases/approval-processes) | 草稿落库后运行进入待审。人审绑定草稿版本，退回时把新任务和审查决定一起提交。 |
| [执行界面](https://kestra.io/docs/ui/executions) | 深色执行列表、运行摘要、可点击的拓扑，以及执行记录、日志、输入 / 输出和审查标签。列表总览、节点状态和输出均来自实际运行。 |

## 运行和恢复

1. 选择主题及 Git ref，worker 将 ref 解析为提交，按主题检索 Wiki。
2. 从该提交提取临时代码快照，用只读模式调用 TRAE，保存草稿 v1。
3. 审查人批准该版本，或退回并写意见。退回后使用固定的提交、已保存的 Wiki 资料和上一版草稿生成 v2。
4. 节点失败时只重试失败节点，保留历史尝试。重启后排队和待审任务仍在。被中断的执行标为失败，由人决定是否重新调用外部工具。

一次运行只允许批准最新待审版本。批准、退回和排队状态在同一个 SQLite 事务内更新。SQLite 适合这版单机部署；日志输出是文件，数据库保存业务状态和历史版本。

## 路线图

| 版本 | 范围 | 完成信号 |
| --- | --- | --- |
| **0.1 本地闭环** | 单仓库、单 Wiki、单 worker、手动运行、审查、返工和下载。 | 实际仓库生成 v1，退回生成 v2，重启后批准 v2。故障注入时能单步重试。 |
| **0.2 内网试用** | 接入组织认证和现有 Git 平台。创建文档 PR/MR，审查事件带反馈回到同一次运行。 | 团队在仓库界面完成一轮文档 Review，审查身份和提交可以追溯。 |
| **0.3 流程复用** | 引入第二条真实流程，例如合并后生成变更说明。根据两条流程提取公共步骤、带版本的 YAML 和配置校验。 | 第二条流程复用现有运行、日志、产物和审查机制。 |
| **后续** | 按使用需求引入触发器、远程 worker 和编辑画布。 | 多仓库、跨网段或并发量需要这些能力时再实施。 |
