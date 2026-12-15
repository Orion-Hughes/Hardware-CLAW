# 会话与工程记录

网页侧栏可以新建聊天、搜索和切换历史。空聊天直接输入需求。绑定工程后记录只读；需要另建工程时以 `/new 需求` 开始，或使用侧栏新建聊天。要保留独立对话，优先用侧栏。没有 `/project` 重新绑定或向旧工程自由追加修改的入口。

一次新建中，主图可以根据构建诊断或正式审查项派发 Agent2 修复并重新审查。这是任务内的自动修复，不是跨聊天操作。恢复历史不会自动重跑任务。`/ports` 和 `/flash-plan` 用于查看端口和烧录预览；实物写入见[烧录指南](FLASHING.md)。

| 本机位置 | 内容 |
|---|---|
| `workspace/.chat/history.sqlite3`、`workspace/.chat/assets/` | 聊天、工具步骤、绑定信息和附件 |
| `workspace/.tasks/coordinator.sqlite3` | 任务、阶段记录和用量 |
| `workspace/<project_id>/files/`、`.hwclaw/revisions/` | 当前文件和历史修订 |
| `workspace/<project_id>/.hwclaw/reviews/` | 分次保存的审查、计划和证据；草稿不是正式报告 |
| `workspace/<project_id>/exports/v<version>/simulation/` | 对应修订的交付目录，用 VS Code 打开 |

侧栏删除聊天不会删除工程。聊天、附件、密钥和生成工程不提交 Git。服务仅面向本机单用户，默认监听 `127.0.0.1`；本地身份机制不能用于公网访问。
