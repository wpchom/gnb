"""LVGL image formats: pack pixels, compress them, write the C array.

Byte layouts match LVGL's own converter (scripts/LVGLImage.py) field for field, so an
array made here decodes exactly like one made there: colours are B,G,R,A, an indexed
image keeps its 32-bit palette in front of the indices, RGB565A8 keeps its alpha plane
after the rows, and compressed data starts with the same 12-byte header LVGL reads as
`lv_image_compressed_t`.
"""

import struct
from dataclasses import dataclass

import lz4.block

BPP = {
    "ARGB8888": 32, "XRGB8888": 32, "RGB888": 24,
    "RGB565": 16, "RGB565_SWAPPED": 16, "ARGB8565": 24, "RGB565A8": 16,
    "L8": 8, "AL88": 16,
    "A8": 8, "A4": 4, "A2": 2, "A1": 1,
    "I8": 8, "I4": 4, "I2": 2, "I1": 1,
}
PALETTE = {"I8": 256, "I4": 16, "I2": 4, "I1": 2}
ALPHA_ONLY = {"A8": 8, "A4": 4, "A2": 2, "A1": 1}
# Formats that keep no alpha of their own, so the image is composited onto a background.
COMPOSITED = {"XRGB8888", "RGB888", "RGB565", "RGB565_SWAPPED", "L8"}
HAS_ALPHA = ({"ARGB8888", "ARGB8565", "RGB565A8", "AL88"} | set(ALPHA_ONLY) |
             set(PALETTE))
COMPRESS = {"NONE": 0x00, "RLE": 0x01, "LZ4": 0x02}

# LVGL's own dither thresholds: 8x8 cells, one step of each channel's quantisation.
_RED = (1, 7, 3, 5, 0, 8, 2, 6, 7, 1, 5, 3, 8, 0, 6, 2, 3, 5, 0, 8, 2, 6, 1, 7,
        5, 3, 8, 0, 6, 2, 7, 1, 0, 8, 2, 6, 1, 7, 3, 5, 8, 0, 6, 2, 7, 1, 5, 3,
        2, 6, 1, 7, 3, 5, 0, 8, 6, 2, 7, 1, 5, 3, 8, 0)
_GREEN = (1, 3, 2, 2, 3, 1, 2, 2, 2, 2, 0, 4, 2, 2, 4, 0, 3, 1, 2, 2, 1, 3, 2, 2,
          2, 2, 4, 0, 2, 2, 0, 4, 1, 3, 2, 2, 3, 1, 2, 2, 2, 2, 0, 4, 2, 2, 4, 0,
          3, 1, 2, 2, 1, 3, 2, 2, 2, 2, 4, 0, 2, 2, 0, 4)
_BLUE = (5, 3, 8, 0, 6, 2, 7, 1, 3, 5, 0, 8, 2, 6, 1, 7, 8, 0, 6, 2, 7, 1, 5, 3,
         0, 8, 2, 6, 1, 7, 3, 5, 6, 2, 7, 1, 5, 3, 8, 0, 2, 6, 1, 7, 3, 5, 0, 8,
         7, 1, 5, 3, 8, 0, 6, 2, 1, 7, 3, 5, 0, 8, 2, 6)


def stride(format: str, w: int, align: int = 1) -> int:
    """Bytes per row of the pixel plane, rounded up to `align`."""
    row = (w * BPP[format] + 7) // 8
    return (row + align - 1) // align * align


def encode(format: str, image, background: int = 0, dither: bool = False,
           align: int = 1) -> "Encoded":
    """The bytes an `lv_image_dsc_t` of `format` points at, rows padded to `align`."""
    if format in PALETTE:
        return _indexed(format, image, align)
    if format in ALPHA_ONLY:
        return Encoded(_alpha_only(format, image, align))
    if format in COMPOSITED:
        image = image.over(background)
    if format == "L8":
        return Encoded(_rows(image.luma(), image.w, stride(format, image.w, align)))
    if format == "AL88":
        return Encoded(_rows(_interleave(image.luma(), image.alpha()), image.w,
                             stride(format, image.w, align), pixel=2))
    return Encoded(_colour(format, image, dither, align))


@dataclass(frozen=True)
class Encoded:
    """The bytes of one image, plus how much an indexed format had to give up."""

    data: bytes
    palette_error: float = 0.0  # mean per-pixel RGB distance, indexed formats only


def _indexed(format: str, image, align: int) -> Encoded:
    ncolors = PALETTE[format]
    palette, indices, error = image.palette(ncolors)
    entries = bytearray()
    for r, g, b, a in palette:
        entries += bytes((b, g, r, a))  # lv_color32_t is B,G,R,A
    entries += bytes(ncolors * 4 - len(entries))  # pad with transparent black
    return Encoded(bytes(entries) + _pack(indices, BPP[format], image.w, align), error)


def _alpha_only(format: str, image, align: int) -> bytes:
    shift = 8 - ALPHA_ONLY[format]
    values = bytes(a >> shift for a in image.alpha())
    return _pack(values, BPP[format], image.w, align)


def _colour(format: str, image, dither: bool, align: int) -> bytes:
    src = image.rgba
    w = image.w
    row = stride(format, w, align)
    out = bytearray()
    for y in range(image.h):
        line = bytearray()
        for x in range(w):
            r, g, b, a = src[(y * w + x) * 4:(y * w + x) * 4 + 4]
            if dither and format in ("RGB565", "RGB565_SWAPPED", "RGB565A8", "ARGB8565"):
                step = ((y & 7) << 3) + (x & 7)
                r = min(r + _RED[step], 0xFF) & 0xF8
                g = min(g + _GREEN[step], 0xFF) & 0xFC
                b = min(b + _BLUE[step], 0xFF) & 0xF8
            if format == "ARGB8888":
                line += bytes((b, g, r, a))
            elif format == "XRGB8888":
                line += bytes((b, g, r, 0xFF))
            elif format == "RGB888":
                line += bytes((b, g, r))
            elif format == "ARGB8565":
                line += struct.pack("<HB", (r >> 3) << 11 | (g >> 2) << 5 | (b >> 3), a)
            elif format in ("RGB565", "RGB565A8"):
                line += struct.pack("<H", (r >> 3) << 11 | (g >> 2) << 5 | (b >> 3))
            elif format == "RGB565_SWAPPED":
                line += struct.pack(">H", (r >> 3) << 11 | (g >> 2) << 5 | (b >> 3))
            else:
                raise ValueError(f"image: no packer for {format}")
        out += _pad(line, row)
    if format == "RGB565A8":
        # the alpha plane follows the colour plane, one byte per pixel, half the stride
        alpha = row // 2
        for y in range(image.h):
            out += _pad(src[y * w * 4 + 3:(y + 1) * w * 4:4], alpha)
    return bytes(out)


def _pack(values: bytes, bpp: int, w: int, align: int) -> bytes:
    """One value per pixel, packed most significant bit first, rows padded to `align`."""
    row = (w * bpp + 7) // 8
    row = (row + align - 1) // align * align
    out = bytearray()
    for y in range(len(values) // w):
        line = bytearray(row)
        for x in range(w):
            bit = x * bpp
            line[bit // 8] |= values[y * w + x] << (8 - bpp - bit % 8)
        out += line
    return bytes(out)


def _rows(values: bytes, w: int, row: int, pixel: int = 1) -> bytes:
    """`pixel` bytes per pixel, rows padded to `row`."""
    line = w * pixel
    out = bytearray()
    for y in range(len(values) // line):
        out += _pad(values[y * line:(y + 1) * line], row)
    return bytes(out)


def _pad(line: bytes, row: int) -> bytes:
    return bytes(line) + bytes(row - len(line))


def _interleave(first: bytes, second: bytes) -> bytes:
    out = bytearray(len(first) * 2)
    out[0::2] = first
    out[1::2] = second
    return bytes(out)


def compress(data: bytes, method: str, bpp: int) -> bytes:
    """`data` with LVGL's compression header in front: method, compressed and raw size."""
    if method == "NONE":
        return data
    if method == "LZ4":
        payload = lz4.block.compress(data, store_size=False)
    elif method == "RLE":
        block = max(1, (bpp + 7) // 8)
        data += bytes(-len(data) % block)  # RLE runs are whole pixels
        payload = _rle(data, block)
    else:
        raise ValueError(f"image: unknown compression {method!r}")
    return struct.pack("<III", COMPRESS[method], len(payload), len(data)) + payload


def rle_decompress(data: bytes, block: int) -> bytes:
    """The inverse of `_rle`; mirrors LVGL's `lv_rle_decompress`."""
    out, i = bytearray(), 0
    while i < len(data):
        control = data[i]
        i += 1
        if control & 0x80:
            count = (control & 0x7F) * block
            out += data[i:i + count]
            i += count
        else:
            out += data[i:i + block] * control
            i += block
    return bytes(out)


def _rle(data: bytes, block: int) -> bytes:
    """Runs shorter than 16 blocks are cheaper as literals, so they are written that way."""
    blocks = len(data) // block
    out = bytearray()
    i = 0
    while i < blocks:
        run = _run(data, i, blocks, block)
        if run >= 16:
            out.append(run)
            out += data[i * block:(i + 1) * block]
            i += run
            continue
        start = i
        while i < blocks and i - start < 127:
            run = _run(data, i, blocks, block)
            if run >= 16 or i - start + run > 127:  # a control byte counts at most 127
                break
            i += run
        out.append(0x80 | (i - start))
        out += data[start * block:i * block]
    return bytes(out)


def _run(data: bytes, i: int, blocks: int, block: int) -> int:
    """How many identical blocks start at `i` (at most 127, what a control byte holds)."""
    first = data[i * block:(i + 1) * block]
    run = 0
    while i + run < blocks and run < 127:
        if data[(i + run) * block:(i + run + 1) * block] != first:
            break
        run += 1
    return run


def write_c(stream, name: str, format: str, w: int, h: int, row: int, data: bytes,
            source: str, compressed: bool, premultiplied: bool) -> None:
    """Write the C array and its `lv_image_dsc_t`, as `LV_IMAGE_DECLARE(name)` expects."""
    flags = ["0"]
    if compressed:
        flags.append("LV_IMAGE_FLAGS_COMPRESSED")
    if premultiplied:
        flags.append("LV_IMAGE_FLAGS_PREMULTIPLIED")
    attribute = f"LV_ATTRIBUTE_{name.upper()}"
    stream.write(f"""/* Generated by lvgl_image.py from {source}; do not edit. */

#include "lvgl.h"

#ifndef LV_ATTRIBUTE_MEM_ALIGN
#define LV_ATTRIBUTE_MEM_ALIGN
#endif

#ifndef {attribute}
#define {attribute}
#endif

static const
LV_ATTRIBUTE_MEM_ALIGN LV_ATTRIBUTE_LARGE_CONST {attribute}
uint8_t {name}_map[] = {{
""")
    for i in range(0, len(data), 16):
        stream.write("    " + "".join(f"0x{b:02x}," for b in data[i:i + 16]) + "\n")
    stream.write(f"""}};

const lv_image_dsc_t {name} = {{
  .header = {{
    .magic = LV_IMAGE_HEADER_MAGIC,
    .cf = LV_COLOR_FORMAT_{format},
    .flags = {" | ".join(flags)},
    .w = {w},
    .h = {h},
    .stride = {row},
    .reserved_2 = 0,
  }},
  .data_size = sizeof({name}_map),
  .data = {name}_map,
  .reserved = NULL,
}};
""")
