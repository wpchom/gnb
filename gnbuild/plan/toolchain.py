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


@dataclass(frozen=True)
class Toolchain:
    name: str  # what the profile called it (builtin name, file or `@package`): for messages
    cc: str
    cxx: str
    ar: str
    style: str = "gcc"  # a builtin GN style name, or a path to the toolchain's own .gni
    prefix: str = ""  # put before cc, cxx and ar
    sysroot: str = ""  # an absolute directory; "" = it declares none

    @property
    def package(self) -> str:
        """The package whose `toolchain.toml` this is (`toolchain = "@name"`), else ""."""
        return self.name[1:] if self.name.startswith("@") else ""

    def moved_source(self, node, source: Path) -> "Toolchain":
        """The same toolchain for its package's source living at `source` (found in the
        fallback cache) instead of the planned `node.root`: a sysroot under the planned
        one follows it."""
        if self.sysroot and not Path(self.sysroot).is_dir():
            sysroot = str(source / Path(self.sysroot).relative_to(node.root))
            return replace(self, sysroot=sysroot)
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
        return cls(name, **table)

    @classmethod
    def from_json(cls, data: object, where: str) -> "Toolchain":
        """The toolchain as build.json holds it: every field, all strings."""
        expected = {field.name for field in fields(cls)}
        if (
            not isinstance(data, dict) or set(data) != expected
            or not all(isinstance(value, str) for value in data.values())
        ):
            raise GnbError(f"invalid generated {where}")
        return cls(**data)

    def executable(self, key: str) -> str:
        """The tool `key` (`cc`, `cxx` or `ar`) as it is run: prefixed and found on PATH,
        where the bindirs of a package are."""
        name = self.prefix + getattr(self, key)
        return utils.find_tool(name) or name
