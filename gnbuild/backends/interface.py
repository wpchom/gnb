"""What a consumer in the GN build needs to know about a package built by another system.

An `Interface` lists library targets with their usage requirements, the way GN's
`public_configs` do: compile and link flags that propagate to every consumer, and the
artifacts and system libraries it links. The requirements of a target are complete as given
(they already include those of the targets it links); `link_deps` only say what to link.
`render` turns one into the `BUILD.gn` that `gnb config`
registers under `<out>/packages/<name>/`; that file builds the package with one GN action
per target, each running its own ninja (see `runner.py`).
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import GnbError
from . import gntext

# What gnb generates in a package's registration, and what a target of the package may not be
# called: one suffix per kind of generated name, so a reader can tell from the name alone what
# it is. `<target>_build` is the action that builds a target, `<target>_public` the config
# carrying its requirements, and `default` is every exported target.
DEFAULT_TARGET = "default"
PUBLIC_SUFFIX = "_public"
BUILD_SUFFIX = "_build"
POOL_SUFFIX = "_pool"
GENERATED_SUFFIXES = (PUBLIC_SUFFIX, BUILD_SUFFIX, POOL_SUFFIX)
# where a package is built, the ninja that builds it, and `runner.py`; None for prebuilt
BuildFiles = tuple[Path, str, Path]
NAME_RE = re.compile(r"[A-Za-z0-9_.+-]+")
# the fields rendered as GN config variables of the same name
CONFIG_VARIABLES = (
    "include_dirs", "defines", "cflags", "ldflags", "lib_dirs", "frameworks", "weak_frameworks",
    "framework_dirs",
)
# the config variables carrying paths (forward slashes in GN, whatever the host's separator)
PATH_VARIABLES = (
    "include_dirs", "lib_dirs", "frameworks", "weak_frameworks", "framework_dirs",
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

    def closure(self, where: str = "") -> list[TargetInterface]:
        """The exported targets and everything they need, in dependency order.

        An explicit stack, so a chain of a thousand targets does not hit the recursion
        limit; a cycle is reported instead of hanging.
        """
        prefix = f"{where}: " if where else ""
        order: list[TargetInterface] = []
        complete: set[str] = set()
        for start in self.exports:
            if start in complete:
                continue
            if start not in self.targets:
                raise GnbError(f"{prefix}exports unknown component {start!r}")
            active = [start]
            stack = [(start, iter(self.targets[start].link_deps))]
            while stack:
                name, deps = stack[-1]
                for dep in deps:
                    if dep in active:
                        chain = " -> ".join([*active[active.index(dep):], dep])
                        raise GnbError(f"{prefix}component dependency cycle: {chain}")
                    if dep in complete:
                        continue
                    if dep not in self.targets:
                        raise GnbError(
                            f"{prefix}component {name!r} requires unknown component {dep!r}"
                        )
                    active.append(dep)
                    stack.append((dep, iter(self.targets[dep].link_deps)))
                    break
                else:
                    stack.pop()
                    active.pop()
                    complete.add(name)
                    order.append(self.targets[name])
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
    sources is two of them. Each has to be declared as an output of an action and named as one
    of its targets, or a consumer asks for a file nothing builds.
    """
    found: list[str] = []
    for target in interface.closure():
        for rel in target_files(target, build_dir):
            if rel not in found:
                found.append(rel)
    return found


def target_files(target: TargetInterface, build_dir: Path) -> list[str]:
    """The files one target builds under `build_dir`, once, relative to it."""
    found: list[str] = []
    for item in ([target.artifact] if target.artifact else []) + target.libs:
        rel = _relative(item, build_dir)
        if rel is not None and rel not in found:
            found.append(rel)
    return found


def _check_names(closure: list[TargetInterface], where: str) -> None:
    """GN target names must be usable and not clash with what gnb generates.

    The action of a target is `<target>_build`, so the suffix alone covers it: a target named
    like it is refused by the same rule that refuses `x_public`."""
    for target in closure:
        name = target.name
        if name == DEFAULT_TARGET or name.endswith(GENERATED_SUFFIXES):
            raise GnbError(f"{where}: target name {name!r} clashes with a name gnb generates")
        if not NAME_RE.fullmatch(name):
            raise GnbError(f"{where}: {name!r} is not usable as a GN target name")


def _lib_entries(target: TargetInterface, outdir: Path) -> list[str]:
    """The config's `libs`: the target's own file as a path from the build directory, then the
    entries its build system asks for (files, or names GN links as `-l<name>`).

    Every file under the output directory is written as `$root_build_dir/<rel>`, like the
    action's outputs, so the action the file comes from is found by its declared path.
    """
    entries = [_path_literal(target.artifact, outdir)] if target.artifact else []
    return entries + [_path_literal(item, outdir) for item in target.libs]


def _posix_entries(key: str, values: list[str]) -> list[str]:
    """Path-valued config entries with `/` separators, the way GN spells every path."""
    return [
        item.replace("\\", "/") if key in PATH_VARIABLES else item for item in values
    ]


def _path_literal(artifact: str, outdir: Path) -> str:
    rel = _relative(artifact, outdir)
    return gntext.under("root_build_dir", rel) if rel else gntext.string(
        artifact.replace("\\", "/")
    )


def _target_lines(
    interface: Interface, closure: list[TargetInterface], outdir: Path,
    waits: dict[str, list[str]], packages: list[str],
) -> list[str]:
    """A config and a group per target, and `default`; a group waits for its own actions.

    The config holds only what the target asks of its own consumers; the targets it links are
    its group's `public_deps`, so naming `a` links `b` and also gets `b`'s requirements — what
    a CMake `PUBLIC` link means. Neither the target's own file nor a dependency's is written
    twice: one config, one file, one `libs` entry. `packages` (the package's dependencies in
    the plan) join `public_deps` as `default` of each one's registration, so a consumer of
    the package waits for the packages it was built against and links their libraries.
    """
    lines: list[str] = []
    for target in closure:
        libs = _lib_entries(target, outdir)
        lines.append(f'config("{target.name}{PUBLIC_SUFFIX}") {{')
        if libs:
            lines.append(f"  libs = [ {', '.join(libs)} ]")
        for key in CONFIG_VARIABLES:
            values = getattr(target, key)
            if values:
                lines.append(f"  {key} = {gntext.literal(_posix_entries(key, values))}")
        lines += ["}", ""]
        lines.append(f'group("{target.name}") {{')
        lines.append(f"  public_configs = [ \":{target.name}{PUBLIC_SUFFIX}\" ]")
        deps = [f'":{dep}"' for dep in target.link_deps]
        deps += [f'"{gnb_package(dep)}"' for dep in packages]
        deps += [f'":{action}"' for action in waits.get(target.name, [])]
        if deps:
            lines.append(f"  public_deps = [ {', '.join(deps)} ]")
        lines += ["}", ""]
    defaults = ", ".join('":%s"' % name for name in interface.exports)
    return [
        *lines, f'group("{DEFAULT_TARGET}") {{', f"  public_deps = [ {defaults} ]", "}", "",
    ]


def gnb_package(name: str) -> str:
    """The GN label of another package's registration: its `default` group."""
    return f"${{gnb_output_dir}}/packages/{name}:{DEFAULT_TARGET}"


def _action_lines(
    package: str, closure: list[TargetInterface], build: BuildFiles, outdir: Path,
) -> tuple[list[str], dict[str, list[str]]]:
    """An action per target that builds files, and the actions each group waits for.

    A package builds several libraries (a CMake project's `lvgl` and `lvgl_demos`), so each
    target gets its own action with its own outputs: a consumer naming one target builds that
    library, not its siblings. The actions share the package's nested build directory, so a
    pool of one keeps their ninja runs apart. A file two targets name is an output of the
    first action that declares it; a group that lists it waits for that action.
    """
    build_dir, ninja, runner = build
    build_rel = Path(os.path.relpath(build_dir, outdir)).as_posix()
    gen_rel = Path(os.path.relpath(build_dir.parent / "gen", outdir)).as_posix()
    ninja_literal = gntext.string(ninja)
    build_literal = gntext.string(str(build_dir).replace("\\", "/"))
    owner: dict[str, str] = {}  # file -> the target whose action declares it
    waits: dict[str, list[str]] = {}
    lines: list[str] = []
    for target in closure:
        action = target.name + BUILD_SUFFIX
        files = target_files(target, build_dir)
        own = [rel for rel in files if rel not in owner]
        foreign = sorted({owner[rel] for rel in files if rel in owner})
        # an action whose target the group already links needs no separate wait
        foreign = [name for name in foreign if name not in target.link_deps]
        if own or foreign:
            waits[target.name] = ([action] if own else []) + [
                name + BUILD_SUFFIX for name in foreign
            ]
        if not own:
            continue
        for rel in own:
            owner[rel] = target.name
        outputs = [gntext.under("root_build_dir", f"{build_rel}/{rel}") for rel in own]
        depfile = gntext.under("root_build_dir", f"{gen_rel}/{target.name}.d")
        targets = [gntext.string(rel) for rel in own]
        # An importing package's `gn gen` has this registration's outputs under *its* build
        # directory; the runner links the one real file to each such place.
        links: list[str] = []
        for rel, declared in zip(own, outputs):
            source = gntext.string((Path(build_dir) / rel).as_posix())
            links += [gntext.string("--link"), source, f"rebase_path({declared}, root_build_dir)"]
        args = [
            gntext.string("--depfile"), f"rebase_path({depfile}, root_build_dir)",
            gntext.string("--output"), f"rebase_path({outputs[0]}, root_build_dir)",
            gntext.string("--dir"), build_literal,
            *links,
            gntext.string("--ninja"), ninja_literal, gntext.string("--targets"), *targets,
            gntext.string("--"), ninja_literal, gntext.string("-C"), build_literal, *targets,
        ]
        lines += [
            f'action("{action}") {{',
            f"  script = {gntext.string(runner.as_posix())}",
            f'  pool = ":{package}{POOL_SUFFIX}"',
            f"  outputs = [ {', '.join(outputs)} ]",
            f"  depfile = {depfile}",
            "  args = [",
            *(f"    {arg}," for arg in args),
            "  ]",
            "}",
            "",
        ]
    return lines, waits


def render(
    package: str, interface: Interface, outdir: Path, where: str, build: BuildFiles | None = None,
    packages: list[str] | None = None,
) -> str:
    """The registration `BUILD.gn` of a package: configs, a group per target, and `default`.

    With `build` (where the package is built, its ninja and the runner) an action per target
    runs that ninja for the target's own files, and the files it makes under that directory
    are the action's declared outputs, so consumers wait for them; libraries outside it
    (system or imported ones) are only linked, and `build=None` describes a package whose
    libraries already exist (prebuilt). A target can be several files (a GN `source_set` is
    its object files), so every one of them is an output and a target of the action.
    """
    closure = interface.closure(where)
    _check_names(closure, where)
    lines = ["# Generated by gnb config; do not edit.", ""]
    waits: dict[str, list[str]] = {}
    if build:
        actions, waits = _action_lines(package, closure, build, outdir)
        if actions:
            lines += [f'pool("{package}{POOL_SUFFIX}") {{', "  depth = 1", "}", ""]
            lines += actions
    lines += _target_lines(interface, closure, outdir, waits, packages or [])
    return "\n".join(lines)
