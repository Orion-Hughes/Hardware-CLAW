# Agent3 仿真观测与运行评价

正式网页及CLI通过`hardware_claw/application.py`统一配置`SimulationPolicy(enabled=True)`，Agent3可自主使用MCP观测及截图视觉输入，每次审查最多10个启动/重启额度，无需用户在消息里重复授权。`/hardware-claw-health`返回当前生效的权限及限制，主Agent通过`get_task_state.runtime_permissions`读取同一策略。恢复旧对话及每轮重新注册执行器均保留宿主权限；历史账本不清零。

直接构造离线Coordinator/SimulationPolicy仍默认禁用；模型和用户消息不能通过工具参数提权或绕到Agent2运行仿真。授权不代表后端已就绪、额度充足或功能验收通过。本文后面的早期测试记录保留当时的默认配置，不代表现行正式入口。

显示方向需分别核对像素与画布摆放。MCP截图通过`framebuffer:read(partId)`取得器件像素缓冲，不是整个diagram画布。`top/left`只改变位置，部件顶层`rotate`改变画布上的元件朝向，固件旋转改变控制器写入方式。当前宿主明确生成`rotate: 0`；ST7789限定配置见`LangChain/knowledge/guidance/st7789.md`。不要通过旋转截图掩盖工程错误，也不要凭尚未完成首帧的黑屏判稳态故障。

## 运行顺序

1. 程序固定审查工程、版本及已有构建证据。`inspect_project`返回登记的输入/输出通道、执行策略和局限，通道能力是资料声明，不是后端实测。
2. Agent3先提出要观察的疑点。可以关联`request_additional_evidence`已返回且`method=simulation`的Q编号，也可以只说明新的观测目标。
3. 首选 `prepare_experiment`，由 Agent3 描述具名步骤和比较方法，程序展开、绑定和检查动作。保留 `prepare_simulation_observation` 和 `prepare_mcp_observation` 兼容入口。准备阶段离线检查构建/电路绑定，保存计划，返回 `plan_id` 及 readiness，不读取令牌、探测 CLI、启动后端或补编译。
4. 三个准备入口直接返回计划和 `unplanned`。功能节点核对刺激、保持时长和读数窗口，必要时重新准备计划，不另调用模型审批。
5. 工程、计划和绑定行为未变、宿主开启执行且 readiness 和会话预算满足时，`run_simulation_observation(plan_id)` 可启动独立 MCP 会话。被改动的计划不能占用启动额度。
6. 获授权时，宿主自动启动、执行整批动作、限时尝试停止并关闭SDK连接；保存原始证据、状态和`observation_id`。同一计划再次调用只返回已有尝试，不自动重试；超时、取消和失败同样计入已尝试次数。

启动或重启失败且 CLI 的 stderr 明确返回本月 CI 分钟耗尽时，宿主标记 `WOKWI_CI_QUOTA_EXHAUSTED`。本轮剩余可执行会话归零，不再启动或自动补测，已有记录仍可读取；缺少证据的行为保持 `unverified`。不修改授权，不永久锁定后续审查。单独的 `Connection closed` 或固件串口文本不会触发此判定。
7. 执行结果的`evidence_bundle`成批提供计划中的实际读取结果，每项包含`evidence_ref`、来源哈希与已交付行范围；正文总计最多24000字符，每份沿用资源行数/字符上限，剩余内容给出明确`next_read`，可用`read_review_resources`批读。原始MCP文件仍完整保留，不逐个重读确认或管理文件。
8. Agent3依据需求/规格与实际观测，正常保存`runtime/pass`或`runtime/fail`。程序要求引用本轮实际采集且已交付的`observation:...`资源，并绑定需求行或已读规格；提交及后续交接重新核对证据身份与哈希。缺证据的其他命题仍为`unverified`。
9. `read_simulation_observation`用于必要的原始证据诊断与分页，不重新仿真。通常无需重读已经成批提供的正文。

模型不填写固件路径、项目路径、输出路径、令牌、MCP命令行、时间线绝对索引或任意执行代码。宿主负责初始启动和最终清理；完整MCP批次可以请求中途启停、恢复和重启。每次运行相互独立，不跨工具调用保留仿真状态。

## 观测工具

| 工具 | 模型输入 | 程序输出 |
|---|---|---|
| `prepare_experiment` | objective、具名 steps、可选 observations、checks、可选 Q 编号 | plan_id、展开时间线 timeline、提示 timing_notes、各行为的刺激 stimuli 和取证绑定 bindings、readiness |
| `prepare_simulation_observation` | objective、可选Q编号、顺序set/write/read步骤 | plan_id、转换后动作数、读取索引、readiness、执行开关状态 |
| `prepare_mcp_observation` | objective、可选Q编号、完整actions | 同一plan_id体系，检查实例/引脚、路径、动作数和启动/重启额度 |
| `run_simulation_observation` | 本轮 prepare 返回的 plan_id | 禁用/前提错误，或保存的观测ID、执行状态、证据清单与可引用的有界观测包；不是自动功能评分 |
| `read_simulation_observation` | observation_id、可选清单内文件、offset/limit | 元数据，或经过身份/哈希核对的原始内容分页 |
| `view_simulation_image` | observation_id、已返回的screenshot文件名 | 真实PNG像素的多模态工具消息和对应evidence_ref；不运行仿真 |

### 从 Agent2 观测表到具名计划

Agent2 在工程 README 写四列 Markdown 表 `event | contains | clock_ms | meaning`：事件 ID、串口完整行中的固定子串、紧接十进制毫秒的前缀（没有填 `-`）、产生条件及含义。不要求特定业务日志格式。程序按修订提取，检查重名、子串歧义及源码内能否找到对应字面量；动态拼出的标签可能被排除。导出文件为 `simulation/_hwclaw/observability.json`，审查通过 `inspect_project.capabilities.observability` 获取 `events` 与 `issues`。登记不证明消息可达，也不定义功能应当如何表现。

`prepare_experiment` 中每个步骤有唯一 `id`。按 `inspect_project.capabilities` 给出的实际通道选择操作：

- 前台 `steps`：`set(channel,value)` 改变输入或写串口，可加 `duration_ms` 指定到下一步前的等待，不自动恢复。`press(channel,duration_ms)` 按下登记的二值按键并自动松开；`pulse(channel,value,duration_ms,restore)` 显式给恢复值。`delay(duration_ms)` 只等待。若保持期间还要改变其他输入，拆成两次 `set`；仅需读数时无需拆分。
- 稳态比较：在 `observations` 中用 `during` 引用有时长的输入或 `delay`，程序把较短的串口窗口或单帧读数居中放入该段。例如保持 1500 ms、采样 900 ms，窗口是第 300–1200 ms。居中不代表信号已经稳定；要在等待结束时读，改用 `after=等待步骤ID`。
- `wait_event(event,timeout_ms,since?,until_event?)` 等待本版登记的串口事件。`since` 是先前输入 ID，默认最近输入；首次输入前可匹配启动缓冲。相同起点的连续等待按顺序取新事件。若下一输入必须发生在某状态内，`until_event` 填该状态的退出事件 ID。下一输入发出前再次刷新：已看到退出（包括同批到达）则记 `window_expired`。未触发、窗口已过或相关记录断档时，不发后续依赖输入，已安排的独立后台读数继续收尾。不能因此判固件失败。
- 前台 `observe(duration_ms,since?)` 是阻塞采样，只能在首次输入前或末次输入后使用。无输入时先建立新水位；有输入时默认从最近一次具名输入前的水位回看，再采指定时长。要覆盖多次输入，在末尾指定 `since=第一项相关输入ID`。持续记录本身不会自动扩大每项证据的取样范围。
- 后台 `observations`：为 `observe` 或 `snapshot` 指定 `after` 和可选 `offset_ms`。偏移从输入写入返回（按下而非松开），或 `delay/wait_event/前台 snapshot` 完成开始算。输入零偏移的串口窗口沿用输入前水位，其他后台采样从自己的首次读取建立基线。等待事件不消耗采样证据。首次输入前的串行 `snapshot` 及被无刺激基线判据引用的读数必须先成功；其他后台空窗口不拦截输入。
- `snapshot(channel)` 读取登记输出，`channel=status` 只表示仿真器状态。`snapshot(part_id)` 请求器件像素。器件存在不保证支持截图。只有分析仪数据脚已接线、输出清单包含 `vcd` 时才规划对应采集。
- 每条 `check` 用 `behavior_id` 指向已登记行为，`stimulus` 指向因果输入（仅独立输入前基线可省），`evidence` 指向读取步骤，`comparison` 说明如何区分正确与错误。程序检查引用、操作顺序和相关读数类型，不推断自然语言判据是否合理。

核对 `stimuli`、`bindings` 和 `timeline`：`holds` 按通道记录输入到下一次异值的区间，同值重设不截断；`hold_ranges_ms` 由程序计算，只列已闭合区间。具名计划预览中的 `relative_windows_ms` 以每个行为的刺激为零，列出相对起止区间和可回看的缓冲起点；共同的前置事件等待相互抵消。`foreground_wait_ms` 是前台等待，`total_wait_ms` 还考虑最后结束的后台读取。`next_input` 提醒窗口可能触及、跨越或晚于下一次输入，需核对证据归属。后台窗口不额外串入前台等待，但 RPC、调度延迟和仿真速度仍会影响实际取证，时间线不能证明精确时序。

后台仅允许串口采样、非清空串口快照、数字引脚、状态和截图。VCD 仍串行；含后台读数的批次不得清空串口或中途启停、恢复、重启。前台等待和所有采样/事件窗口保守相加不得超过 150 秒，含偏移的最迟计划结束时间也不得超过 150 秒。底层兼容入口仍可串行采样，复核时应检查其对后续输入的延迟。

### 持续时间线 v2：怎样看执行结果

**先定判据，再选端点。** 核对当前版本源码和观测表，在 `event_roles` 区分周期 `sample`、输入确认 `input_ack`、状态切换 `transition`、完成 `completion` 和不明 `unknown`。角色是模型对打印点的解释，不是宿主证明。测量某段固件时长时，行为的 `firmware_interval` 写两个事件 ID，缺端点用 `?`；周期读数不是首次达标时间。非时长行为不填。不要用下一段动作的耗时代替此前的等待时间。

**先跑完整过程，再做中断实验。** 已知同钟起止事件时，补全该时钟事件角色，刺激后用 `wait_event` 等终点，并将它和能覆盖起点的读数绑定给该行为。刻意限定时窗或打断才设 `fixed_window=true`，这不豁免正式时差取证。等待总额超限会给出具名步骤与调整量，不能为了凑预算截断要测的过程。`since` 只能引用前面的输入步骤，不引用等待或读数。

`interval_scopes` 按行为列出计划的终点等待和之前插入的其他输入；未绑定终点时只列到最后一个绑定读数步骤之前。它不推断输入是否影响固件，也不替代后台观测的实际截止时刻。`missed_gate.planned_controls` 对照 `send_seq` 定位计划值和实际发送，空值表示索引中没有对应发送记录，不能据此断定器件故障。

**区分必需读数与辅助观测。** `checks.evidence` 的每一项都必须取得；一条全程串口记录可供多个行为共享。只要求某状态下看到某画面时，绑定状态事件和截图即可；事件后没有周期输出时，额外局部采样可能为空。普通空采样不会拦住独立截图，但会让绑定它的行为缺证据。必要的基线失败或等待超时仍阻断后续操作。

**复盘真实时间。** `actual_timeline.firmware_edges` 给出同一声明时钟的相邻事件及差值。`behavior_reads` 下的 `measured_intervals` 仅收录本会话中刺激后、由该行为正式串口读数覆盖的相邻端点。未知事件、时钟回退、断档等可使配对中断；先核对两端确属同一次过程。若缺少测量就保留时长未验证，独立评价已经看到的状态或画面。不要用宿主等待、输入回执或其他会话的读数补齐。

同一事件可在一次会话中反复出现。若某项绑定了终点 `wait_event`，时差必须结束在该等待实际命中的串口行。测多轮时逐一绑定对应的终点等待；共享长记录只补充上下文和起点，不能用后一次完整过程替代前一次未能配对的终点。未绑定终点等待的限时对照仍按实际采样范围列出相邻事件。

准备时，`serial_traces` 显示有输入锚点的串行串口读数：`from_input` 是回看的起点，`extra_ms` 是收尾追加的等待，不是整段记录长度。跨段判据可共享同一条正式读数。`timing_notes` 会提示同一器件在同一锚点、同一偏移安排了多张截图；这只是提醒，不会阻止执行或替模型推断状态。

新 `prepare_experiment` 计划默认使用 v2。`timing_notes` 提示启动前提、恢复边界、重复设置、未松开和串口覆盖范围等风险，只供 Agent3 核对，不是错误裁决。旧计划和底层入口沿用原调度方式。

每个 `wait_serial` 的 `held_controls` 列出等待时计划保持的通道值、来源步骤与动作索引，包含 `press` 的松开和 `pulse` 的恢复。未设置的通道不猜初值，串口写入也不是持续控制。用它对照源码中的状态进入条件，检查是否漏掉输入变化；这不是 MCU 已采到输入的证据。

一次会话只有一个串口采集器，轮询非清空累计缓冲，按增量保存完整行；起始缓冲、跨次半行、断档、超时和容量限制分别记录。`press/pulse` 恢复不等待并行截图；异常退出会尝试恢复，未确认时查看 `release_status`。这是宿主侧调度，不保证后端并发、无损或实时响应。

1. 先看 `halt`、`actual_timeline.inputs` 和 `events`，按 `seq` 对照控制发出、应答、事件首末记录和次数。`host_ms` 是宿主会话时间，`firmware_ms` 来自声明的日志字段，不跨时钟相减。应答不等于固件已采到输入。
2. 检查 `gaps`、`truncated` 和各读数窗口。要定位原始行，用 `read_simulation_observation(observation_id,filename="timeline.json",offset=...)`，起点取 `step_offsets` 或事件 `first/last.offset`，按 `next_offset` 续读。偏移是脱敏文件中的字符位置。文件未生成或被截断时不能假定记录完整。
3. `timeline.json` 是诊断轨迹，不替代已绑定和交付的 `evidence_ref`。正式结论仍用读数、波形或已查看的图像；若错过窗口，须说明缺口。截图是离散取样，不是持续录像。

### 兼容入口

`prepare_simulation_observation` 使用 `inspect_project.capabilities` 给出的通道：

- `set`：模型控制项及有限数值，程序检查来源、范围和整型要求。
- `write`：向固件串口写入字符串；只有固件实现的协议才有业务效果。
- `read`：串口快照、仿真器状态、登记且已接线的数字端点，或有已登记逻辑分析仪时的VCD。
- `wait_before_ms`：在该步骤前等待；程序拆成受限等待动作，不把宿主时间冒充精确仿真时间。

完整入口开放固定后端全部11个MCP工具：start、stop、resume、restart、get_status、write_serial、read_serial、read_pin、set_control、take_screenshot、export_vcd；另可list_tools、list_resources、read_resource（仅diagram.json/wokwi.toml）和wait。实例与来源引脚见`inspect_project.simulation.parts`；模型不自行传入文件路径或凭据。Agent2没有这些观测工具。

PNG先返回经完整性、CRC/像素流、哈希和版本校验的文件路径/尺寸；只有`view_simulation_image`将实际像素作为`image_url` Base64块发送到模型。程序在包含图片的请求成功得到模型响应后，登记截图哈希、工具调用ID与请求序号；仅此类截图引用可使用`screenshot_pixels`视觉证据范围。只有保存图片、返回路径、准备消息或失败的模型请求均不算实际视觉输入。

当前`deepseek-flash`官方API支持tool消息中的图片块。已安装的`langchain-deepseek`仍将tool块序列化为字符串，因此项目内`adapters/deepseek_vision.py`仅恢复实际多模态ToolMessage的内容数组，不修改第三方安装文件、不把普通JSON文本解析成图片。完整像素保留在本地请求记录，工具事件仅保存哈希及元数据；不要提交这些运行文件。视觉输入并不保证模型判断正确；单帧不证明动画、频闪或时序。

VCD返回可分页原文及基本格式/时间戳/记录统计，不等于已有PWM或协议自动验收器。工具清单、仿真状态、资源正文和PNG元数据不能单独支持固件运行通过/失败。

2026-11-25实测：SSD1306与现有ST7789均能返回完整PNG，先前ST7789 framebuffer不可用的记录已不适用于本次观测；不意味着所有模型都支持截图。早期ST截图为黑帧，后续截图出现局部图形，图像传输可用与完整界面正确仍是两件事。

### 图片输入与独立故障试验

已真实验证DeepSeek的tool图片输入。正常电位器屏幕同源码副本在0/50/100%显示相应数字和进度条，Agent3看图后正式提交报告。随后在独立副本注入文字/背景同色，主Agent收到Agent3视觉失败报告，调用Agent2修改，再独立派发Agent3仿真复核；新截图文字恢复，但终稿在总预算阈值处停止，不能称完整验收通过。

同时记录两项未修复质量问题：Agent3把不存在的`canvas.setFont`要求当成根因；Agent2代码虽修了颜色，README却重复这个不实调用。截图能支持“文字不可见”这一现象，不会自动证明模型解释的因果或建议正确。原报告、修改和失败证据都保留，没有人工修补产物。下一步需要事实/根因/假设分开及文档与源码差异复核，不应靠工程特例掩盖。

本轮66次响应，1987445输入＋22201输出＝2009646 reported tokens，阶段总耗时362.407秒，4/6个启动额度；最后在途响应越过200万阈值9646后停止，未追加模型/仿真。正常备份、每轮输入与响应、费用统计和截图见本机`temp/agent3-mcp-live/vision-trial-20261125-a/RESULTS.md`。默认生产执行门仍关闭。

## 必须区分的结果

- 准备成功不等于具备构建前提，更不等于已启动仿真。
- 工具包装器`execution_status=ok`只表示返回了结构化记录；实际运行看`data.execution_status`及逐动作状态。
- 控制接口的确认文本不证明固件已经响应。
- 串口只证明固件报告了文本，不证明电机角度、屏幕内容或电气状态。
- 数字端点只能判断高低电平，不能据此判断电压、ADC值、PWM频率/脉宽或机械动作。
- 停止确认只记作`stop_acknowledged`；清理超时或出错记`stop_unconfirmed`，不假称远端已经完全停止。
- 已取消“运行项只能未验证”的固定限制。Agent3依据真实观测评价具体命题，程序汇总必要运行项得到`functional_verdict`：有失败为`fail`，有必要缺项为`unverified`，所有必要且适用的运行项通过才为`pass`。这仍是模型基于证据的审查，不是独立物理测量证明或完整需求覆盖的形式化证明。
- 串口可评价固件报告的输入/输出关系，不能证明机械位置；数字快照不能证明PWM频率/脉宽；没有独立时间依据不判精确时序通过。必须分开已观察命题与尚未采证命题，不将二者混成整项永远未验证。

## 上限和异常处理

沿用既有每次会话64个计划动作（含展开等待，不含宿主启动/停止）、显式等待合计60秒、MCP单请求45秒、会话主体180秒；异常退出另有最多5秒的停止尝试。宿主每个审查实例最多允许`SimulationPolicy.max_sessions`次尝试，默认上限来自`limits.SIMULATION_CALLS`，不代表本轮授权执行。

完整批次按“宿主初始启动 + 显式start + restart”保守预留执行额度，失败不返还，不能在一次SDK连接中无限重启绕过限制。官方stop暂停仿真，resume恢复；结束时关闭SDK服务进程。观测类操作失败保留结果并允许后续独立读取，刺激/管理操作失败则停止批次，防止下游误判。

工程或固件变更、计划文件变化、证据被篡改、缺少构建和未知通道均明确阻止相应操作，不自动编译或修改源码。观测执行期间禁止同时改审查草稿或提交报告；取消/超时保留状态，原始传输失败数据按底层适配器留在根目录temp。中途模型停止的摘要如实区分已采集观测与未确认启动，不再固定声称未仿真。

## 文件位置与开发入口

```text
workspace/<project>/.hwclaw/reviews/<review>/simulation/
  plan-<plan_id>.json
  review-<plan_id>.json
  observation-<observation_id>.json
  state.json
workspace/<project>/.hwclaw/mcp/<adapter_attempt>/
  manifest.json
  response-*.json
  result.json / server.log / optional waveform-*.vcd / screenshot-*.png
temp/mcp-simulations/<project>/<adapter_attempt>/
  受控运行快照与失败/取消时的原始记录
```

- `contracts/review_simulation.py`：模型面对的步骤及返回ID参数。
- `stages/review_simulation.py`：通道转换、离线准备、宿主执行门、尝试复用、预算与证据读取。
- `projects/observability.py`：按当前工程修订提取观测表和不予登记的原因。
- `stages/experiment_compiler.py`：将具名步骤转为受控动作、读数绑定和时间线。
- `tools/review_simulation_tools.py`：Agent3 的七个观测工具与参数错误反馈。
- `adapters/deepseek_vision.py`：保留官方API支持的多模态tool消息。
- `adapters/vcd_evidence.py`：VCD基本结构与样本检查，不是功能判定器。
- `adapters/wokwi_mcp.py`：复用已有官方SDK/MCP后端；新增离线preflight及异常退出停止逻辑，没有另写仿真协议。
- `tests/test_review_simulation.py`：软件机制与SDK传输替身测试；不是实际仿真或功能证明。
- `tests/test_review_mcp_full.py`：完整入口、PNG/VCD/资源正文、元数据证据边界及启动额度回归。
- `tests/test_review_vision.py`：真实提供方请求转换、PNG像素/来源绑定、失败请求不记交付及元数据不能冒充视觉证据。

本地Git基线：`8b84a72`（接入前检查点，未推送）。后续改动在`codex/agent3-mcp-observation`分支工作树内开发。真实运行授权按轮次和宿主实例生效，不由模型自行扩大。

## 初始增量验证（历史记录，运行判定能力以后续说明为准）

383项Python离线回归通过，最终观测模块定向16项通过。测试包含通道转换与范围检查、64动作/60秒等待限制、准备不读令牌或连接后端、默认执行门拒绝、当前版本/计划/证据篡改保护、超时/取消留痕、模拟SDK停止及限时清理、同一计划不重复执行，以及真实LangChain图中的模拟模型调用。

上述离线回归的执行分支均用替身；令牌、真实进程和网络入口设置了测试断言。该批回归真实LLM API调用0、真实Wokwi MCP/CLI调用0。原始测试日志位于本机`temp/agent3-tools-rewrite/mcp-observation-*.log`。

## 首次授权真实工具链测试

在已有电位器与舵机工程上，宿主单独注入`SimulationPolicy(enabled=True, max_sessions=1)`，直接调用上述三个注册工具；没有调用模型、重新编译、改写工程或烧录。

- 后端为既有上游通用修复版`0.29.0-hwclaw.1`，不是未经改动的官方二进制。
- 一个真实会话完成启动、三次输入设置、四次串口读取、一次状态读取和停止；所有MCP动作返回成功，停止返回确认。
- 电位器位置设为0、0.5、1后，串口稳定输出的ADC值分别为0、2048、4095，固件报告的目标角分别为0、90、180度。
- 改变输入后，串口快照仍可能含少量上一个输入的日志。因此不能将“设置后立即读取的一整段日志”简单视作纯净的单一输入结果；后续判定需处理过渡与采样窗口，不能按工程名称或固定输出硬编码。
- 会话主体耗时15.563秒，工具测试整体16.719秒；状态读取时仿真累计约4.551秒。二者不是同一种时间。
- 工程身份和源码未变化。没有观察机械位置或PWM波形，没有验证自主Agent规划/判定，整工程功能仍未正式验收。

原始记录保存在受Git忽略的项目内`.hwclaw/reviews/<review>/transport-test.json`和`.hwclaw/mcp/<attempt>/`；测试入口和最近记录索引在根目录`temp/agent3-mcp-live/`。该轮授权仅用于独立测试，网页服务仍默认关闭自动执行。

## 自主Agent3真实测试

随后使用生产`VerificationExecutor`、系统提示词与完整注册工具，独立授权30万reported tokens、最多一个MCP会话。没有向模型预填刺激值、预期读数或测试步骤。

Agent3自行读取工程与资料、生成观测方案、执行仿真，逐文件读回三档输入的串口结果。仿真及停止确认成功；没有改工程、编译或烧录。但完整报告未提交：10次真实模型响应后，用量194,510 tokens（输入193,078、输出1,432），测试入口的保守请求预留在第11次请求发送前停止运行。预留以UTF-8字节作为token上界，不能把这次停止描述为实际已用30万token或MCP失败。

整体耗时32.906秒，MCP会话18.579秒。三次单文件证据读取消耗76,705累计tokens，体现了反复传上下文的成本，不是日志本身有这么大。后续可研究通用批量证据读取/受限观测包，保留原始证据索引和分页。

另发现通用错误报告缺陷：异常`StageResult`仍含“未改工程或执行仿真”的固定文案，与实际完成观测矛盾。原记录未改写，执行真相以simulation状态及底层证据为准；不能据该文案否认仿真已执行。此次只记录，未用额外付费重跑掩盖问题。该测试证明自主取证链路，不证明最终验收或模型推理可靠性。完整说明在本地`temp/agent3-mcp-live/AUTONOMOUS_RESULT.md`。

## 运行评价更新后的三项负向测试

390项全量Python离线回归、40项定向回归通过。新增覆盖实际观测引用支持通过与失败、源码/启动确认不能替代运行证据、未提供范围不可引用、证据变更阻止提交及报告交接、有界观测包续读、中止摘要如实保留执行状态。

原工程事先完整备份并逐文件核对SHA-256。三份独立副本各注入一处错误，均通过基础检查和真实编译；负向变更说明不提供给Agent，不进入生产规则或提示词。新流程每项独立运行最多一个真实MCP会话，保留原始证据和失败草稿：

| 负向变更 | 实际检出与报告 | 模型响应 | reported tokens | 审查耗时 |
| --- | --- | ---: | ---: | ---: |
| 信号接到GPIO6，固件仍读GPIO4 | 静态定位错配；观测显示输入通路异常；已提交失败报告 | 9 | 183483 | 63.797秒 |
| LEDC写入把GPIO5作为通道，而配置通道0 | 静态准确定位API误用；已提交失败报告 | 9 | 169492 | 92.906秒 |
| 固件角度固定，忽略ADC输入 | 静态定位常量赋值；运行显示ADC变化而目标角始终不变；已提交失败报告 | 14+1 | 326928+28719 | 60.704+5.906秒 |

第三项最初在完整性检查通过后达到真实token阈值，原停止记录保留；经用户明确追加最多5万tokens授权，恢复原消息上下文与已保存草稿，仅用一次模型响应提交终稿，没有重跑仿真。它不是生产通用断点恢复功能的验收。

合计33次真实响应：输入687328、输出21294、总计708622 tokens；审查耗时合计223.313秒，非总开发耗时。原工程身份未变化，没有烧录实物、修补原工程或让Agent2自动纠错。

**仍存在误报风险**：第二项仿真为`completed_with_gaps`、停止状态`stop_unconfirmed`。模型额外把异常ADC快照判为固件映射错误并提出修改，但缺乏确认模拟时间推进、输入生效与稳定采样的独立证据；不能把它计为额外确认的固件缺陷。该原始结论未被人工改写或隐藏。下一步需改进工具/采样异常与工程错误的区分及观测时间基准，而不是简单允许更多重试。

本机完整结果索引：`temp/agent3-mcp-live/negative-tests/runtime-review-results.json`。正式报告分别位于三个副本自己的`.hwclaw/reviews/<review>/review.md`，失败记录、逐轮输入输出及费用统计与报告共存；不提交Git。

### 在同一会话等待事件和采样

`prepare_mcp_observation` 提供两种宿主组合操作，底层只轮询 MCP 的累计串口，不靠模型逐次读。`wait_serial` 用 `contains` 匹配新增完整行的字面子串，`timeout_ms` 是宿主等待上限。初始游标在启动处，后续 set/write 前建立新游标，连续事件按顺序消费。同一批缓冲中的后续行可以供下一次等待使用；时间线表示接收顺序，不保证与控制 ACK 原子同步。未触发、读取超时或串口历史缺口会中止后续动作并尝试停止会话，结果不是固件失败。

`sample_serial` 默认在本步骤第一次读取时建立基线，收集 `duration_ms` 内收到的新完整行。两者均可选 `since_action`，引用同次启动、未清空串口前的先前输入，从输入前保存的串口位置读取；事件等待依序推进，采样另用独立游标，不会吃掉待匹配事件。两者均可选 `interval_ms`（默认 500）与 `clock_prefix`（紧接十进制毫秒的固件日志前缀）。单窗口最多 90 秒，等待与窗口合计最多 150 秒。`host_offset_ms` 为接收时间；缓存中已接收的行可能是负偏移。`last_read_offset_ms` 到窗口末端没有进一步读数，不能据此证明绝无事件。`firmware_ms` 来自固件，不能与宿主毫秒直接相减。

每个响应型行为用 `stimulus_index` 绑定相关 set/write，其 `read_indices` 必须包括同一次启动内、刺激后的对应输出。独立启动基线可声明 `passive:true`，纯诊断可不登记行为。先收到状态转换再截图也不是显示已经刷新；必要时继续取样核对，检查实际像素。

### 区分实验缺口和功能错误

`actual_timeline.firmware_edges[].last_send_before_receipt` 给出收行前最近的发送位置，仅用于按 `seq` 找到干预或释放，不能证明某次发送导致该事件。读到一次性启动事件后没有新行是正常现象，别再将静默窗口当成必需基线。若固件在保持输入期间报告目标状态，测能否触发时可 `set` 施加、`wait_event` 等状态、再 `set` 恢复；测临界时长仍需独立起点与终点。

`missed_gate` 区分超时与目标在刺激前已经出现。后一种情况应重建初态；原样重放相同的动作前缀、仅修改本次等待超时或后续动作会被拒绝。`followup` 提醒尚可补测的行为，不代表必须用完额度。必需窗口缺读数时，先找同一行为的完整会话；无有效证据则保留行为编号和运行范围，标 `unverified` 并说明如何补测，不给缺证据的结论填 `experiment_observation_id`。

先逐行为看 `behavior_reads.missing_read_indices`（原始步骤索引）和 `halt`（展开后的动作索引，自动启动失败为 `null`）。动作被拒、等待未命中、采样无数据是不同的中止原因；后续步骤没执行不等于工程没有响应。先前独立采齐的行为仍可评价。读数齐全也只代表工具取得文件，不保证刺激生效、时间窗充分或已看过像素。

对限状态干预，`behavior_reads.<B>.stimulus_context` 列出以刺激发送为界、已索引的前一个边沿和下次发送（含释放）前的首个边沿。它不是 MCU 输入确认；空值也不证明没有响应。核对原始读数，确认输入在目标状态内生效。若只在状态退出后才确认输入，不能据此判干预失败。可在进入事件后立即施加刺激，用 `until_event` 防止在已观测到退出后继续发送；该保护不能消除通信延迟。

若两种解释都能成立，用剩余 `sessions_remaining` 在新计划中重建前提，沿用行为编号和判据，只改变最有区分力的条件。同一 `plan_id` 返回缓存。想证明事件没发生时，不能把该事件本身设成唯一取证前提；可用持续运行的独立信号确认采样覆盖，再检查目标响应。没有有效观测就保留 `unverified`；明确违背需求但尚未定位时用 `fail + collect_evidence`。只有能把问题定位到本版工程并排除合理替代解释，才建议主 Agent 派修。
