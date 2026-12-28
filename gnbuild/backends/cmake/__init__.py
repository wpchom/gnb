"""CMake packages: configured with `cmake -G Ninja`, built by the package's own ninja.

CMake evaluates the usage requirements itself: `gnb_cps.cmake` is injected into the
configure and writes them as the package's `.cps` document, which `_introspect_targets`
reads back. That is what keeps PRIVATE properties private and makes the interface follow the
package's options.
"""

import os
import re
from pathlib import Path

from ... import GnbError, backends, resources, utils
from ...plan.nodes import PackageNode
from .. import cps
from ..external import ExternalBackend
from ..interface import Interface

NO_SYSROOT_DIR = "gnb-no-sysroot"  # an empty directory standing in for a missing sysroot
# CMake 4.3 is the first whose `find_package` reads the `.cps` documents gnb writes for
# packages, so a CMake package's dependencies are found only with it or newer
MIN_CMAKE_VERSION = (4, 3)


def cmake_value(value: object) -> str:
    if value is True:
        return "ON"
    if value is False:
        return "OFF"
    if isinstance(value, list):
        return ";".join(str(item) for item in value)
    return str(value)


class CMakeBackend(ExternalBackend):
    name = "cmake"

    CACHE_KEYS = (
        "CMAKE_C_COMPILER", "CMAKE_CXX_COMPILER", "CMAKE_AR", "CMAKE_SYSROOT",
        "CMAKE_C_COMPILER_LAUNCHER", "CMAKE_SYSTEM_NAME", "CMAKE_SYSTEM_PROCESSOR",
    )

    def __init__(self, plan):
        super().__init__(plan)
        self._cmake_checked = False

    def configure_environment(self) -> tuple:
        """The base environment plus the target in CMake's own words, as the cache
        records them (see `recorded_environment`). The sysroot is left out unless the
        build is a cross one: cmake's cache has it only then (see `_run_configure`)."""
        target = self.plan.profile.target
        return (*super().configure_environment(), self._target_words(target))

    def recorded_environment(self, build: Path) -> tuple | None:
        """The environment of an existing CMakeCache.txt: the values cmake pinned into it,
        in the same shape as `environment`. A cache without the pinned values is not
        evidence — None makes `configure` keep the directory, cmake itself refuses to
        change a compiler within an existing cache."""
        cache = build / "CMakeCache.txt"
        try:
            lines = cache.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return None
        recorded = {}
        for line in lines:
            key, sep, value = line.partition(":")
            if sep and key in self.CACHE_KEYS:
                recorded[key] = value.partition("=")[2]
        if "CMAKE_C_COMPILER" not in recorded:
            return None
        return (
            recorded.get("CMAKE_C_COMPILER", ""), recorded.get("CMAKE_CXX_COMPILER", ""),
            recorded.get("CMAKE_AR", ""), recorded.get("CMAKE_SYSROOT", ""),
            recorded.get("CMAKE_C_COMPILER_LAUNCHER", ""),
            (recorded.get("CMAKE_SYSTEM_NAME", ""), recorded.get("CMAKE_SYSTEM_PROCESSOR", "")),
        )

    @staticmethod
    def _target_words(target) -> tuple[str, str]:
        """The target as CMake names it, or empty words for a host build (a host cache
        records no system keys at all)."""
        if not target.cross:
            return ("", "")
        return (target.os_info.cmake, target.cpu_info.cmake)

    def flags(self, node: PackageNode, language_key: str) -> str:
        return " ".join(self.compile_flags(node, language_key))

    def _cmake(self, name: str) -> str:
        """The cmake executable, checked once for the minimum version the backend needs."""
        cmake = backends.require_tool("cmake")
        if not self._cmake_checked:
            output = utils.run_command(
                [cmake, "--version"], f"package {name!r}: cmake --version", stream=False
            )
            first = output.splitlines()[0] if output else ""
            match = re.search(r"(\d+)\.(\d+)", first)
            version = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
            if version < MIN_CMAKE_VERSION:
                found = match.group(0) if match else first or "unknown"
                raise GnbError(
                    f"cmake {found} is too old; CMake "
                    f"{MIN_CMAKE_VERSION[0]}.{MIN_CMAKE_VERSION[1]} or newer is required"
                )
            self._cmake_checked = True
        return cmake

    def _run_configure(self, name: str, node: PackageNode, dropped: list[str]) -> None:
        source = Path(node.entry).parent
        toolchain, launcher = self.toolchain, self.launcher
        command = [
            self._cmake(name), "-G", "Ninja", "-S", str(source), "-B", node.builddir,
            f"-DCMAKE_PROJECT_INCLUDE={resources.cmake_module()}",
            # what the injection writes and where; the CPS directory is the one
            # `find_package` searches (`<prefix>/<name>/cps/`) and `cps.read_cps` reads
            f"-DGNB_CPS_DIR={self.package_dir(name) / cps.CPS_SUBDIR}",
            f"-DGNB_PACKAGE_NAME={name}",
            f"-DGNB_PACKAGE_VERSION={node.version}",
            f"-DGNB_EXPORT_LIBS={cmake_value(self.declared_libs(node))}",
            # `packages/` is the prefix the packages' `.cps` files live under (`<name>/cps/`),
            # so `find_package(<dependency>)` finds them
            f"-DCMAKE_PREFIX_PATH={self.package_dir(name).parent}",
        ]
        # an option dropped from the plan keeps its old value in the CMake cache unless unset
        command += [f"-U{key}" for key in dropped]
        for lang in ("C", "CXX", "ASM"):
            command.append(f"-DCMAKE_{lang}_COMPILER_LAUNCHER={launcher}")
        cc, cxx, ar = (toolchain.executable(key) for key in ("cc", "cxx", "ar"))
        for variable, value in (
            ("CMAKE_C_COMPILER", cc), ("CMAKE_ASM_COMPILER", cc),
            ("CMAKE_CXX_COMPILER", cxx), ("CMAKE_AR", ar),
        ):
            command.append(f"-D{variable}={value}")
        target = self.plan.profile.target
        if target.cross:
            command += [
                f"-DCMAKE_SYSTEM_NAME={target.os_info.cmake}",
                f"-DCMAKE_SYSTEM_PROCESSOR={target.cpu_info.cmake}",
                # cross builds must not try to link host executables
                "-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY",
            ]
            if toolchain.sysroot:
                command.append(f"-DCMAKE_SYSROOT={toolchain.sysroot}")
            command += self.find_root_settings(node)
            if target.triple:
                for lang in ("C", "CXX", "ASM"):
                    command.append(f"-DCMAKE_{lang}_COMPILER_TARGET={target.triple}")
        for lang, key in (("C", "cflags_c"), ("CXX", "cflags_cc"), ("ASM", "asmflags")):
            command.append(f"-DCMAKE_{lang}_FLAGS={self.flags(node, key)}")
        ldflags = " ".join(node.configs.get("ldflags", []))
        for kind in ("EXE", "SHARED", "MODULE"):
            command.append(f"-DCMAKE_{kind}_LINKER_FLAGS={ldflags}")
        command += [f"-D{key}={cmake_value(value)}" for key, value in node.options.items()]
        utils.run_command(command, f"package {name!r}: cmake configure", env=self.environment())

    def find_root_settings(self, node: PackageNode) -> list[str]:
        """Make find_library/find_path/find_package look only below the sysroot.

        The root is the sysroot (the toolchain's, else the compiler's own: a cross toolchain's
        libraries and headers). With neither it is an empty directory, so nothing is found:
        the host's /usr/lib is never the target's, not even through a path
        the package spells out itself (`CMAKE_FIND_USE_*` would only switch off the default
        paths). Programs (code generators and the like) run on the host and are searched
        there."""
        sysroot = self.sysroot
        if not sysroot:
            empty = Path(node.builddir) / NO_SYSROOT_DIR
            empty.mkdir(parents=True, exist_ok=True)
            sysroot = str(empty)
        modes = {"PROGRAM": "NEVER", "LIBRARY": "ONLY", "INCLUDE": "ONLY", "PACKAGE": "ONLY"}
        return [f"-DCMAKE_FIND_ROOT_PATH={sysroot}"] + [
            f"-DCMAKE_FIND_ROOT_PATH_MODE_{kind}={mode}" for kind, mode in modes.items()
        ]

    def environment(self) -> dict:
        """The configure's environment; a cross build sees only the pkg-config files that
        exist in the sysroot (a bare-metal sysroot has none: an empty search finds nothing,
        which is right for the wrong machine's libraries)."""
        env = dict(os.environ)
        if self.plan.profile.cross:
            env.pop("PKG_CONFIG_PATH", None)
            env["PKG_CONFIG_LIBDIR"] = os.pathsep.join(self.pkg_config_libdirs())
        return env

    def _introspect_targets(self, name: str, node: PackageNode) -> Interface:
        path = self.package_dir(name) / cps.CPS_SUBDIR / f"{name}.cps"
        if not path.is_file():
            raise GnbError(
                f"package {name!r}: {path} does not exist; run `gnb config` to write it"
            )
        return cps.read_cps(path, f"package {name!r}")


