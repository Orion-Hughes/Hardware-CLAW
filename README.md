# Hardware-CLAW

电脑端嵌入式开发 Agent。输入需求，得到版本化源码、接线、可在 VS Code 打开的 Wokwi 工程和审查结果。LangGraph 控制主流程，三个角色在各自的工具范围内使用 LangChain；模型不直接操作串口或烧录设备。

| 阶段 | 做什么 | 怎样看结果 |
|---|---|---|
| Agent1 选型 | 检索硬件卡、仿真模型及驱动 API，核对需求和兼容性 | 选型报告及未解决问题 |
| Agent2 生成 | 设计接线，在工程 README 写功能计划、实现固件并声明可观测事件；程序生成 GPIO 表、检查、编译、导出 | 源码、README、构建记录与版本化导出 |
| Agent3 审查 | 静态筛查、独立拆解原始需求、结合源码设计输入和观测；程序展开时间线，Agent3 核对后按授权采证 | 分开查看通过、失败、未验证、未完成及建议 |
| 主图收尾 | 对可定位问题派修后复核，证据不足时可安排补证，次数有界 | 只有总体及功能都通过才是 `verified`；导出成功不代表验收通过 |

本页用于启动、使用和定位代码。支持范围及待办见 [当前状态](docs/STATUS.md)，详细操作见 [文档导航](docs/README.md)。目前以 Windows / PowerShell 为支持环境。

## 1. 启动与使用

首次使用或队友在新电脑上运行，先按 [环境配置指南](docs/guides/SETUP.md) 安装 Python 依赖、配置本地 API 密钥与编译工具链。Git 仓库不包含这些本机环境。

```powershell
git clone https://github.com/Orion-Hughes/Hardware-CLAW.git
cd Hardware-CLAW
```

需要 Python 3.12、Git，以及你自己的模型 API 密钥。查看仿真还需 VS Code 和 Wokwi 扩展。首次安装/编译需要联网；克隆仓库本身不包含 Python 环境或编译器。

环境已就绪时：

1. 双击 `LangChain/Start-Agent.cmd`，打开网页前端。
2. 输入需求，例如“用 ESP32-S3 和摇杆做串口监测，输出两个轴的方向和按键状态，松手后恢复居中”。
3. 已绑定工程的聊天只读，侧栏可切换记录。另建工程请输入 `/new 需求` 或新建聊天。`/ports` 和 `/flash-plan` 用于查看串口及烧录预览。
4. 用完后双击 `LangChain/Stop-Agent.cmd`。关闭网页不会停止服务；改动代码或配置后需重启。

命令行也使用同一主协调流程：

```powershell
cd LangChain
.\.venv\Scripts\python.exe -X utf8 -B main.py --help
.\.venv\Scripts\python.exe -X utf8 -B main.py --question "描述需要生成的嵌入式系统"
```

真实任务会产生 API 费用；运行结束查看调用次数、耗时、提供方 token 和工程交付状态。只运行 `--help` 不调用模型。

## 2. 查看生成结果

成功导出后，用 VS Code 打开整个目录：

```text
workspace/<project_id>/exports/v<version>/simulation/
```

安装并授权 VS Code 的 Wokwi 扩展后，运行 `Wokwi: Start Simulator`。交付目录包含电路、配置和预编译固件，具体见 [VS Code 交付指南](docs/guides/VSCODE_DELIVERY.md)。

工程审查记录在 `workspace/<project_id>/.hwclaw/reviews/<run>/`。先看 `review.md`，中断时检查 `partial-review.md` 或草稿。`simulation/` 下区分实验计划和实际读数；计划通过程序检查不代表功能通过。

对于独立的 C++ 控制模块，Agent3 还可在本机隔离环境中注入输入与虚拟时间。`controller/` 保存实验源码、读数及其版本依据。这项检查不消耗 Wokwi 额度，也不能代替整机验收。依赖及适用范围见 [PC 控制实验指南](docs/guides/CONTROLLER_TESTS.md)。

**费用与权限：** 正式网页和 CLI 默认允许 MCP 仿真及截图视觉输入，可能消耗 Wokwi 额度和模型 tokens。启动前核对本机配置，服务启动后可查看 `/hardware-claw-health`。每任务共享 1000 万 reported tokens 上限；直接构造离线策略默认不执行。见 [观测指南](docs/guides/AGENT3_SIMULATION.md) 和 [实验质量记录](docs/architecture/EXPERIMENT_QUALITY.md)。

点击聊天网页顶部“固件烧录”，选择工程文件夹、串口和目标配置，准备固件后点击“烧录到开发板”即可执行；无需重复勾选声明、弹窗或输入确认文字。打开页面或准备预览不写入硬件，也不调用 LLM。见 [烧录指南](docs/guides/FLASHING.md)。

烧录页当前单独构建 N32R16V（32MB OPI Flash / 16MB OPI PSRAM 配置），不覆盖8MB/无PSRAM的Wokwi构建和旧导出。目标配置不等于自动识别板型或完成全容量内存测试；仿真与实物的屏幕尺寸、供电和接线需分别匹配。

## 3. 文件位置

| 位置 | 用途 |
|---|---|
| `LangChain/main.py`、`app.py` | 命令行与网页入口 |
| `LangChain/hardware_claw/` | 主协调、三个阶段、工具、工程管理、检查及编译适配 |
| `LangChain/prompts/`、`skills/`、`templates/` | 提示词、技能、只读配置与规划格式 |
| `LangChain/knowledge/` | 运行时硬件库：连接卡、上游资料、API、来源锁及本地驱动 |
| `LangChain/tests/`、`firmware/graphics/` | Python 软件回归、独立 C++ 绘图测试 |
| `workspace/` | 本机工程、修订、编译报告、测试计划、导出和任务/聊天数据库 |
| `docs/` | 安装使用、开发指南、当前架构和支持范围 |
| `references/` | 知识库引用的硬件配置清单与来源索引 |
| `temp/` | 临时脚本、构建缓存、服务日志和调试证据 |
| `tools/`、`pio/`、`.secrets/` | 本机工具安装、PlatformIO 数据和凭据，不提交 Git |

完整目录与数据流见 [文件结构](docs/guides/PROJECT_STRUCTURE.md)。历史研究、实验报告、旧示例、个人材料和本机备份不属于公开运行包。第三方资料与许可见 [来源说明](THIRD_PARTY_NOTICES.md)。

## 4. 开发从哪里看

| 要修改什么 | 优先查看 |
|---|---|
| 网页与启动 | `LangChain/app.py`、`Agent-Service.ps1`、`chainlit-config.toml` |
| 主图调度、证据与修复交接 | `hardware_claw/create_runtime.py`、`hardware_claw/coordinator/create_graph.py` |
| 串口观测表、时间线与需求勘察 | `hardware_claw/projects/observability.py`、`hardware_claw/stages/` 下的 `review_graph.py`、`experiment_compiler.py` 和 `experiment_review.py` |
| 选型 / 生成 / 工程审查 | `hardware_claw/stages/`、对应 `prompts/` 与 `skills/stages/` |
| 硬件检索及资料读取 | `hardware_claw/catalog/`、`tools/hardware_catalog.py`、[入库指南](docs/guides/HARDWARE_ONBOARDING.md) |
| 工程、GPIO 表、检查与交付 | `hardware_claw/projects/`、`validation/`、`adapters/compiler.py` |
| 烧录界面、镜像与显式执行 | `hardware_claw/deployment/http.py`、`deployment/ui/`、[烧录指南](docs/guides/FLASHING.md) |
| API 接入与运行上限 | `hardware_claw/api_config.py`、`limits.py` |

上表代码路径除特别注明外相对 `LangChain/`。阶段职责、工具边界和数据流见 [架构说明](docs/architecture/OVERVIEW.md)。

在 `LangChain/` 运行离线回归：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
```

离线回归不调用真实模型，不能代替真实 Agent 或硬件验收。真实集成测试需先明确预算，并保留请求、响应、用量和失败证据。

协作前阅读 [开发约束](AGENTS.md) 和 [Git 指南](docs/guides/VERSION_CONTROL.md)。不要提交 API 密钥、聊天、生成工程、虚拟环境或安装目录；不要手改 Agent 输出后宣称生成成功，也不要加入只为某个工程通过的规则。
