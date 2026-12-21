# 当前架构与开发入口

## 职责

用户只有“新建工程”一个入口。[完整框图](LANGGRAPH_CREATE_FLOW_PROPOSAL.svg)中，主协调层是 LangGraph 程序：依照阶段结果派发，不额外调用模型决定下一步。节点内保留 LangChain 模型和工具；宿主掌握权限、版本、文件和证据。

| 角色 | 负责 | 不负责 |
|---|---|---|
| 主协调Agent | 理解任务、阶段委派、进度/证据读取和有限修复交接 | 任意Shell、无界重试、未经确认的烧录 |
| Agent1 / selection | 查询连接卡与上游资料、硬件选型、兼容性和选型复用 | 固件生成、虚构缺失参数 |
| Agent2 / generation | 接线设计、固件源码、版本化修改、提交候选 | 手写宿主配置、安装任意库、运行Wokwi或烧录 |
| Agent3 / verification | 静态审查后进行功能实验；生产应用授予受控 MCP 采证权限 | 不改工程；静态节点无仿真权限；执行许可不代表可观测或功能通过 |
| 宿主程序 | 目录/修订、配置生成、GPIO表、静态检查、编译、导出、人工确认的实物上传 | 把编译成功或Agent口头声明当成硬件功能证明 |

## 一次需求的数据流

1. 网页及 CLI 共用 `create_runtime.execute_turn`；新建入口不覆盖已有绑定工程。
2. `coordinator/create_graph.py` 控制 receive、select、generate、review、collect_evidence、repair、deliver；图状态传阶段引用和版本，不转发完整子对话。`coordinator/` 保存原始任务和阶段记录；预算受 `limits.py` 约束。可定位错误与缺证据走不同分支：前者按报告派修并重审，后者满足条件才在同一修订补证一次。
3. `stages/selection.py`读取本地连接卡、驱动API和资料，保存选型报告。
4. `stages/generation.py`读取已选硬件，设计接线；在既有README先保存简短功能/状态计划，再调用工程工具保存源码与修订，最后更新实际行为并提交候选。`generation_records.py`记录计划写入顺序、实际文件差异及逐项修改处理说明，沿用既有阶段证据接口，不把这些记录当作功能验收。
5. `generation_finish.py`接管静态检查、编译和导出；失败时提供有界诊断反馈。不得手改输出后冒充Agent成功。
6. `review_graph.py` 按静态筛查、需求勘察、功能审查执行。静态节点只筛查接线、接口配置和构建/交付，生成绑定本修订的 `static-handoff.json`。勘察节点只看需求和当前请求，保存仅供查漏的 `discovery.json`。功能节点先对照原文读相关实现及 Agent2 的串口事件声明，再登记行为，编排刺激和观测，直接核对宿主展开的时间线和读数绑定。正式应用可通过 MCP 采证；离线策略默认关闭。程序核对证据、哈希和覆盖。只有总体和功能都通过才能交付 `verified`。见[工作台](AGENT3_TOOLS.md)及[评估边界](EXPERIMENT_QUALITY.md)。[持续观测与条件输入方案](AGENT3_CONTINUOUS_OBSERVATION_PLAN.md)尚未实施。
7. 用户在VS Code手动仿真；实物上传在独立网页中选择工程、端口和目标，准备镜像后单击烧录，不重复勾选或弹窗，不交给模型直接执行。宿主仍校验版本、设备和镜像，限制每个计划仅执行一次。

已有设计的工程由Agent2的`modify`模式接收宿主背景，保持同一工程修改，不为补交接重跑选型。Agent3提交错误报告给主Agent；主Agent明确传`review_from`派发集中修复，再对新版本独立审查。两者不直接通信；详见[修改与交接](../guides/AGENT2_MODIFICATION.md)。

## 工具与资料

- `tools/hardware_catalog.py`：`search_hardware` / `read_hardware`。连接卡链接Wokwi模型、驱动API、指导文件；资料从本地来源锁定库读取。
- `tools/project_tools.py`：设计保存、只读配置生成、源码读写/补丁、版本和候选提交等。具体工具范围由阶段注册决定。
- `catalog/`、`knowledge/`：名称/依赖/属性/引脚与来源。正式API、资料状态和实测状态分开维护，不能为单个工程加入答案模板。
- `projects/`：不可变修订、目录保护、GPIO表及VS Code导出；`validation/`提供确定性的基础检查。
- `coordinator/evidence.py`、`projects/source_context.py`：让主协调层读取实际阶段、源码和错误证据。
- `adapters/`与`integrations/wokwi_mcp/`：编译与仿真观察适配。正式入口授权 Agent3 受控执行，直接构造离线策略默认关闭。曾经的真实观测与负向测试不代表新版计划已获实测验证。见[观测指南](../guides/AGENT3_SIMULATION.md)。
- `deployment/`：本机网页、串口枚举、实物构建、镜像校验、人工授权、日志和取消。执行权限不注册给Agent。
- `prompts/` / `skills/` / `templates/`：系统提示、阶段规则、按需技能以及宿主只读格式。不要把演示工程或测试fixture放进生产提示作为答案。

## 仿真与实物构建

共用生成源码与固定Arduino 2.0.17，PlatformIO平台固定`espressif32@6.12.0`，但不是同一份二进制：

| 用途 | 构建 | 报告 |
|---|---|---|
| Wokwi / VS Code交付 | 通用ESP32-S3，8MB，未启用PSRAM | `.hwclaw/build.json` |
| 当前网页实物上传 | 按采购记录N32R16V，32MB OPI Flash，启用OPI PSRAM | `.hwclaw/build-physical.json` |

实物构建在临时快照加入固定参数，不覆盖生成源码、Wokwi构建或旧导出。当前板上已完成写入、UART0运行和显示联调；模组型号仍依据采购记录，未核验丝印或全部内存容量。16MB标称PSRAM不等于已验证应用可用16MB；分区与存储模式不能跨板卡猜测复用。

## 扩展顺序

扩展板卡/硬件先维护有来源的规格与驱动，再做软件检查、真实编译以及独立功能验收。新增观察与执行能力时同时设计输入输出、时限、取消、失败证据和退出条件。约束见[AGENTS](../../AGENTS.md)。
