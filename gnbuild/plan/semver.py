"""Semantic version spec parsing, matching and resolution.

Supports optional ``^``/``~`` op, 1-3 numeric parts, ``v`` prefix tolerated,
missing parts are wildcards (exact match) or zero-padded with npm range
semantics. A range never matches a prerelease; an exact prerelease spec
matches only itself. Build metadata and prerelease suffixes are stripped
before numeric comparison.
"""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Constraint:
    parts: tuple[int, ...]  # 1-3 numeric parts
    op: str  # '', '^', '~' or '*'
    exact: str = ""  # the normalised spec when it is an exact prerelease, else ""


@dataclass(frozen=True)
class SortKey:
    version: str

    def __lt__(self, other: "SortKey") -> bool:
        return _numbers(self.version) < _numbers(other.version)


def _numbers(version: str) -> tuple[int, int, int]:
    """Numeric (major, minor, patch) of a version string, zero-padded."""
    v = _strip(version)
    parts = v.split(".")
    _check_parts(parts, version)
    return tuple(int(p) for p in parts) + (0,) * (3 - len(parts))


def _normalise(version: str) -> str:
    """The version with a leading `v` and build metadata dropped; the prerelease stays."""
    return version.strip().lstrip("v").split("+", 1)[0]


def _strip(version: str) -> str:
    v = version.lstrip("v")
    if "+" in v:
        v = v.split("+", 1)[0]
    if "-" in v:
        v = v.split("-", 1)[0]
    return v


def _check_parts(parts: list[str], original: str) -> None:
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() and p for p in parts):
        raise ValueError(f"invalid version: {original!r}")


def parse_constraint(spec: str) -> Constraint:
    spec = spec.strip()
    if not spec:
        raise ValueError("empty constraint")
    if spec == "*":
        return Constraint(parts=(), op="*")
    op = ""
    if spec[0] in "^~":
        op, spec = spec[0], spec[1:].strip()
    parts = _strip(spec).split(".")
    _check_parts(parts, spec)
    parts = tuple(int(p) for p in parts)
    # an exact prerelease pin matches only itself; a range never reaches one
    normalised = _normalise(spec)
    exact = normalised if op == "" and "-" in normalised else ""
    return Constraint(parts=parts, op=op, exact=exact)


def satisfies(rule: Constraint, version: str) -> bool:
    if rule.exact:
        return _normalise(version) == rule.exact
    if "-" in version.split("+", 1)[0]:
        return False  # a range never matches a prerelease
    if rule.op == "*":
        return True
    v = _numbers(version)
    if rule.op == "":
        # Missing parts are wildcards.
        return v[: len(rule.parts)] == rule.parts
    lower = rule.parts + (0,) * (3 - len(rule.parts))
    if rule.op == "~":
        # npm tilde: patch-level drift given a minor, minor-level given only a major
        upper = (
            (lower[0], lower[1] + 1, 0)
            if len(rule.parts) >= 2
            else (lower[0] + 1, 0, 0)
        )
    else:  # '^': lock at the leftmost nonzero given part (^0.3.0 -> <0.4.0)
        idx = next((i for i, n in enumerate(rule.parts) if n), None)
        if idx is None:  # all-zero spec: bump its last given part (^0 -> <1.0.0, ^0.0 -> <0.1.0)
            idx = len(rule.parts) - 1
        upper = tuple((lower[i] + 1 if i == idx else 0) for i in range(3))
    return lower <= v < upper


def highest_satisfying(spec: str, versions: Iterable[str]) -> str:
    """Best (highest) candidate satisfying the spec."""
    rule = parse_constraint(spec)
    matching = [v for v in versions if satisfies(rule, v)]
    if not matching:
        raise ValueError(f"no version matching {spec!r} among {sorted(versions)}")
    return max(matching, key=SortKey)
