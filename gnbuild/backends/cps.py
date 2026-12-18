"""The `.cps` files packages exchange instead of gnb-private interface data.

A `.cps` document describes one package only: a component per target (usage
requirements as consumers see them) and the components a consumer gets by
default. It never names another package — the dependency graph lives in the
plan, and each build system meets it in its own way (`gnb_package`, `find_package`,
`dependency()`). `cps_document` and `write_cps` turn an `Interface` into such a
document, and `read_cps` turns one back.

Component fields map to `TargetInterface` fields: `includes` ← `include_dirs`,
`definitions` ← `defines`, `compile_flags` ← `cflags`, `link_flags` ←
`["-L" + d for d in lib_dirs] + ldflags`, `link_libraries` ← `libs`,
`requires` ← `[":" + d for d in link_deps]` (in-package only), and `location`
is the artifact of an archive/dylib component. macOS frameworks travel in
tool-specific extensions (`x_gnb_frameworks` and friends): the spec says
unrecognized attributes are ignored and recommends the `x_<tool>_` prefix, so
the file stays a valid CPS for other readers.
"""

import json
from pathlib import Path

from .. import GnbError, utils
from .interface import Interface, TargetInterface

# the version gnb writes and accepts when reading; the spec-compatible field
# set used here (components, default_components) has not changed since
CPS_VERSION = "0.15.0"
# the directory segment cmake's find_package searches: <prefix>/<name>/cps/
CPS_SUBDIR = "cps"
# the directory pkg-config searches below a prefix it is given: <prefix>/pkgconfig/
PKG_CONFIG_SUBDIR = "pkgconfig"


def cps_document(
    name: str, version: str, interface: Interface, where: str
) -> dict:
    """One package's usage requirements as a CPS document dict."""
    components = {target.name: _component_of(target) for target in interface.targets.values()}
    missing = [n for n in interface.exports if n not in components]
    if missing:
        raise GnbError(f"{where}: exported targets {', '.join(missing)} are not in the interface")
    return {
        "cps_version": CPS_VERSION,
        "name": name,
        # where this file sits below the package's prefix: CMake refuses a `.cps`
        # without it (or an absolute `prefix`), and it is the layout gnb writes
        "cps_path": f"@prefix@/{name}/{CPS_SUBDIR}",
        "version": version,
        "components": components,
        "default_components": list(interface.exports),
    }


def write_cps(
    name: str, version: str, interface: Interface, package_dir: Path, where: str
) -> Path:
    """Write `<package_dir>/cps/<name>.cps` and return its path."""
    directory = package_dir / CPS_SUBDIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.cps"
    document = cps_document(name, version, interface, where)
    utils.atomic_write(path, json.dumps(document, indent=2) + "\n")
    return path

def _pc_token(value: str) -> str:
    """One `.pc` `Cflags:`/`Libs:` token: pkg-config's backslash escapes keep it whole."""
    out: list[str] = []
    for char in value:
        if char.isspace() or char in '"\'\\#$':
            out.append("\\")
        out.append(char)
    return "".join(out)


def write_pkg_config(
    interface: Interface, package_dir: Path, name: str, version: str, requires: list[str]
) -> Path:
    """Write `<package_dir>/pkgconfig/<name>.pc`, the pkg-config view of a package's `.cps`
    (the same interface `read_cps` gives), for the build systems that find their
    dependencies through pkg-config (meson's `dependency()`).

    One library per package: what its default components ask of a consumer, the files
    they link first. A `.pc` is a line-based format, so a flag may not contain a newline.
    """
    lines = [f"Name: {name}", "Description: a gnb package", f"Version: {version}"]
    if requires:
        lines.append("Requires: " + ", ".join(requires))
    flags: list[str] = []
    link: list[str] = []
    for target in interface.closure():
        flags += [f"-I{path}" for path in target.include_dirs]
        flags += [f"-D{define}" for define in target.defines]
        flags += list(target.cflags)
        link += ([target.artifact] if target.artifact else []) + list(target.libs)
        link += [f"-L{path}" for path in target.lib_dirs] + list(target.ldflags)
    if any("\n" in flag for flag in flags + link):
        raise GnbError(f"package {name!r}: a flag with a newline cannot be written to a .pc file")
    flags = [_pc_token(flag) for flag in flags]
    link = [_pc_token(item) for item in link]
    lines += ["Cflags: " + " ".join(flags), "Libs: " + " ".join(link)]
    directory = package_dir / PKG_CONFIG_SUBDIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.pc"
    utils.atomic_write(path, "\n".join(lines) + "\n")
    return path


def read_cps(path: Path, where: str) -> Interface:
    """The `Interface` of a `.cps` document; `path` must be one gnb (or its cmake
    injection) wrote."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GnbError(f"{where}: cannot read {path}: {e}") from e
    if not isinstance(document, dict) or document.get("cps_version") != CPS_VERSION:
        raise GnbError(f"{where}: {path} is not a CPS document of version {CPS_VERSION}")
    components = document.get("components")
    if not isinstance(components, dict):
        raise GnbError(f"{where}: {path}: 'components' is not an object")
    targets = {name: _target_of(name, component, where) for name, component in components.items()}
    exports = document.get("default_components")
    if not isinstance(exports, list) or not all(isinstance(n, str) for n in exports):
        raise GnbError(f"{where}: {path}: 'default_components' is not a list of names")
    missing = [n for n in exports if n not in targets]
    if missing:
        raise GnbError(f"{where}: {path}: default components {', '.join(missing)} are missing")
    return Interface(targets=targets, exports=list(exports))


def _component_of(target: TargetInterface) -> dict:
    """One target as a CPS component; empty fields are left out of the file."""
    component = {"type": _component_type(target.artifact)}
    if target.artifact:
        component["location"] = target.artifact
    if target.include_dirs:
        component["includes"] = list(target.include_dirs)
    if target.defines:
        component["definitions"] = _definitions_of(target.defines, f"target {target.name!r}")
    if target.cflags:
        component["compile_flags"] = list(target.cflags)
    link_flags = [f"-L{directory}" for directory in target.lib_dirs] + list(target.ldflags)
    if link_flags:
        component["link_flags"] = link_flags
    if target.libs:
        component["link_libraries"] = list(target.libs)
    if target.link_deps:
        component["requires"] = [f":{dep}" for dep in target.link_deps]
    # macOS frameworks: a tool-specific extension (the spec says unrecognized attributes
    # are ignored and recommends the x_<tool>_ prefix), so a GN consumer still gets them
    for key in ("frameworks", "weak_frameworks", "framework_dirs"):
        values = getattr(target, key)
        if values:
            component[f"x_gnb_{key}"] = list(values)
    return component


def _component_type(artifact: str) -> str:
    """The CPS component type an artifact file is: library kinds by suffix, else an
    interface (header-only) component. An object file (`source_set`) is an interface
    with a location: it has no library file to link, but what it built is still the
    component's."""
    name = artifact.rsplit("/", 1)[-1].lower()
    if name.endswith((".a", ".lib")):
        return "archive"
    # `libfoo.so.1` and `.so.1.2` are the same shared library as `libfoo.so`
    if name.endswith(".so") or ".so." in name or name.endswith((".dylib", ".dll")):
        return "dylib"
    return "interface"


def _definitions_of(defines: list[str], where: str) -> dict:
    """CMake-style `NAME`/`NAME=VALUE` defines as CPS's per-config mapping.

    A name defined twice with different meanings (`NAME` and `NAME=VALUE`) cannot
    live in one CPS mapping, so that is an error rather than a silent override."""
    mapping: dict[str, str | None] = {}
    for define in defines:
        name, separator, value = define.partition("=")
        meaning = value if separator else None
        if name in mapping and mapping[name] != meaning:
            raise GnbError(
                f"{where}: define {name!r} is both bare and set to a value; "
                "the CPS document cannot say both"
            )
        mapping[name] = meaning
    return {"*": mapping}


def _target_of(name: str, component: object, where: str) -> TargetInterface:
    """One CPS component back into a `TargetInterface`."""
    if not isinstance(component, dict):
        raise GnbError(f"{where}: CPS component {name!r} is not an object")
    location = component.get("location")
    if location is not None and not isinstance(location, str):
        raise GnbError(f"{where}: CPS component {name!r}: 'location' is not a string")
    lists = {}
    for key in ("includes", "compile_flags", "link_libraries"):
        value = component.get(key)
        if value is None:
            value = []
        if not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
            raise GnbError(f"{where}: CPS component {name!r}: '{key}' is not a list of strings")
        lists[key] = value
    link_flags = component.get("link_flags")
    if link_flags is None:
        link_flags = []
    if not (isinstance(link_flags, list) and all(isinstance(f, str) for f in link_flags)):
        raise GnbError(f"{where}: CPS component {name!r}: 'link_flags' is not a list of strings")
    link_deps = []
    for dep in component.get("requires") or []:
        if not (isinstance(dep, str) and dep.startswith(":")):
            raise GnbError(f"{where}: CPS component {name!r}: bad requires entry {dep!r}")
        link_deps.append(dep[1:])
    lib_dirs, ldflags = [], []
    for flag in link_flags:
        if flag.startswith("-L"):
            lib_dirs.append(flag[2:])
        else:
            ldflags.append(flag)
    return TargetInterface(
        name=name,
        artifact=location or "",
        include_dirs=lists["includes"],
        defines=_defines_of(component.get("definitions")),
        cflags=lists["compile_flags"],
        ldflags=ldflags,
        lib_dirs=lib_dirs,
        libs=lists["link_libraries"],
        link_deps=link_deps,
        frameworks=_extension_of(name, component, "frameworks", where),
        weak_frameworks=_extension_of(name, component, "weak_frameworks", where),
        framework_dirs=_extension_of(name, component, "framework_dirs", where),
    )


def _extension_of(name: str, component: dict, key: str, where: str) -> list[str]:
    """A gnb tool-specific extension attribute (`x_gnb_<key>`) back into the
    interface; other tools' extensions are ignored, as the spec says."""
    value = component.get(f"x_gnb_{key}")
    if value is None:
        return []
    if not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
        raise GnbError(
            f"{where}: CPS component {name!r}: 'x_gnb_{key}' is not a list of strings"
        )
    return value


def _defines_of(definitions: object) -> list[str]:
    """The `NAME`/`NAME=VALUE` names of CPS `definitions` (any config), as GN's `defines`
    takes them: bare names, never `-D` flags."""
    if not isinstance(definitions, dict):
        return []
    names = []
    for config, mapping in definitions.items():
        if isinstance(mapping, dict):
            names += [
                name if value is None else f"{name}={value}"
                for name, value in mapping.items()
            ]
    return names

