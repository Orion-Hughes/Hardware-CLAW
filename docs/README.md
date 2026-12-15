# 开发文档

从 [根README](../README.md) 开始。公开仓库只保留运行、测试和开发所需文档；历史研究和实验记录不作为安装依赖。

| 需要做什么 | 文档 |
|---|---|
| 安装环境、配置API、启动网页 | [环境配置](guides/SETUP.md) |
| 了解源码和运行文件的位置 | [文件结构与数据流](guides/PROJECT_STRUCTURE.md) |
| 理解主Agent和三个子Agent | [当前架构](architecture/OVERVIEW.md) |
| 判断实验设计能否发现错误、查看对照结果 | [实验质量与已知局限](architecture/EXPERIMENT_QUALITY.md) |
| 切换历史记录和新建任务 | [聊天与工程绑定](guides/CHAT_HISTORY.md) |
| 开发Agent3验收、执行与修复闭环 | [Agent3开发顺序](architecture/VERIFICATION_ROADMAP.md) |
| 查看Agent3工具、数据和权限边界 | [Agent3工具工作台](architecture/AGENT3_TOOLS.md) |
| 开发MCP观测工具与受控运行逻辑 | [Agent3仿真观测](guides/AGENT3_SIMULATION.md) |
| 理解验收状态同步与跨轮问题追踪 | [审查生命周期](guides/AGENT3_REVIEW_LIFECYCLE.md) |
| 查看已实现功能与边界 | [当前状态](STATUS.md) |
| 打开VS Code仿真 | [仿真交付](guides/VSCODE_DELIVERY.md) |
| 在网页准备与烧录固件 | [烧录指南](guides/FLASHING.md) |
| 扩展硬件及驱动库 | [硬件入库](guides/HARDWARE_ONBOARDING.md) |
| 排查预算与停止条件 | [运行限制](guides/DEVELOPMENT_LIMITS.md) |
| 分支开发、提交与隐私 | [Git协作](guides/VERSION_CONTROL.md) |

完整操作索引见 [guides](guides/README.md)，第三方资料来源见 [说明](../THIRD_PARTY_NOTICES.md)。

测试结果只证明对应软件检查通过，不代表模型每次都能完成任务，也不代表仿真或实物功能验收通过。
