#include "HwClawGraphics.h"
#include <algorithm>
#include <new>
#ifdef ARDUINO
#include <Arduino.h>
#endif

namespace hwclaw {

namespace {
GraphicsErrorHandler handler = nullptr;
}

void setGraphicsErrorHandler(GraphicsErrorHandler value) { handler = value; }

const char *graphicsErrorName(GraphicsError error) {
  switch (error) {
  case GraphicsError::none: return "none";
  case GraphicsError::invalid_dimensions: return "invalid_dimensions";
  case GraphicsError::allocation_failed: return "allocation_failed";
  case GraphicsError::invalid_region: return "invalid_region";
  case GraphicsError::buffer_too_small: return "buffer_too_small";
  case GraphicsError::target_bounds: return "target_bounds";
  case GraphicsError::not_active: return "not_active";
  case GraphicsError::invalid_text: return "invalid_text";
  case GraphicsError::text_too_large: return "text_too_large";
  case GraphicsError::owned_canvas_required: return "owned_canvas_required";
  }
  return "unknown";
}

RegionCanvas::RegionCanvas(uint16_t w, uint16_t h) : Adafruit_GFX(0, 0) {
  setTextWrap(false);
  if (!w || !h || w > 32767 || h > 32767) {
    error_ = GraphicsError::invalid_dimensions;
    return;
  }
  owned_width_ = w;
  owned_height_ = h;
  storage_.reset(new (std::nothrow) GFXcanvas16(w, h));
  if (!storage_ || !storage_->getBuffer()) {
    error_ = GraphicsError::allocation_failed;
    return;
  }
  scratch_ = storage_->getBuffer();
  capacity_ = size_t(w) * h;
  _width = w;
  _height = h;
}

RegionCanvas::RegionCanvas(uint16_t *scratch, size_t pixels)
    : Adafruit_GFX(0, 0), scratch_(scratch), capacity_(pixels) {
  setTextWrap(false);
}

bool RegionCanvas::fail(GraphicsError error, Rect region, int16_t tw, int16_t th) {
  error_ = error;
  active_ = false;
  GraphicsDiagnostic diagnostic{error, region, capacity_, tw, th};
  const auto &old = last_reported_;
  if (old.code != error || old.region.x != region.x || old.region.y != region.y ||
      old.region.width != region.width || old.region.height != region.height ||
      old.target_width != tw || old.target_height != th) {
    if (handler) handler(diagnostic);
#ifdef ARDUINO
    else Serial.printf(
        "[HwClawGraphics] error=%s region=%d,%d,%d,%d capacity_pixels=%lu target=%d,%d\r\n",
        graphicsErrorName(error), region.x, region.y, region.width, region.height,
        static_cast<unsigned long>(capacity_), tw, th);
#endif
    last_reported_ = diagnostic;
  }
  return false;
}

bool RegionCanvas::begin(int16_t x, int16_t y, uint16_t background) {
  if (!owned_width_ || !owned_height_)
    return fail(error_ == GraphicsError::invalid_dimensions
                    ? error_ : GraphicsError::owned_canvas_required, {x, y, 0, 0});
  return begin({x, y, owned_width_, owned_height_}, background);
}

bool RegionCanvas::begin(Rect region, uint16_t background) {
  active_ = false;
  if (!ready()) return fail(error_ == GraphicsError::invalid_dimensions
                                ? error_ : GraphicsError::allocation_failed, region);
  if (!valid(region)) return fail(GraphicsError::invalid_region, region);
  if ((owned_width_ && (region.width > owned_width_ || region.height > owned_height_)) ||
      size_t(region.height) > capacity_ / region.width)
    return fail(GraphicsError::buffer_too_small, region);
  region_ = region;
  offset_x_ = offset_y_ = 0;
  _width = region.width;
  _height = region.height;
  const size_t pixels = size_t(_width) * _height;
  for (size_t i = 0; i < pixels; ++i) {
    scratch_[i] = background;
  }
  active_ = true;
  error_ = GraphicsError::none;
  return true;
}

void RegionCanvas::drawPixel(int16_t x, int16_t y, uint16_t color) {
  if (active_ && x >= 0 && y >= 0 && x < _width && y < _height) {
    const int32_t tx = int32_t(x) - offset_x_, ty = int32_t(y) - offset_y_;
    if (tx >= 0 && ty >= 0 && tx < region_.width && ty < region_.height)
      scratch_[size_t(ty) * region_.width + tx] = color;
  }
}

void RegionCanvas::fillRect(int16_t x, int16_t y, int16_t w, int16_t h,
                            uint16_t color) {
  if (!active_ || w <= 0 || h <= 0) return;
  const int32_t left = std::max<int32_t>(0, std::max<int32_t>(x, offset_x_));
  const int32_t top = std::max<int32_t>(0, std::max<int32_t>(y, offset_y_));
  const int32_t right = std::min<int32_t>(_width, std::min<int32_t>(
      int32_t(x) + w, int32_t(offset_x_) + region_.width));
  const int32_t bottom = std::min<int32_t>(_height, std::min<int32_t>(
      int32_t(y) + h, int32_t(offset_y_) + region_.height));
  for (int32_t yy = top; yy < bottom; ++yy)
    for (int32_t xx = left; xx < right; ++xx)
      scratch_[size_t(yy - offset_y_) * region_.width + xx - offset_x_] = color;
}

GraphicsError RegionCanvas::fitLabel(Rect area, const char *text, uint8_t maxScale, uint8_t &scale) {
  scale = 0;
  if (!text || !*text || !maxScale) return GraphicsError::invalid_text;
  if (area.width < 6 || area.height < 8) return GraphicsError::text_too_large;
  // Bound the scan and arithmetic to the width that can fit at 1x.
  const size_t maxChars = size_t(area.width / 6);
  size_t length = 0;
  for (auto p = reinterpret_cast<const unsigned char *>(text); *p; ++p) {
    if (*p < 0x20 || *p > 0x7e) return GraphicsError::invalid_text;
    if (++length > maxChars) return GraphicsError::text_too_large;
  }
  const int16_t byWidth = int16_t(size_t(area.width) / (6 * length));
  const int16_t byHeight = area.height / 8;
  const int16_t limit = byWidth < byHeight ? byWidth : byHeight;
  scale = uint8_t(limit < maxScale ? limit : maxScale);
  return GraphicsError::none;
}

uint8_t fitTextScale(Rect area, const char *text, uint8_t maxScale) {
  uint8_t scale = 0;
  RegionCanvas::fitLabel(area, text, maxScale, scale);
  return scale;
}

bool RegionCanvas::drawText(const char *text, uint16_t color, uint8_t scale,
                            Horizontal align) {
  if (!active_) return fail(GraphicsError::not_active, region_);
  uint8_t usable = 0;
  const auto error = fitLabel({0, 0, _width, _height}, text, scale, usable);
  if (error != GraphicsError::none) return fail(error, region_);
  if (usable != scale) return fail(GraphicsError::text_too_large, region_);
  setTextSize(scale);
  int16_t x1, y1;
  uint16_t w, h;
  getTextBounds(text, 0, 0, &x1, &y1, &w, &h);
  if (!w || !h || w > _width || h > _height) {
    return fail(GraphicsError::text_too_large, region_);
  }
  int16_t x = 0;
  if (align == Horizontal::center) {
    x = (_width - w) / 2;
  } else if (align == Horizontal::right) {
    x = _width - w;
  }
  setTextColor(color);
  setCursor(x - x1, (_height - h) / 2 - y1);
  print(text);
  return true;
}

} // namespace hwclaw
