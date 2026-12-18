"""A toolchain: the tools a profile runs and the sysroot they build against.

The tables it is written in (a builtin `gnbuild/toolchains/*.toml`, a toml of the profile's own,
the `toolchain.toml` beside a package recipe) are plain dicts;
`Toolchain.from_table` makes the resolved one. It says which tools to run, never what they build
for: that is the profile's `Target`.
"""

import re

from dataclasses import dataclass, fields, replace
from pathlib import Path

from .. import GnbError, utils

REQUIRED_TOOLS = ("cc", "cxx", "ar")
_BUILTIN_STYLE_RE = re.compile(r"[A-Za-z0-9_]+")
# the parts of a linker's whole-archive spelling a toolchain may set; each is a list of
# linker flags, in the order `gnb_whole_config` puts them (see `gnb_style_whole`)
WHOLE_ARCHIVE_PARTS = ("begin", "each", "end")


@dataclass(frozen=True)
class Toolchain:
    name: str  # what the profile called it (builtin name, file or `@package`): for messages
    cc: str
    cxx: str
    ar: str
    style: str = "gcc"  # a builtin GN style name, or a path to the toolchain's own .gni
    prefix: str = ""  # put before cc, cxx and ar
    sysroot: str = ""  # an absolute directory; "" = it declares none
    # how the real linker spells "link an archive in full": the parts it sets, each a list
    # of flags (absent = the style's spelling). Only a linker that differs from its style
    # needs one — Apple ld's `-force_load`, MSVC's `/WHOLEARCHIVE`.
    whole_archive: dict[str, list[str]] | None = None

    @property
    def package(self) -> str:
        """The package whose `toolchain.toml` this is (`toolchain = "@name"`), else ""."""
        return self.name[1:] if self.name.startswith("@") else ""

    def moved_source(self, node, source: Path) -> "Toolchain":
        """The same toolchain for its package's source living at `source` (found in the
        fallback cache) instead of the planned `node.root`: a sysroot or a custom style
        file under the planned one follows it."""
        from .nodes import _rewrite_root

        moved = lambda text: _rewrite_root(text, node.root, str(source))
        sysroot = self.sysroot
        if sysroot and not Path(sysroot).is_dir() and Path(sysroot).is_relative_to(node.root):
            sysroot = str(source / Path(sysroot).relative_to(node.root))
        style = self.style
        if style and not self.builtin_style:
            style = moved(style)
        if (sysroot, style) != (self.sysroot, self.style):
            return replace(self, sysroot=sysroot, style=style)
        return self

    @staticmethod
    def builtin_style_of(style: str) -> bool:
        """Whether a `style` value names a builtin style (not a path to a toolchain's own .gni)."""
        return _BUILTIN_STYLE_RE.fullmatch(style) is not None

    @property
    def builtin_style(self) -> bool:
        """Whether `style` is a builtin style's name (not a path to the toolchain's own .gni)."""
        return Toolchain.builtin_style_of(self.style)

    @staticmethod
    def table_keys() -> tuple[str, ...]:
        """The keys a toolchain table may have: every field but the name."""
        return tuple(field.name for field in fields(Toolchain) if field.name != "name")

    @classmethod
    def from_table(cls, name: str, table: dict) -> "Toolchain":
        """The toolchain a table describes; `cc`, `cxx` and `ar` are required."""
        missing = [key for key in REQUIRED_TOOLS if not table.get(key)]
        if missing:
            raise GnbError(f"toolchain {name}: a toolchain needs {', '.join(missing)}")
        _check_whole_archive(table.get("whole_archive"), f"toolchain {name}")
        return cls(name, **table)

    @classmethod
    def from_json(cls, data: object, where: str) -> "Toolchain":
        """The toolchain as build.json holds it: the tools and the style as strings, the
        whole-archive spelling as a table of flag lists (or null when it has none)."""
        expected = {field.name for field in fields(cls)}
        if not isinstance(data, dict) or set(data) != expected:
            raise GnbError(f"invalid generated {where}")
        for key, value in data.items():
            if key == "whole_archive":
                continue
            if not isinstance(value, str):
                raise GnbError(f"invalid generated {where}")
        try:
            _check_whole_archive(data["whole_archive"], where)
        except GnbError as error:
            raise GnbError(f"invalid generated {where}") from error
        return cls(**data)

    def executable(self, key: str) -> str:
        """The tool `key` (`cc`, `cxx` or `ar`) as it is run: prefixed and found on PATH,
        where the bindirs of a package are."""
        name = self.prefix + getattr(self, key)
        return utils.find_tool(name) or name


def _check_whole_archive(value: object, where: str) -> None:
    """`whole_archive` is a table of the spelling's parts, each a list of flags; None is
    "the style's default"."""
    if value is None:
        return
    if not isinstance(value, dict) or set(value) - set(WHOLE_ARCHIVE_PARTS):
        raise GnbError(
            f"{where}: whole_archive takes {', '.join(WHOLE_ARCHIVE_PARTS)}"
        )
    for part, flags in value.items():
        if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
            raise GnbError(f"{where}: whole_archive.{part} must be a list of flags")
