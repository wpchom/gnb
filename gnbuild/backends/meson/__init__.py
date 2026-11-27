"""meson packages: configured with `meson setup`, built by the package's own ninja.

meson cannot report which of a target's flags are public: `meson introspect` lists the
flags of every target as a whole, private ones included. What consumers need is therefore
declared by the recipe next to `libs`, in the `exports` table:

    [version.default.exports]
    libs = ["mylib"]                          # meson target names; the link order
    include_dirs = ["include", "${builddir}"] # relative to the source directory
    defines = ["MYLIB_STATIC"]
    cflags = ["-pthread"]
    system_libs = ["m"]

`${srcdir}` and `${builddir}` may be used in the paths. Libraries are exposed in the order
listed, which must put a library before the ones it depends on.
"""

import json
import os
from pathlib import Path

from ... import GnbError, backends, utils
from ...plan.nodes import PackageNode
from ..external import ExternalBackend
from ..interface import Interface, TargetInterface

CROSS_FILE = "gnb-cross.ini"


def meson_string(item: object) -> str:
    return "'" + str(item).replace("\\", "\\\\").replace("'", "\\'") + "'"


def meson_list(items: list) -> str:
    """meson's array syntax: unlike a comma-separated value it keeps commas inside items."""
    return "[" + ", ".join(meson_string(item) for item in items) + "]"


def meson_value(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, list):
        return meson_list(value)
    return str(value)


class MesonBackend(ExternalBackend):
    name = "meson"

    def environment(self) -> dict:
        """Compilers for a native configure: meson reads CC, CXX and AR.

        A cross configure takes its tools from the cross file instead: meson applies these
        variables to the build machine, not to the target."""
        toolchain, env = self.toolchain, dict(os.environ)
        if self.plan.profile.cross:
            return env
        launcher = f"{self.launcher} " if self.launcher else ""
        for variable, key in (("CC", "cc"), ("CXX", "cxx")):
            env[variable] = launcher + toolchain.executable(key)
        env["AR"] = toolchain.executable("ar")
        return env

    def cross_flags(self) -> list[str]:
        """What the profile's triple and the toolchain's sysroot add to every compile and link
        command."""
        triple = self.plan.profile.target.triple
        flags = [f"--target={triple}"] if triple else []
        sysroot = self.toolchain.sysroot
        return flags + ([f"--sysroot={sysroot}"] if sysroot else [])

    def write_cross_file(self, node: PackageNode) -> Path:
        """`<build>/gnb-cross.ini`: the profile's target and the toolchain's tools."""
        target, toolchain = self.plan.profile.target, self.toolchain
        cpu, os_name = target.cpu_info, target.os_info
        launcher = [self.launcher] if self.launcher else []

        quoted, listed = meson_string, meson_list
        sections = ["[binaries]"]
        for key, tool in (("c", "cc"), ("cpp", "cxx")):
            sections.append(f"{key} = {listed([*launcher, toolchain.executable(tool)])}")
        sections.append(f"ar = {listed([toolchain.executable('ar')])}")
        sections += [
            "[host_machine]",
            f"system = {quoted(os_name.meson)}",
            f"cpu_family = {quoted(cpu.meson)}",
            f"cpu = {quoted(cpu.meson)}",
            f"endian = {quoted(cpu.endian)}",
            "[properties]",
            "needs_exe_wrapper = true",
        ]
        sections.append(f"pkg_config_libdir = {listed(self.pkg_config_libdirs())}")
        if self.sysroot:
            sections.append(f"sys_root = {quoted(self.sysroot)}")
        path = Path(node.out) / CROSS_FILE
        utils.atomic_write(path, "\n".join(sections) + "\n")
        return path

    def arguments(
        self, node: PackageNode, language_key: str, configs: dict | None = None
    ) -> list[str]:
        return [*self.cross_flags(), *self.compile_flags(node, language_key, configs)]

    def run_configure(
        self, name: str, node: PackageNode, previous: dict, configs: dict | None = None
    ) -> None:
        source = Path(node.entry).parent
        command = [backends.require_tool("meson"), "setup"]
        if (Path(node.out) / "meson-private").is_dir():
            command.append("--reconfigure")
        if self.plan.profile.cross:
            command += ["--cross-file", str(self.write_cross_file(node))]
        merged = configs if configs is not None else node.configs
        link_args = meson_list([*self.cross_flags(), *merged.get("ldflags", [])])
        command += [
            node.out, str(source),
            f"-Dc_args={meson_list(self.arguments(node, 'cflags_c', merged))}",
            f"-Dcpp_args={meson_list(self.arguments(node, 'cflags_cc', merged))}",
            f"-Dc_link_args={link_args}", f"-Dcpp_link_args={link_args}",
        ]
        command += [f"-D{key}={meson_value(value)}" for key, value in node.options.items()]
        utils.run_command(command, f"package {name!r}: meson setup", env=self.environment())

    def read_interface(self, name: str, node: PackageNode) -> Interface:
        out = utils.run_command(
            [backends.require_tool("meson"), "introspect", "--targets", node.out],
            f"package {name!r}",
            stream=False,
        )
        try:
            listed = json.loads(out)
        except ValueError as error:
            raise GnbError(f"package {name!r}: unreadable meson introspection: {error}") from error
        by_name = {t["name"]: t for t in listed if t["type"].endswith("library")}
        exports = node.exports if isinstance(node.exports, dict) else {}
        libs = self.exported_targets(name, node)
        missing = [lib for lib in libs if lib not in by_name]
        if missing:
            raise GnbError(
                f"package {name!r}: exports libs {', '.join(missing)} are not library targets "
                f"of the meson project (it has {', '.join(sorted(by_name)) or 'none'})"
            )
        values = {"srcdir": str(Path(node.entry).parent), "builddir": node.out}

        def expanded(key: str) -> list[str]:
            return [utils.expand_variables(item, values) for item in exports.get(key, [])]

        include_dirs = [
            path if os.path.isabs(path) else str(Path(node.entry).parent / path)
            for path in expanded("include_dirs")
        ]
        targets = {}
        for lib in libs:
            artifact = by_name[lib]["filename"][0]
            targets[lib] = TargetInterface(
                name=lib, artifact=artifact, include_dirs=include_dirs,
                defines=expanded("defines"), cflags=expanded("cflags"),
                ldflags=expanded("ldflags"), libs=expanded("system_libs"),
            )
        result = Interface(targets, libs)
        return result
