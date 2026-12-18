"""meson packages: configured with `meson setup`, built by the package's own ninja.

meson cannot report which of a target's flags are public: `meson introspect` lists
the flags of every target as a whole, private ones included. What a package asks of
its consumers is therefore collected from what its build files declare — the
`declare_dependency` a library's `dependencies:` names is its public interface
(see `ast_parse`) — with the recipe's `exports` table as the declared fallback for
what the files compute instead of spell out:

    [versions.default.exports]
    libs = ["mylib"]                          # meson target names; the link order
    include_dirs = ["include", "${builddir}"] # relative to the source directory
    defines = ["MYLIB_STATIC"]
    cflags = ["-pthread"]
    system_libs = ["m"]

`libs` is always the recipe's (which targets to expose and in what order); the
other fields are read from the build files whenever they can be, this table only
when they cannot. `${srcdir}` and `${builddir}` may be used in the paths.
"""

import json
import os
from pathlib import Path

from ... import GnbError, backends, log, utils
from ...plan.nodes import PackageNode
from ...plan.target import CPUS, OSES, host
from .. import cps
from ..external import ExternalBackend
from ..interface import Interface, TargetInterface
from . import ast_parse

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
    # the languages gnb predicts; a record in a language gnb does not predict is not evidence
    LANGUAGES = ("c", "cpp")

    def pkg_config_dirs(self, name: str, node: PackageNode) -> list[str]:
        """The directories holding the `.pc` of each of the package's dependencies, those
        of dependencies first (pkg-config then expands their `Requires` itself)."""
        return [
            str(self.package_dir(dep) / cps.PKG_CONFIG_SUBDIR)
            for dep in self._deps_closure(name, node)
        ]

    def environment(self, name: str, node: PackageNode) -> dict:
        """Compilers for a native configure: meson reads CC, CXX and AR; and the pkg-config
        files of the package's dependencies come first in its search path.

        A cross configure takes its tools from the cross file instead: meson applies these
        variables to the build machine, not to the target. Its dependencies' pkg-config
        files travel in the cross file too (see `write_cross_file`)."""
        toolchain, env = self.toolchain, dict(os.environ)
        if self.plan.profile.cross:
            return env
        launcher = f"{self.launcher} " if self.launcher else ""
        for variable, key in (("CC", "cc"), ("CXX", "cxx")):
            env[variable] = launcher + toolchain.executable(key)
        env["AR"] = toolchain.executable("ar")
        pkg_dirs = self.pkg_config_dirs(name, node)
        if pkg_dirs:
            env["PKG_CONFIG_PATH"] = os.pathsep.join(
                pkg_dirs + ([env["PKG_CONFIG_PATH"]] if env.get("PKG_CONFIG_PATH") else [])
            )
        return env


    def configure_environment(self) -> tuple:
        """The environment the package will be configured with, in the shape meson's own
        introspection records it: the *host* machine's C and C++ executable lists (launcher
        included — the machine this profile builds for, or this host itself) and that
        machine's words. The sysroot and the other tools travel in the cross file, whose
        words the machine records stand for."""
        target = self.plan.profile.target
        cpu, os_name = (target.cpu, target.os) if target.cross else host()
        machine = (OSES[os_name].meson, CPUS[cpu].meson) if cpu and os_name else ("", "")
        launcher = [self.launcher] if self.launcher else []
        return (
            {
                "c": tuple([*launcher, self.toolchain.executable("cc")]),
                "cpp": tuple([*launcher, self.toolchain.executable("cxx")]),
            },
            *machine,
        )

    def recorded_environment(self, build: Path) -> tuple | None:
        """The environment of an existing build directory: what meson itself recorded in
        `meson-info/intro-compilers.json` (the host machine's executable lists, launcher
        included) and `intro-machines.json` (the host machine words). A record that cannot
        be read is not evidence — None keeps the directory and lets `meson setup
        --reconfigure` decide."""
        try:
            compilers = json.loads(
                (build / "meson-info" / "intro-compilers.json").read_text(encoding="utf-8")
            )["host"]
            exelists = {
                lang: tuple(entry["exelist"])
                for lang, entry in compilers.items()
                if "exelist" in entry
            }
            machine = json.loads(
                (build / "meson-info" / "intro-machines.json").read_text(encoding="utf-8")
            )["host"]
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            return None
        if set(compilers) - set(self.LANGUAGES) or not exelists:
            return None
        return (exelists, machine["system"], machine["cpu_family"])

    def environment_matches(self, recorded) -> bool:
        """A directory's languages are the project's own; the plan predicts them all, so only
        the recorded ones are compared. The host machine words must match too: a different
        target would otherwise keep its old cross information in the build directory."""
        predicted_compilers, predicted_system, predicted_cpu = self.configure_environment()
        compilers, recorded_system, recorded_cpu = recorded
        return (recorded_system, recorded_cpu) == (predicted_system, predicted_cpu) and all(
            predicted_compilers[lang] == exelist for lang, exelist in compilers.items()
        )

    def cross_flags(self) -> list[str]:
        """What the profile's triple and the toolchain's sysroot add to every compile and link
        command."""
        triple = self.plan.profile.target.triple
        flags = [f"--target={triple}"] if triple else []
        sysroot = self.toolchain.sysroot
        return flags + ([f"--sysroot={sysroot}"] if sysroot else [])

    def write_cross_file(self, name: str, node: PackageNode) -> Path:
        """`<build>/gnb-cross.ini`: the profile's target, the toolchain's tools and the
        pkg-config that reads the gnb packages' `.pc` files, from the build machine."""
        target, toolchain = self.plan.profile.target, self.toolchain
        cpu, os_name = target.cpu_info, target.os_info
        launcher = [self.launcher] if self.launcher else []

        quoted, listed = meson_string, meson_list
        sections = ["[binaries]"]
        for key, tool in (("c", "cc"), ("cpp", "cxx")):
            sections.append(f"{key} = {listed([*launcher, toolchain.executable(tool)])}")
        sections.append(f"ar = {listed([toolchain.executable('ar')])}")
        if self.pkg_config_dirs(name, node):
            # meson looks for no pkg-config of its own in a cross build (`allow_default_for_cross`
            # is false), so the one reading the gnb packages' `.pc` is named here: the build
            # machine's, on directories of gnb's own — what they list was built for the target
            sections.append(f"pkg-config = {quoted(backends.require_tool('pkg-config'))}")
        sections += [
            "[host_machine]",
            f"system = {quoted(os_name.meson)}",
            f"cpu_family = {quoted(cpu.meson)}",
            f"cpu = {quoted(cpu.meson)}",
            f"endian = {quoted(cpu.endian)}",
            "[properties]",
            "needs_exe_wrapper = true",
        ]
        sections.append("pkg_config_libdir = " + listed([
            *self.pkg_config_dirs(name, node), *self.pkg_config_libdirs(),
        ]))
        if self.sysroot:
            sections.append(f"sys_root = {quoted(self.sysroot)}")
        path = Path(node.builddir) / CROSS_FILE
        utils.atomic_write(path, "\n".join(sections) + "\n")
        return path

    def arguments(self, node: PackageNode, language_key: str) -> list[str]:
        return [*self.cross_flags(), *self.compile_flags(node, language_key)]

    def _run_configure(self, name: str, node: PackageNode, dropped: list[str]) -> None:
        """Meson's own `setup` is idempotent, and options are re-set every time; `dropped`
        needs no unsetting here."""
        source = Path(node.entry).parent
        command = [backends.require_tool("meson"), "setup"]
        if (Path(node.builddir) / "meson-private").is_dir():
            command.append("--reconfigure")
        if self.plan.profile.cross:
            command += ["--cross-file", str(self.write_cross_file(name, node))]
        link_args = meson_list([*self.cross_flags(), *node.configs.get("ldflags", [])])
        command += [
            node.builddir, str(source),
            f"-Dc_args={meson_list(self.arguments(node, 'cflags_c'))}",
            f"-Dcpp_args={meson_list(self.arguments(node, 'cflags_cc'))}",
            f"-Dc_link_args={link_args}", f"-Dcpp_link_args={link_args}",
        ]
        command += [f"-D{key}={meson_value(value)}" for key, value in node.options.items()]
        utils.run_command(command, f"package {name!r}: meson setup", env=self.environment(name, node))

    def _introspect_targets(self, name: str, node: PackageNode) -> Interface:
        out = utils.run_command(
            [backends.require_tool("meson"), "introspect", "--targets", node.builddir],
            f"package {name!r}",
            stream=False,
        )
        try:
            listed = json.loads(out)
        except ValueError as error:
            raise GnbError(f"package {name!r}: unreadable meson introspection: {error}") from error
        by_name = {t["name"]: t for t in listed if t["type"].endswith("library")}
        libs = self.exported_targets(name, node)
        missing = [lib for lib in libs if lib not in by_name]
        if missing:
            raise GnbError(
                f"package {name!r}: exports libs {', '.join(missing)} are not library targets "
                f"of the meson project (it has {', '.join(sorted(by_name)) or 'none'})"
            )
        source = ast_parse.public_interfaces(
            Path(node.entry).parent, f"package {name!r}"
        )
        targets = {}
        for lib in libs:
            artifact = by_name[lib]["filename"][0]
            targets[lib] = TargetInterface(
                name=lib, artifact=artifact,
                **self._public_requirements(name, node, lib, source),
            )
        return Interface(targets, libs)

    def _public_requirements(
        self, name: str, node: PackageNode, lib: str, source: dict
    ) -> dict:
        """What `lib` asks of its consumers: collected from the package's
        `declare_dependency` when its build files spell it out, else the recipe's
        `exports` table (the declared fallback)."""
        collected = source.get(lib)
        if collected is not None:
            return {
                "include_dirs": collected["include_dirs"],
                "defines": collected["defines"],
                "cflags": collected["cflags"],
                "ldflags": collected["ldflags"],
                "libs": collected["libs"],
            }
        exports = node.exports if isinstance(node.exports, dict) else {}
        values = {
            "srcdir": utils.posix(Path(node.entry).parent), "builddir": utils.posix(node.builddir),
        }

        def expanded(key: str) -> list[str]:
            return [utils.expand_variables(item, values) for item in exports.get(key, [])]

        if exports:
            log.debug(
                f"package {name!r}: {lib}: interface from the recipe's exports "
                "(not collectable from the build files)"
            )
            return {
                "include_dirs": [
                    path if os.path.isabs(path) else str(Path(node.entry).parent / path)
                    for path in expanded("include_dirs")
                ],
                "defines": expanded("defines"),
                "cflags": expanded("cflags"),
                "ldflags": expanded("ldflags"),
                "libs": expanded("system_libs"),
            }
        raise GnbError(
            f"package {name!r}: {lib}: its public requirements are not in the build "
            "files (a computed `declare_dependency`) and the recipe has no exports "
            "table for it; add one"
        )
