#pragma once
// Mechanism fixture only. Never bundled with hardware or shown to production Agents.
template <typename Canvas>
void graphicsScene(Canvas &c, int w, int h, int phase, int ox = 0, int oy = 0) {
  c.fillRect(-ox, -oy, w, h, 0);
  c.fillRect(-ox, -oy, w / 2, h / 2, 0xf800);
  c.fillRect(w / 2 - ox, -oy, w - w / 2, h / 2, 0x07e0);
  c.fillRect(-ox, h / 2 - oy, w / 2, h - h / 2, 0x001f);
  c.drawRect(-ox, -oy, w, h, 0xffff);
  c.drawCircle(w / 2 - ox, h / 2 - oy, 19, 0xffff);
  c.drawLine(-10 - ox, h - 1 - oy, w + 10 - ox, -oy, 0x1234);
  c.fillCircle(30 + phase * 24 - ox, h / 2 - oy, 10, 0xffe0);
  c.fillRect(-5 - ox, -5 - oy, 8, 8, 0xabcd);
}
