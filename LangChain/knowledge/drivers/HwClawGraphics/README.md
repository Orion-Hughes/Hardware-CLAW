# HwClawGraphics 0.3.0：有界离屏绘图

本地宿主注入包，依赖正式 Adafruit GFX 1.13.0。使用其 `GFXcanvas16` 分配/释放 RGB565 缓冲；不替换 ST7789 驱动，不写入 `lib_deps`。头文件为 `HwClawGraphics.h`、`HwClawSpiBitmap.h`。供不同界面、仪表和动态图形使用，不包含业务场景。

## 屏幕初始化

先按器件资料完成硬件 SPI、`init` 和方向设置；布局取旋转后的 `screen.width()/height()`。`SpiBitmap<Panel>` 需要兼容 Adafruit_SPITFT 的硬件 SPI 屏幕，批量提交不代表已实际显示正确。

## 常用组件：按需阅读

下列是可组合的绘制方法，不是整屏模板，也不是新增库 API。使用本库实现对应组件时，通过显示器连接卡读取所需条目；无关条目不必加载。

- [多行文字与状态栏](components/text-and-status.md)：按行定位、同一栏中的独立字段、长短内容切换。
- [进度条与数字时钟](components/progress-and-clock.md)：值回退、固定宽度数字、按显示值刷新和时间来源边界。

## 固定小区域：尺寸只定义一次

```cpp
// screen 已按实际型号、引脚和方向初始化。
hwclaw::SpiBitmap<Adafruit_ST7789> bitmap(screen);
hwclaw::RegionCanvas label(120, 24); // 自动分配，长期复用，不在每帧重新构造
bool ok = label.begin(8, 12, 0x0000) &&
          label.drawText("READY", 0xffff, 2, hwclaw::Horizontal::center) &&
          label.present(bitmap);
if (!ok) {
  // 保留错误状态；默认Arduino诊断已输出到Serial。
  // 也可读取label.errorName()，不要把失败当绘制完成。
}
```

`RegionCanvas(width,height)` 分配一次，`ready()` 检查是否成功，每像素2字节。不要再单独声明像素数组。`begin(x,y,background)` 使用构造尺寸；内部坐标以区域左上角为(0,0)。小区域最大形状固定；更大的绘图区域用 `render`，不是扩大每次 `begin` 的宽高。

`drawText(text,color,scale,align)` 使用内置单行可打印ASCII字形，无需 `setFont`；垂直居中，可左/中/右对齐。文字/字号放不下返回false，不静默截断或换行。`width()/height()` 返回当前逻辑绘图区域。

同一个区域中多次 `drawText` 共用同一垂直中心；`fillRect` 只改像素，不修改文字原点。多行独立标签优先对每个不相交的字段调用 `canvas.renderLabel(target, box, text, fg, bg, maxScale, align)`：绘制前按宽高选字号，最小字号仍不合适则返回失败、不写该区域；`""` 清除背景。`fitTextScale(box,text,maxScale)` 可独立预计算（0 表示非空文本不能绘制或参数无效）。这两个接口均不负责自动换行、管理字段布局或失败后重试。

## 大区域与首帧：自动分块

```cpp
hwclaw::RegionCanvas painter(64, 16); // 仅分配64×16像素，不是全屏
hwclaw::Rect region{0, 0, screen.width(), screen.height()};
bool ok = painter.render(bitmap, region, 0x0000,
    [&](hwclaw::RegionCanvas &c) {
      // 坐标相对于整个region，不是某个条带；回调仅绘图。
      c.drawRect(0, 0, region.width, region.height, 0xffff);
      c.fillCircle(region.width / 2, region.height / 2, 8, 0x07e0);
    });
```

库自动横向/纵向分块、处理边缘块、裁剪并保持统一坐标，按块批量提交。不计算条带容量、不调整每块原点、不在回调中手动 `begin/present`。

**回调会被重放，只根据同一状态快照绘图。** 采样输入、推进时间/动画/游戏、修改计分和随机数必须在回调外完成，不在回调里再次 `begin/render/present`。回调中的 `drawText` 失败也使 `render` 返回false。

首帧显式 `render` 整个可见区。后续只重画变化区域：重画移动图形旧区域与新区域的并集，先恢复背景/静态图形，再画当前位置。库不猜测业务背景、不保存应用图层、不自动判断变化。子区域绘图仍使用相对该整块区域的坐标，场景位置需减去其左上角。

## 错误与适用边界

- 图元：`drawPixel`、`drawLine`、`drawRect/fillRect`、`drawCircle/fillCircle`、`drawFastHLine/drawFastVLine`、`fillScreen`。在逻辑绘图区域内裁剪是正常操作。
- `begin` 拒绝负位置/零尺寸/超过画布容量。`render/present` 严格拒绝超出旋转后屏幕边界的整个区域，不悄悄裁掉HUD。
- 失败返回false，`lastError()/errorName()`说明原因：`allocation_failed`、`invalid_dimensions`、`invalid_region`、`buffer_too_small`、`target_bounds`、`not_active`、`invalid_text`、`text_too_large`、`owned_canvas_required`。有效的 `begin/render` 清除上次错误。
- Arduino默认Serial输出带区域、容量与目标尺寸的通用诊断，相同错误去重；图形初始化前正常启动串口。可用 `setGraphicsErrorHandler(handler)` 接收 `GraphicsDiagnostic` 替换默认输出。
- 构造可能发生在串口启动之前，构造分配失败只保留原因；串口启动后检查 `ready()` 并输出 `errorName()`，或由失败的 `begin/render` 发出诊断。不要只用短路条件跳过所有错误反馈。
- 成功仅表示已提交驱动，不证明图像内容、物理SPI、帧率或无频闪。分块失败不会回滚已提交部分；应用必须明确错误/重试状态，不能继续宣称首帧完整。
- 旧 `RegionCanvas(uint16_t*,size_t)` 和 `begin(Rect,background)` 只为已有源码兼容；新工程不使用手算容量接口。借用外部缓冲的旧对象不支持自动分块 `render`。
- 本包升级后，旧导出仍携带原版本，不覆盖历史产物。历史工程重新编译前应通过宿主刷新硬件/驱动快照；不能把旧版本清单与新版本文件混用。

依据：正式 [GFXcanvas16 API](../../upstream/drivers/Adafruit-GFX-Library/Adafruit_GFX.h)及[分配实现](../../upstream/drivers/Adafruit-GFX-Library/Adafruit_GFX.cpp)。宿主固定版本和来源，不调用不存在的方法。
