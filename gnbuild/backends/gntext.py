"""Render Python values as GN source text."""

import re

from .. import GnbError

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def string(text: str) -> str:
    """A GN string literal: backslash, double quote and `$` are escaped.

    GN string literals cannot contain a raw newline or control character; refusing
    them here keeps the generated file parseable and names the offending value."""
    if any(ord(char) < 0x20 and char != "\t" for char in text):
        raise GnbError(f"cannot render {text!r} as a GN string: control character")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def under(variable: str, relative: str) -> str:
    """A GN string literal for the path `relative` below the GN variable `$variable`."""
    return '"$' + variable + "/" + string(relative)[1:]


def literal(value) -> str:
    """A GN literal for a bool, integer, string or list of those."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        raise GnbError(f"cannot render {value!r} as a GN value: GN has no float literal")
    if isinstance(value, int):
        if not -(2**63) <= value < 2**63:
            raise GnbError(f"cannot render {value!r} as a GN value: integer is out of range")
        return str(value)
    if isinstance(value, str):
        return string(value)
    if isinstance(value, list):
        return "[" + ", ".join(literal(item) for item in value) + "]"
    raise GnbError(f"cannot render {value!r} as a GN value")


def assignments(values: dict, where: str, indent: str = "  ") -> str:
    """`key = value` lines for a flat dict of GN-renderable values; every key must be a GN
    variable name."""
    for key in values:
        if not _IDENTIFIER_RE.match(key):
            raise GnbError(f"{where}: {key!r} is not a valid GN variable name")
    return "\n".join(f"{indent}{key} = {literal(value)}" for key, value in values.items())
