# 进度条与数字时钟

适用：使用 `HwClawGraphics` 的屏幕；传入的是旋转后的屏幕坐标与已经换算好的可见值。以下片段接收已初始化的目标和长期复用的画布。

**进度条。** 将输入归一化为一个有明确范围的值。数字标签和条形从同一快照计算，并给数字留出最大值所需空间。以下示例刷新整块小条形区域，在下降时自动清除旧填充；0% 无填充、100% 填满内框，边框保留。

```cpp
template<class Target>
bool paintProgress(hwclaw::RegionCanvas &canvas, Target &target, hwclaw::Rect box,
                   int percent, uint16_t background, uint16_t border, uint16_t fill) {
  if (box.width < 3 || box.height < 3) return false;
  const int bounded = percent < 0 ? 0 : percent > 100 ? 100 : percent;
  const int16_t filled = int16_t(int32_t(box.width - 2) * bounded / 100);
  return canvas.render(target, box, background, [&](hwclaw::RegionCanvas &c) {
    c.drawRect(0, 0, box.width, box.height, border);
    if (filled > 0) c.fillRect(1, 1, filled, box.height - 2, fill);
  });
}
```

只在填充像素数或其样式变化时重画条形；百分比文字可独立刷新。先测从小到大，再反向回到低值；留意 0%、100%、进度条回退后的背景，以及数字从三位变成一位后有无残留。

**数字时钟。** 时间来源（RTC、网络、启动后的计时或演示用初值）由应用负责，绘图不读 RTC、不校时。固定宽度的 `HH:MM:SS` 避免对齐漂移，格式化应在分块回调外完成。下一帧只在格式化结果变化时重画数字区域；在显示内容旁标注时间来源，不能把演示时钟标成真实本地时间。

```cpp
#include <cstdio>

// 24小时制；secondsOfDay 是应用取得的时间快照，不是绘制耗时。
inline void formatClock(char (&text)[9], uint32_t secondsOfDay) {
  const unsigned t = unsigned(secondsOfDay % 86400UL);
  std::snprintf(text, sizeof(text), "%02u:%02u:%02u",
                t / 3600U, (t / 60U) % 60U, t % 60U);
}
```

把结果传给独立标签区域；首帧和后续都使用同一个矩形，以 `renderLabel` 处理整串的宽高（例如 3 倍字号至少需要 24px 高）。带闪烁冒号的设计也应明确它自己的刷新状态。演示时钟从接近整分或整天的初值启动，便于检查自然进位；应用应从时间源或经过时间算出显示值，不用“每画一帧就累加一秒”计时。
