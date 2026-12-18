"""Convert one image to an LVGL C array, as a GN action.

    lvgl_image.py --plan build.json --depfile D --output C --name SYM [options] SRC

The image is rasterised for the DPI of the project's lv_conf.h (LV_DPI_DEF). `--dpi` is
the artwork's own DPI: it becomes round(px * screen_dpi / artwork_dpi) pixels on that
screen. 0 (the default) keeps the source pixels untouched; 160 is 1x art at 160 DPI;
320 is 2x art (a 96 px icon is a 48 dp icon at 160 DPI).

Everything the platform needs is here (decode, resample, palette, compression, C array), so
the build needs only pypng and lz4: no pngquant, and no LVGL script whose private pypng API
breaks on newer pypng releases.
"""

import argparse
import re
import sys

sys.dont_write_bytecode = True  # no __pycache__ in the package directory

import img_codec  # noqa: E402
import img_pixels  # noqa: E402
import lvconf  # noqa: E402

SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DEFAULT_FORMAT = "ARGB8888"
# Above this, an indexed image visibly loses detail: tell the caller instead of hiding it.
PALETTE_ERROR = 2.0


def parse(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="lvgl_image.py")
    for name in ("plan", "depfile", "output", "name"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--format", default=DEFAULT_FORMAT, choices=sorted(img_codec.BPP))
    parser.add_argument("--dpi", type=int, default=0,
                        help="the artwork's DPI; 0 keeps the source pixels")
    parser.add_argument("--filter", default="auto", choices=img_pixels.FILTERS)
    parser.add_argument("--align", type=int, default=1, help="stride alignment in bytes")
    parser.add_argument("--background", default="0x000000", help="behind formats without alpha")
    parser.add_argument("--premultiply", action="store_true", help="RGB times alpha")
    parser.add_argument("--rgb565dither", action="store_true", help="dither 565 formats")
    parser.add_argument("--compress", choices=sorted(img_codec.COMPRESS), help="default: lv_conf.h")
    parser.add_argument("source")
    options = parser.parse_args(arguments)
    if not SYMBOL.fullmatch(options.name):
        parser.error(f"{options.name!r} is not a valid C symbol")
    if options.align < 1:
        parser.error("--align must be a positive integer")
    if options.dpi < 0:
        parser.error("--dpi must be 0 or a positive integer")
    try:
        options.background = int(options.background, 0)
    except ValueError:
        parser.error(f"--background {options.background!r} is not a number")
    if not 0 <= options.background <= 0xFFFFFF:
        parser.error("--background must be 0xRRGGBB")
    if options.premultiply and options.format not in img_codec.HAS_ALPHA:
        parser.error(f"--premultiply needs an alpha format, {options.format} has none")
    return options


def compression(options: argparse.Namespace, conf: lvconf.LvConf) -> str:
    """The compression to use, checked against what the project's LVGL can decode."""
    method = options.compress
    if method is None:
        method = "NONE"
        if conf.ram_load:
            method = "LZ4" if conf.lz4 else ("RLE" if conf.rle else "NONE")
    if method == "NONE":
        return method
    where = f"in {conf.path}" if conf.path else "(the project has no lv_conf.h)"
    if not conf.ram_load:
        raise SystemExit(
            f"lvgl_image: {options.name}: {method} needs LV_BIN_DECODER_RAM_LOAD=1 {where}")
    if not (conf.lz4 if method == "LZ4" else conf.rle):
        raise SystemExit(f"lvgl_image: {options.name}: {method} needs LV_USE_{method}=1 {where}")
    return method


def screen_pixels(source: int, screen_dpi: int, dpi: int = 0) -> int:
    """Source pixels to screen pixels at `screen_dpi`.

    `dpi` is the artwork's own DPI: 0 keeps the source pixels, 160 is 1x art, 320 is
    2x art. Rounded to nearest, as lvgl_font.py rounds sizes.
    """
    if dpi == 0:
        return source
    return max(1, (screen_dpi * source + dpi // 2) // dpi)


def main() -> int:
    options = parse(sys.argv[1:])
    conf = lvconf.read(options.plan)
    method = compression(options, conf)
    dpi = conf.dpi

    try:
        image = img_pixels.decode(options.source)
    except (ValueError, OSError) as error:
        raise SystemExit(f"lvgl_image: {options.name}: {error}") from error
    target_w = screen_pixels(image.w, dpi, options.dpi)
    target_h = screen_pixels(image.h, dpi, options.dpi)
    if (target_w != image.w) or (target_h != image.h):
        image = image.resized(target_w, target_h, options.filter)
    if options.premultiply:
        image = image.premultiplied()

    row = img_codec.stride(options.format, image.w, align=options.align)
    encoded = img_codec.encode(options.format, image, background=options.background,
                               dither=options.rgb565dither, align=options.align)
    if encoded.palette_error > PALETTE_ERROR:
        sys.stderr.write(
            f"lvgl_image: {options.name}: {options.format} holds "
            f"{img_codec.PALETTE[options.format]} colours at {dpi} DPI, mean error "
            f"{encoded.palette_error:.1f} per channel; consider RGB565A8 or higher-resolution "
            f"artwork\n")
    data = img_codec.compress(encoded.data, method, img_codec.BPP[options.format])

    with open(options.output, "w", encoding="utf-8") as stream:
        img_codec.write_c(stream, options.name, options.format, image.w, image.h, row, data,
                          options.source, method != "NONE", options.premultiply)
    lvconf.write_depfile(options.depfile, options.output, conf)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
