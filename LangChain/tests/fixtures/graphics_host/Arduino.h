#pragma once
// Host-only Arduino compatibility, not a fake Adafruit renderer.
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <string>
using String = std::string;
class __FlashStringHelper;
inline double radians(double degrees) { return degrees * 3.14159265358979323846 / 180.0; }
#define PROGMEM
struct HostSerial {
  int printf(const char *format, ...) {
    va_list args;
    va_start(args, format);
    int result = vprintf(format, args);
    va_end(args);
    return result;
  }
};
extern HostSerial Serial;
