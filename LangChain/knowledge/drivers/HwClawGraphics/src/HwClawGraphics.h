#pragma once

#include <Adafruit_GFX.h>
#include <stddef.h>
#include <memory>

namespace hwclaw {

struct Rect {
  int16_t x, y, width, height;
};

enum class Horizontal { left, center, right };

enum class GraphicsError {
  none, invalid_dimensions, allocation_failed, invalid_region, buffer_too_small,
  target_bounds, not_active, invalid_text, text_too_large, owned_canvas_required
};

struct GraphicsDiagnostic {
  GraphicsError code;
  Rect region;
  size_t capacity_pixels;
  int16_t target_width, target_height;
};
using GraphicsErrorHandler = void (*)(const GraphicsDiagnostic &);
void setGraphicsErrorHandler(GraphicsErrorHandler handler);
const char *graphicsErrorName(GraphicsError error);

// Classic printable ASCII; choose the largest usable scale at or below maxScale.
// Zero means invalid text or insufficient space. Empty labels are handled by renderLabel.
uint8_t fitTextScale(Rect area, const char *text, uint8_t maxScale);

// Owned storage is an upstream GFXcanvas16. Allocate once, reuse on each frame.
// Drawing coordinates are local to the whole requested render region, even
// while render() splits it into tiles; callers never adjust tile coordinates.
class RegionCanvas : private Adafruit_GFX {
public:
  RegionCanvas(uint16_t width, uint16_t height);
  // Compatibility for previous exports. New applications use owned dimensions.
  RegionCanvas(uint16_t *scratch, size_t pixels);
  RegionCanvas(const RegionCanvas &) = delete;
  RegionCanvas &operator=(const RegionCanvas &) = delete;

  bool ready() const { return scratch_ != nullptr && capacity_ > 0; }
  size_t capacityPixels() const { return capacity_; }
  GraphicsError lastError() const { return error_; }
  const char *errorName() const { return graphicsErrorName(error_); }
  bool begin(int16_t x, int16_t y, uint16_t background);
  bool begin(Rect region, uint16_t background);
  bool drawText(const char *text, uint16_t color, uint8_t scale = 1,
                Horizontal align = Horizontal::center);

  void drawPixel(int16_t x, int16_t y, uint16_t color) override;
  void fillRect(int16_t x, int16_t y, int16_t w, int16_t h, uint16_t color) override;
  void fillScreen(uint16_t color) override { fillRect(0, 0, _width, _height, color); }
  void drawFastVLine(int16_t x, int16_t y, int16_t h, uint16_t color) override {
    fillRect(x, y, 1, h, color);
  }
  void drawFastHLine(int16_t x, int16_t y, int16_t w, uint16_t color) override {
    fillRect(x, y, w, 1, color);
  }
  using Adafruit_GFX::width;
  using Adafruit_GFX::height;
  using Adafruit_GFX::drawCircle;
  using Adafruit_GFX::drawLine;
  using Adafruit_GFX::drawRect;
  using Adafruit_GFX::fillCircle;

  // Strict screen bounds: do not silently crop a HUD or falsely report success.
  template <typename Target> bool present(Target &target) {
    if (!active_) return fail(GraphicsError::not_active, region_);
    if (!fits(target, region_))
      return fail(GraphicsError::target_bounds, region_, target.width(), target.height());
    target.drawRGBBitmap(region_.x, region_.y, scratch_, region_.width,
                         region_.height);
    active_ = false;
    return true;
  }

  // Paint one independent label, including its background. Fit before touching
  // the display; a string that cannot fit at 1x is not silently clipped.
  template <typename Target>
  bool renderLabel(Target &target, Rect area, const char *text, uint16_t foreground,
                   uint16_t background, uint8_t maxScale = 1,
                   Horizontal align = Horizontal::center) {
    if (!valid(area)) return fail(GraphicsError::invalid_region, area);
    if (!text || !maxScale) return fail(GraphicsError::invalid_text, area);
    if (!*text) return render(target, area, background, [](RegionCanvas &) {});
    uint8_t scale = 0;
    const auto error = fitLabel(area, text, maxScale, scale);
    if (error != GraphicsError::none) return fail(error, area);
    return render(target, area, background, [&](RegionCanvas &canvas) {
      canvas.drawText(text, foreground, scale, align);
    });
  }

  // The callback may be replayed, so it only draws from an immutable snapshot.
  // Do NOT advance animation, read sensors or perform side effects inside it.
  template <typename Target, typename Draw>
  bool render(Target &target, Rect area, uint16_t background, Draw draw) {
    if (!owned_width_ || !owned_height_)
      return fail(error_ == GraphicsError::invalid_dimensions
                      ? error_ : GraphicsError::owned_canvas_required, area);
    if (!ready()) return fail(error_, area);
    if (!valid(area)) return fail(GraphicsError::invalid_region, area);
    if (!fits(target, area))
      return fail(GraphicsError::target_bounds, area, target.width(), target.height());
    for (int32_t y = 0; y < area.height; y += owned_height_) {
      const int16_t h = int16_t(area.height - y < owned_height_
                                  ? area.height - y : owned_height_);
      for (int32_t x = 0; x < area.width; x += owned_width_) {
        const int16_t w = int16_t(area.width - x < owned_width_
                                    ? area.width - x : owned_width_);
        Rect tile{int16_t(area.x + x), int16_t(area.y + y), w, h};
        if (!begin(tile, background)) return false;
        offset_x_ = int16_t(x);
        offset_y_ = int16_t(y);
        _width = area.width;
        _height = area.height;
        draw(*this);
        if (error_ != GraphicsError::none) return false;
        if (!present(target)) return false;
      }
    }
    return true;
  }

private:
  std::unique_ptr<GFXcanvas16> storage_;
  uint16_t *scratch_ = nullptr;
  size_t capacity_ = 0;
  int16_t owned_width_ = 0, owned_height_ = 0;
  int16_t offset_x_ = 0, offset_y_ = 0;
  Rect region_{};
  bool active_ = false;
  GraphicsError error_ = GraphicsError::none;
  GraphicsDiagnostic last_reported_{GraphicsError::none, {}, 0, 0, 0};
  bool fail(GraphicsError error, Rect region, int16_t tw = 0, int16_t th = 0);
  friend uint8_t fitTextScale(Rect area, const char *text, uint8_t maxScale);
  static GraphicsError fitLabel(Rect area, const char *text, uint8_t maxScale, uint8_t &scale);
  static bool valid(Rect r) {
    return r.x >= 0 && r.y >= 0 && r.width > 0 && r.height > 0;
  }
  template <typename Target> static bool fits(Target &target, Rect r) {
    return valid(r) && int32_t(r.x) + r.width <= target.width() &&
           int32_t(r.y) + r.height <= target.height();
  }
};

} // namespace hwclaw
