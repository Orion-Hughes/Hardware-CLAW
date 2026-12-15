#pragma once

#include <cstddef>
#include <cstdint>

using std::size_t;

struct TwoWire {
  size_t operations = 0;
  size_t failAt = 0;
  bool failBufferedRead = false;
  bool failBufferedWrite = false;
  uint8_t id = 0x55;
  uint16_t coefficients[11]{408, uint16_t(-72), uint16_t(-14383), 32741,
    32757, 23153, 6190, 4, uint16_t(-32768), uint16_t(-8711), 2868};
  uint16_t rawTemp = 27898;
  uint16_t rawPressure = 23843;
  uint8_t command = 0;
  uint8_t pointer = 0;
  uint8_t tx[2]{};
  uint8_t rx[2]{};
  size_t written = 0;
  size_t readable = 0;
  size_t offset = 0;

  void beginTransmission(uint8_t address);
  size_t write(uint8_t byte) { return write(&byte, 1); }
  size_t write(const uint8_t* bytes, size_t count);
  uint8_t endTransmission(bool stop);
  size_t requestFrom(uint8_t address, size_t count, bool stop);
  int read() { return offset < readable ? rx[offset++] : -1; }
};
