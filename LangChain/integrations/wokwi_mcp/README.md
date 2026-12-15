# 通用Wokwi MCP返回格式补丁

这是对固定上游提交`940b7237d26f`的本地补丁，不是官方发行版。不修改固件、元件参数或生成工程，不绕过仿真服务。

改动仅包括：

1. 截图从截断的文本前缀改成标准MCP PNG image块。
2. 引脚读取保留原始响应，声明只读数字高低电平、不能读取电压/ADC/PWM；不猜测电压。
3. MCP服务标识包含补丁版本，仿真服务握手仍使用原版版本号和提交。

## 安装/重建

前提：已安装Node.js、npm，以及项目已有Python环境和Wokwi CLI。根目录运行：

```powershell
.\LangChain\.venv\Scripts\python.exe -X utf8 -B LangChain/integrations/wokwi_mcp/build_backend.py
```

脚本校验上游归档和原文件哈希，使用固定pnpm版本及上游lockfile安装构建依赖，默认不执行依赖安装脚本。源码、npm/pnpm缓存与编译文件均留在根目录temp；只有CLI bundle、上游许可证和manifest安装到tools/wokwi-mcp/0.29.0-hwclaw.1。不提交下载依赖或二进制，也不覆盖用户原先的wokwi-cli.exe。

修改补丁必须更新版本号，不能覆盖同版本的不同bundle。服务运行时验证bundle哈希；修改后需要重新安装与测试。构建成功后重启Agent服务。

没有安装修复版时使用原版CLI，保留原版截图截断限制；安装文件损坏时明确报错，不静默回退。先前ST7789 framebuffer读取失败属于历史记录；2026-11-25用相同修复版及真实生成工程已取得完整240×240 PNG。不能据此外推所有模型都支持截图；此补丁不能创造服务没有提供的图像。图片传输可用也不代表画面正确。Agent3另用`view_simulation_image`把已校验像素传给支持图像输入的DeepSeek模型；截图路径/元数据仍不算视觉证据，接口与验收边界见`docs/guides/AGENT3_SIMULATION.md`。

接口边界见[当前架构](../../../docs/architecture/OVERVIEW.md)，回归位于`LangChain/tests/test_wokwi_mcp.py`。测试夹具仅验证通用接口，绝不作为生产Agent生成答案。
