"""CMake packages: configured with `cmake -G Ninja`, built by the package's own ninja.

CMake evaluates the usage requirements itself: `gnb_cps.cmake` is injected into the
configure and writes them as the package's `.cps` document, which `_introspect_targets`
reads back. That is what keeps PRIVATE properties private and makes the interface follow the
back. That is what keeps PRIVATE properties private and makes the interface follow the
package's options.
"""

import os
from pathlib import Path

from ... import GnbError, backends, utils
from ...plan.nodes import PackageNode
from .. import cps
from ..external import ExternalBackend
from ..interface import Interface

CPS_MODULE = Path(__file__).resolve().parent / "gnb_cps.cmake"
NO_SYSROOT_DIR = "gnb-no-sysroot"  # an empty directory standing in for a missing sysroot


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

    def extra_state(self, node: PackageNode) -> dict:
        return {"options": sorted(node.options)}

    def flags(
        self, node: PackageNode, language_key: str, configs: dict | None = None
    ) -> str:
        return " ".join(self.compile_flags(node, language_key, configs))

    def _run_configure(
        self, name: str, node: PackageNode, previous: dict, configs: dict | None = None
    ) -> None:
        source = Path(node.entry).parent
        toolchain, launcher = self.toolchain, self.launcher
        command = [
            backends.require_tool("cmake"), "-G", "Ninja", "-S", str(source), "-B", node.builddir,
            f"-DCMAKE_PROJECT_INCLUDE={CPS_MODULE}",
            # what the injection writes and where; the CPS directory is the one
            # `find_package` searches (`<prefix>/<name>/cps/`) and `cps.read_cps` reads
            f"-DGNB_CPS_DIR={self.package_dir(name) / cps.CPS_SUBDIR}",
            f"-DGNB_PACKAGE_NAME={name}",
            f"-DGNB_PACKAGE_VERSION={node.version}",
            f"-DGNB_EXPORT_LIBS={cmake_value(self.declared_libs(node))}",
        ]
        # an option dropped from the plan keeps its old value in the CMake cache unless unset
        dropped = sorted(set(previous.get("options", [])) - set(node.options))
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
            command.append(f"-DCMAKE_{lang}_FLAGS={self.flags(node, key, configs)}")
        ldflags = " ".join(
            (configs if configs is not None else node.configs).get("ldflags", [])
        )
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


