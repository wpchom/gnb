"""Parse gnb.toml (project and package recipes) and profile TOML files.

Project file (<root>/gnb.toml):

    [project]
    name = "..."
    version = "..."
    repos = ["packages/"]           # package dirs, relative to the project dir

    [deps.<pkgname>]
    version = "..."                  # spec: "", "9.6.0", "^9.6", ...
    options = {KEY = "value", ...}   # package options; ${project_dir} expands later
    configs = {defines = ["FEATURE"]} # package compile flags

    [configs]                        # project-only compile flags
    cflags = ["-O2"]

    [options]                        # project-only options
    KEY = "value"

Package recipe (<repo>/<pkg>/gnb.toml): [package] name/kind, then
[version.default] (the template) and [version."<key>"] pins. A package
may depend on other packages:

    [package]
    name = "..."
    kind = "source"

    [version.default]
    url = "..."                       # git, archive or local path
    hash = "..."                      # sha256 (archive) or rev (git)
    entry = "BUILD.gn"                # required for a source package: the build file that
                                      # builds it (BUILD.gn, CMakeLists.txt, meson.build),
                                      # ${srcdir}-relative or ${pkgdir}/... with the package;
                                      # a library package names its describing BUILD.gn

    scripts = ["${pkgdir}/tools.gni"] # GN files imported into every BUILD.gn: templates and
                                      # their scripts are the package's own business

    # what a *consumer* of the package needs (not how the package itself was built):
    # exported targets, and the flags/defines/dirs its headers and library ask of them
    [version.default.exports]
    libs = ["target", ...]            # exported targets: optional for cmake, required for meson

    [version.default.deps.<pkgname>]  # same shape as the project's [deps]
    version = "..."
    options = {KEY = "value"}
    configs = {defines = ["FEATURE"]}

Profile file (<name>.toml): [profile] holds name/toolchain/launcher; [platform] the
cross-build target; [configs]/[options]/[deps] are its top-level siblings. Compile configs are
shared defaults; top-level options apply only to the project. The name
defaults to the filename stem when omitted. No profile path loads the bundled
profiles/none.toml through the same parser.

    [profile]
    name = "size"                   # optional; default: filename stem
    toolchain = "gcc"               # builtin name, a toolchain .toml path or @package; "" = host
    launcher = "sccache"            # omitted: auto-detect; "": none; "x": x

    [platform]                       # what is built for; omitted: this host
    os = "none"                     # GN os (linux win mac android none) ...
    cpu = "arm"                     # ... and GN cpu (x86 x64 arm arm64 ...); both or neither
    triple = "thumbv7m-none-eabi"   # optional, clang-style compilers: passed as --target=

    [configs]                        # compile flags via gnb_cc_configs
    cflags = ["-Os"]

    [options]                        # project options via GN default_args
    KEY = "value" / true / false

    [deps.<pkgname>.options]         # overlay on this reachable package only
    # dependency configs and an optional version constraint are also supported
    KEY = "value" / true / false
"""

import re
import tomllib
from pathlib import Path

from .. import GnbError, utils
from . import validate
from .inputs import Dependency, Profile, Project, Recipe, RecipeVersion

GNB_TOML = "gnb.toml"
BUNDLED_PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "none.toml"
BUILTIN_TOOLCHAINS = Path(__file__).resolve().parent.parent / "toolchains"
TOOLCHAIN_FILE = "toolchain.toml"  # a package's toolchain, beside its gnb.toml
HOST_TOOLCHAIN = "host"
# toolchain spellings: `@package`, a builtin name, or a .toml path (relative or absolute)
_TOOLCHAIN_RE = rf"@{utils.PACKAGE_NAME_RE}|([./]|[A-Za-z0-9_])[A-Za-z0-9_./-]*"


def _read(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError as e:
        raise GnbError(f"{path}: file not found") from e
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise GnbError(f"{path}: {e}") from e


def _load_dependencies(path: Path, where: str, value) -> dict[str, Dependency]:
    if not isinstance(value, dict):
        raise GnbError(f"{path}: [{where}] must be a table")
    deps = {}
    for name, table in value.items():
        validate.package_name(path, name)
        dep_where = f"[{where}.{name}]"
        validate.table_fields(path, dep_where, table, {"version", "options", "configs"})
        deps[name] = Dependency(
            name=name,
            version=str(table.get("version", "")),
            options=validate.options(path, f"{dep_where}.options", table.get("options", {})),
            configs=validate.configs(path, f"{dep_where}.configs", table.get("configs", {})),
        )
    return deps


def load_project(root: Path) -> Project:
    path = root / GNB_TOML
    if not path.exists():
        return Project(
            root=root,
            name="",
            version="",
            repos=[],
            deps={},
        )

    data = _read(path)
    validate.table_fields(path, GNB_TOML, data, {"project", "deps", "configs", "options"})

    project = data.get("project", {})
    validate.table_fields(path, "[project]", project, {"name", "version", "repos"})
    if "name" not in project:
        raise GnbError(f"{path}: [project] name is required")
    validate.package_name(path, project["name"])
    repos = validate.paths(path, "[project] repos", project.get("repos", []))

    deps = _load_dependencies(path, "deps", data.get("deps", {}))

    return Project(
        root=root,
        name=project["name"],
        version=str(project.get("version", "")),
        repos=repos,
        deps=deps,
        configs=validate.configs(path, "[configs]", data.get("configs", {})),
        options=validate.options(path, "[options]", data.get("options", {})),
    )


def load_toolchain(
    path: Path, variables: dict[str, str] | None = None, base: Path | None = None
) -> dict:
    """A toolchain file: the toolchain table itself (see `validate.toolchain`), whoever wrote
    it. For the file of a package `variables` are that package's (`${srcdir}` and the like) and
    `base` is its unpacked directory; a relative `sysroot` is relative to `base`, else to the
    file."""
    table = validate.toolchain(path, path.name, _read(path))
    if variables:
        table = utils.expand_variables(table, variables)
    if table.get("sysroot"):
        table["sysroot"] = str(((base or path.parent) / table["sysroot"]).resolve())
    return table


def load_profile(path: Path | None) -> Profile:
    path = (BUNDLED_PROFILE if path is None else path).resolve()

    data = _read(path)
    # [profile] holds name/toolchain/launcher; [platform] the target; [configs]/[options]/[deps]
    # stay top-level siblings of it
    validate.table_fields(
        path,
        path.name,
        data,
        {"profile", "platform", "configs", "options", "deps"},
    )
    table = data.get("profile")
    if not isinstance(table, dict) or not table:
        raise GnbError(f"{path}: [profile] table is required")
    validate.table_fields(path, "[profile]", table, {"name", "toolchain", "launcher"})

    # name: the [profile] name field, else the filename stem
    name = str(table.get("name", "")) or path.stem
    if name != path.stem and not re.fullmatch(utils.PACKAGE_NAME_RE, name):
        raise GnbError(f"{path}: invalid profile name {name!r}")

    toolchain = str(table.get("toolchain", ""))
    if toolchain and not re.fullmatch(_TOOLCHAIN_RE, toolchain):
        raise GnbError(f"{path}: invalid toolchain {toolchain!r}")

    raw_launcher = table.get("launcher")
    if raw_launcher is None:
        launcher = None  # omitted: auto-detect (sccache, ccache)
    else:
        launcher = str(raw_launcher)  # "" disables the launcher
    if launcher and not re.fullmatch(utils.PACKAGE_NAME_RE, launcher):
        raise GnbError(f"{path}: invalid launcher {launcher!r}")

    target = validate.platform(path, data.get("platform", {}))

    configs = validate.configs(path, "[configs]", data.get("configs", {}))

    options = validate.options(path, "[options]", data.get("options", {}))

    return Profile(
        path=path,
        name=name,
        launcher=launcher,
        toolchain=toolchain,
        target=target,
        configs=configs,
        options=options,
        deps=_load_dependencies(path, "deps", data.get("deps", {})),
    )


def load_recipe(root: Path) -> Recipe:
    """Load <root>/gnb.toml: [package] name/kind plus every
    [version.<key>] table (default = fallback template, the rest pins).
    Versions are selected by the solver or `inputs.select_version`."""
    path = root / GNB_TOML
    data = _read(path)
    validate.table_fields(path, GNB_TOML, data, {"package", "version"})

    package = data.get("package", {})
    validate.table_fields(path, "[package]", package, {"name", "kind", "license"})
    if "name" not in package:
        raise GnbError(f"{path}: [package] name is required")
    name = validate.package_name(path, package["name"])
    if name != root.name:
        raise GnbError(
            f"{path}: package name {name!r} != directory name {root.name!r}"
        )
    kind = package.get("kind", "source")
    if kind not in ("source", "binary", "library"):
        raise GnbError(f"{path}: kind must be source, binary or library, got {kind!r}")

    license = package.get("license", "")
    if not isinstance(license, str):
        raise GnbError(f"{path}: [package] license must be a string")

    raw = data.get("version", {})
    if not isinstance(raw, dict):
        raise GnbError(f"{path}: [version] must be a table")
    if "default" not in raw:
        raise GnbError(f"{path}: [version.default] is required")

    versions = {}
    for key, table in raw.items():
        version_where = "version.default" if key == "default" else f'version."{key}"'
        where = f"[{version_where}]"
        validate.table_fields(
            path, where, table,
            {"url", "exports", "hash", "entry", "deps", "configs", "scripts", "platform"},
        )
        exports = (  # None: unset here, resolution falls back to default
            validate.exports(path, "exports", table["exports"]) if "exports" in table else None
        )
        deps = (
            _load_dependencies(path, f"{version_where}.deps", table["deps"])
            if "deps" in table else None
        )
        # url may be empty: a host's `platform` entry can supply it (checked at selection)
        versions[key] = RecipeVersion(
            url=str(table.get("url", "")),
            hash=str(table.get("hash", "")),
            exports=exports,
            entry=str(table.get("entry", "")),
            deps=deps,
            configs=(
                validate.configs(path, f"{where}.configs", table["configs"])
                if "configs" in table else None
            ),
            scripts=(
                validate.paths(path, f"{where}.scripts", table["scripts"])
                if "scripts" in table else None
            ),
            platform=(
                validate.version_platforms(path, f"{where}.platform", table["platform"])
                if "platform" in table else None
            ),
        )

    return Recipe(name=name, kind=kind, versions=versions, license=license)
