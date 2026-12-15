// Independent renderer mechanism test, not an Agent-generated application.
#include <Arduino.h>
#include <SPI.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7789.h>
#include <HwClawGraphics.h>
#include <HwClawSpiBitmap.h>
#include "graphics_scene.h"

constexpr int LCD_SCK = 12;
constexpr int LCD_MOSI = 11;
constexpr int LCD_CS = 10;
constexpr int LCD_DC = 9;
constexpr int LCD_RST = 8;
Adafruit_ST7789 screen(&SPI, LCD_CS, LCD_DC, LCD_RST);
hwclaw::SpiBitmap<Adafruit_ST7789> panel(screen);
hwclaw::RegionCanvas painter(64, 16);
int phase = 0;

bool paint(bool dirty) {
  hwclaw::Rect region = dirty ? hwclaw::Rect{15, 105, 70, 31}
                             : hwclaw::Rect{0, 0, screen.width(), screen.height()};
  const int snapshot = phase;
  return painter.render(panel, region, 0, [&](hwclaw::RegionCanvas &c) {
    graphicsScene(c, screen.width(), screen.height(), snapshot, region.x, region.y);
  });
}
void setup() {
  Serial.begin(115200);
  Serial.println("HWCLAW_BOOT");
  SPI.begin(LCD_SCK, -1, LCD_MOSI, LCD_CS);
  screen.init(240, 240, SPI_MODE0);
  screen.setRotation(2);
  screen.setSPISpeed(24000000);
  const bool ok = painter.ready() && paint(false);
  Serial.printf("PROBE phase=0 ok=%d capacity=%u\r\n", ok, unsigned(painter.capacityPixels()));
}
void loop() {
  if (Serial.available()) {
    const int ch = Serial.read();
    if (ch == '1' || ch == '2') {
      phase = ch - '0';
      const bool ok = paint(phase == 1);
      Serial.printf("PROBE phase=%d ok=%d\r\n", phase, ok);
    } else if (ch == 'E') {
      const bool rejected = !painter.render(panel, {0, 0, 241, 240}, 0,
                                            [](hwclaw::RegionCanvas &) {});
      const bool recovered = paint(false);
      Serial.printf("PROBE rejected=%d recovered=%d\r\n", rejected, recovered);
    }
  }
  delay(1);
}
