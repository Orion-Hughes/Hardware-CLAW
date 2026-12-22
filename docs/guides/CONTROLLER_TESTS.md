# PC 控制实验

用途：直接编译当前工程的可移植 C++ 实现，输入一系列时间戳、采样、按键值，观察状态、计数和输出指令。例如，可以检验“持续输入刚到阈值时是否触发”，但不能据此断言真实采样周期、PWM、接线、机械动作或显示画面正确。它不是 ESP32 模拟器。

## 开启条件

Windows 使用 WSL2，默认发行版名为 `Ubuntu`；如不同，在启动服务前设置环境变量 `HWCLAW_WSL_DISTRO`。发行版使用普通用户，在 Linux 内安装：

```sh
sudo apt install python3 g++ bubblewrap libseccomp2
```

需要能够从 WSL 访问仓库，支持非特权用户命名空间、bubblewrap 的 `--disable-userns` 和 seccomp。部分发行版的应用安全策略可能限制命名空间。不应为此关闭系统安全策略、使用 root 运行服务或在 Windows 上直接执行模型生成的程序。Linux 工作进程也可在具备同样条件的原生 Linux 上运行；这不代表整个产品已在 Linux 上验收。

在仓库根目录的 PowerShell 中检查隔离环境，无需 API 或 Wokwi：

```powershell
cd LangChain
.\.venv\Scripts\python.exe -X utf8 -B -m unittest tests.test_controller_review -v
```

检查 `test_real_isolation_when_installed` 是否实际运行。`skipped` 不是环境验证通过。诊断时可在同一目录执行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -c "from hardware_claw.adapters.controller_runner import capabilities; print(capabilities({'src/example.h': ''}))"
```

宿主先探测隔离编译与执行能力。探测失败或没有候选头文件时不提供 `run_controller_test`，没有绕过隔离的降级路径。有头文件不代表模块一定能脱离板端编译。**关闭 Wokwi 不会关闭可用的 PC 实验；开启 PC 实验也不会关闭原有 Wokwi 策略。** 真实 Agent 仍会调用模型并产生费用。

## 生成和审查的分工

1. Agent2 将需要测试的状态、计时或联锁决策放入 `src/` 或 `include/` 的 C++11 模块。固件调用同一份实现，板端负责采集和输出。工程 README 描述入口、初始化、单位、极性、采样节拍及必要源文件。简单直通工程不强制拆分。
2. Agent3 的功能节点读取原始要求、入口和控制实现，核对实际调用关系。将软件决策登记为 `observable=controller` 的行为，串口、引脚和画面等单独登记。静态筛查节点不运行实验。
3. `run_controller_test` 接收行为编号、含 `main()` 且直接包含工程头文件的 `harness`，以及额外链接的 `.cpp` 相对路径 `units`。宿主只传入当前版本允许的源码快照；编译、运行分开隔离，检查编译器依赖记录。不能传入任意编译参数。每轮审查最多 8 次实验，编译失败也占一次。
4. Agent3 根据原始要求和实验前提解释观测。保存明确的控制结论时，提供 `controller_test_id`、`behavior_ids` 和 `observation_basis`。宿主校验版本、证据及比较方向；不得借用 Wokwi 观测编号。要对失败派修，仍须定位源码并排查其他解释。

## 时间与比较

| 辅助函数 | 语义 |
|---|---|
| `hw_hold(now, ms, tick)` | 在起点调用一次，随后逐毫秒至终点，更新 `uint32_t now`。连续两次调用会重复边界时刻；注意一次性事件。 |
| `hw_first(now, limit, tick)` | 首次返回真时停止，返回相对起点经过的毫秒数；立即命中为 0，超时为 -1。 |
| `hw_require("B1", "入口", valid)` | 前提不成立时，本次该行为的比较作废。 |
| `hw_check("B1", "标签", actual, expected)` | 记录整数、枚举或布尔比较。范围、趋势要转成明确条件。 |

以首次有效采样为时间零点，区分消抖、动作延迟和测试驱动多推进的时间。按接口节拍调用模块，不要把第 N 次采样当成经过 N 个间隔。期望来自需求，不从实测值反推；若只是确认实现中的常量，应与需求验收分开。

## 读取证据

打开 `workspace/<project_id>/.hwclaw/reviews/<run>/review.md`，再按 `C1` 等链接查看 `controller/C1.json`。记录包括工程身份、受测行为、完整实验源码、编译单元、源码摘要、执行输出和逐项比较。源码和测试内容应分开核对。项目交付源码在 `exports/v<version>/simulation/`，检查时要使用同一版。

- `completed` 只表示程序正常退出。编译错误、超时、截断输出或没有有效比较均不能作为功能结论。
- `matches` 只比较实验作者提供的实际值与期望值。一个行为含多条读数时，任一不符都会标记该实验中的该行为为 `fail`，不代表所有读数都错。
- 宿主检查头文件被编译器引用，不能证明调用有意义、实验条件充分或期望正确。若不同实验改变了期望、控制入口或起始状态，先回看原始要求和 `harness`，不要靠多数表决。单靠 PC 实验不得判整机通过。

实现入口：`hardware_claw/adapters/controller_runner.py` 和 `controller_worker.py` 负责隔离；`hardware_claw/stages/controller_review.py` 管理比较和证据；`hardware_claw/tools/project_review_tools.py` 提供工具。以上路径相对 `LangChain/`。
