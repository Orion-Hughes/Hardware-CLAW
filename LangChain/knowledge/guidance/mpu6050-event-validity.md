# MPU6050：事件返回值与读数有效性

适用：硬件卡锁定的 Adafruit MPU6050 `2.2.9`。来源：`upstream/drivers/Adafruit_MPU6050/library.properties` 与同目录 `Adafruit_MPU6050.cpp` 中的 `begin`、`_read`、`getEvent`。

- `begin(address, &Wire)` 用于检查初始化是否成功；它不保证此后每一次读数有效。
- `getEvent()` 填充事件后恒返回 `true`。其内部 `_read()` 没有检查 `data_reg.read` 的结果。不要用 `if (!getEvent(...))` 声称已覆盖读数失败，也不要把事件时间戳当成传输成功的证据。
- 如果需求明确要求发现运行中的读数失败，必须让读取数据的事务本身提供可检查的状态（包括所需字节数），并据此更新或失效读数。独立的 I²C 地址探测只证明探测时收到应答，不证明之后的数据读取成功。若没有这种接口或证据，明确标注该故障路径未验证，不把读数标为已确认有效。
