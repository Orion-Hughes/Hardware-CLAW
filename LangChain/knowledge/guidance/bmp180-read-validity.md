# BMP180：气压读数与事务状态

当前硬件卡使用随工程安装的 `HwClawBMP180`。只有 `read(sample)` 返回 `Status::Ok` 时，`sample` 才代表本次有效气压与温度。`pressurePa` 除以 `100.0f` 即 hPa。失败时 `sample` 不会改写；只更新该来源自己的可用状态，下一次读数会重试设备识别和校准。不能把上一次有效样本当作本次成功。

旧工程可能引用 Adafruit BMP085 Library `1.2.4`；其 `readPressure()` 不返回成功标志，`read8`、`read16` 和 `write8` 不检查 I²C 操作结果。范围检查、正值或地址探测均不能弥补这条证据缺口。当前版本不需要该库，也不把本地包写入 `lib_deps`。
