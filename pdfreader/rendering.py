"""Render visible PDF tiles at physical display resolution, without page downsampling.

MuPDF stays on the GUI thread. Display lists avoid reinterpreting fonts and
paths for each tile; a byte budget bounds raster memory independently of zoom.
"""
from collections import OrderedDict
import math
import pymupdf as fitz
from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage, QPainter

TILE_PIXELS = 512
CACHE_BYTES = 64 * 1024 * 1024


def qt_rect(rect):
    return QRectF(rect.x0, rect.y0, rect.width, rect.height)


class PageRenderer:
    def __init__(self, document, budget=CACHE_BYTES):
        self.document, self.budget = document, budget
        self.revision = None
        self.tiles, self.lists = OrderedDict(), OrderedDict()
        self.bytes = 0

    def clear(self):
        self.tiles.clear()
        self.lists.clear()
        self.bytes = 0
        self.revision = self.document.revision

    def invalidate_pages(self, numbers):
        if self.revision not in (self.document.revision - 1, self.document.revision):
            self.clear()
            return
        for number in numbers:
            self.lists.pop(number, None)
        for key in list(self.tiles):
            if key[0] in numbers:
                image, _, _ = self.tiles.pop(key)
                self.bytes -= image.sizeInBytes()
        self.revision = self.document.revision

    def display_list(self, number):
        if self.revision != self.document.revision:
            self.clear()
        if number not in self.lists:
            self.lists[number] = self.document.doc[number].get_displaylist(annots=True)
            while len(self.lists) > 8:
                self.lists.popitem(last=False)
        self.lists.move_to_end(number)
        return self.lists[number]

    def visible_tiles(self, number, exposed, scale, phase=(0.0, 0.0)):
        display = self.display_list(number)
        # Subpixel translation is part of rasterization, not a second Qt filter.
        # Thus thin mathematical strokes are sampled exactly once on HiDPI screens.
        matrix = fitz.Matrix(scale, 0, 0, scale, *phase)
        inverse = ~matrix
        bounds = (display.rect * matrix).irect
        visible = ((fitz.Rect(exposed) & display.rect) * matrix).irect & bounds
        if visible.is_empty:
            return
        x0, x1 = visible.x0 // TILE_PIXELS, math.ceil(visible.x1 / TILE_PIXELS)
        y0, y1 = visible.y0 // TILE_PIXELS, math.ceil(visible.y1 / TILE_PIXELS)
        pending = {}
        for y in range(y0, y1):
            for x in range(x0, x1):
                core = fitz.IRect(x * TILE_PIXELS, y * TILE_PIXELS, (x + 1) * TILE_PIXELS, (y + 1) * TILE_PIXELS) & bounds
                key = (number, scale, phase, x, y)
                if key in self.tiles:
                    self.tiles.move_to_end(key)
                    image, left, top = self.tiles[key]
                    yield image, qt_rect(fitz.Rect(core) * inverse), QRectF(core.x0 - left, core.y0 - top, core.width, core.height)
                else:
                    pending[(x, y)] = core
        # One bounded raster pass per contiguous group avoids decoding the same
        # image for every tile. Keep two pixels of bleed on each cached tile.
        while pending:
            x, y = next(iter(pending))
            width = 1
            while width < 8 and (x + width, y) in pending:
                width += 1
            height = 1
            while (height + 1) * width <= 16 and all((x + dx, y + height) in pending for dx in range(width)):
                height += 1
            first, last = pending[(x, y)], pending[(x + width - 1, y + height - 1)]
            clip = fitz.Rect(first.x0 - 2, first.y0 - 2, last.x1 + 2, last.y1 + 2) * inverse
            pix = display.get_pixmap(matrix=matrix, clip=clip, colorspace=fitz.csRGB, alpha=False)
            raster = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
            for row in range(y, y + height):
                for col in range(x, x + width):
                    core = pending.pop((col, row))
                    border = fitz.IRect(core.x0 - 2, core.y0 - 2, core.x1 + 2, core.y1 + 2) & pix.irect
                    image = raster.copy(border.x0 - pix.x, border.y0 - pix.y, border.width, border.height)
                    self.tiles[(number, scale, phase, col, row)] = (image, border.x0, border.y0)
                    self.bytes += image.sizeInBytes()
                    while self.bytes > self.budget and len(self.tiles) > 1:
                        _, old = self.tiles.popitem(last=False)
                        self.bytes -= old[0].sizeInBytes()
                    yield image, qt_rect(fitz.Rect(core) * inverse), QRectF(core.x0 - border.x0, core.y0 - border.y0, core.width, core.height)
            del raster, pix

    def paint(self, painter, number, exposed, *, preview=False):
        transform = painter.deviceTransform()
        scale = math.hypot(transform.m11(), transform.m12())
        if not math.isfinite(scale) or scale <= 0:
            return
        phase = (transform.dx() % 1, transform.dy() % 1)
        display = self.display_list(number)
        if preview:
            for page, cached_scale, cached_phase, _, _ in reversed(self.tiles):
                if page == number and 0.7 <= scale / cached_scale <= 1.5:
                    scale, phase = cached_scale, cached_phase
                    break
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, preview)
        try:
            painter.setClipRect(qt_rect(display.rect))
            for image, target, source in self.visible_tiles(number, exposed, scale, phase):
                painter.drawImage(target, image, source)
        finally:
            painter.restore()
