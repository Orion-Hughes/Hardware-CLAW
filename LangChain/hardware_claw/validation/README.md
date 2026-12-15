# 静态检查与观察结果

`files.py` 检查必需文件、格式、设计与端点、依赖及构建配置等基础一致性；`observation.py` 整理已有观察结果和未支持的验收缺口。静态检查不等于功能验收。

Agent3默认工程审查在`stages/verification.py`及`stages/project_review_*.py`，工具在`tools/project_review_tools.py`，报告保存在工程`.hwclaw/reviews/`。原场景/时间线规划器保留为显式可选模块；执行适配在`adapters/`。运行观测接入、执行判定及自动多轮功能修正尚未接通，不能把静态审查或临时输出当作功能通过与固定验收标准。

后续判定器不得修改需求或被测代码，需绑定工程、工件与测试版本，并保留原始证据。见 [工具边界](../../../docs/architecture/OVERVIEW.md)。
