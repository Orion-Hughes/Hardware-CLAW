#pragma once

#include <stdint.h>
#include <Wire.h>

class HwClawBMP180 {
 public:
  enum class Status : uint8_t {
    Ok, BusWriteFailed, ShortRead, WrongDevice, InvalidCalibration, InvalidSample
  };

  struct Sample {
    int32_t pressurePa;
    int32_t temperatureDeciC;
  };

  explicit HwClawBMP180(TwoWire& wire) : wire_(wire) {}

  // Initialize Wire on the wired pins first. This call does not reconfigure it.
  // Returns Ok only when the current acquisition succeeds; on error 'out' is
  // unchanged. Retries identification and calibration on the next call.
  Status read(Sample& out);

 private:
  static constexpr uint8_t Address = 0x77;
  TwoWire& wire_;
  bool calibrated_ = false;
  int32_t calibration_[11] = {};

  Status readRegisters(uint8_t reg, uint8_t* bytes, size_t count);
  Status command(uint8_t value);
  Status calibrate();
  Status acquire(Sample& out);
};
