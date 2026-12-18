"""Shared part of the backends that build packages with their own ninja-based build system.

Such a package is a black box to GN: an action per target runs the package's ninja (`runner.py`)
and a few `config`s carry its usage requirements (`interface.py`). A subclass only says how
to configure the build system and how to read the interface back (CMake: an injected module
reports it; meson: introspection plus the recipe's `exports`; GN: `gn desc`).
"""

from abc import abstractmethod
from pathlib import Path

from .. import GnbError, backends, log, resources, utils
from ..plan import Plan
from ..plan.nodes import PackageNode
from ..plan.toolchain import Toolchain
from . import BuildBackend, cps, interface, toolchain

GN_PROJECT_PRODUCTS = ("obj", "build.ninja", "build.ninja.d", "toolchain.ninja")


class ExternalBackend(BuildBackend):
    """A package built by a ninja-generating build system in `<out>/packages/<name>/build`."""

    def __init__(self, plan: Plan):
        super().__init__(plan)
        self._interfaces: dict[str, interface.Interface] = {}
        self._cps: dict[str, interface.Interface] = {}

    def introspect(self, name: str, node: PackageNode) -> interface.Interface:
        """`_introspect_targets`, asked of the build system once until `configure`/`refresh`
        may have changed the answer."""
        if name not in self._interfaces:
            self._interfaces[name] = self._introspect_targets(name, node)
        return self._interfaces[name]

    @property
    def toolchain(self) -> Toolchain:
        return self.plan.profile.toolchain

    @abstractmethod
    def _run_configure(self, name: str, node: PackageNode, dropped: list[str]) -> None:
        """Run the build system's configure step into `node.builddir`.

        `dropped` are the option keys an earlier configure set and the plan no longer has."""
        raise NotImplementedError

    @abstractmethod
    def _introspect_targets(self, name: str, node: PackageNode) -> interface.Interface:
        raise NotImplementedError

    @property
    def sysroot(self) -> str:
        """Where a cross build looks for the target's libraries and pkg-config files: the
        toolchain's sysroot, else the one the compiler reports for itself; "" when neither.
        (Only the toolchain's own is also given to the compiler as `--sysroot`: without one the
        compiler uses its own.)"""
        chain = self.toolchain
        return chain.sysroot or toolchain.compiler_sysroot(chain.executable("cc"))

    def pkg_config_libdirs(self) -> list[str]:
        """The pkg-config directories that exist in the sysroot (bare-metal sysroots have
        none: an empty list is normal, not an error). The host's are never listed: they
        describe the wrong machine, and a library found there links for the wrong cpu."""
        sysroot = self.sysroot
        if not sysroot:
            return []
        triple = self.plan.profile.target.triple
        candidates = [
            "usr/lib/pkgconfig",
            "usr/share/pkgconfig",
            f"usr/lib/{triple}/pkgconfig" if triple else "",
            "lib/pkgconfig",
        ]
        return [
            f"{sysroot}/{part}"
            for part in candidates
            if part and Path(f"{sysroot}/{part}").is_dir()
        ]


    @staticmethod
    def compile_flags(node: PackageNode, language_key: str) -> list[str]:
        """The package's own compile flags for one language: cflags, the language's own,
        -D, -I."""
        parts = [*node.configs.get("cflags", []), *node.configs.get(language_key, [])]
        parts += [f"-D{define}" for define in node.configs.get("defines", [])]
        parts += [f"-I{path}" for path in node.configs.get("include_dirs", [])]
        return [str(part) for part in parts]

    def configure_environment(self) -> tuple:
        """The environment the package will be configured with, as comparable values:
        the three executables, the sysroot and the launcher. Target words differ per
        build system, so backends that need them extend this pair (see cmake, meson)."""
        cross = self.plan.profile.cross
        return (
            self.toolchain.executable("cc"), self.toolchain.executable("cxx"),
            self.toolchain.executable("ar"), self.toolchain.sysroot if cross else "",
            self.launcher,
        )

    def recorded_environment(self, build: Path) -> tuple | None:
        """The environment the existing build directory was configured with, read from what
        the build system itself recorded there — or None when nothing readable is. Derived
        classes whose build system keeps no such record return None: they have nothing an
        environment change could corrupt."""
        return None

    def environment_matches(self, recorded) -> bool:
        """Whether `recorded` is what `configure_environment` would produce now."""
        return recorded == self.configure_environment()

    def configure(self, name: str, node: PackageNode, *, dropped: list[str] = ()) -> None:
        """Prepare the package's build directory; `dropped` the option keys an earlier
        configure set and the plan no longer has.

        A build directory configured for another environment is emptied first: cmake and
        meson cannot change compilers within an existing one. The evidence is the build
        system's own record (see `recorded_environment`), not one of ours — a directory
        configured by other means carries its own truth."""
        if not Path(node.entry).is_file():
            raise GnbError(f"package {name!r}: {node.entry} not found")
        build = Path(node.builddir)
        recorded = self.recorded_environment(build) if build.is_dir() else None
        if recorded is not None and not self.environment_matches(recorded):
            log.debug(f"{name}: environment changed, starting from an empty build directory")
            self.clear_build_directory(node, build)
        build.mkdir(parents=True, exist_ok=True)
        self._interfaces.pop(name, None)
        self._cps.pop(name, None)
        self._run_configure(name, node, list(dropped))

    def clear_build_directory(self, node: PackageNode, build: Path) -> None:
        """Empty a build directory for a configure from scratch. The project's is the
        output directory itself, which also holds the plan files and the packages' own
        builds: only what its `gn gen` produced is cleared (it writes all of it again)."""
        if not node.is_project:
            if build.is_dir():
                utils.remove_tree(build)
            return
        for product in GN_PROJECT_PRODUCTS:
            path = build / product
            if path.is_dir() and not path.is_symlink():
                utils.remove_tree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()

    def _interface(self, name: str) -> interface.Interface:
        path = self.package_dir(name) / cps.CPS_SUBDIR / f"{name}.cps"
        if not path.is_file():
            raise GnbError(
                f"package {name!r}: {path} does not exist; run `gnb config` to write it"
            )
        if name not in self._cps:
            self._cps[name] = cps.read_cps(path, f"package {name!r}")
        return self._cps[name]

    def render_registration(self, name: str, node: PackageNode) -> str:
        """The registration `BUILD.gn`, rendered from the `.cps` the configure wrote —
        the same file every consumer reads, so what GN links is what the interface says.
        Each package the plan says this one depends on joins every group's `public_deps`,
        so a consumer links the packages it was built against."""
        return interface.render(
            name, self._interface(name), self.outdir, f"package {name!r}",
            (Path(node.builddir), backends.require_tool("ninja"), resources.runner()),
            packages=self._deps_closure(name, node),
        )

    def render_interface_registration(self, name: str, node: PackageNode) -> str:
        """The interface-only registration `interfaces/<name>/BUILD.gn`, imported by a
        package's own `gn gen`: configs and target groups, no build actions or outputs."""
        return interface.render(
            name, self._interface(name), self.outdir, f"package {name!r}",
            packages=self._deps_closure(name, node), interface_only=True,
        )

    def _deps_closure(self, name: str, node: PackageNode) -> list[str]:
        """The package's dependencies in the plan, dependencies of dependencies first, each
        name once; binary packages have no registration to depend on."""
        order: list[str] = []
        complete: set[str] = {name}
        for start in node.deps:
            if start in complete:
                continue
            active = [start]
            stack = [(start, iter(self.plan.packages[start].deps))]
            while stack:
                package, deps = stack[-1]
                for dep in deps:
                    if dep in active:
                        chain = " -> ".join([*active[active.index(dep):], dep])
                        raise GnbError(f"package dependency cycle: {chain}")
                    if dep in complete:
                        continue
                    active.append(dep)
                    stack.append((dep, iter(self.plan.packages[dep].deps)))
                    break
                else:
                    stack.pop()
                    active.pop()
                    complete.add(package)
                    if self.plan.packages[package].kind != "binary":
                        order.append(package)
        return order

    def refresh(self, name: str, node: PackageNode) -> None:
        """Let the package's ninja regenerate its own build files (it reruns configure when
        the package's build description changed)."""
        self._interfaces.pop(name, None)
        self._cps.pop(name, None)
        if (Path(node.builddir) / "build.ninja").is_file():
            ninja = backends.require_tool("ninja")
            utils.run_command([ninja, "-C", node.builddir, "build.ninja"], name)

    def build(self, name: str, node: PackageNode, jobs: list[str]) -> None:
        """Run the package's ninja here rather than inside the GN action: ninja shows the
        output of an action only when it ends, so a long package build would look stuck.
        The action then finds nothing to do (it still records what the build read)."""
        if node.is_project:
            # the project has no exports, so there are no named targets to build: its own
            # ninja builds everything (`all`)
            command = [backends.require_tool("ninja"), "-C", node.builddir, *jobs]
            if log.is_verbose():
                command.append("-v")
            backends.run_ninja(command, name)
            return
        targets = interface.built_files(self.introspect(name, node), Path(node.builddir))
        if not targets:
            return
        command = [backends.require_tool("ninja"), "-C", node.builddir, *jobs, *targets]
        if log.is_verbose():
            command.append("-v")
        backends.run_ninja(command, name)

    def clean(self, name: str, node: PackageNode) -> None:
        if (Path(node.builddir) / "build.ninja").is_file():
            ninja = backends.require_tool("ninja")
            utils.run_command([ninja, "-C", node.builddir, "-t", "clean"], name)

    def declared_libs(self, node: PackageNode) -> list[str]:
        """The library targets the recipe lists (`exports.libs`, or a plain list); may be empty."""
        exports = node.exports
        return list((exports.get("libs") if isinstance(exports, dict) else exports) or [])

    def exported_targets(self, name: str, node: PackageNode) -> list[str]:
        """The library targets the recipe exports; for backends that cannot find them out."""
        libs = self.declared_libs(node)
        if not libs:
            raise GnbError(f"package {name!r}: a {self.name} package must declare exports libs")
        return libs
