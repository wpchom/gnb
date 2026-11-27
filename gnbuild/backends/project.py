"""The output directory: configuring, refreshing, building and cleaning every backend.

    <out>/.gn                      GN's dotfile (written by `configure`)
    <out>/build.json               the plan (`gnb build`/`gnb config` replan from it)
    <out>/toolchain.json           the profile's toolchain (read in templates/BUILD.gn)
    <out>/pkginfo.json             the plan, its scripts and targets (GN: `gnb_packages_info`)
    <out>/packages/<name>/BUILD.gn registration of one package with the GN build
    <out>/packages/<name>/cps/<name>.cps the package's interface, a standard CPS document
    <out>/packages/<name>/build/   the package's own build directory
"""

import functools
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from .. import GnbError, backends, log, utils
from ..backends import cps
from ..plan import Plan
from ..plan.nodes import PackageNode
from . import BuildBackend, toolchain
from . import BuildBackend, toolchain
from .cps import CPS_SUBDIR
from .cmake import CMakeBackend
from .gn import GNBackend
from .meson import MesonBackend
from .prebuilt import PrebuiltBackend

BACKENDS = {
    "gn": GNBackend, "cmake": CMakeBackend, "meson": MesonBackend,
    "prebuilt": PrebuiltBackend,
}


# The two files GN reads, and the only things it knows about the plan: the profile's toolchain
# (`<out>/toolchain.json`, never changes once configured) and what the plan says about the
# packages, their scripts and their targets (`<out>/pkginfo.json`, written again once the
# packages are configured). `BUILDCONFIG.gn` reads both, once each; `build.json` stays the
# record `gnb build`/`gnb config` replan from, and GN never reads it.
TOOLCHAIN_FILE = Path("toolchain.json")
INFO_FILE = Path("pkginfo.json")
# the backends whose `.cps` Python writes after configure; cmake's is written by the
# script gnb injects into its configure, so Python must not write it again
CPS_IN_PYTHON = ("gn", "prebuilt")


def _gn_value(value: object) -> object:
    """A value as GN's `read_file` takes it: a float, and an integer beyond its 32 bits, become
    their text. GN fails the whole file on either, not on the offending value alone, so there is
    nothing to fall back on; a template that needs the number back parses the text.

    Only option values reach here: they are the one field a recipe writes freely."""
    if isinstance(value, list):
        return [_gn_value(item) for item in value]
    if isinstance(value, bool) or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value if -(2**31) <= value < 2**31 else str(value)
    if isinstance(value, float):
        return str(value)
    return value


def _uses_tools(method):
    """Run an `OutputDir` method with its binary packages on PATH."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._tools_on_path():
            return method(self, *args, **kwargs)

    return wrapper


class OutputDir:
    def __init__(self, plan: Plan):
        self.plan = plan
        self.backends = {name: cls(plan) for name, cls in BACKENDS.items()}

    @property
    def gn(self) -> GNBackend:
        return self.backends["gn"]

    def gn_info(self, targets: dict[str, list[dict]]) -> dict:
        """`<out>/pkginfo.json`: the scripts the packages ship (dependency order)
        and, per package, what the plan knows about it (name, kind, version and license,
        dependencies, entry, where it came from, its source, recipe, build and gen directories,
        configs and options) and its targets (`targets`: package -> `interface.target_table`,
        from `configure`); the project, profile and target are the tables around them.

        GN reads all of it with one `read_file` (see `BUILDCONFIG.gn`), so the shape is lists
        and scopes only: GN rejects JSON keys that are not identifiers (`arm-none-eabi-gcc`),
        and its reader takes neither a float nor an integer beyond 32 bits (`_gn_value` says
        those as text).
        """
        profile = self.plan.profile
        packages = []
        for name in self.plan.order:
            node = self.plan.packages[name]
            packages.append({
                "name": name,
                "kind": node.kind,
                "version": node.version,
                "license": node.license,
                "deps": node.deps,
                "entry": node.entry,
                "url": node.url,
                "hash": node.hash,
                "srcdir": node.root,
                "pkgdir": str(Path(node.recipe).parent),
                "out": node.out,
                "gen_dir": str(Path(node.out).parent / "gen"),
                "configs": {
                    key: [_gn_value(item) for item in values]
                    for key, values in node.configs.items()
                },
                # a list of pairs, not a table: option keys are arbitrary (`LV_BUILD_CONF_PATH`),
                # and GN refuses a JSON scope key that is not an identifier
                "options": [[key, _gn_value(value)] for key, value in node.options.items()],
                "targets": targets.get(name, []),
            })
        scripts = [
            item for name in self.plan.order for item in self.plan.packages[name].scripts
        ]
        return {
            "project": {
                "name": self.plan.project.name,
                "version": self.plan.project.version,
                "root": self.plan.project.root,
            },
            "profile": {"name": profile.name, "path": profile.path},
            # what is built for, as GN's own `target_os`/`target_cpu` see it
            "target": asdict(profile.target),
            "scripts": scripts,
            "packages": packages,
        }

    def backend(self, name: str, node: PackageNode) -> BuildBackend:
        if node.backend() is None:
            raise GnbError(
                f"package {name!r}: no backend builds it (entry {node.entry}; "
                f"kind {node.kind}); entries are BUILD.gn, CMakeLists.txt and meson.build"
            )
        return self.backends[node.backend()]

    def packages(self) -> Iterator[tuple[str, PackageNode, BuildBackend]]:
        """(name, node, backend) for every package that is built, dependencies first."""
        for name in self.plan.order:
            node = self.plan.packages[name]
            if node.kind != "binary":
                yield name, node, self.backend(name, node)

    def _tool_dirs(self) -> list[str]:
        """The `exports.bindirs` of every binary package (relative to its source directory)."""
        directories = []
        for name in self.plan.order:
            node = self.plan.packages[name]
            if node.kind != "binary":
                continue
            root = Path(node.root).resolve()
            exports = node.exports if isinstance(node.exports, dict) else {}
            for relative in exports.get("bindirs", []):
                directory = (root / relative).resolve()
                if not directory.is_relative_to(root) or not directory.is_dir():
                    raise GnbError(
                        f"package {name!r}: bindirs entry {relative!r} is not a directory "
                        f"inside {root}"
                    )
                directories.append(str(directory))
        return directories

    @contextmanager
    def _tools_on_path(self):
        """Run with the binary packages' directories first on PATH; PATH is restored after."""
        directories = self._tool_dirs()
        saved = os.environ.get("PATH")
        if directories:
            os.environ["PATH"] = os.pathsep.join([*directories, *([saved] if saved else [])])
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = saved

    def _compile_configs(self, name: str, node: PackageNode) -> dict:
        """The package's compile table with every dependency's public compile flags merged
        in (transitive, plan packages only, binary ones skipped; a dependency's flags first).

        Each dependency's flags come from the `.cps` its configure wrote; the plan's order
        is dependency-first, so walking `node.deps` depth-first keeps the merge topological.
        """
        merged: dict[str, list[str]] = {}
        for dep in self._deps_closure(name, node):
            path = self._cps_path(dep, self.plan.packages[dep])
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise GnbError(
                    f"package {name!r} depends on {dep!r}, whose {path} cannot be read "
                    f"({error}); run `gnb config` again"
                ) from error
            flags = cps.compile_flags_of_document(
                document, f"package {name!r}: dependency {dep!r}"
            )
            merged["cflags"] = [
                *(item for item in flags if item not in merged.get("cflags", [])),
                *merged.get("cflags", []),
            ]
        for key, values in node.configs.items():
            merged.setdefault(key, [])
            merged[key] = [*merged[key], *[
                item for item in values if item not in merged[key]
            ]]
        return merged

    def _deps_closure(self, name: str, node: PackageNode) -> list[str]:
        """The package's dependencies, direct ones first, each name once; binary packages
        have no interface to merge."""
        order: list[str] = []
        seen: set[str] = set()

        def visit(package: str) -> None:
            if package in seen:
                return
            seen.add(package)
            target = self.plan.packages[package]
            for dep in target.deps:
                visit(dep)
            if package != name and target.kind != "binary":
                order.append(package)

        for dep in node.deps:
            visit(dep)
        return order

    def _cps_path(self, name: str, node: PackageNode) -> Path:
        """Where the `.cps` of a package lives, whichever backend wrote it."""
        return self.backend(name, node).package_dir(name) / CPS_SUBDIR / f"{name}.cps"

    def _register(self, name: str, node: PackageNode, backend: BuildBackend) -> bool:
        """Write the package's `BUILD.gn` if it changed; True when it did."""
        path = backend.package_dir(name) / "BUILD.gn"
        text = backend.registration(name, node)
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        utils.atomic_write(path, text)
        return True

    def toolchain_info(self) -> dict:
        """`<out>/toolchain.json`: the profile's toolchain as GN's `gnb_toolchain` takes
        it (every `Toolchain` field but its `name`, which is only how the profile spelled it)."""
        chain = asdict(self.plan.profile.toolchain)
        chain.pop("name")
        return chain

    def write_info(self, targets: dict[str, list[dict]] | None = None) -> None:
        """Write the two files the GN templates ask for: `<out>/toolchain.json` (from the
        plan alone) and `<out>/pkginfo.json` (`targets`: package ->
        `interface.target_table`; empty until the packages are configured).

        Both are written as soon as the plan is, so a `gnb config --skip`, or a package that
        fails to configure, still leaves GN a complete picture of the plan.
        """
        for relative, value in (
            (TOOLCHAIN_FILE, self.toolchain_info()),
            (INFO_FILE, self.gn_info(targets or {})),
        ):
            path = self.gn.out_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            utils.atomic_write(
                path, json.dumps(value, indent=2, ensure_ascii=False) + "\n"
            )

    @_uses_tools
    def configure(self) -> None:
        """Configure every package with its dependencies' flags merged in, register it with
        GN, write its `.cps`, then write `.gn` and run `gn gen`.

        Both files GN reads are written before the packages — a package's own `gn gen` imports
        `BUILDCONFIG.gn` and so needs the toolchain and the scripts — and the packages file is
        written again afterwards, with the targets that only configuring a package reveals.

        shortcut: it records what the packages were at this `gnb config`; a package that only
        starts exporting a library later needs `gnb config` again.
        """
        toolchain.check_target(self.plan.profile, self.gn.out_dir)
        utils.ensure_ignored_dir(self.gn.out_dir)
        self.write_info()
        targets: dict[str, list[dict]] = {}
        for name, node, backend in self.packages():
            with log.progress(f"configuring {name} ({backend.name})"):
                configs = self._compile_configs(name, node)
                backend.configure(name, node, configs)
                self._register(name, node, backend)
                targets[name] = backend.targets(name, node)
                if backend.name in CPS_IN_PYTHON:
                    cps.write_cps(
                        name, node.version, backend.interface_of(name, node),
                        backend.package_dir(name), f"package {name!r}",
                    )
        self.write_info(targets)
        self.gn.generate()

    def check_configured(self) -> None:
        if not (self.gn.out_dir / "build.ninja").is_file():
            raise GnbError(f"{self.gn.out_dir} is not configured; run `gnb config` first")

    def _build_package(
        self, name: str, node: PackageNode, backend: BuildBackend, limit: list[str]
    ) -> None:
        """Bring the package's registration up to date with its build system's own inputs,
        then build it ahead of the project (backends without a build of their own do nothing)."""
        backend.refresh(name, node)
        self._register(name, node, backend)
        backend.build(name, node, limit)

    @_uses_tools
    def build(self, jobs: int | None = None) -> None:
        self.check_configured()
        ninja = backends.require_tool("ninja")
        started = time.monotonic()
        limit = ["-j", str(jobs)] if jobs else []  # else ninja's own default
        try:
            for name, node, backend in self.packages():
                with log.progress(f"building {name} ({backend.name})"):
                    self._build_package(name, node, backend, limit)
            command = [ninja, "-C", str(self.gn.out_dir), *limit]
            if log.is_verbose():
                command.append("-v")
            log.stage("building project (gn)")  # ninja's own output follows, with or without -v
            utils.run_command(command, "build", stream=True)
        finally:
            log.info(f"{log.tag('build')} {time.monotonic() - started:.1f}s")

    @_uses_tools
    def clean(self) -> None:
        """Remove build products: GN's outputs and every package's own build."""
        self.check_configured()
        ninja = backends.require_tool("ninja")
        for name, node, backend in self.packages():
            with log.progress(f"cleaning {name} ({backend.name})"):
                backend.clean(name, node)
        with log.progress("cleaning project (gn)"):
            utils.run_command([ninja, "-C", str(self.gn.out_dir), "-t", "clean"], "clean")
