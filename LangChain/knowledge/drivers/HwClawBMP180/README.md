# Checked BMP180 acquisition

Call `Wire.begin(...)` with the diagram's SDA/SCL before using the library.
Use `#include <HwClawBMP180.h>` and `HwClawBMP180 barometer(Wire);` with the
already-configured bus. Do not initialize the shared bus again in this driver.
`HwClawBMP180::Sample sample{};` and `barometer.read(sample)` return a fresh
sample only when the return value equals `HwClawBMP180::Status::Ok`. The result
contains `pressurePa` and `temperatureDeciC`. Divide by `100.0f` for hPa or
`10.0f` for °C as needed. An error leaves the output unchanged; do not publish it
as a fresh sample. A later call retries identification and calibration.

The library uses synchronous BMP180 OSS=0 conversions (two 5 ms waits,
plus bus transactions and any bus timeout), so it is not a real-time or
nonblocking interface. A successful result establishes I²C operation success,
not sensor accuracy or module compatibility. The board/model mapping, bus
speed, and supply remain separate from this API.

Registers, calibration order, conversions and compensation: Bosch Sensortec
BMP180 data sheet BST-BMP180-DS000-09, sections 3.5 and 5.4. The upstream Adafruit
BMP085 driver disclosed the transport-status gap that this independent interface
addresses; neither that driver nor Adafruit BusIO is linked by this bundle.
