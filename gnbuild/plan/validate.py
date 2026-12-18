"""Shape checks for TOML tables and generated JSON; most return their (checked) argument.

`where` names the table in error messages, `path` the file it came from.
"""

import re
from pathlib import Path

from .. import GnbError, utils
from . import target as platform_target
from .toolchain import WHOLE_ARCHIVE_PARTS, Toolchain

# option keys (cmake -D / GN args): identifiers, uppercase allowed
_OPTION_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# GN has no float syntax, and every option is rendered into GN text (info.gni or .gn)
_SCALARS = (str, bool, int)


def _has_float(value: object) -> bool:
    """Whether a TOML scalar/list value holds a float (including NaN/Inf)."""
    if isinstance(value, float):
        return True
    return isinstance(value, list) and any(isinstance(item, float) for item in value)


def table_fields(path: Path | str, where: str, table: object, allowed: set[str]) -> None:
    if not isinstance(table, dict):
        raise GnbError(f"{path}: {where} must be a table")
    unknown = set(table) - allowed
    if "*" not in allowed and unknown:
        raise GnbError(
            f"{path}: unknown field(s) in {where}: " + ", ".join(sorted(unknown))
        )


def package_name(path: Path, name: object) -> str:
    if not isinstance(name, str) or not utils.PACKAGE_NAME_RE.fullmatch(name):
        raise GnbError(f"{path}: invalid package name {name!r}")
    return name


def exports(path: Path, where: str, value: object) -> list | dict:
    """`exports`: a plain list of target names, or a table of string lists. Which keys a table
    may carry depends on the backend, so each one reads the keys it knows."""
    if isinstance(value, dict):
        for key, items in value.items():
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise GnbError(f"{path}: {where}.{key} must be a list of strings")
    elif not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise GnbError(f"{path}: {where} must be a list or a table")
    return value


def version_platforms(path: Path, where: str, value: object) -> dict:
    """A version's `platform` table: per `<os>-<cpu>` (target.py's names) the `url` and `hash`
    that replace the version's own, and `exports` that add to it."""
    table_fields(path, where, value, {"*"})
    for key, entry in value.items():
        os_name, _, cpu = key.partition("-")
        if os_name not in platform_target.OSES or cpu not in platform_target.CPUS:
            raise GnbError(
                f"{path}: {where}: {key!r} is not <os>-<cpu>; os is one of "
                f"{', '.join(platform_target.OSES)} and cpu one of "
                f"{', '.join(platform_target.CPUS)}"
            )
        entry_where = f'{where}."{key}"'
        table_fields(path, entry_where, entry, {"url", "hash", "exports"})
        for field, text in entry.items():
            if field == "exports":
                exports(path, f"{entry_where}.exports", text)
                continue
            if not isinstance(text, str):
                raise GnbError(f"{path}: {entry_where} {field} must be a string")
    return value


def toolchain(path: Path | str, where: str, value: object) -> dict:
    """A toolchain table: only known keys; the tools and the style are strings, the
    `[whole_archive]` spelling a table of flag lists."""
    table_fields(path, where, value, set(Toolchain.table_keys()))
    for key, entry in value.items():
        if key == "whole_archive":
            whole_archive(path, f"{where}.whole_archive", entry)
        elif not isinstance(entry, str):
            raise GnbError(f"{path}: {where} {key} must be a string")
    return value


def whole_archive(path: Path | str, where: str, value: object) -> dict:
    """A linker's whole-archive spelling: `begin`, `each` and `end`, each a list of flags."""
    table_fields(path, where, value, set(WHOLE_ARCHIVE_PARTS))
    for part, flags in value.items():
        if not isinstance(flags, list) or not all(
            isinstance(flag, str) and flag for flag in flags
        ):
            raise GnbError(f"{path}: {where}.{part} must be a list of flags")
    return value


def paths(path: Path, where: str, value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(s, str) and s for s in value):
        raise GnbError(f"{path}: {where} must be a list of paths")
    return value


def options(path: Path | str, where: str, value: object) -> dict:
    """Options table: values are scalars or lists of scalars (cmake -D /
    GN args payload); keys are checked as valid identifiers."""
    if not isinstance(value, dict):
        raise GnbError(f"{path}: {where} must be a table")
    for key, val in value.items():
        if not _OPTION_RE.fullmatch(str(key)):
            raise GnbError(f"{path}: {where}: invalid option key {key!r}")
        if isinstance(val, dict):
            raise GnbError(f"{path}: {where}.{key}: nested tables are not supported")
        if _has_float(val):
            raise GnbError(
                f"{path}: {where}.{key}: float options are not supported (GN has no "
                "float literal)"
            )
        if not isinstance(val, _SCALARS) and not (
            isinstance(val, list) and all(isinstance(v, _SCALARS) for v in val)
        ):
            raise GnbError(f"{path}: {where}.{key} must be a scalar or list")
    return value


def declared_options(path: Path | str, where: str, value: object) -> dict:
    """A recipe's declared option defaults: bool/int/string/list — the types whose
    merge rule gnb knows (booleans maximize, lists union, the rest must agree)."""
    if isinstance(value, dict):
        for key, val in value.items():
            if _has_float(val):
                raise GnbError(
                    f"{path}: {where}.{key}: a declared option is a bool, int, string or "
                    "list, not a float"
                )
    return options(path, where, value)


def configs(path: Path | str, where: str, value: object) -> dict:
    """Compile config values are lists of TOML scalars, never nested tables."""
    if not isinstance(value, dict):
        raise GnbError(f"{path}: {where} must be a table")
    for key, val in value.items():
        if not isinstance(val, list) or not all(isinstance(v, _SCALARS) for v in val):
            raise GnbError(f"{path}: {where} {key} must be a list of scalars")
    return value


def dependency_platforms(path: Path | str, where: str, value: object) -> tuple[str, ...]:
    """A dependency entry's `platform`: one `<os>` (every cpu of it) or `<os>-<cpu>`, or a
    list of them; the dependency is for those targets only (the profile's, this host
    when it builds natively)."""
    if value is None:
        return ()
    items = (value,) if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not items or not all(
        isinstance(item, str) for item in items
    ):
        raise GnbError(f"{path}: {where} platform must be a string or a list of strings")
    for item in items:
        os_name, separator, cpu = item.partition("-")
        if (
            os_name not in platform_target.OSES
            or (separator and cpu not in platform_target.CPUS)
            or (cpu and cpu not in platform_target.CPUS)
        ):
            raise GnbError(
                f"{path}: {where} platform {item!r} is not <os> or <os>-<cpu>; os is one of "
                f"{', '.join(platform_target.OSES)} and cpu one of "
                f"{', '.join(platform_target.CPUS)}"
            )
    return tuple(items)


def platform(path: Path, table: dict) -> platform_target.Target:
    """The [platform] table as a `Target`, all "" for a native build.

    A cross build names both os and cpu; a triple (clang-style compilers) only makes sense
    then, and it must agree with the os and cpu."""
    table_fields(path, "[platform]", table, {"os", "cpu", "triple"})
    values = []
    for key in ("os", "cpu", "triple"):
        value = table.get(key, "")
        if not isinstance(value, str):
            raise GnbError(f"{path}: [platform] {key} must be a string")
        values.append(value)
    os_name, cpu, triple = values
    for key, value, known in (
        ("os", os_name, platform_target.OSES), ("cpu", cpu, platform_target.CPUS)
    ):
        if value and value not in known:
            raise GnbError(
                f"{path}: [platform] {key} {value!r} is not supported; "
                f"use one of {', '.join(known)}"
            )
    if bool(os_name) != bool(cpu):
        raise GnbError(f"{path}: [platform] os and cpu must be given together")
    if triple and not os_name:
        raise GnbError(f"{path}: [platform] triple needs os and cpu")
    if triple:
        if not platform_target.TRIPLE_RE.fullmatch(triple):
            raise GnbError(f"{path}: [platform] invalid triple {triple!r}")
        triple_cpu, triple_os = platform_target.classify(triple)
        for what, given, wanted in (("cpu", triple_cpu, cpu), ("os", triple_os, os_name)):
            if given and given != wanted:
                raise GnbError(
                    f"{path}: [platform] triple {triple!r} is for {what} {given!r}, "
                    f"but {what} is {wanted!r}"
                )
    return platform_target.Target(os_name, cpu, triple)
