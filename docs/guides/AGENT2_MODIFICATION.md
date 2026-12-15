# 已有工程修改与审查修复

## 职责与数据流

Agent2和Agent3不直接通信，也不注册委派工具。唯一调度者是主Agent：

1. 主Agent用`run_stage(stage=verification)`派发工程审查。
2. Agent3提交正式报告；宿主向主Agent返回`review_report_ref`、整批`review_feedback.repair_requests`和`repair_action`。
3. 仅在用户已要求修复时，主Agent调用`run_stage(stage=generation, generation_mode=modify, review_from=verification交接ID)`。
4. 宿主校验同任务、同工程、当前版本、报告哈希及证据。Agent2读取工程并集中修复；宿主静态检查、编译、导出。
5. 主Agent对新版本重新委派Agent3。旧报告保留，但不能作为新修订的通过证据。

只有缺证据、环境故障或没有明确修改项时，不自动修改固件。本实现每个用户轮次至多派发一次基于正式审查的修复，不是无界自愈循环，也不是数值评分收敛。

## Agent2模式

| 模式 | 入口 | 资料与工程范围 |
|---|---|---|
| `create` | 新建工程或按新选型更新设计 | 必须有有效选型交接；首次由宿主创建工程 |
| `modify` | 已有工程的用户反馈、审查修复 | 从当前保存设计恢复器件集合，不伪造选型成功，不为补交接重跑Agent1 |

未传模式时，已有设计默认`modify`，否则`create`。已确认选型改变器件集合时，自动入口走`create`；显式`modify`拒绝不一致的集合。最近选型未完成仍会阻止生成，不能绕过选型冲突。

## 自动提供的工程背景

`project_background`包括工程ID/版本、原始需求、已有完整设计（含依赖/接线/引脚定义）、宿主GPIO表、文件索引与哈希、当前基础检查和构建状态。它不包含整段聊天，也不默认发送全部源码。

Agent2通过`read_project_file`定向读取源码与README，通过`read_hardware(view=usage)`获取当前正式API/使用资料。覆盖现有完整文件前必须完整读取；文字补丁可以基于已读取片段。编辑创建不可变修订，不删除历史失败。不修改选型范围、不新增项目、不调用仿真或烧录。

引用只接受实际交付的硬件资料ref、背景source_ref、审查反馈source_ref或读取源码返回的source_ref。文件索引不等于已读源码。未知引用会收到具体拒绝项与可用引用清单，不能因引用检查只支持硬件而错误拒绝工程证据。

## 编码前说明与现有README

读齐资料后，Agent2先在已有README中保存一份简短计划，再写入或修改业务源码。计划描述准备实现的功能、启动/正常/异常状态、输入输出关系，以及必要的执行节奏和未知项。modify先读取原README并保留已有说明，只补本轮范围。代码完成后在同一README更新实际行为与未验证项，不新建计划或修改文档，不要求固定标题、表格或业务输出格式。

宿主在既有`generation_detail`中记录`implementation_notes`：前置README的版本、哈希及来源，还有首次源码变更版本。尚未单独保存README计划时，业务源码写入返回`IMPLEMENTATION_NOTES_REQUIRED`且该批不写入；同批首次提交README与源码也会被拒绝。该门槛只检查写入顺序，不解析固定标题，不能证明计划完整或实现正确。历史修订保留原计划。

## 修改项处理记录

有正式`review_feedback.repair_requests`时，Agent2在README的修改说明中保留原问题编号、处理理由、涉及文件及待复核内容，并在已有`GenerationReport`中提交逐项`repair_responses`：

- `changed`：已经修改，关联本轮实际有差异的文件。
- `not_changed`：核对后未改，解释依据；不把审查建议默认视为正确。
- `blocked`：仍有阻碍，使用blocked/needs_input报告，不提交无阻碍候选。

宿主阻止问题编号遗漏/重复/未知、引用不存在的文件，以及用未变文件或仅增加版本号证明修改。文件变化按阶段开始至结束的实际哈希差异记录，包括编译收尾修改；不把曾改过但最后已还原的文件算作净变化。README正文仍是模型说明，不自动解析标题或证明说明与代码语义一致。

`implementation_notes`、`change_summary`与`repair_responses`保存在原阶段详细记录，并通过主Agent已有的`read_task_evidence(kind=stage)`读取。它们不改变原审查结论，也不把changed自动转换为resolved；新版本仍需Agent3独立复核。普通用户修改没有审查编号时，使用原README说明及宿主差异记录，不编造编号。

## 两种故障交接不要混用

- `review_from`：已完成Agent3审查交接，处理整批明确工程缺陷，必须绑定修复前的当前版本。
- `repair_from`：最近一次生成失败的诊断续修入口，保留原有的一轮一次等限制；不是Agent3报告ID。

编译/导出成功不表示缺陷已消除。最终结论来自新版本独立审查及实际取得的证据。仿真执行默认仍关闭，由宿主另行授权，模型不能自行开启。

实现入口：`coordinator/service.py`、`stages/generation_context.py`、`stages/generation.py`、`stages/generation_records.py`、`stages/project_review_records.py`。软件回归：`tests/test_generation_modify.py`、`tests/test_generation_records.py`；fixture不替代真实Agent与硬件验收。
