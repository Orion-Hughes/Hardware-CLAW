#include "HwClawBMP180.h"
#include <cassert>
#include <cstdio>

static unsigned waits = 0;
void delay(unsigned long milliseconds) {
  assert(milliseconds == 5);
  ++waits;
}

void TwoWire::beginTransmission(uint8_t address) {
  assert(address == 0x77);
  written = 0;
}

size_t TwoWire::write(const uint8_t* bytes, size_t count) {
  assert(count <= 2);
  if (failBufferedWrite && operations + 1 == failAt) return 0;
  for (size_t i = 0; i < count; ++i) tx[i] = bytes[i];
  return written = count;
}

uint8_t TwoWire::endTransmission(bool stop) {
  assert(stop);
  if (++operations == failAt && !failBufferedWrite) return 2;
  if (written == 0) return 0;
  pointer = tx[0];
  if (written == 2) {
    assert(pointer == 0xF4 && (tx[1] == 0x2E || tx[1] == 0x34));
    command = tx[1];
  }
  return 0;
}

size_t TwoWire::requestFrom(uint8_t address, size_t count, bool stop) {
  assert(address == 0x77 && stop);
  offset = 0;
  readable = count;
  if (++operations == failAt) {
    --readable;
    return failBufferedRead ? count : readable;
  }
  if (pointer == 0xD0) {
    assert(count == 1);
    rx[0] = id;
  } else {
    assert(count == 2);
    uint16_t value;
    if (pointer == 0xF6) {
      assert(command == 0x2E || command == 0x34);
      value = command == 0x2E ? rawTemp : rawPressure;
    } else {
      assert(pointer >= 0xAA && pointer <= 0xBE && pointer % 2 == 0);
      value = coefficients[(pointer - 0xAA) / 2];
    }
    rx[0] = value >> 8;
    rx[1] = value & 255;
  }
  return count;
}

using Status = HwClawBMP180::Status;

int main() {
  TwoWire baseline;
  HwClawBMP180 good(baseline);
  HwClawBMP180::Sample sample{};
  assert(good.read(sample) == Status::Ok);
  // Bosch BMP180 datasheet reference compensation vector, OSS=0.
  assert(sample.pressurePa == 69964 && sample.temperatureDeciC == 150);
  assert(waits == 2 && baseline.operations == 30);
  baseline.rawPressure += 1200;
  assert(good.read(sample) == Status::Ok && sample.pressurePa > 69964);
  assert(baseline.operations == 36);  // calibration cached across good samples

  // Fail each individual startup or acquisition transaction, then recover.
  for (size_t point = 1; point <= 30; ++point) {
    TwoWire bus;
    HwClawBMP180 driver(bus);
    bus.failAt = point;
    sample = {123, 456};
    const auto status = driver.read(sample);
    assert(status == Status::BusWriteFailed || status == Status::ShortRead);
    assert(sample.pressurePa == 123 && sample.temperatureDeciC == 456);
    assert(bus.operations == point);
    assert(driver.read(sample) == Status::Ok && sample.pressurePa == 69964);
    // Fail during a later pressure read of a previously valid sensor.
    bus.failAt = bus.operations + 6;
    bus.failBufferedRead = true;
    assert(driver.read(sample) == Status::ShortRead && sample.pressurePa == 69964);
    const auto afterLoss = bus.operations;
    assert(driver.read(sample) == Status::Ok && bus.operations == afterLoss + 30);
  }

  TwoWire bus;
  HwClawBMP180 sensor(bus);
  bus.id = 0;
  assert(sensor.read(sample) == Status::WrongDevice);
  bus.id = 0x55;
  bus.coefficients[3] = 0;
  assert(sensor.read(sample) == Status::InvalidCalibration);
  bus.coefficients[3] = 32741;
  bus.coefficients[10] = uint16_t(-4743);  // first compensation divisor is zero
  assert(sensor.read(sample) == Status::InvalidSample);
  bus.coefficients[10] = 2868;
  bus.failAt = bus.operations + 25;
  bus.failBufferedWrite = true;
  assert(sensor.read(sample) == Status::BusWriteFailed);
  assert(sensor.read(sample) == Status::Ok && sample.pressurePa == 69964);
  std::puts("PASS: BMP180 reference vector, transaction faults and recovery");
}
