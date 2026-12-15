# DS1307 I²C 时钟速率

来源：[Analog Devices DS1307 数据手册](https://www.analog.com/media/en/technical-documentation/data-sheets/ds1307.pdf)，“AC Electrical Characteristics” 表的 `fSCL` 与 “I²C Data Bus” 章节。

DS1307 芯片支持 Standard-mode I²C，SCL 最大 100 kHz；不要以 400 kHz 访问实物芯片。共享总线依据所有器件和板卡的规格取共同支持的速率。这是芯片规格，不构成对采购模块的确认，也不声称 Wokwi 会拒绝超速访问。为便于同一固件后续适配实物，仿真工程也优先采用符合这一规格的设置。

## 固定版本驱动的读数状态

本卡锁定的 RTClib 实现见 `upstream/drivers/RTClib/src/RTC_DS1307.cpp`。`begin(&Wire)` 只验证初始化时可找到器件。`now()` 返回 `DateTime`，但不会检查内部 `write_then_read` 的返回状态；`DateTime::isValid()` 只能检查日期时间字段，不能证明总线读取成功。`isrunning()` 解释 Clock Halt 位，不是独立的通信检查。

若需区分不可用、停走和有效时间，只有检查读事务与所需字节数后才能据读到的 Clock Halt 位和时间字段作判断。数据有效性与上一次可用时间分开：运行中读错时，旧时间不得继续当作当前时间；需要保留时明确标示为旧值。恢复后用新的有效读取解除故障。不要在读取异常后自动设时。
