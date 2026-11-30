"""CMake packages: configured with `cmake -G Ninja`, built by the package's own ninja.

CMake evaluates the usage requirements itself: `gnb_export.cmake` is injected into the
configure and writes them as plain data that `read_interface` turns into GN configs. That is
what keeps PRIVATE properties private and makes the interface follow the package's options.
"""

import os
from pathlib import Path

from ... import GnbError, backends, utils
from ...plan.nodes import PackageNode
from ..external import ExternalBackend
from ..interface import Interface, TargetInterface

EXPORT_MODULE = Path(__file__).resolve().parent / "gnb_export.cmake"
NO_SYSROOT_DIR = "gnb-no-sysroot"  # an empty directory standing in for a missing sysroot
DATA_DIR = "gnb"  # below the build directory: where the module writes the interface data


def safe_name(name: str) -> str:
    """A CMake target name as a GN target name (`SDL2::SDL2` -> `SDL2__SDL2`)."""
    return "".join(c if c.isalnum() or c in "_.+-" else "_" for c in name)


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
    entry_file = "CMakeLists.txt"

    def extra_state(self, node: PackageNode) -> dict:
        return {"options": sorted(node.options)}

    def flags(self, node: PackageNode, language_key: str) -> str:
        return " ".join(self.compile_flags(node, language_key))

    def run_configure(self, name: str, node: PackageNode, previous: dict) -> None:
        source = Path(node.entry).parent
        if not Path(node.entry).is_file():
            raise GnbError(f"package {name!r}: {node.entry} not found")
        toolchain, launcher = self.toolchain, self.launcher
        command = [
            backends.require_tool("cmake"), "-G", "Ninja", "-S", str(source), "-B", node.out,
            f"-DCMAKE_PROJECT_INCLUDE={EXPORT_MODULE}",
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
            empty = Path(node.out) / NO_SYSROOT_DIR
            empty.mkdir(parents=True, exist_ok=True)
            sysroot = str(empty)
        modes = {"PROGRAM": "NEVER", "LIBRARY": "ONLY", "INCLUDE": "ONLY", "PACKAGE": "ONLY"}
        return [f"-DCMAKE_FIND_ROOT_PATH={sysroot}"] + [
            f"-DCMAKE_FIND_ROOT_PATH_MODE_{kind}={mode}" for kind, mode in modes.items()
        ]

    def environment(self) -> dict:
        """The configure's environment; a cross build sees only the sysroot's pkg-config files."""
        env = dict(os.environ)
        if self.plan.profile.cross:
            env.pop("PKG_CONFIG_PATH", None)
            env["PKG_CONFIG_LIBDIR"] = os.pathsep.join(self.pkg_config_libdirs())
            sysroot = self.sysroot
            if sysroot:
                env["PKG_CONFIG_SYSROOT_DIR"] = sysroot
            else:
                env.pop("PKG_CONFIG_SYSROOT_DIR", None)
        return env

    def read_interface(self, name: str, node: PackageNode) -> Interface:
        data = Path(node.out) / DATA_DIR
        names_file = data / "targets.txt"
        if not names_file.is_file():
            raise GnbError(f"package {name!r}: cmake wrote no interface data in {data}")
        records = {
            safe_name(listed): _read_records(data / f"{listed}.txt")
            for listed in names_file.read_text(encoding="utf-8").split()
        }
        targets = {listed: _target_of(listed, found) for listed, found in records.items()}
        declared = self.declared_libs(node)
        exports = [safe_name(target) for target in declared] or [
            listed for listed, found in records.items() if "default" in found
        ]
        if not exports:
            raise GnbError(
                f"package {name!r}: the CMake project has no static or header-only library "
                "that is built by default; list the ones to export in exports.libs"
            )
        missing = [target for target in exports if target not in targets]
        if missing:
            raise GnbError(
                f"package {name!r}: exports libs {', '.join(missing)} are not library targets "
                f"of the CMake project (it has {', '.join(sorted(targets)) or 'none'})"
            )
        return Interface(targets, exports)


def _read_records(path: Path) -> dict[str, list[str]]:
    """One target's `key<TAB>value` records, as written by gnb_export.cmake."""
    records: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("\t")
        if key and value:
            records.setdefault(key, []).append(value)
    return records


def _target_of(name: str, records: dict[str, list[str]]) -> TargetInterface:
    """The interface of one CMake target; `name` is already a GN-safe target name."""
    includes = records.get("include", [])
    # a directory that is already an include directory needs no -isystem copy
    system_only = [d for d in records.get("system_include", []) if d not in includes]
    return TargetInterface(
        name=name,
        artifact=(records.get("artifact") or [""])[0],
        include_dirs=records.get("include", []),
        defines=records.get("define", []),
        cflags=[
            *(flag for item in system_only for flag in ("-isystem", item)),
            *records.get("option", []),
        ],
        ldflags=records.get("link_option", []),
        lib_dirs=records.get("link_dir", []),
        system_libs=records.get("syslib", []),
        link_deps=[safe_name(dep) for dep in records.get("link", [])],
    )
