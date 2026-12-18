"""Convert one font with lv_font_conv (run through npx), as a GN action.

    lvgl_font.py --plan build.json --depfile D --output C --size LOGICAL [--dpi N]
                 -- lv_font_conv arguments (without --size)

`--size` is the size at 160 DPI; the font is rasterized for the DPI of the project's lv_conf.h
(LV_DPI_DEF) or for `--dpi`: max(1, (dpi * size + 80) // 160) pixels. lv_font_conv reports every
other error itself. Needs Node.js: the first run fetches the pinned tool.
"""

import argparse
import re
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True  # no __pycache__ in the package directory

import lvconf  # noqa: E402

LV_FONT_CONV = "lv_font_conv@1.5.3"
SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def main() -> int:
    arguments = sys.argv[1:]
    split = arguments.index("--")
    parser = argparse.ArgumentParser(prog="lvgl_font.py")
    for name in ("plan", "depfile", "output"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--dpi", type=int, default=0)
    options, rest = parser.parse_args(arguments[:split]), arguments[split + 1:]

    name = rest[rest.index("--lv-font-name") + 1] if "--lv-font-name" in rest else ""
    if not SYMBOL.fullmatch(name):
        sys.exit(f"lvgl_font: {name!r} is not a valid C symbol")
    if options.size < 1:
        sys.exit(f"lvgl_font: {name}: size must be a positive integer")
    conf = lvconf.read(options.plan)
    pixels = max(1, ((options.dpi or conf.dpi) * options.size + 80) // 160)
    npx = shutil.which("npx")
    if npx is None:
        sys.exit("lvgl_font: npx not found: install Node.js and npm")
    # --yes: fetch the tool without asking; under ninja there is no terminal to ask on.
    # --loglevel=warn: npm itself says "notice run ..." for every run; its warnings and errors stay
    command = [npx, "--loglevel=warn", "--yes", LV_FONT_CONV, *rest, "--size", str(pixels)]
    code = subprocess.call(command)
    if code == 0:
        lvconf.write_depfile(options.depfile, options.output, conf)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
