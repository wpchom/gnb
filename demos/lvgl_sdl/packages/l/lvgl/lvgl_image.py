"""Convert one image with LVGL's own LVGLImage.py, as a GN action.

    lvgl_image.py --plan build.json --lvgl SRCDIR --depfile D --output C [--compress X]
                  -- LVGLImage.py arguments (without --compress)

An image is compressed when lv_conf.h lets LVGL decode it: LZ4, else RLE, with
LV_BIN_DECODER_RAM_LOAD on; an explicit --compress is checked against lv_conf.h. Raw formats
are not converted and so not compressed. The converter reports every other error itself.
"""

import argparse
import re
import subprocess
import sys

sys.dont_write_bytecode = True  # no __pycache__ in the package directory

import lvconf  # noqa: E402

SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RAW_FORMATS = ("RAW", "RAW_ALPHA")


def option(arguments: list[str], flag: str) -> str:
    return arguments[arguments.index(flag) + 1] if flag in arguments else ""


def main() -> int:
    arguments = sys.argv[1:]
    split = arguments.index("--")
    parser = argparse.ArgumentParser(prog="lvgl_image.py")
    for name in ("plan", "lvgl", "depfile", "output"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--compress", choices=("NONE", "RLE", "LZ4"))
    options, rest = parser.parse_args(arguments[:split]), arguments[split + 1:]

    name = option(rest, "--name")
    if not SYMBOL.fullmatch(name):
        sys.exit(f"lvgl_image: {name!r} is not a valid C symbol")
    conf = lvconf.read(options.plan)
    raw = option(rest, "--cf") in RAW_FORMATS
    compress = options.compress
    if compress is None:
        compress = "NONE"
        if conf.ram_load and not raw:
            compress = "LZ4" if conf.lz4 else ("RLE" if conf.rle else "NONE")
    if compress != "NONE":
        if raw:
            sys.exit(f"lvgl_image: {name}: RAW formats cannot use LVGL compression")
        if not conf.ram_load:
            sys.exit(
                f"lvgl_image: {name}: {compress} needs LV_BIN_DECODER_RAM_LOAD=1 in {conf.path}"
            )
        if not (conf.lz4 if compress == "LZ4" else conf.rle):
            sys.exit(f"lvgl_image: {name}: {compress} needs LV_USE_{compress}=1 in {conf.path}")
    converter = f"{options.lvgl}/scripts/LVGLImage.py"
    code = subprocess.call([sys.executable, converter, *rest, "--compress", compress])
    if code == 0:
        lvconf.write_depfile(options.depfile, options.output, conf)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
