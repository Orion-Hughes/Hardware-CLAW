# 输入输出契约

`review_simulation.py`定义Agent3观测目标、登记通道步骤、计划ID与证据分页参数；不接受令牌、路径、执行授权或任意代码。它只支持取证调用链，不新增运行验收判据，默认执行门关闭。

`project.py`定义工程设计模型，`project_review.py`定义当前Agent3整工程审查的小型工具输入；`verification_tools.py`、`verification.py`保留可选测试规划工具及声明式时间线规则。`acceptance.py`区分静态/运行证据与结果，`simulation_mcp.py`定义受控仿真参数。各模块分别维护，不建设强制全局Project IR；主协调交接模型在`coordinator/contracts.py`。模型不计算最终哈希、任意分数或自由拼装整份审查终稿。

规则支持串口数值/文本、数字电平及人工审查；程序校验依据、通道和比较基线并转换，尚不执行或判定通过。`numeric/capture`只提取基线，不猜阈值或产生通过。`acceptance_eligible`排除review、capture和假设依据，仍不证明依据真实支持判据。任意正则只作为受限长度的提取声明保存，后续执行器必须加入运行时资源限制，不可无界执行。

字段以相应模型为准；校验覆盖软件输入结构，不证明硬件功能正确。权限和交接见 [当前架构](../../../docs/architecture/OVERVIEW.md)。
