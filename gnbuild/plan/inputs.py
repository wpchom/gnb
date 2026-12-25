"""Typed inputs read from gnb.toml, profile and recipe files, and version selection.

A recipe (`Recipe`) is a package definition: its `[versions.<key>]` tables become
`RecipeVersion`s. It is not a plan node (`nodes.PackageNode`), which is one chosen
version inside a build plan.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from .. import GnbError
from . import semver, target
from .target import Target


@dataclass(frozen=True)
class Dependency:
    name: str
    version: str  # spec: "", "9.6.0", "^9.6", ...
    options: dict = field(default_factory=dict)  # gn or cmake -D options
    configs: dict = field(default_factory=dict)  # package compile flags
    # the targets the dependency is for (`<os>` or `<os>-<cpu>`): none, every one
    platforms: tuple[str, ...] = ()

    def skipped_for(self, target_key: str | None) -> bool:
        """Whether the dependency names platforms but `target_key` is unknown, so nothing
        can tell which of them it is for."""
        return bool(self.platforms) and target_key is None

    def applies_to(self, target_key: str | None) -> bool:
        """Whether the dependency is for what the profile builds for (`<os>-<cpu>`;
        None when the host is not recognised, which is an error when the dependency is
        platform-scoped: dropping it silently would leave the build wrong)."""
        if self.skipped_for(target_key):
            raise GnbError(
                f"dependency {self.name!r} is for {', '.join(self.platforms)} and this "
                "host's os/cpu is not recognised; set the profile's [platform]"
            )
        return not self.platforms or target_key in self.platforms or any(
            target_key is not None and target_key.startswith(f"{os_name}-")
            for os_name in self.platforms if "-" not in os_name
        )

@dataclass(frozen=True)
class Project:
    root: Path
    name: str
    version: str
    repos: list[str]
    deps: dict[str, Dependency]
    configs: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)
    description: str = ""  # the project's own words, recorded (not interpreted)
    license: str = ""
    url: str = ""  # [versions.default] url: "" means the project directory itself
    entry: str = ""  # [versions.default] entry: "" means BUILD.gn at the project root
    cache: str | None = None  # the top-level `cache` path as written; None: ~/.gnb

    def cache_root(self) -> Path:
        """The directory `cache` names, resolved against the project directory; `~/.gnb`
        when the gnb.toml says nothing."""
        if self.cache is None:
            return Path.home() / ".gnb"
        return (self.root / self.cache).expanduser().resolve()


@dataclass(frozen=True)
class Profile:
    path: Path  # actual profile file, including the bundled default
    name: str
    launcher: str | None  # None: auto-detect; "": none; "cmd": use cmd
    toolchain: str  # builtin name, toml path or "@package"; "" = the builtin host toolchain
    target: Target  # what it builds for; all "" = this host
    configs: dict  # cflags, defines, include_dirs, ...
    options: dict  # cmake -D options / gn --args=  (the project's own)
    strict_options: bool = False  # [packages] strict: an undeclared option key is an error
    overrides: dict[str, Dependency] = field(default_factory=dict)  # [packages.override.<name>]

    @property
    def toolchain_package(self) -> str:
        """The package whose `toolchain.toml` the profile uses (`toolchain = "@name"`), or ""."""
        return self.toolchain[1:] if self.toolchain.startswith("@") else ""


@dataclass(frozen=True)
class RecipeVersion:
    """One [versions.<key>] table, including package configs. "default"
    is the fallback template; a concrete version overlays it field by field."""

    version: str = ""  # the resolved key (empty on raw package tables)
    url: str = ""
    hash: str = ""
    entry: str = ""  # the build file: bare path defaults to ${srcdir}, ${pkgdir}/... ships
    # with the package; required for source (any build file) and library (a BUILD.gn)
    exports: list | dict | None = None  # list: GN targets; dict: interface
    deps: dict[str, Dependency] | None = None  # other packages this needs
    configs: dict | None = None
    options: dict | None = None  # declared option surface: key -> default (TOML type is the type)
    scripts: list[str] | None = None  # GN files the package ships; imported into every BUILD.gn
    # "<os>-<cpu>" -> {"url", "hash"} that replace the above
    platform: dict | None = None


@dataclass(frozen=True)
class Recipe:
    name: str
    kind: str  # "source" | "binary" | "library"
    versions: dict[str, RecipeVersion]  # "default" = fallback, pins = keys
    license: str = ""  # what the package is distributed under, as the recipe words it
    description: str = ""  # free text; recorded, not interpreted
    version: str = ""  # the top-level version key: a project's one, a package's default pin
    repos: list[str] = field(default_factory=list)  # a project's recipe repositories (a
    # recipe's parses but is ignored)
    cache: str | None = None  # a project's top-level `cache` path; a recipe's is ignored too


def select_version(
    recipe: Recipe, spec: str, profile_target: Target = Target()
) -> RecipeVersion:
    """Select the version satisfying `spec` ("" = a plain dependency: the recipe's top-level
    `version` pin when it names one, else the newest) and overlay its recipe pin."""
    keys = [key for key in recipe.versions if key != "default"]
    if spec == "" and recipe.version:
        if recipe.version not in keys:
            raise GnbError(
                f"{recipe.name}: default version pin {recipe.version!r} is not one of "
                f"{', '.join(sorted(keys)) or 'its versions'}"
            )
        key = recipe.version
    else:
        try:
            key = semver.highest_satisfying(spec or "*", keys)
        except ValueError as e:
            raise GnbError(f"{recipe.name}: {e}") from e
    return pin_version(recipe, key, profile_target)


def pin_version(
    recipe: Recipe, key: str, profile_target: Target = Target()
) -> RecipeVersion:
    """Overlay a selected key without reselecting equivalent semantic versions.

    Configs/exports tables merge by key; dependency tables merge by
    recipe name. Returned mutable values do not alias the raw recipe. The `platform` entry
    applies by the host, or for a library by what `profile_target` builds for.
    """
    if key == "default" or key not in recipe.versions:
        raise GnbError(f"{recipe.name}: unknown version pin {key!r}")
    if "default" not in recipe.versions:
        raise GnbError(f"{recipe.name}: [versions.default] is required")
    base, selected = recipe.versions["default"], recipe.versions[key]
    exports = selected.exports if selected.exports is not None else base.exports
    if isinstance(base.exports, dict) and isinstance(exports, dict):
        exports = {**base.exports, **exports}
    url, digest = selected.url or base.url, selected.hash or base.hash
    platforms = {**(base.platform or {}), **(selected.platform or {})}
    if platforms:
        chosen = _platform_entry(recipe, key, platforms, profile_target)
        url, digest = chosen.get("url") or url, chosen.get("hash") or digest
        if "exports" in chosen:  # a per-target SDK: the files of this one
            per_target = chosen["exports"]
            exports = {**exports, **per_target} if isinstance(exports, dict) else per_target
    if not url:
        raise GnbError(f"{recipe.name}: version {key!r} has no url")
    entry = selected.entry or base.entry
    if recipe.kind == "library" and entry:
        # a library is described by its recipe; nothing is built, so nothing names an entry
        raise GnbError(
            f"{recipe.name}: version {key!r}: a library package names no entry "
            f"(got {Path(entry).name!r}); its exports say what the files are"
        )
    if recipe.kind == "source" and not entry:
        # the entry names what builds the package; the backend is not guessed
        raise GnbError(
            f"{recipe.name}: version {key!r} has no entry; a source package names its "
            "build file (BUILD.gn, CMakeLists.txt or meson.build)"
        )
    return RecipeVersion(
        version=key,
        url=url.replace("${version}", key),
        hash=digest,
        exports=deepcopy(exports),
        entry=entry,
        deps=deepcopy({**(base.deps or {}), **(selected.deps or {})}),
        configs=deepcopy({**(base.configs or {}), **(selected.configs or {})}),
        options=deepcopy({**(base.options or {}), **(selected.options or {})}),
        scripts=list(selected.scripts if selected.scripts is not None else base.scripts or []),
    )


def _platform_entry(recipe: Recipe, key: str, platforms: dict, profile_target: Target) -> dict:
    """The `platform` entry for what the package is for: the machine gnb runs on (tools ship
    per host), or what the profile builds for (a library is linked into that); a GnbError
    when there is none."""
    library = recipe.kind == "library"
    wanted = profile_target.key() if library else target.host_key()
    if wanted not in platforms:
        what = "the target" if library else "this host"
        raise GnbError(
            f"{recipe.name}@{key}: no platform entry for {what} ({wanted or 'unrecognised'}); "
            f"the recipe has {', '.join(sorted(platforms))}"
        )
    return platforms[wanted]
