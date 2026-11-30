"""The output directory: configuring, refreshing, building and cleaning every backend.

    <out>/.gn                      GN's dotfile (written by `configure`)
    <out>/build.json               the plan
    <out>/packages/<name>/BUILD.gn registration of one package with the GN build
    <out>/packages/<name>/build/   a package's own build directory (non-GN packages)
"""

import functools
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .. import GnbError, backends, log, utils
from ..plan import Plan
from ..plan.nodes import PackageNode
from . import BuildBackend, toolchain
from .cmake import CMakeBackend
from .gn import GNBackend
from .meson import MesonBackend
from .prebuilt import PrebuiltBackend

BACKENDS = {
    "gn": GNBackend, "cmake": CMakeBackend, "meson": MesonBackend, "prebuilt": PrebuiltBackend,
}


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

    def backend(self, name: str, node: PackageNode) -> BuildBackend:
        if node.backend is None:
            raise GnbError(
                f"package {name!r}: no backend builds it (entry {node.entry}; "
                f"kind {node.kind}); entries are BUILD.gn, CMakeLists.txt and meson.build"
            )
        return self.backends[node.backend]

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

    def _register(self, name: str, node: PackageNode, backend: BuildBackend) -> bool:
        """Write the package's `BUILD.gn` if it changed; True when it did."""
        path = backend.package_dir(name) / "BUILD.gn"
        text = backend.registration(name, node)
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        utils.atomic_write(path, text)
        return True

    @_uses_tools
    def configure(self) -> None:
        """Configure every package, register it with GN, then write `.gn` and run `gn gen`."""
        toolchain.check_target(self.plan.profile)
        utils.ensure_ignored_dir(self.gn.out_dir)
        gn_args: dict = {}
        for name, node, backend in self.packages():
            with log.progress(f"configuring {name} ({backend.name})"):
                backend.configure(name, node)
                self._register(name, node, backend)
            gn_args.update(backend.gn_args(name, node))
        self.gn.generate(gn_args)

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
                if backend.own_build:
                    with log.progress(f"building {name} ({backend.name})"):
                        self._build_package(name, node, backend, limit)
                else:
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
            if backend.own_build:
                with log.progress(f"cleaning {name} ({backend.name})"):
                    backend.clean(name, node)
        with log.progress("cleaning project (gn)"):
            utils.run_command([ninja, "-C", str(self.gn.out_dir), "-t", "clean"], "clean")
