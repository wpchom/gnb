"""The output directory: configuring, refreshing, building and cleaning every backend.

    <out>/.gn                       the project's own GN dotfile (written by `configure`)
    <out>/build.json               the plan (`gnb build`/`gnb config` replan from it)
    <out>/packages.json            the packages' scripts, sources and options
                                  (GN reads it as `gnb_packages_info`)
    <out>/packages/<name>/BUILD.gn registration of one package with the GN build
    <out>/packages/<name>/cps/<name>.cps the package's interface, a standard CPS document
    <out>/packages/<name>/build/   the package's own build directory (its `.gn` lives there)
"""

import functools
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .. import GnbError, log, utils
from ..backends import cps
from ..plan import Plan
from ..plan.nodes import PackageNode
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


# The one file GN reads about the plan: the packages' scripts, source directories and
# options (`<out>/packages.json`, written as soon as the plan is). The toolchain travels
# in the dotfile's default_args (`gnb_toolchain_*`). `build.json` stays the record `gnb
# build`/`gnb config` replan from, and GN never reads it.
PACKAGES_FILE = Path("packages.json")
# the backends whose `.cps` Python writes after configure; cmake's is written by the
# script gnb injects into its configure, so Python must not write it again
CPS_IN_PYTHON = ("gn", "prebuilt", "meson")

import functools
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .. import GnbError, log, utils
from ..backends import cps
from ..plan import Plan
from ..plan.nodes import PackageNode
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


# The one file GN reads about the plan: the packages' scripts, source directories and
# options (`<out>/packages.json`, written as soon as the plan is). The toolchain travels
# in the dotfile's default_args (`gnb_toolchain_*`). `build.json` stays the record `gnb
# build`/`gnb config` replan from, and GN never reads it.
PACKAGES_FILE = Path("packages.json")
# the backends whose `.cps` Python writes after configure; cmake's is written by the
# script gnb injects into its configure, so Python must not write it again
CPS_IN_PYTHON = ("gn", "prebuilt", "meson")


def _gn_value(value: object) -> object:
    """A value as GN's `read_file` takes it: a float, and an integer beyond its 32 bits,
    become their text. GN fails the whole file on either, not on the offending value
    alone, so there is nothing to fall back on; a template that needs the number back
    parses the text."""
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

    def packages_info(self) -> dict:
        """`<out>/packages.json`: the scripts the packages ship (dependency order) and
        per package its source directory and its recipe directory — the `pkgdir` is what
        a recipe's own `.gni` templates need (`lvgl_image.gni` finds its wrapper script
        beside the recipe), the `srcdir` what `gnb_action` runs a script against."""
        return {
            "scripts": [
                item for name in self.plan.order for item in self.plan.packages[name].scripts
            ],
            "packages": [
                {
                    "name": name,
                    "srcdir": node.root,
                    "pkgdir": str(Path(node.recipe).parent),
                    # a list of pairs, not a table: option keys are arbitrary
                    # (`LV_BUILD_CONF_PATH`), and GN refuses a JSON scope key that
                    # is not an identifier
                    "options": [
                        # GN's reader takes neither a float nor an integer beyond
                        # 32 bits, so anything not an int that fits is written as text
                        [key, _gn_value(value)] for key, value in node.options.items()
                    ],
                }
                for name in self.plan.order
                for node in (self.plan.packages[name],)
            ],
        }

    def _cps_path(self, name: str, node: PackageNode) -> Path:
        """Where the `.cps` of a package lives, whichever backend wrote it."""
        return self.backend(name, node).package_dir(name) / CPS_SUBDIR / f"{name}.cps"

    def backend(self, name: str, node: PackageNode) -> BuildBackend:
        if node.backend() is None:
            raise GnbError(
                f"package {name!r}: no backend builds it (entry {node.entry}; "
                f"kind {node.kind}); entries are BUILD.gn, CMakeLists.txt and meson.build"
            )
        return self.backends[node.backend()]

    def packages(self) -> Iterator[tuple[str, PackageNode, BuildBackend]]:
        """(name, node, backend) for every package that is built, dependencies first; the
        project itself is the last one (see `Solver._project_node`), built by GN."""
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

    def _register(self, name: str, node: PackageNode, backend: BuildBackend) -> bool:
        """Write the package's `BUILD.gn` if it changed; True when it did."""
        path = backend.package_dir(name) / "BUILD.gn"
        text = backend.render_registration(name, node)
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        utils.atomic_write(path, text)
        return True

    def _write_cps(self, name: str, node: PackageNode, backend: BuildBackend) -> None:
        """The `.cps` of a package Python writes after configure (cmake's configure writes
        its own); the registration and every consumer read the same file."""
        cps.write_cps(
            name, node.version, backend.introspect(name, node),
            backend.package_dir(name), f"package {name!r}",
        )

    def write_packages_info(self) -> None:
        """Write `<out>/packages.json`; it depends on the plan alone, so it is written
        as soon as the plan is — a `gnb config --skip`, or a package that fails to
        configure, still leaves GN a complete picture of the plan."""
        self._write_json(PACKAGES_FILE, self.packages_info())

    def _write_json(self, relative: Path, value: dict) -> None:
        path = self.gn.outdir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        utils.atomic_write(
            path, json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        )

    @_uses_tools
    def configure(self) -> None:
        """Configure every package with its dependencies' flags merged in, register it with
        GN and write its `.cps`; the project itself is the last package, its `gn gen` like
        any GN package's.

        Both files GN reads were written with the plan, before the sources were fetched —
        a package's own `gn gen` imports `BUILDCONFIG.gn` and so needs the toolchain and
        the scripts.
        """

        toolchain.check_target(self.plan.profile, self.gn.outdir)
        utils.ensure_ignored_dir(self.gn.outdir)
        for name, node, backend in self.packages():
            with log.progress(f"configuring {name} ({backend.name})"):
                configs = self._compile_configs(name, node)
                backend.configure(name, node, configs)
                if node.is_project:
                    continue
                if backend.name in CPS_IN_PYTHON:
                    self._write_cps(name, node, backend)
                self._register(name, node, backend)

    def check_configured(self) -> None:
        if not (self.gn.outdir / "build.ninja").is_file():
            raise GnbError(f"{self.gn.outdir} is not configured; run `gnb config` first")

    def _build_package(
        self, name: str, node: PackageNode, backend: BuildBackend, limit: list[str]
    ) -> None:
        """Bring the package's registration up to date with its build system's own inputs,
        then build it ahead of the project (backends without a build of their own do nothing)."""
        backend.refresh(name, node)
        if not node.is_project:
            self._register(name, node, backend)
        backend.build(name, node, limit)

    @_uses_tools
    def build(self, jobs: int | None = None) -> None:
        self.check_configured()
        started = time.monotonic()
        limit = ["-j", str(jobs)] if jobs else []  # else ninja's own default
        try:
            for name, node, backend in self.packages():
                with log.progress(f"building {name} ({backend.name})"):
                    self._build_package(name, node, backend, limit)
        finally:
            log.info(f"{log.tag('build')} {time.monotonic() - started:.1f}s")

    @_uses_tools
    def clean(self) -> None:
        """Remove build products: the project's and every package's own build."""
        self.check_configured()
        for name, node, backend in self.packages():
            with log.progress(f"cleaning {name} ({backend.name})"):
                backend.clean(name, node)
