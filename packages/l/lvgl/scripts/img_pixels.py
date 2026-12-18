"""Pixels of one source image: decode a PNG, resample, quantize.

Only pixels live here; LVGL's colour formats are img_codec's business.

Resampling works on premultiplied RGB: a transparent pixel has no colour of its own, so
averaging its raw RGB with opaque neighbours would pull a dark fringe into the edge.

Every weight is truncated to Q16 and every accumulator is an integer, so the same PNG
and the same filter give the same bytes on any machine.
"""

import math
from heapq import heapify, heappop, heappush

import png

Q16 = 1 << 16
FILTERS = ("auto", "nearest", "box", "bilinear", "lanczos3")
LANCZOS_LOBES = 3
# Above this many colours, comparing every pair costs more than it buys (see _cut).
MERGE_LIMIT = 512


def decode(path: str) -> "Image":
    """The pixels of a PNG. Only 8-bit sources are supported; pypng expands palettes."""
    w, h, rows, info = png.Reader(filename=path).asRGBA()
    if info["bitdepth"] != 8:
        raise ValueError(f"{path}: {info['bitdepth']}-bit PNG is not supported, 8-bit only")
    return Image(w, h, b"".join(rows))


class Image:
    """w x h RGBA8 pixels, row-major, straight (not premultiplied) alpha."""

    def __init__(self, w: int, h: int, rgba: bytes):
        if len(rgba) != w * h * 4:
            raise ValueError(f"image: {len(rgba)} bytes is not {w}x{h} RGBA")
        self.w = w
        self.h = h
        self.rgba = bytes(rgba)

    def resized(self, w: int, h: int, kind: str = "auto") -> "Image":
        """The same picture at w x h pixels.

        `auto` averages whole blocks when both axes shrink by an integer factor — for that
        case a box filter is exact, while a windowed sinc would ring at every edge — and uses
        Lanczos3 everywhere else, including upscaling, where it keeps edges sharper than any
        2-tap filter.
        """
        if (w, h) == (self.w, self.h):
            return self
        if kind == "auto":
            box = (self.w % w == 0 and self.h % h == 0 and w < self.w and h < self.h)
            kind = "box" if box else "lanczos3"
        if kind not in FILTERS:
            raise ValueError(f"image: unknown filter {kind!r}")
        rows = _rows(_premultiplied(self.rgba), self.w)
        rows = _vertical(rows, self.w, h, _taps(self.h, h, kind))
        rows = _horizontal(rows, self.w, w, _taps(self.w, w, kind))
        return Image(w, h, _unpremultiplied(b"".join(rows)))

    def over(self, background: int) -> "Image":
        """The picture composited onto an opaque `background` (0xRRGGBB), alpha dropped.

        Rounded division by 255, as LVGL's own blender does (`LV_UDIV255`): dividing by 256
        would darken every fully opaque pixel by one step, and other formats in the same
        screen would no longer match it.
        """
        br, bg, bb = (background >> 16) & 0xFF, (background >> 8) & 0xFF, background & 0xFF
        src = self.rgba
        out = bytearray(len(src))
        for i in range(0, len(src), 4):
            a = src[i + 3]
            k = 255 - a
            out[i] = (src[i] * a + br * k + 127) // 255
            out[i + 1] = (src[i + 1] * a + bg * k + 127) // 255
            out[i + 2] = (src[i + 2] * a + bb * k + 127) // 255
            out[i + 3] = 0xFF
        return Image(self.w, self.h, out)

    def premultiplied(self) -> "Image":
        """RGB multiplied by alpha, as LV_IMAGE_FLAGS_PREMULTIPLIED expects.

        Rounded division by 255, so `lv_color32_unpremultiply` (which divides back by alpha)
        returns the original colour instead of one step darker.
        """
        return Image(self.w, self.h, _premultiplied(self.rgba))

    def alpha(self) -> bytes:
        """One alpha byte per pixel."""
        return self.rgba[3::4]

    def luma(self) -> bytes:
        """One BT.709 luma byte per pixel: averaged in linear light, back in sRGB."""
        src = self.rgba
        out = bytearray(self.w * self.h)
        for i in range(0, len(src), 4):
            linear = (0.2126 * _to_linear(src[i]) + 0.7152 * _to_linear(src[i + 1]) +
                      0.0722 * _to_linear(src[i + 2]))
            out[i // 4] = _to_srgb(linear)
        return bytes(out)

    def palette(self, ncolors: int) -> tuple[list[tuple[int, int, int, int]], bytes, float]:
        """(palette, indices, error) for at most `ncolors` colours, one index per pixel.

        An image that already has few enough colours keeps all of them, so an icon stays
        exactly as its author drew it. Otherwise the colour cloud is folded down by `_cut`;
        `error` is the mean per-pixel RGB distance that costs, so a caller can warn instead
        of losing detail silently.
        """
        src = self.rgba
        counts: dict[int, int] = {}
        for i in range(0, len(src), 4):
            packed = int.from_bytes(src[i:i + 4], "little")
            counts[packed] = counts.get(packed, 0) + 1
        colors = [tuple(p.to_bytes(4, "little")) for p in counts]
        if len(colors) > ncolors:
            colors = _cut(colors, list(counts.values()), ncolors)
        index = {color: i for i, color in enumerate(colors)}
        out = bytearray(self.w * self.h)
        error = 0
        for p in range(len(out)):
            color = tuple(src[p * 4:p * 4 + 4])
            i = index.get(color)
            if i is None:
                i = _nearest(color, colors)
                index[color] = i
                error += max(abs(color[c] - colors[i][c]) for c in range(3))
            out[p] = i
        return colors, bytes(out), error / max(1, len(out))


def _to_linear(value: int) -> float:
    return value / (12.92 * 255.0) if value < 10 else ((value / 255.0 + 0.055) / 1.055) ** 2.4


def _to_srgb(linear: float) -> int:
    if linear <= 0.0031308:
        return round(linear * 12.92 * 255.0)
    return max(0, min(255, round((1.055 * linear ** (1 / 2.4) - 0.055) * 255.0)))


def _nearest(color, palette) -> int:
    """The palette entry closest to `color` in RGBA."""
    best, best_distance = 0, None
    for i, entry in enumerate(palette):
        distance = sum((color[c] - entry[c]) ** 2 for c in range(4))
        if best_distance is None or distance < best_distance:
            best, best_distance = i, distance
    return best


def _cut(colors, counts, ncolors):
    """At most `ncolors` representatives for a larger colour cloud.

    Few enough colours to compare pairwise are folded together greedily, nearest pair first:
    for the icon case (a few hundred colours) that is what gets the smallest error, and an
    icon palette is small by definition. Beyond that the cloud is median cut, which is
    coarser but needs a sort per split instead of a distance for every pair; the converter
    reports the error either way, so artwork that needs more colours can move to RGB565A8.
    """
    if len(colors) <= MERGE_LIMIT:
        return _merge(colors, counts, ncolors)
    boxes = [(colors, counts)]
    while len(boxes) < ncolors:
        splittable = [b for b in boxes if len(b[0]) > 1]
        if not splittable:
            break
        box = max(splittable, key=lambda b: (_widest(b[0])[1], sum(b[1])))
        boxes.remove(box)
        boxes += _split(*box)
    return [_mean(box_colors, box_counts) for box_colors, box_counts in boxes]


def _mean(colors, counts) -> tuple[int, int, int, int]:
    total = sum(counts)
    return tuple(round(sum(c[channel] * n for c, n in zip(colors, counts)) / total)
                 for channel in range(4))


def _merge(colors, counts, ncolors):
    """Greedy closest-pair merging, nearest pair first, each merge weighted by pixel count.

    Stale pairs stay in the heap and are skipped by version, so each merge only costs the
    distances to the colours that are still standing.
    """
    groups = [[list(color), count, 0] for color, count in zip(colors, counts)]  # (colour, count, version)
    heap = [(sum((a - b) ** 2 for a, b in zip(groups[i][0], groups[j][0])), 0, i, 0, j)
            for i in range(len(groups)) for j in range(i + 1, len(groups))]
    heapify(heap)
    standing = len(groups)
    while standing > ncolors:
        _, first, i, second, j = heappop(heap)
        if groups[i][2] != first or groups[j][2] != second:
            continue  # one of the two has been merged since; the pair is stale
        target, merged = groups[i], groups[j]
        total = target[1] + merged[1]
        target[0] = [round((target[0][c] * target[1] + merged[0][c] * merged[1]) / total)
                     for c in range(4)]
        target[1] = total
        target[2] += 1
        merged[2] = -1
        standing -= 1
        for k, other in enumerate(groups):
            if k != i and other[2] >= 0:
                heappush(heap, (sum((a - b) ** 2 for a, b in zip(target[0], other[0])),
                                target[2], i, other[2], k))
    return [tuple(group[0]) for group in groups if group[2] >= 0]


def _widest(colors) -> tuple[int, int]:
    """(channel, range) with the widest spread; ties go to the lower channel."""
    channel, spread = 0, -1
    for c in range(4):
        values = [color[c] for color in colors]
        if max(values) - min(values) > spread:
            channel, spread = c, max(values) - min(values)
    return channel, spread


def _split(colors, counts):
    channel = _widest(colors)[0]
    order = sorted(range(len(colors)), key=lambda i: colors[i][channel])
    total = sum(counts)
    running, cut = 0, 1
    for position, i in enumerate(order):
        running += counts[i]
        if running * 2 >= total and position + 1 < len(colors):
            cut = position + 1
            break
    left = [order[i] for i in range(cut)]
    right = [order[i] for i in range(cut, len(order))]
    return (([colors[i] for i in left], [counts[i] for i in left]),
            ([colors[i] for i in right], [counts[i] for i in right]))


def _rows(pixels: bytes, w: int) -> list[bytes]:
    stride = w * 4
    return [pixels[y * stride:(y + 1) * stride] for y in range(len(pixels) // stride)]


def _taps(src: int, dst: int, kind: str):
    """Per destination index: (first source index, Q16 weights), summing to Q16."""
    if src == dst:
        return [(j, (Q16,)) for j in range(dst)]
    if kind == "nearest":
        return [((j * src) // dst, (Q16,)) for j in range(dst)]
    if kind == "box":
        return [_box(src, dst, j) for j in range(dst)]
    if kind == "bilinear":
        return [_linear(src, dst, j) for j in range(dst)]
    return [_lanczos(src, dst, j) for j in range(dst)]


def _box(src: int, dst: int, j: int):
    """Area average: how much of each source pixel the destination pixel covers."""
    lo, hi = j * src, (j + 1) * src  # source pixels scaled by `dst`
    first = lo // dst
    last = (hi + dst - 1) // dst
    overlaps = [min(hi, (i + 1) * dst) - max(lo, i * dst) for i in range(first, last)]
    return first, _q16(overlaps)


def _linear(src: int, dst: int, j: int):
    center = (j + 0.5) * src / dst - 0.5
    first = math.floor(center)
    frac = center - first
    first, weights = _clamped(src, first, [1.0 - frac, frac])
    return first, _q16(weights)


def _lanczos(src: int, dst: int, j: int):
    center = (j + 0.5) * src / dst - 0.5
    first = math.floor(center) - LANCZOS_LOBES + 1
    weights = []
    for i in range(first, first + 2 * LANCZOS_LOBES):
        x = i - center
        if abs(x) < LANCZOS_LOBES:
            weights.append(_sinc(x) * _sinc(x / LANCZOS_LOBES))
        else:
            weights.append(0.0)
    first, weights = _clamped(src, first, weights)
    return first, _q16(weights)


def _sinc(x: float) -> float:
    if x == 0:
        return 1.0
    return math.sin(math.pi * x) / (math.pi * x)


def _clamped(src: int, first: int, weights):
    """Drop the taps that fall outside the image and renormalize the rest to 1.0."""
    kept = [(i, w) for i, w in zip(range(first, first + len(weights)), weights) if 0 <= i < src]
    total = sum(w for _, w in kept)
    return kept[0][0], [w / total for _, w in kept]


def _q16(weights):
    """Integer weights summing to exactly Q16. Negative lobes are kept: they are the filter."""
    total = sum(weights)
    scaled = [round(w * Q16 / total) for w in weights]
    scaled[max(range(len(scaled)), key=lambda i: abs(scaled[i]))] += Q16 - sum(scaled)
    return tuple(scaled)


def _vertical(rows, w: int, dst: int, taps) -> list[bytes]:
    if len(rows) == dst:
        return rows
    width = w * 4
    out = []
    for first, weights in taps:
        acc = [0] * width
        for k, weight in enumerate(weights):
            row = rows[first + k]
            for i in range(width):
                acc[i] += row[i] * weight
        out.append(bytes(_clamp((value + Q16 // 2) >> 16) for value in acc))
    return out


def _horizontal(rows, w: int, dst: int, taps) -> list[bytes]:
    if w == dst:
        return rows
    out = []
    for row in rows:
        line = bytearray(dst * 4)
        for j, (first, weights) in enumerate(taps):
            for channel in range(4):
                acc, i = 0, first * 4 + channel
                for weight in weights:
                    acc += row[i] * weight
                    i += 4
                line[j * 4 + channel] = _clamp((acc + Q16 // 2) >> 16)
        out.append(bytes(line))
    return out


def _clamp(value: int) -> int:
    return 0 if value < 0 else (255 if value > 255 else value)


def _premultiplied(rgba: bytes) -> bytes:
    out = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        a = rgba[i + 3]
        out[i] = (rgba[i] * a + 127) // 255
        out[i + 1] = (rgba[i + 1] * a + 127) // 255
        out[i + 2] = (rgba[i + 2] * a + 127) // 255
        out[i + 3] = a
    return bytes(out)


def _unpremultiplied(rgba: bytes) -> bytes:
    out = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        a = rgba[i + 3]
        if a == 0:
            continue  # no colour survives: leave the pixel fully transparent black
        out[i] = min(255, (rgba[i] * 255 + a // 2) // a)
        out[i + 1] = min(255, (rgba[i + 1] * 255 + a // 2) // a)
        out[i + 2] = min(255, (rgba[i + 2] * 255 + a // 2) // a)
        out[i + 3] = a
    return bytes(out)
