# 编译与VS Code交付

适用template=vscode；依赖版本的写操作不能并行。
1. get_project，查询所选硬件，load_skill读取hardware_selection与firmware_and_observation。
2. update_project_design→scaffold_project(expected_version)。后者从只读模板生成platformio.ini、wokwi.toml、diagram.json，不写业务源码。load_template("esp32s3_vscode")可查看固定模板。
3. write_project_files保存src/main.cpp与README.md。README包含启动状态、输入输出/单位、周期、操作/串口命令和限制，未知项明确说明。固定配置不要自行改写；设计变更后再次scaffold。
4. Agent2写齐文件后提交GenerationReport候选。宿主执行check_project_files→compile_project；工具不直接注册给当前Agent2。
5. 编译失败由宿主将诊断集中反馈，Agent2修复后再检查编译，在统一预算内迭代；相同错误连续无进展时停止。不得削弱检查或替换假固件，不要求用满预算。
6. compile pass→宿主export_project，导出simulation文件夹和ZIP，并程序生成_hwclaw验收资料与清单索引。Agent2不手写版本、GPIO表、构建事实、哈希或自评分。当前不运行Wokwi CLI/MCP；修改文件后旧检查和编译结果失效，重新检查编译。
7. ready_for_vscode只确认可打开交付，给用户simulation_folder路径，另报simulation/behavior=not_run及未验证范围。失败或unsupported证据若已存在也不得称功能通过。

用户VS Code打开simulation文件夹→安装Wokwi插件并激活自己的授权→Wokwi: Start Simulator。交付包含固件，不需再次编译；修改源码需要重新编译。
限制：当前为登记的ESP32-S3 N8/8MB、无PSRAM仿真基线；具体范围由受控模板与导出handoff.target给出。README是实现声明，不是验收标准。该构建不证明实物N32R16V布局兼容，不支持任意自定义分区/OTA/文件系统或自定义芯片资源。

参考：https://docs.wokwi.com/vscode/getting-started 、 https://docs.wokwi.com/vscode/project-config
