"""What a consumer in the GN build needs to know about a package built by another system.

An `Interface` lists library targets with their usage requirements, the way GN's
`public_configs` do: compile and link flags that propagate to every consumer, and the
artifacts and system libraries it links. The requirements of a target are complete as given
(they already include those of the targets it links); `link_deps` only say what to link.
`render` turns one into the `BUILD.gn` that `gnb config`
registers under `<out>/packages/<name>/`; that file builds the package with one GN action
running its own ninja (see `runner.py`).
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import GnbError
from . import gntext

HELPER_SUFFIXES = ("_link", "_public")
# where a package is built, the ninja that builds it, and `runner.py`; None for prebuilt
BuildFiles = tuple[Path, str, Path]
NAME_RE = re.compile(r"[A-Za-z0-9_.+-]+")
BUILD_ACTION_SUFFIX = "__build"
# the fields rendered as GN config variables of the same name
CONFIG_VARIABLES = (
    "include_dirs", "defines", "cflags", "ldflags", "lib_dirs", "frameworks", "weak_frameworks",
    "framework_dirs",
)


@dataclass
class TargetInterface:
    """One target of a package built by another system, as a GN consumer sees it.

    Renders into a config and the group that carries it: `CONFIG_VARIABLES` are GN config
    variables of the same name, `link_deps` become its nested `configs`, and `artifact`/`libs`
    become its `libs`. `name` names the group and the config; a GN group holds dependencies and
    configs, never flags.
    """

    name: str
    artifact: str = ""  # the target's own file ("" for header-only); the build action's output
    include_dirs: list[str] = field(default_factory=list)
    defines: list[str] = field(default_factory=list)
    cflags: list[str] = field(default_factory=list)
    ldflags: list[str] = field(default_factory=list)  # link options consumers get
    lib_dirs: list[str] = field(default_factory=list)  # link directories consumers get
    frameworks: list[str] = field(default_factory=list)  # macOS: `Cocoa.framework`
    weak_frameworks: list[str] = field(default_factory=list)
    framework_dirs: list[str] = field(default_factory=list)
    libs: list[str] = field(default_factory=list)  # files to link, or names GN links as -l*
    link_deps: list[str] = field(default_factory=list)  # linked, nothing propagates


@dataclass
class Interface:
    targets: dict[str, TargetInterface]
    exports: list[str]  # the targets consumers may name; `default` is all of them

    def closure(self) -> list[TargetInterface]:
        """The exported targets and everything they need, in dependency order."""
        order: list[TargetInterface] = []
        seen: set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            target = self.targets[name]
            for dep in target.link_deps:
                visit(dep)
            order.append(target)

        for name in self.exports:
            visit(name)
        return order


def safe_name(name: str) -> str:
    """A target name from a build system, made usable as a GN target name.

    CMake's `SDL2::SDL2` and a GN label's `a/b` both contain characters GN does not take, so
    every backend passes names through here (`SDL2__SDL2`, `a_b`)."""
    return "".join(c if c.isalnum() or c in "_.+-" else "_" for c in name)


def _relative(path: str, directory: Path) -> str | None:
    """`path` relative to `directory` in POSIX form, or None when it is outside."""
    try:
        return Path(path).relative_to(directory).as_posix()
    except ValueError:
        return None


def built_files(interface: Interface, build_dir: Path) -> list[str]:
    """Every file the package builds under `build_dir`, once, relative to it.

    One target is not always one file: a GN `source_set` is its object files, and one with two
    sources is two of them. Each has to be declared as an output of the action and named as one
    of its targets, or a consumer asks for a file nothing builds.
    """
    found: list[str] = []
    for target in interface.closure():
        items = ([target.artifact] if target.artifact else []) + target.libs
        for item in items:
            rel = _relative(item, build_dir)
            if rel is not None and rel not in found:
                found.append(rel)
    return found


def target_table(interface: Interface) -> list[dict]:
    """Every target of the closure as plain data, for the GN templates (they read them as
    `gnb_packages_info.packages[*].targets` in `pkginfo.json`).

    The names are the ones a consumer writes (`gnb_package`), and every field is a GN-readable
    value: strings, bools, ints and lists of those.
    """
    exported = set(interface.exports)
    return [
        {
            "name": target.name,
            "artifact": target.artifact,
            "exported": target.name in exported,
            "include_dirs": target.include_dirs,
            "defines": target.defines,
            "cflags": target.cflags,
            "ldflags": target.ldflags,
            "lib_dirs": target.lib_dirs,
            "frameworks": target.frameworks,
            "weak_frameworks": target.weak_frameworks,
            "framework_dirs": target.framework_dirs,
            "libs": target.libs,
            "link_deps": target.link_deps,
        }
        for target in interface.closure()
    ]


def _check_names(closure: list[TargetInterface], reserved: str, where: str) -> None:
    """GN target names must be usable and not clash with what gnb generates."""
    for target in closure:
        name = target.name
        if name == "default" or name == reserved or name.endswith(HELPER_SUFFIXES):
            raise GnbError(f"{where}: target name {name!r} clashes with a name gnb generates")
        if not NAME_RE.fullmatch(name):
            raise GnbError(f"{where}: {name!r} is not usable as a GN target name")


def _lib_entries(target: TargetInterface, out_dir: Path) -> list[str]:
    """The config's `libs`: the target's own file as a path from the build directory, then the
    entries its build system asks for (files, or names GN links as `-l<name>`).

    Every file under the output directory is written as `$root_build_dir/<rel>`, like the
    action's outputs, so the action the file comes from is found by its declared path.
    """
    entries = [_path_literal(target.artifact, out_dir)] if target.artifact else []
    return entries + [_path_literal(item, out_dir) for item in target.libs]


def _path_literal(artifact: str, out_dir: Path) -> str:
    rel = _relative(artifact, out_dir)
    return gntext.under("root_build_dir", rel) if rel else gntext.string(artifact)


def _target_lines(
    interface: Interface, closure: list[TargetInterface], out_dir: Path, action: str | None
) -> list[str]:
    """Two configs and a group per target, and `default`; the groups wait for `action`."""
    lines: list[str] = []
    for target in closure:
        deps = target.link_deps
        libs = _lib_entries(target, out_dir)
        lines.append(f'config("{target.name}_link") {{')
        if libs:
            lines.append(f"  libs = [ {', '.join(libs)} ]")
        if deps:
            link_configs = ", ".join('":%s_link"' % dep for dep in deps)
            lines.append(f"  configs = [ {link_configs} ]")
        lines += ["}", ""]
        lines.append(f'config("{target.name}_public") {{')
        for key in CONFIG_VARIABLES:
            values = getattr(target, key)
            if values:
                lines.append(f"  {key} = {gntext.literal(values)}")
        lines += [f'  configs = [ ":{target.name}_link" ]', "}", ""]
        lines.append(f'group("{target.name}") {{')
        lines.append(f'  public_configs = [ ":{target.name}_public" ]')
        if action:
            lines.append(f'  public_deps = [ ":{action}" ]')
        lines += ["}", ""]
    defaults = ", ".join('":%s"' % name for name in interface.exports)
    return [*lines, 'group("default") {', f"  public_deps = [ {defaults} ]", "}", ""]


def render(
    package: str, interface: Interface, out_dir: Path, where: str, build: BuildFiles | None = None,
) -> str:
    """The registration `BUILD.gn` of a package: configs, a group per target, and `default`.

    With `build` (where the package is built, its ninja and the runner) an action runs that
    ninja, and the files it makes under that directory are the action's declared outputs, so
    consumers wait for them; libraries outside it (system or imported ones) are only linked,
    and `build=None` describes a package whose libraries already exist (prebuilt). A target
    can be several files (a GN `source_set` is its object files), so every one of them is an
    output and a target of the action.
    """
    closure = interface.closure()
    action = package + BUILD_ACTION_SUFFIX
    _check_names(closure, action, where)

    built = built_files(interface, build[0]) if build else []
    lines = ["# Generated by gnb config; do not edit.", ""]
    if built:  # a package of header-only targets, and a prebuilt one, has nothing to build
        build_dir, ninja, runner = build
        build_rel = Path(os.path.relpath(build_dir, out_dir)).as_posix()
        outputs = [gntext.under("root_build_dir", f"{build_rel}/{rel}") for rel in built]
        gen_rel = Path(os.path.relpath(build_dir.parent / "gen", out_dir)).as_posix()
        depfile = gntext.under("root_build_dir", f"{gen_rel}/{package}.d")
        targets = [gntext.string(rel) for rel in built]
        ninja_literal, build_literal = gntext.string(ninja), gntext.string(build_rel)
        args = [
            gntext.string("--depfile"), f"rebase_path({depfile}, root_build_dir)",
            gntext.string("--output"), f"rebase_path({outputs[0]}, root_build_dir)",
            gntext.string("--dir"), build_literal,
            gntext.string("--ninja"), ninja_literal, gntext.string("--targets"), *targets,
            gntext.string("--"), ninja_literal, gntext.string("-C"), build_literal, *targets,
        ]
        lines += [
            f'action("{action}") {{',
            f"  script = {gntext.string(str(runner))}",
            f"  outputs = [ {', '.join(outputs)} ]",
            f"  depfile = {depfile}",
            "  args = [",
            *(f"    {arg}," for arg in args),
            "  ]",
            "}",
            "",
        ]
    lines += _target_lines(interface, closure, out_dir, action if built else None)
    return "\n".join(lines)
