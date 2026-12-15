#pragma once
#include <stdint.h>
#include <stddef.h>
class Print {
public:
  virtual ~Print() = default;
  virtual size_t write(uint8_t value) = 0;
  size_t print(const char *text) {
    size_t count = 0;
    while (*text) count += write(uint8_t(*text++));
    return count;
  }
};
