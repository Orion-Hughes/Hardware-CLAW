// Test executable only. Actual pinned Adafruit GFX plus actual local bundle.
#include <HwClawGraphics.h>
#include <cassert>
#include <cstring>
#include <fstream>
#include <iostream>
#include <vector>
#include "../graphics_scene.h"
#ifdef HWCLAW_TEST_COMPONENT_DOCS
#include "documented_components.h"
#endif

HostSerial Serial;
static bool rejectAllocation = false;
void *operator new(size_t bytes, const std::nothrow_t &) noexcept {
  return rejectAllocation ? nullptr : malloc(bytes);
}
void operator delete(void *ptr, const std::nothrow_t &) noexcept { free(ptr); }

struct Target {
  int16_t w, h;
  std::vector<uint16_t> pixels;
  int writes = 0;
  Target(int16_t width, int16_t height)
      : w(width), h(height), pixels(size_t(w) * h, 0xdead) {}
  int16_t width() const { return w; }
  int16_t height() const { return h; }
  void drawRGBBitmap(int16_t x, int16_t y, uint16_t *p, int16_t ww, int16_t hh) {
    assert(x >= 0 && y >= 0 && x + ww <= w && y + hh <= h);
    ++writes;
    for (int y0 = 0; y0 < hh; ++y0)
      for (int x0 = 0; x0 < ww; ++x0)
        pixels[size_t(y + y0) * w + x + x0] = p[y0 * ww + x0];
  }
};
static std::vector<hwclaw::GraphicsDiagnostic> diagnostics;
static void capture(const hwclaw::GraphicsDiagnostic &diagnostic) {
  diagnostics.push_back(diagnostic);
}

template <typename Canvas> void primitives(Canvas &c, int w, int h, int phase) {
  graphicsScene(c, w, h, phase);
}

int main(int argc, char **argv) {
  using namespace hwclaw;
  setGraphicsErrorHandler(capture);
  for (auto dimensions : {std::pair<int, int>{240, 240}, {240, 320}, {320, 240}, {127, 93}}) {
    int w = dimensions.first, h = dimensions.second;
    for (auto tile : {std::pair<int, int>{64, 16}, {13, 7}, {300, 400}}) {
      RegionCanvas c(tile.first, tile.second);
      assert(c.ready() && c.capacityPixels() == size_t(tile.first) * tile.second);
      Target target(w, h);
      assert(c.render(target, {0, 0, int16_t(w), int16_t(h)}, 0,
                      [&](RegionCanvas &p) { primitives(p, w, h, 0); }));
      GFXcanvas16 expected(w, h);
      primitives(expected, w, h, 0);
      assert(target.pixels == std::vector<uint16_t>(expected.getBuffer(), expected.getBuffer() + w * h));
      const Rect dirty{15, int16_t(h / 2 - 15), 70, 31};
      assert(c.render(target, dirty, 0, [&](RegionCanvas &p) {
        graphicsScene(p, w, h, 1, dirty.x, dirty.y);
      }));
      primitives(expected, w, h, 1);
      assert(target.pixels == std::vector<uint16_t>(expected.getBuffer(), expected.getBuffer() + w * h));
    }
  }
  Target tiled(127, 41), whole(127, 41);
  RegionCanvas small(13, 7), full(127, 41);
  auto title = [](RegionCanvas &p) { p.drawText("ABC 123", 0xffff, 2); };
  assert(small.render(tiled, {0, 0, 127, 41}, 0, title));
  assert(full.render(whole, {0, 0, 127, 41}, 0, title));
  assert(tiled.pixels == whole.pixels);
  Target fitTiled(96, 64), fitWhole(96, 64);
  const Rect widthLimited{3, 4, 49, 24}, heightLimited{2, 32, 75, 17};
  assert(fitTextScale(widthLimited, "ABCDE", 4) == 1);
  assert(fitTextScale(heightLimited, "XYZ", 4) == 2);
  assert(small.renderLabel(fitTiled, widthLimited, "ABCDE", 0xffff, 0, 4));
  assert(small.renderLabel(fitTiled, heightLimited, "XYZ", 0x001f, 0, 4, Horizontal::right));
  assert(full.render(fitWhole, widthLimited, 0, [](RegionCanvas &c) { c.drawText("ABCDE", 0xffff, 1); }));
  assert(full.render(fitWhole, heightLimited, 0, [](RegionCanvas &c) {
    c.drawText("XYZ", 0x001f, 2, Horizontal::right);
  }));
  assert(fitTiled.pixels == fitWhole.pixels);
  const auto fitWrites = fitTiled.writes;
  assert(!small.renderLabel(fitTiled, widthLimited, "0123456789AB", 0xffff, 0, 4));
  assert(small.lastError() == GraphicsError::text_too_large && fitTiled.writes == fitWrites);
  assert(!small.renderLabel(fitTiled, widthLimited, "a\nb", 0xffff, 0, 4));
  assert(small.lastError() == GraphicsError::invalid_text && fitTiled.writes == fitWrites);
  assert(small.renderLabel(fitTiled, widthLimited, "", 0xffff, 0x42, 4));
  for (int y = 4; y < 28; ++y)
    for (int x = 3; x < 52; ++x)
      assert(fitTiled.pixels[y * 96 + x] == 0x42);
  for (int y = 32; y < 49; ++y)
    for (int x = 2; x < 77; ++x)
      assert(fitTiled.pixels[y * 96 + x] == fitWhole.pixels[y * 96 + x]);
#ifdef HWCLAW_TEST_COMPONENT_DOCS
  Target widgets(96, 70);
  assert(paintLabel(small, widgets, {4, 2, 70, 12}, "TOP", 0xffff, 0, 1, Horizontal::left));
  const auto firstRow = widgets.pixels;
  assert(paintLabel(small, widgets, {4, 18, 70, 12}, "LONG STATUS", 0xffff, 0, 1, Horizontal::left));
  assert(paintLabel(small, widgets, {4, 18, 70, 12}, "OK", 0xffff, 0, 1, Horizontal::left));
  Target singleWrite(96, 70);
  assert(paintLabel(full, singleWrite, {4, 18, 70, 12}, "LONG STATUS", 0xffff, 0, 1, Horizontal::left));
  assert(singleWrite.writes == 1);
  assert(paintLabel(full, singleWrite, {4, 18, 70, 12}, "OK", 0xffff, 0, 1, Horizontal::left));
  assert(singleWrite.writes == 2);
  for (int y = 18; y < 30; ++y)
    for (int x = 4; x < 74; ++x)
      assert(singleWrite.pixels[y * 96 + x] == widgets.pixels[y * 96 + x]);
  for (int y = 2; y < 14; ++y)
    for (int x = 4; x < 74; ++x)
      assert(widgets.pixels[y * 96 + x] == firstRow[y * 96 + x]);
  for (int y = 18; y < 30; ++y)
    for (int x = 16; x < 74; ++x)
      assert(widgets.pixels[y * 96 + x] == 0);
  const Rect bar{4, 35, 42, 9};
  assert(paintProgress(small, widgets, bar, 100, 0, 0xffff, 0x07e0));
  assert(widgets.pixels[36 * 96 + 44] == 0x07e0);
  assert(paintProgress(small, widgets, bar, 25, 0, 0xffff, 0x07e0));
  assert(widgets.pixels[36 * 96 + 14] == 0x07e0);
  assert(widgets.pixels[36 * 96 + 15] == 0);
  assert(paintProgress(small, widgets, bar, 0, 0, 0xffff, 0x07e0));
  assert(widgets.pixels[36 * 96 + 5] == 0);
  assert(widgets.pixels[36 * 96 + 45] == 0xffff);
  char time[9];
  formatClock(time, 86399U);
  assert(std::strcmp(time, "23:59:59") == 0);
  formatClock(time, 86400U);
  assert(std::strcmp(time, "00:00:00") == 0);
#endif
  const size_t before = diagnostics.size();
  RegionCanvas header(276, 16);
  assert(header.begin(0, 0, 0));
  Target screen(240, 240);
  assert(!header.present(screen) && header.lastError() == GraphicsError::target_bounds);
  assert(screen.writes == 0);
  assert(header.begin(0, 0, 0));
  assert(!header.present(screen) && diagnostics.size() == before + 1);
  RegionCanvas strip(64, 16);
  assert(!strip.begin({0, 0, 224, 16}, 0));
  assert(strip.lastError() == GraphicsError::buffer_too_small);
  assert(strip.render(screen, {0, 0, 240, 240}, 0, [](RegionCanvas &) {}));
  assert(strip.lastError() == GraphicsError::none);
  assert(!strip.render(screen, {0, 0, 241, 240}, 0, [](RegionCanvas &) {}));
  assert(!strip.begin(-1, 0, 0));
  RegionCanvas invalid(uint16_t(0), uint16_t(16));
  assert(!invalid.ready() && !invalid.begin(0, 0, 0));
  assert(invalid.lastError() == GraphicsError::invalid_dimensions);
  assert(!invalid.render(screen, {0, 0, 16, 16}, 0, [](RegionCanvas &) {}));
  assert(invalid.lastError() == GraphicsError::invalid_dimensions);
  rejectAllocation = true;
  RegionCanvas unavailable(16, 16);
  rejectAllocation = false;
  assert(!unavailable.ready() && !unavailable.begin(0, 0, 0));
  assert(unavailable.lastError() == GraphicsError::allocation_failed);
  RegionCanvas shortText(12, 16);
  assert(shortText.begin(0, 0, 0));
  assert(!shortText.drawText("TOO LONG", 0xffff, 2));
  assert(shortText.lastError() == GraphicsError::text_too_large);
  Target unchanged(12, 16);
  assert(!shortText.render(unchanged, {0, 0, 12, 16}, 0,
                          [](RegionCanvas &p) { p.drawText("TOO LONG", 0xffff, 2); }));
  assert(unchanged.writes == 0);
  uint16_t legacyBuffer[16];
  RegionCanvas legacy(legacyBuffer, 16);
  assert(legacy.begin({0, 0, 4, 4}, 0));
  assert(legacy.present(screen));
  assert(!legacy.render(screen, {0, 0, 4, 4}, 0, [](RegionCanvas &) {}));
  // The Arduino default diagnostic path must also be observable without a handler.
  setGraphicsErrorHandler(nullptr);
  RegionCanvas logged(8, 8);
  assert(!logged.render(screen, {239, 239, 8, 8}, 0, [](RegionCanvas &) {}));
  if (argc > 1) {
    for (int phase = 0; phase != 3; ++phase) {
      Target snapshot(240, 240);
      RegionCanvas painter(64, 16);
      assert(painter.render(snapshot, {0, 0, 240, 240}, 0, [&](RegionCanvas &p) {
        primitives(p, 240, 240, phase);
      }));
      std::ofstream output(std::string(argv[1]) + "/native-" + std::to_string(phase) + ".rgb565",
                           std::ios::binary);
      output.write(reinterpret_cast<const char *>(snapshot.pixels.data()),
                   snapshot.pixels.size() * sizeof(uint16_t));
    }
  }
  std::cout << "PASS: upstream GFX pixel oracle, dimensions, tiling, text, dirty restoration, "
               "allocation, bounds, diagnostics and legacy compatibility\n";
}
