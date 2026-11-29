"""Typed build-plan nodes; `from_json` validates data read back from build.json."""

from dataclasses import dataclass, fields
from pathlib import Path
from typing import ClassVar

from .. import GnbError, utils
from . import validate
from .inputs import Profile, Project
from .target import Target
from .toolchain import Toolchain

_NONE = type(None)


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
        return self.target.cross


@dataclass
class ProjectNode(_Node):
    root: str
    builddir: str
    name: str
    version: str
    repos: list[str]
    deps: list[str]
    configs: dict  # merged: profile, gnb.toml and the overrides, variables expanded
    options: dict
    config_overrides: dict  # the `--configs`/`--options` of `gnb config`, kept to plan again
    option_overrides: dict
    _types: ClassVar = {
        "root": str, "builddir": str, "name": str, "version": str,
        "repos": list, "deps": list, "configs": dict, "options": dict,
        "config_overrides": dict, "option_overrides": dict,
    }
    _string_lists: ClassVar = ("repos", "deps")

    def check(self, where: str) -> None:
        validate.configs(where, "configs", self.configs)
        validate.options(where, "options", self.options)
        validate.configs(where, "config_overrides", self.config_overrides)
        validate.options(where, "option_overrides", self.option_overrides)

    @classmethod
    def from_inputs(
        cls, root: Path, out: Path, project: Project, profile: Profile,
        config_overrides: dict, option_overrides: dict,
    ) -> "ProjectNode":
        """The project of a plan: its configs and options are the profile's and gnb.toml's with
        the overrides on top (kept, to plan again), variables expanded."""
        values = {"project_dir": str(root), "srcdir": str(root), "version": project.version}
        return cls(
            root=str(root), builddir=str(out), name=project.name, version=project.version,
            repos=project.repos, deps=list(project.deps),
            configs=utils.expand_variables(
                {**profile.configs, **project.configs, **config_overrides}, values
            ),
            options=utils.expand_variables(
                {**project.options, **profile.options, **option_overrides}, values
            ),
            config_overrides=config_overrides, option_overrides=option_overrides,
        )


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
    _types: ClassVar = {
        "recipe": str, "kind": str, "version": str, "url": str, "hash": str,
        "root": str, "builddir": str, "entry": str, "exports": (dict, list),
        "configs": dict, "options": dict, "deps": list, "scripts": list, "license": str,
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

    def check(self, where: str) -> None:
        if self.kind not in ("source", "binary", "library"):
            raise GnbError(f"invalid generated {where}: bad kind {self.kind!r}")
        validate.configs(where, "configs", self.configs)
        validate.options(where, "options", self.options)
