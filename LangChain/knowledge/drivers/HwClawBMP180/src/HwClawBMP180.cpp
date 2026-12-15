#include "HwClawBMP180.h"
#include <Arduino.h>

namespace {
uint16_t bigEndian(const uint8_t* bytes) {
  return static_cast<uint16_t>((uint16_t(bytes[0]) << 8) | bytes[1]);
}

int64_t shiftRight(int64_t n, unsigned bits) {
  // Specify arithmetic shift for C++11, even when n is negative.
  const int64_t unit = int64_t{1} << bits;
  return n / unit - (n % unit < 0 ? 1 : 0);
}
}

HwClawBMP180::Status HwClawBMP180::readRegisters(uint8_t reg, uint8_t* bytes,
                                                size_t count) {
  wire_.beginTransmission(Address);
  const auto written = wire_.write(reg);
  // Release the bus on write failure as well. The subsequent read is required
  // to succeed independently of the register-pointer write.
  const auto result = wire_.endTransmission(true);
  if (written != 1 || result != 0) return Status::BusWriteFailed;
  if (wire_.requestFrom(uint8_t(Address), count, true) != count) {
    return Status::ShortRead;
  }
  for (size_t i = 0; i < count; ++i) {
    const int byte = wire_.read();
    if (byte < 0) return Status::ShortRead;
    bytes[i] = uint8_t(byte);
  }
  return Status::Ok;
}

HwClawBMP180::Status HwClawBMP180::command(uint8_t value) {
  const uint8_t bytes[]{0xF4, value};
  wire_.beginTransmission(Address);
  const auto written = wire_.write(bytes, sizeof(bytes));
  const auto result = wire_.endTransmission(true);
  return written == sizeof(bytes) && result == 0 ? Status::Ok : Status::BusWriteFailed;
}

HwClawBMP180::Status HwClawBMP180::calibrate() {
  uint8_t id;
  auto status = readRegisters(0xD0, &id, 1);
  if (status != Status::Ok) return status;
  if (id != 0x55) return Status::WrongDevice;
  for (unsigned i = 0; i < 11; ++i) {
    uint8_t bytes[2];
    status = readRegisters(uint8_t(0xAA + i * 2), bytes, sizeof(bytes));
    if (status != Status::Ok) return status;
    const auto raw = bigEndian(bytes);
    if (raw == 0 || raw == 0xFFFF) return Status::InvalidCalibration;
    const bool signedValue = i < 3 || i > 5;
    calibration_[i] = signedValue && raw >= 0x8000 ? int32_t(raw) - 65536 : raw;
  }
  calibrated_ = true;
  return Status::Ok;
}

HwClawBMP180::Status HwClawBMP180::acquire(Sample& out) {
  auto status = command(0x2E);
  if (status != Status::Ok) return status;
  delay(5);
  uint8_t data[2];
  status = readRegisters(0xF6, data, sizeof(data));
  if (status != Status::Ok) return status;
  const int64_t ut = bigEndian(data);
  status = command(0x34);  // OSS=0, only the upper 16 result bits are needed.
  if (status != Status::Ok) return status;
  delay(5);
  status = readRegisters(0xF6, data, sizeof(data));
  if (status != Status::Ok) return status;
  const int64_t up = bigEndian(data);

  // BMP180 data sheet, section 3.5, OSS=0 fixed-point compensation.
  const auto& c = calibration_;  // AC1..AC6, B1, B2, MB, MC, MD.
  auto x1 = shiftRight((ut - c[5]) * c[4], 15);
  const auto denominator = x1 + c[10];
  if (denominator == 0) return Status::InvalidSample;
  auto x2 = (int64_t(c[9]) * 2048) / denominator;
  const auto b5 = x1 + x2;
  const auto b6 = b5 - 4000;
  const auto b6Squared = shiftRight(b6 * b6, 12);

  x1 = shiftRight(c[7] * b6Squared, 11);
  x2 = shiftRight(c[1] * b6, 11);
  const auto b3 = (int64_t(c[0]) * 4 + x1 + x2 + 2) / 4;
  x1 = shiftRight(c[2] * b6, 13);
  x2 = shiftRight(c[6] * b6Squared, 16);
  const auto x3 = shiftRight(x1 + x2 + 2, 2);
  const auto b4 = shiftRight(c[3] * (x3 + 32768), 15);
  if (b4 <= 0 || up <= b3) return Status::InvalidSample;
  const auto b7 = (up - b3) * 50000;
  auto p = b7 < 0x80000000LL ? (b7 * 2) / b4 : (b7 / b4) * 2;
  if (p > INT32_MAX) return Status::InvalidSample;
  const auto scaled = shiftRight(p, 8);
  x1 = shiftRight(scaled * scaled * 3038, 16);
  x2 = shiftRight(-7357 * p, 16);
  p += shiftRight(x1 + x2 + 3791, 4);
  if (p <= 0 || p > INT32_MAX) return Status::InvalidSample;
  out = {int32_t(p), int32_t(shiftRight(b5 + 8, 4))};
  return Status::Ok;
}

HwClawBMP180::Status HwClawBMP180::read(Sample& out) {
  auto status = calibrated_ ? Status::Ok : calibrate();
  if (status == Status::Ok) status = acquire(out);
  if (status != Status::Ok) calibrated_ = false;
  return status;
}
