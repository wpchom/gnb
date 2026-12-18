"""Typed build-plan nodes; `from_json` validates data read back from build.json."""

import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import ClassVar

from .. import GnbError, utils
from . import validate
from .inputs import Project
from .target import Target
from .toolchain import Toolchain


def backend_for(kind: str, entry: str) -> str | None:
    """The backend that handles a package: by entry file name; None for binary or unknown.

    A `kind = "library"` package ships files nothing builds and has no entry: its recipe's
    `exports` describe it, and `prebuilt` renders that.
    """
    if kind == "binary":
        return None
    if kind == "library":
        return "prebuilt"
    return {"BUILD.gn": "gn", "CMakeLists.txt": "cmake", "meson.build": "meson"}.get(
        Path(entry).name
    )


@dataclass
class _Node:
    _types: ClassVar[dict[str, type | tuple]] = {}
    _string_lists: ClassVar[tuple[str, ...]] = ()
    _nested: ClassVar[dict[str, type]] = {}  # keys read back by that type's own `from_json`

    @classmethod
    def from_json(cls, data: object, where: str) -> "_Node":
        if not isinstance(data, dict):
            raise GnbError(f"invalid generated {where}")
        for key, kind in cls._types.items():
            if key not in data or not isinstance(data.get(key), kind):
                raise GnbError(f"invalid generated {where}: bad {key!r}")
        for key in cls._string_lists:
            if not isinstance(data[key], list) or not all(isinstance(v, str) for v in data[key]):
                raise GnbError(f"invalid generated {where}: {key!r} must be a list of strings")
        values = {field.name: data.get(field.name) for field in fields(cls)}
        for key, kind in cls._nested.items():
            values[key] = kind.from_json(values[key], f"{where}: {key}")
        node = cls(**values)
        node.check(where)
        return node

    def check(self, where: str) -> None:
        """Extra semantic checks beyond field types."""


@dataclass
class ProfileNode(_Node):
    path: str
    name: str
    launcher: str  # "" = none
    target: Target
    toolchain: Toolchain
    _types: ClassVar = {
        "path": str, "name": str, "launcher": str, "target": dict, "toolchain": dict,
    }
    _nested: ClassVar = {"target": Target, "toolchain": Toolchain}

    @property
    def cross(self) -> bool:
        """Whether the profile builds for another machine than this one."""
        return self.target.cross


@dataclass
class ProjectNode(_Node):
    root: str
    builddir: str
    name: str
    version: str
    description: str  # the project's own words, recorded (not interpreted)
    repos: list[str]
    deps: list[str]
    config_overrides: dict  # the `--configs`/`--options` of `gnb config`, kept to plan again
    option_overrides: dict
    _types: ClassVar = {
        "root": str, "builddir": str, "name": str, "version": str, "description": str,
        "repos": list, "deps": list,
        "config_overrides": dict, "option_overrides": dict,
    }
    _string_lists: ClassVar = ("repos", "deps")

    def check(self, where: str) -> None:
        validate.configs(where, "config_overrides", self.config_overrides)
        validate.options(where, "option_overrides", self.option_overrides)

    @classmethod
    def from_inputs(
        cls, root: Path, out: Path, project: Project, config_overrides: dict,
        option_overrides: dict,
    ) -> "ProjectNode":
        """The project of a plan. Its merged configs/options live on its package node (the
        solver puts them there); only the overrides are kept here, to plan again."""
        return cls(
            root=str(root), builddir=str(out), name=project.name, version=project.version,
            description=project.description, repos=project.repos, deps=list(project.deps),
            config_overrides=config_overrides, option_overrides=option_overrides,
        )


def _rewrite_root(text: str, planned: str, source: str) -> str:
    """`text` with the planned source directory replaced by `source`, as a whole path
    component: `/c/lib/1.0.0-extra` is a different directory and stays, while
    `-I/c/lib/1.0.0/inc` and `-DROOT=/c/lib/1.0.0/x` follow. The path may start a string,
    follow a separator or flag, or be the prefix after `-I`/`-L`."""
    pattern = (
        r"(?:(?<=^)|(?<=[\s=:,;])|(?<=-I)|(?<=-L))" + re.escape(planned) + r"(?=[\\/]|$)"
    )
    return re.sub(pattern, lambda _: source, text)


@dataclass
class PackageNode(_Node):
    recipe: str
    kind: str  # "source" | "binary" | "library"
    version: str
    url: str
    hash: str
    root: str  # source directory (planned for remote sources)
    builddir: str  # the node's build directory (the project's is the output directory itself)
    entry: str
    exports: dict | list
    configs: dict
    options: dict
    deps: list[str]
    scripts: list[str]  # absolute paths of the GN files the package ships
    license: str  # the recipe's top-level `license`, "" when it names none
    description: str  # the recipe's top-level `description`, "" when it names none
    _types: ClassVar = {
        "recipe": str, "kind": str, "version": str, "url": str, "hash": str,
        "root": str, "builddir": str, "entry": str, "exports": (dict, list),
        "configs": dict, "options": dict, "deps": list, "scripts": list, "license": str,
        "description": str,
    }
    _string_lists: ClassVar = ("deps", "scripts")

    @property
    def is_project(self) -> bool:
        """Whether this is the project itself, synthesized by the solver rather than chosen
        from a recipe (its `recipe`, `url` and `hash` are empty)."""
        return not self.recipe

    def backend(self) -> str | None:
        """Which backend handles the package: from its kind and entry, never stored."""
        return backend_for(self.kind, self.entry)

    def move_source(self, source: Path) -> None:
        """Record that the source lives at `source` (found in the fallback cache) instead of
        the planned `root`: `entry`, `configs`, `options` and `scripts` name paths under
        `root` and move with it; the entry and `scripts` of a recipe (`${pkgdir}/...`) name
        the recipe's directory and stay."""
        if self.entry and Path(self.entry).is_relative_to(self.root):
            self.entry = str(source / Path(self.entry).relative_to(self.root))
        moved = lambda text: _rewrite_root(text, self.root, str(source))
        self.configs = utils.map_strings(self.configs, moved)
        self.options = utils.map_strings(self.options, moved)
        self.scripts = [moved(path) for path in self.scripts]
        self.root = str(source)

    def check(self, where: str) -> None:
        if self.kind not in ("source", "binary", "library"):
            raise GnbError(f"invalid generated {where}: bad kind {self.kind!r}")
        validate.configs(where, "configs", self.configs)
        validate.options(where, "options", self.options)
