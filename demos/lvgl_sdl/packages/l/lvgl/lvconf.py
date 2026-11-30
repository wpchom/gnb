"""What the project's lv_conf.h says that asset conversion needs: the DPI and the decoders.

LVGL gets its lv_conf.h through the option LV_BUILD_CONF_PATH of the lvgl package (recorded in
build.json). Without one LVGL's defaults apply: 160 DPI and no binary image decoder.

shortcut: literal `#define NAME value` lines only (comments are skipped), no preprocessing; use
the compiler's preprocessor if macro expressions or conditional overrides are needed.
"""

import json
import re
from dataclasses import dataclass

DEFAULT_DPI = 160


@dataclass(frozen=True)
class LvConf:
    path: str  # "" = the project has none
    dpi: int
    ram_load: bool  # LV_BIN_DECODER_RAM_LOAD
    rle: bool  # LV_USE_RLE
    lz4: bool  # LV_USE_LZ4


def _define(text: str, macro: str) -> str | None:
    found = re.search(rf"^[ \t]*#[ \t]*define[ \t]+{macro}[ \t]+([^\r\n]+)", text, re.M)
    return found.group(1).strip() if found else None


def _flag(text: str, macro: str, path: str) -> bool:
    value = _define(text, macro)
    if value not in (None, "0", "1"):
        raise SystemExit(f"{macro} must be 0 or 1 in {path}, not {value!r}")
    return value == "1"


def read(plan_file: str) -> LvConf:
    """The configuration of the project described by `plan_file` (its build.json)."""
    with open(plan_file, encoding="utf-8") as stream:
        plan = json.load(stream)
    path = plan["packages"].get("lvgl", {}).get("options", {}).get("LV_BUILD_CONF_PATH", "")
    try:
        with open(path, encoding="utf-8") as stream:
            text = stream.read()
    except OSError:  # no file: LVGL's defaults
        return LvConf("", DEFAULT_DPI, False, False, False)
    text = re.sub(r"//[^\r\n]*", "", re.sub(r"/\*.*?\*/", "", text, flags=re.S))
    dpi = _define(text, "LV_DPI_DEF")
    if dpi is not None and not (dpi.isdigit() and int(dpi) > 0):
        raise SystemExit(f"LV_DPI_DEF must be a positive integer in {path}, not {dpi!r}")
    return LvConf(
        path, int(dpi) if dpi else DEFAULT_DPI,
        _flag(text, "LV_BIN_DECODER_RAM_LOAD", path), _flag(text, "LV_USE_RLE", path),
        _flag(text, "LV_USE_LZ4", path),
    )


def write_depfile(depfile: str, output: str, conf: LvConf) -> None:
    """Tell ninja that `output` also depends on the lv_conf.h it was made with."""
    with open(depfile, "w", encoding="utf-8") as stream:
        stream.write(f"{output.replace(' ', chr(92) + ' ')}:")
        if conf.path:
            stream.write(" " + conf.path.replace(" ", "\\ "))
        stream.write("\n")
