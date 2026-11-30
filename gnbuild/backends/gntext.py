"""Render Python values as GN source text."""

import re

from .. import GnbError

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def string(text: str) -> str:
    """A GN string literal: backslash, double quote and `$` are escaped."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def under(variable: str, relative: str) -> str:
    """A GN string literal for the path `relative` below the GN variable `$variable`."""
    return '"$' + variable + "/" + string(relative)[1:]


def literal(value) -> str:
    """A GN literal for a bool, number, string or list of those."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return string(value)
    if isinstance(value, list):
        return "[" + ", ".join(literal(item) for item in value) + "]"
    raise GnbError(f"cannot render {value!r} as a GN value")


def identifier(name: str, where: str) -> str:
    """`name` unchanged if it is a valid GN variable name, else a GnbError naming `where`."""
    if not _IDENTIFIER_RE.match(name):
        raise GnbError(f"{where}: {name!r} is not a valid GN variable name")
    return name


def assignments(values: dict, where: str, indent: str = "  ") -> str:
    """`key = value` lines for a flat dict of GN-renderable values."""
    return "\n".join(
        f"{indent}{identifier(key, where)} = {literal(value)}" for key, value in values.items()
    )
