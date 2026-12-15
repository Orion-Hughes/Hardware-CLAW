# 多行文字与状态栏

适用：使用 `HwClawGraphics` 的屏幕；坐标按驱动完成旋转后的 `width()/height()` 计算。先给每个标签分配独占矩形，再决定对齐方式。以下片段接收已初始化的显示目标与长期复用的画布，不负责驱动初始化或首帧背景。

```cpp
template<class Target>
bool paintLabel(hwclaw::RegionCanvas &canvas, Target &target, hwclaw::Rect box,
                const char *text, uint16_t foreground, uint16_t background,
                uint8_t scale, hwclaw::Horizontal align) {
  return canvas.renderLabel(target, box, text, foreground, background, scale, align);
}
```

**多行文字。** 逐行调用，每次传不同且不相交的 `box`。`drawText` 不接收坐标、不识别换行，`fillRect` 不会移动文字原点。在一个大回调里重复调用 `drawText`，各行仍会共享一个垂直中心。使用可打印 ASCII；默认字形按每字符 `6 × scale` 宽、每行 `8 × scale` 高预留，再给行间距和边距留空间。对可变文本，先按词拆成能放下的行，超长单词可继续拆分；最后一行仍放不下时，明确缩字号、分页或截断并用 ASCII `...` 表示。中文需要另外确认字库与绘制接口，不把 UTF-8 直接传给 `drawText`。

**状态栏。** 首帧给状态栏涂统一背景，再给标题、状态标签或图标分配独立区域。状态变化时重画整个旧字段区域，不能只覆盖新文字占的像素；例如旧文字比新文字长，尾部也应恢复为栏的背景色。`renderLabel` 已经在同一次渲染中提交字段的背景和文字，不要先单独清空同一区域；那会多传一遍像素，也可能露出空白帧。需要清空字段时只传空字符串。文字和图标共用区域时要一起重画，避免某个组件把另一个擦掉。

**刷新与检查。** 首帧画完整背景，然后使用与局部更新相同的 `paintLabel` 和字段矩形逐块画完。`renderLabel` 按宽和高自动缩到能放下的最大字号（不超过 `scale`），空字符串清除背景，最小字号仍放不下则返回失败、不提交该字段的像素；此时业务可用简短的替代文案、扩大矩形或换行。可提前用 `fitTextScale(box, text, scale)` 测正常和最长/异常文案。后续比较格式化后的可见文字和样式，只更新变化字段；更新成功后才记录已显示值。不要在首帧失败后永久停止显示；对布局错误采用可见的短替代或明确报错，对可恢复失败保持待刷新并节流重试。验收至少检查相邻行、左右边界、长值到短值或空值，以及异常恢复。
