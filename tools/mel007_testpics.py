#!/usr/bin/env python3
"""Synthetic pictures for tests and benchmarks of the MEL007 display.

page() imitates a page of KlipperScreen: dark background, title bar, buttons
with anti-aliased icons and rows of anti-aliased "text". Everything is drawn
from scratch, letters included (random strokes, they mean nothing). What
matters is how well it compresses: a real page took 14 KB as BLIT_PAL and
29 KB as BLIT_RLE, and these are close to that.

All pictures are RGB565 arrays (uint16) of the shape size = (height, width)
and always the same for the same arguments. Needs only numpy.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import numpy as np

SIZE = (320, 480)               # (480, 320) for a screen in portrait

BACKGROUND, BAR, BUTTON = (18, 20, 26), (34, 38, 48), (28, 31, 39)
WHITE, GREY = (232, 234, 238), (150, 156, 166)
ACCENTS = ((38, 150, 220), (236, 120, 40), (80, 190, 90), (220, 60, 70), (170, 110, 220))
LABEL_X, LABEL_Y, LABEL_W, LABEL_H = 60, 2, 100, 30     # what label_change() draws


def _random(seed):
    # not default_rng(): only RandomState promises the same numbers in every
    # version of numpy
    return np.random.RandomState(seed)


def _to_rgb565(picture):
    r, g, b = np.moveaxis(picture.astype(np.uint16), 2, 0)
    return (r >> 3) << 11 | (g >> 2) << 5 | b >> 3


# ---- shapes as coverage from 0 (outside) to 1, soft at the edges ----

def _strokes(ends, thickness, height, width):
    """Lines with round ends. ends has the shape (..., lines, 4) with x0, y0,
    x1, y1 from 0 to 1; returns (..., height, width)."""
    ends = np.asarray(ends, np.float32)[..., None, None]
    margin = thickness / 2 + 0.5
    x0, x1 = (margin + ends[..., i, :, :] * (width - 1 - 2 * margin) for i in (0, 2))
    y0, y1 = (margin + ends[..., i, :, :] * (height - 1 - 2 * margin) for i in (1, 3))
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    dx, dy = x1 - x0, y1 - y0
    along = ((x - x0) * dx + (y - y0) * dy) / np.maximum(dx * dx + dy * dy, 1e-6)
    along = np.clip(along, 0, 1)
    distance = np.hypot(x - x0 - along * dx, y - y0 - along * dy)
    return np.clip(margin - distance, 0, 1).max(axis=-3)


def _ring(radius, thickness, size):
    y, x = np.mgrid[0:size, 0:size] - (size - 1) / 2
    return np.clip(thickness / 2 + 0.5 - np.abs(np.hypot(x, y) - radius), 0, 1)


def _box(height, width, radius):
    """A filled rectangle with round corners."""
    y, x = np.ogrid[0:height, 0:width]
    dx = np.maximum(np.abs(x - (width - 1) / 2) - (width / 2 - radius), 0)
    dy = np.maximum(np.abs(y - (height - 1) / 2) - (height / 2 - radius), 0)
    return np.clip(radius + 0.5 - np.hypot(dx, dy), 0, 1)


def _letters(height, thickness, count=26):
    """A made-up alphabet: each letter is three strokes between the points of
    a 3 x 3 grid."""
    random = _random(1)
    grid = np.array([(x / 2, y / 2) for y in range(3) for x in range(3)])
    start = random.randint(0, 9, (count, 3))
    end = (start + random.choice([1, 2, 3, 4, 6], (count, 3))) % 9
    ends = np.concatenate((grid[start], grid[end]), axis=2)
    return _strokes(ends, thickness, height, int(height * 0.7))


def _text(random, letters, count):
    """A row of words; the gap between two words is an empty letter."""
    gap = np.zeros_like(letters[:1])
    row = random.randint(0, len(letters), count)
    row[random.randint(4, 9)::random.randint(5, 9)] = len(letters)
    return np.concatenate(np.concatenate((letters, gap))[row], axis=1)


def _icon(random, size):
    lines = _strokes(random.randint(0, 5, (2, 4)) / 4, size / 14, size, size)
    ring = _ring(size * random.uniform(0.25, 0.42), size / 12, size)
    return np.maximum(lines, ring)


def _paint(picture, x, y, coverage, color):
    """Blends color into the picture; cuts off what does not fit. Few steps
    between the two colors are enough for a real page, too."""
    height, width = picture.shape[0] - y, picture.shape[1] - x
    coverage = np.rint(coverage[:max(height, 0), :max(width, 0), None] * 8) / 8
    area = picture[y:y + coverage.shape[0], x:x + coverage.shape[1]]
    area += coverage * (np.array(color, np.float32) - area)


# ---- pictures ----

def page(n=0, size=SIZE):
    """An imitation of a KlipperScreen page, another one for each n: a grid of
    buttons if n is even, a list if it is odd."""
    random = _random(100 + n)
    height, width = size
    picture = np.empty((height, width, 3), np.float32)
    picture[:] = BACKGROUND
    picture[:34] = BAR
    letters = _letters(13, 1.6)
    side = 48                                       # width of the bar at the left

    _paint(picture, 170, 10, _text(random, letters, min(14, (width - 230) // 9)), WHITE)
    _paint(picture, width - 50, 10, _text(random, letters, 4), GREY)
    for i in range(4):
        _paint(picture, 11, 54 + i * (height - 48) // 4, _icon(random, 26), WHITE)
    if n % 2:
        _list(picture, random, side, letters)
    else:
        _buttons(picture, random, side, letters)
    _label(picture[LABEL_Y:LABEL_Y + LABEL_H, LABEL_X:LABEL_X + LABEL_W], random)
    return _to_rgb565(picture)


def _buttons(picture, random, side, letters):
    height, width = picture.shape[:2]
    columns, rows = (4, 2) if width > height else (2, 4)
    w, h = (width - side) // columns, (height - 36) // rows
    for i in range(columns * rows):
        x, y = side + i % columns * w, 36 + i // columns * h
        _paint(picture, x + 3, y + 3, _box(h - 6, w - 6, 6), BUTTON)
        _paint(picture, x + w // 2 - 20, y + h // 2 - 30, _icon(random, 40),
               ACCENTS[random.randint(5)])
        text = _text(random, letters, random.randint(6, 10))[:, :w - 10]
        _paint(picture, x + (w - text.shape[1]) // 2, y + h // 2 + 24, text, WHITE)


def _list(picture, random, side, letters):
    height, width = picture.shape[:2]
    step = (height - 40) // 5
    for y in range(38, 38 + 5 * step, step):
        _paint(picture, side + 2, y, _box(step - 4, width - side - 6, 6), BUTTON)
        _paint(picture, side + 12, y + 10, _icon(random, 30), ACCENTS[random.randint(5)])
        _paint(picture, side + 56, y + 9, _text(random, letters, 10), WHITE)
        _paint(picture, side + 56, y + 30, _text(random, letters, 5), GREY)
        _paint(picture, width - 40, y + 14, _icon(random, 24), WHITE)


def _label(area, random):
    area[:] = BAR
    _paint(area, 0, 2, _text(random, _letters(26, 2.6), 6), WHITE)


def label_change(picture, n=1):
    """A copy of the picture with another value in a label of 100 x 30 pixels,
    like a temperature that changes; each n gives another one."""
    label = np.empty((LABEL_H, LABEL_W, 3), np.float32)
    _label(label, _random(n))
    picture = picture.copy()
    picture[LABEL_Y:LABEL_Y + LABEL_H, LABEL_X:LABEL_X + LABEL_W] = _to_rgb565(label)
    return picture


def noise(seed=0, size=SIZE):
    """Every pixel random: nothing to compress."""
    return _random(seed).randint(0, 0x10000, size, dtype=np.uint16)


def solid(color, size=SIZE):
    return np.full(size, color, np.uint16)


def stripes(size=SIZE):
    """Columns of one pixel, black and white: all data lines change with every
    pixel."""
    picture = np.zeros(size, np.uint16)
    picture[:, 1::2] = 0xFFFF
    return picture


def checker(size=SIZE):
    """Like stripes(), but every other row begins with white."""
    picture = stripes(size)
    picture[1::2] ^= 0xFFFF
    return picture
