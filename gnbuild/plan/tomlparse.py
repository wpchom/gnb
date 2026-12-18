"""Parse gnb.toml (one grammar, top-level identity keys) and profiles.

A gnb.toml is the same file for a project and for a package recipe, and the
parser does not know which one it reads: `load_package` takes the top-level
identity keys plus the [versions.<key>] tables, and the consumers decide what
the fields mean (`load_recipe` checks the directory-name rule, `load_project`
checks the one-version rule and reads the project's own table).

Identity keys (all optional except name):

    name = "..."                      # required; a package name
    kind = "source"                   # or "binary" (tools), "library" (prebuilt)
    version = "..."                   # a project's one version; a package's default
                                      # pin, "" meaning newest stable
    description = "..."               # recorded, not interpreted
    license = "..."
    repos = ["packages/"]             # recipe dirs, relative to the project dir;
                                      # a recipe may write it, and it is ignored
    cache = ".gnb"                    # package cache, relative to the project dir (~/.gnb when
                                      # omitted); a recipe may write it, and it is ignored

Version tables: "default" is the fallback template, every other key a pin

    [versions.default]
    url = "..."                       # git, archive or local path (default ".")
    hash = "..."                      # sha256 (archive) or rev (git)
    entry = "BUILD.gn"                # required for a source package: the build file that
                                      # builds it (BUILD.gn, CMakeLists.txt, meson.build),
                                      # ${srcdir}-relative or ${pkgdir}/... with the package;
                                      # a library package names no entry

    scripts = ["${pkgdir}/tools.gni"] # GN files imported into every BUILD.gn: templates and
                                      # their scripts are the package's own business

    # what a *consumer* of the package needs (not how the package itself was built):
    # exported targets, and the flags/defines/dirs its headers and library ask of them
    [versions.default.exports]
    libs = ["target", ...]            # exported targets: optional for cmake, required for meson

    [versions.default.deps.<pkgname>] # a package this one uses (a project's deps too)
    version = "..."                   # spec: "", "9.6.0", "^9.6", ...
    options = {KEY = "value", ...}    # package options; ${project_dir} expands later
    configs = {defines = ["FEATURE"]} # package compile flags
    platform = "linux"              # only for some targets: <os> or <os>-<cpu>, or a list of them

    [versions.default.configs]         # the package's own compile flags
    cflags = ["-O2"]

    [versions.default.options]         # declared option surface: key -> default
    KEY = "value"

    [versions."1.2.0"]                 # a pin, merged over default field by field
    hash = "..."

A project differs only in what its fields mean: it is the last package on the
tree, implicitly kind "source", built by GN itself, its source the project
directory (url defaults to "."), its entry the root BUILD.gn. Its one check is
the consumer's: [versions."x"] other than "default" is an error, the version
lives in the top-level `version` key.


Profile file (<name>.toml): [profile] holds name/toolchain/launcher; [platform] the
cross-build target; [configs]/[options]/[packages] are its top-level siblings. Compile
configs are shared defaults; top-level options apply only to the project; [packages]
holds the tree's policies and the arbiter. The name defaults to the filename stem when
omitted. No profile path loads the bundled profiles/none.toml through the same parser.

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

    [packages]                       # the package tree's policies
    strict = false                   # true: options must be declared by the recipe

    [packages.override.<pkgname>.options]   # the arbiter, on this reachable package only
    # dependency configs and an optional version constraint are also supported
    KEY = "value" / true / false
"""

import re
import tomllib
from pathlib import Path

from .. import GnbError, resources, utils
from . import validate
from .inputs import Dependency, Profile, Project, Recipe, RecipeVersion
from .toolchain import Toolchain

GNB_TOML = "gnb.toml"
TOOLCHAIN_FILE = "toolchain.toml"  # a package's toolchain, beside its gnb.toml
HOST_TOOLCHAIN = "host"
# toolchain spellings: `@package`, a builtin name, or a .toml path (relative or absolute)
_TOOLCHAIN_RE = re.compile(rf"@{utils.PACKAGE_NAME_RE.pattern}|([./]|[A-Za-z0-9_])[A-Za-z0-9_./-]*")


def _read(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError as e:
        raise GnbError(f"{path}: file not found") from e
    except OSError as e:  # unreadable, a directory, a bad link: never a traceback
        raise GnbError(f"{path}: {e.strerror or e}") from e
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise GnbError(f"{path}: {e}") from e


def _load_dependencies(path: Path, where: str, value) -> dict[str, Dependency]:
    if not isinstance(value, dict):
        raise GnbError(f"{path}: [{where}] must be a table")
    deps = {}
    for name, table in value.items():
        validate.package_name(path, name)
        dep_where = f"[{where}.{name}]"
        # `platform` filters a dependency by target; an override is found by name, so it has none
        allowed = {"version", "options", "configs"} | (
            set() if where == "packages.override" else {"platform"}
        )
        validate.table_fields(path, dep_where, table, allowed)
        deps[name] = Dependency(
            name=name,
            version=str(table.get("version", "")),
            options=validate.options(path, f"{dep_where}.options", table.get("options", {})),
            configs=validate.configs(path, f"{dep_where}.configs", table.get("configs", {})),
            platforms=validate.dependency_platforms(path, dep_where, table.get("platform")),
        )
    return deps


def load_package(root: Path) -> Recipe:
    """Load <root>/gnb.toml: the top-level identity keys plus every [versions.<key>]
    table ("default" = fallback template, the rest pins). One grammar for a project
    and a package recipe alike; the consumers decide what the fields mean."""
    path = root / GNB_TOML
    data = _read(path)

    if "version" in data and not isinstance(data["version"], str):
        raise GnbError(
            f"{path}: version is the package's version string, not a table; "
            'the version tables are [versions.<key>] ("default" plus one per pin)'
        )
    validate.table_fields(
        path, GNB_TOML, data,
        {"name", "kind", "version", "description", "license", "repos", "versions", "cache"},
    )

    if "name" not in data:
        raise GnbError(f"{path}: name is required")
    name = validate.package_name(path, data["name"])
    kind = data.get("kind", "source")
    if kind not in ("source", "binary", "library"):
        raise GnbError(f"{path}: kind must be source, binary or library, got {kind!r}")
    for key in ("version", "description", "license"):
        if not isinstance(data.get(key, ""), str):
            raise GnbError(f"{path}: {key} must be a string")
    repos = validate.paths(path, "repos", data.get("repos", []))
    cache = data.get("cache")
    if cache is not None and (not isinstance(cache, str) or not cache):
        raise GnbError(f"{path}: cache must be a path")

    raw = data.get("versions", {})
    if not isinstance(raw, dict):
        raise GnbError(f"{path}: [versions] must be a table")
    if "default" not in raw:
        raise GnbError(f"{path}: [versions.default] is required")
    versions = {
        key: _load_version(path, key, table)
        for key, table in raw.items()
    }
    return Recipe(
        name=name, kind=kind, versions=versions,
        version=data.get("version", ""), repos=repos,
        description=data.get("description", ""), license=data.get("license", ""),
        cache=cache,
    )


def _load_version(path: Path, key: str, table: dict) -> RecipeVersion:
    """One [versions.<key>] table; fields left unset here fall back to `default`
    at selection time."""
    version_where = "versions.default" if key == "default" else f'versions."{key}"'
    where = f"[{version_where}]"
    validate.table_fields(
        path, where, table,
        {"url", "exports", "hash", "entry", "deps", "configs", "options", "scripts",
         "platform"},
    )
    return RecipeVersion(
        url=str(table.get("url", "")),
        hash=str(table.get("hash", "")),
        # None: unset here, resolution falls back to default
        exports=(
            validate.exports(path, "exports", table["exports"]) if "exports" in table else None
        ),
        deps=(
            _load_dependencies(path, f"{version_where}.deps", table["deps"])
            if "deps" in table else None
        ),
        # url may be empty: a host's `platform` entry can supply it (checked at selection)
        entry=str(table.get("entry", "")),
        configs=(
            validate.configs(path, f"{where}.configs", table["configs"])
            if "configs" in table else None
        ),
        options=(
            validate.declared_options(path, f"{where}.options", table["options"])
            if "options" in table else None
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


def load_recipe(root: Path) -> Recipe:
    """A package recipe: `load_package` plus the recipe-side rule that the package
    name is the directory name (its `repos`, if written, is ignored)."""
    recipe = load_package(root)
    if recipe.name != root.name:
        raise GnbError(
            f"{root / GNB_TOML}: package name {recipe.name!r} != directory name {root.name!r}"
        )
    return recipe


def load_project(root: Path) -> Project:
    """The project's gnb.toml as a `Project`: `load_package` plus the project-side
    rules — one version ([versions."x"] other than "default" is an error), kind
    "source", repos defaulting to ["packages"] — the project's deps/configs/options
    read from its [versions.default] table."""
    path = root / GNB_TOML
    if not path.exists():
        # a project without a gnb.toml still has a name (its directory's, or the neutral
        # "project" when the directory name is not a package name) and the default repos
        name = root.name if utils.PACKAGE_NAME_RE.fullmatch(root.name or "") else "project"
        return Project(root=root, name=name, version="", repos=["packages"], deps={})
    recipe = load_package(root)
    if recipe.kind != "source":
        raise GnbError(f"{path}: a project is built by GN itself; kind must be source")
    pins = sorted(recipe.versions.keys() - {"default"})
    if pins:
        listed = ", ".join(f'[versions."{key}"]' for key in pins)
        raise GnbError(
            f"{path}: a project has one version, the top-level `version` key "
            f"(unexpected {listed})"
        )
    default = recipe.versions["default"]
    return Project(
        root=root,
        name=recipe.name,
        version=recipe.version,
        repos=recipe.repos or ["packages"],
        deps=default.deps or {},
        configs=default.configs or {},
        options=default.options or {},
        description=recipe.description,
        license=recipe.license,
        url=default.url,
        entry=default.entry,
        cache=recipe.cache,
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
    if table.get("style") and not Toolchain.builtin_style_of(table["style"]):
        table["style"] = str(((base or path.parent) / table["style"]).resolve())
    return table


def load_profile(path: Path | None) -> Profile:
    path = (resources.bundled_profile() if path is None else path).resolve()

    data = _read(path)
    # [profile] holds name/toolchain/launcher; [platform] the target; [configs]/[options]
    # stay top-level siblings of it; [packages] holds the package-tree policy (strict)
    # and the per-package arbitration tables ([packages.override.<name>])
    validate.table_fields(
        path,
        path.name,
        data,
        {"profile", "platform", "configs", "options", "packages"},
    )
    table = data.get("profile")
    if not isinstance(table, dict) or not table:
        raise GnbError(f"{path}: [profile] table is required")
    validate.table_fields(path, "[profile]", table, {"name", "toolchain", "launcher"})

    # name: the [profile] name field, else the filename stem
    name = str(table.get("name", "")) or path.stem
    if name != path.stem and not utils.PACKAGE_NAME_RE.fullmatch(name):
        raise GnbError(f"{path}: invalid profile name {name!r}")

    toolchain = str(table.get("toolchain", ""))
    if toolchain and not _TOOLCHAIN_RE.fullmatch(toolchain):
        raise GnbError(f"{path}: invalid toolchain {toolchain!r}")

    raw_launcher = table.get("launcher")
    if raw_launcher is None:
        launcher = None  # omitted: auto-detect (sccache, ccache)
    else:
        launcher = str(raw_launcher)  # "" disables the launcher
    if launcher and not utils.PACKAGE_NAME_RE.fullmatch(launcher):
        raise GnbError(f"{path}: invalid launcher {launcher!r}")

    target = validate.platform(path, data.get("platform", {}))
    configs = validate.configs(path, "[configs]", data.get("configs", {}))
    options = validate.options(path, "[options]", data.get("options", {}))
    packages = data.get("packages", {})
    validate.table_fields(path, "[packages]", packages, {"strict", "override"})
    strict = packages.get("strict", False)
    if not isinstance(strict, bool):
        raise GnbError(f"{path}: [packages] strict must be a boolean")
    overrides = _load_dependencies(
        path, "packages.override", packages.get("override", {})
    )

    return Profile(
        path=path,
        name=name,
        launcher=launcher,
        toolchain=toolchain,
        target=target,
        configs=configs,
        options=options,
        strict_options=strict,
        overrides=overrides,
    )


