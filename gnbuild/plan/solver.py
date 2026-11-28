"""Solve package versions into source-free package nodes in dependency order."""

from collections import deque
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

from .. import GnbError, log, utils
from ..package import sources
from ..package.cache import Cache
from . import inputs, nodes, recipes, semver, tomlparse
from .inputs import Dependency, Profile, Project, Recipe
from .nodes import PackageNode


class LocatedRecipe(NamedTuple):
    recipe: Recipe
    directory: Path


def _dependency_order(graph):
    order, active, complete = [], [], set()

    def visit(name):
        if name in active:
            chain = " -> ".join([*active[active.index(name):], name])
            raise GnbError(f"package dependency cycle: {chain}")
        if name in complete:
            return
        active.append(name)
        for child in graph.get(name, []):
            visit(child)
        active.pop()
        complete.add(name)
        order.append(name)

    for name in sorted(graph):
        visit(name)
    return order

def _merge_configs(profile, recipe, requests, overlay):
    """A package's compile table: the profile's defaults, then the recipe's own and
    every consumer's request merged key by key (lists concatenated and deduplicated,
    the recipe's flags first), an overlay replacing a whole key (the profile's
    [packages.override.<name>] arbitrates)."""
    merged = deepcopy(recipe)
    for key in {**profile, **merged}:
        values = list(profile.get(key) or [])
        values += [item for item in merged.get(key) or [] if item not in values]
        merged[key] = values
    for configs, _ in requests:
        for key, value in configs.items():
            current = merged.setdefault(key, [])
            merged[key] = current + [item for item in value if item not in current]
    if overlay:
        merged.update(deepcopy(overlay))
    return merged


def _merge_options(name, consumers, overlay, declared, strict=False):
    """A package's options: every consumer's request agreed on one value per key.

    The recipe's declared defaults are the base (`declared`, from its
    [versions.<key>.options] tables; a key absent from it is undeclared). A declared
    boolean merges with `or` — a feature, maximized: any consumer turning it on gets
    it on, and one instance serves everyone. A list merges as a union. Any other
    value must be the same everywhere: one package, one instance, one value. An
    undeclared key follows the same rule in lenient mode (the default); in strict
    mode (the profile's [packages] strict) requesting one is an error. The overlay
    (the profile's [packages.override.<name>].options) replaces keys whole: it
    arbitrates, so no request is checked against it.

    `consumers` are (Dependency, origin, depth) as `_node` receives them; the sort
    that puts the deepest first (so a nearer consumer's value wins on ties) happens
    here, not at the caller."""
    consumers = sorted(consumers, key=lambda item: (-item[2], item[1]))
    final = overlay.options if overlay else {}
    requests = [(dep.options, origin) for dep, origin, _ in consumers]
    merged: dict = deepcopy(declared or {})
    for key in sorted({k for options, _ in requests for k in options} - final.keys()):
        if key not in (declared or {}) and strict:
            raise GnbError(
                f"package {name!r}: option {key!r} is not declared by its recipe "
                "(add it to [versions.<key>.options]); the profile's [packages] "
                "strict demands declared options"
            )
        asked = [(options[key], origin) for options, origin in requests if key in options]
        default = merged.get(key)
        if key not in (declared or {}) and default is None:
            default = asked[0][0]  # undeclared: no type to check against, first wins ties
        for value, origin in asked[1:]:
            _check_option(name, key, value, asked[0][0], origin, asked[0][1])
        if key in (declared or {}) and isinstance(declared[key], (bool, int, str)):
            # a request must match the declared type (bool is an int in Python:
            # True would equal 1)
            first_value = asked[0][0]
            if isinstance(declared[key], bool) != isinstance(first_value, bool) or (
                not isinstance(first_value, bool)
                and type(declared[key]) is not type(first_value)
            ):
                raise GnbError(
                    f"package {name!r}: option {key!r}: {first_value!r} (from "
                    f"{asked[0][1]}) does not match its recipe's declared type "
                    f"{type(declared[key]).__name__}"
                )
        value = _option_value(name, key, asked, default)
        merged[key] = value
    for key, value in final.items():
        merged[key] = deepcopy(value)
    return merged


def _check_option(name, key, value, first, origin, first_origin):
    """Refuse one key asked for two values that cannot coexist: booleans (a feature,
    maximized by `or`) and lists (a union) always can."""
    if isinstance(value, bool) and isinstance(first, bool):
        return
    if isinstance(value, list) or isinstance(first, list):
        return  # lists merge as a union
    if type(value) is not type(first):  # bool is an int in Python: True would equal 1
        raise GnbError(
            f"package {name!r}: option {key!r} conflict: {value!r} (from {origin}) "
            f"and {first!r} (from {first_origin}); the profile's "
            "[packages.override.<name>] decides one"
        )
    if value is not first and value != first:
        raise GnbError(
            f"package {name!r}: option {key!r} conflict: {value!r} (from {origin}) "
            f"and {first!r} (from {first_origin}); the profile's "
            "[packages.override.<name>] decides one"
        )


def _option_value(name, key, asked, default):
    """The value one key takes: a boolean is `or`ed (a feature, maximized), a list is
    the union, anything else is the value every request agreed on."""
    values = [value for value, _ in asked]
    if all(isinstance(value, bool) for value in values):
        # the recipe's default turns on too: a feature declared on is on
        base = bool(default) if isinstance(default, bool) else False
        return any([base, *values])
    if all(isinstance(value, list) for value in values):
        unique = list(default or []) if isinstance(default, list) else []
        for value in values:
            unique += [item for item in value if item not in unique]
        return unique
    return deepcopy(values[0])


def _describe_constraints(wanted: list[tuple[str, str]]) -> str:
    """`'^1' (from project .../gnb.toml [deps.a]), '*' (from ...)`: who asked for what."""
    return ", ".join(f"{spec!r} (from {origin})" for spec, origin in wanted)


class Solver:
    """Select one stable pin per reachable package satisfying every constraint.

    Each search branch rebuilds its closure from selected pins; dependencies
    from rejected candidates never constrain another branch.
    """

    def __init__(
        self, project: Project, profile: Profile, out: Path, cache: Cache,
        directories: list[Path], previous: dict[str, str] | None = None,
        config_overrides: dict | None = None, option_overrides: dict | None = None,
    ):
        self.project, self.profile, self.cache = project, profile, cache
        self.root, self.out = project.root.resolve(), out.resolve()
        self.directories = directories
        # package -> version the earlier plan chose, preferred while the constraints allow it
        self.previous = previous or {}
        self.located: dict[str, LocatedRecipe] = {}
        # the project node's configs/options: the profile's and gnb.toml's with the
        # overrides on top, expanded the way ProjectNode.from_inputs does
        values = {"project_dir": str(self.root), "srcdir": str(self.root),
                  "version": project.version}
        self.project_configs = utils.expand_variables(
            {**profile.configs, **project.configs, **(config_overrides or {})}, values
        )
        self.project_options = utils.expand_variables(
            {**profile.options, **project.options, **(option_overrides or {})}, values
        )

    def solve(self) -> tuple[dict[str, PackageNode], list[str]]:
        """Return the selected packages by name and their dependency-first order; the
        project itself is the last one, synthesized as the source package GN builds."""
        chosen, requests, graph, order = self._search({})
        for name in order:
            log.debug(
                f"selected {name}@{chosen[name].version}  wanted "
                f"{_describe_constraints(self._constraints(name, requests[name]))}"
            )
        depths = self._depths(graph)
        packages = {
            name: self._node(name, chosen[name], requests[name], graph[name], depths)
            for name in sorted(chosen)
        }
        order.append(self.project.name)
        packages[self.project.name] = self._project_node()
        return packages, order

    def _project_node(self) -> PackageNode:
        """The project as a package: kind "source" with the entry its [versions.default]
        names (BUILD.gn at the project root when it does not), built by GN itself into
        the output directory; no recipe, url or hash, so nothing fetches it."""
        name = self.project.name
        if name in self.located or name in self.previous:
            raise GnbError(
                f"the project name {name!r} is also a package name; rename one of them"
            )
        # what the project's [versions.default] says, with the same defaults a
        # package gets: the entry names the build file, the url a local source dir
        entry = utils.expand_variables(self.project.entry, {"srcdir": str(self.root)}) or "BUILD.gn"
        entry_path = Path(entry)
        source_root = sources.local_dir(
            utils.expand_variables(self.project.url, {"srcdir": str(self.root)}) or ".",
            self.root, self.root, name,
        )
        return PackageNode(
            recipe="",
            kind="source",
            version=self.project.version,
            url="",
            hash="",
            root=str(source_root),
            out=str(self.out),
            entry=str(entry_path if entry_path.is_absolute() else source_root / entry_path),
            exports={},
            configs=deepcopy(self.project_configs),
            options=deepcopy(self.project_options),
            deps=sorted(self.project.deps),
            scripts=[],
            license=self.project.license,
        )

    def _locate_recipe(self, name, entries) -> LocatedRecipe:
        if name not in self.located:
            path = recipes.find_recipe_dir(self.directories, name)
            if path is None:
                origins = ", ".join(origin for _, origin, _ in entries)
                raise GnbError(
                    f"package {name!r} not found in repos "
                    f"{', '.join(map(str, self.directories)) or '(none configured)'} "
                    f"(a recipe is <repo>/{name[0]}/{name}/gnb.toml); required by {origins}"
                )
            self.located[name] = LocatedRecipe(tomlparse.load_recipe(path), path)
        return self.located[name]

    def _roots(self) -> list[tuple[str, Dependency, str]]:
        """What the build asks for: the project's dependencies, and the package whose
        toolchain the profile uses."""
        roots = [
            (name, dep, f"project {self.root / tomlparse.GNB_TOML} [versions.default.deps.{name}]")
            for name, dep in sorted(self.project.deps.items())
        ]
        if self.profile.toolchain_package:
            name = self.profile.toolchain_package
            roots.append((name, Dependency(name, ""), f"profile {self.profile.path} toolchain"))
        return roots

    def _closure(self, chosen):
        queue = deque((name, dep, origin, None) for name, dep, origin in self._roots())
        requests, graph = {}, {}
        expanded = set()
        while queue:
            name, dep, origin, parent = queue.popleft()
            requests.setdefault(name, []).append((dep, origin, parent))
            if name not in chosen or name in expanded:
                continue
            expanded.add(name)
            selected = chosen[name]
            graph[name] = sorted(selected.deps or {})
            for child, req in sorted((selected.deps or {}).items()):
                origin = (
                    f"package {name}@{selected.version} "
                    f"{self.located[name].directory / tomlparse.GNB_TOML} [deps.{child}]"
                )
                queue.append((child, req, origin, name))
        return requests, graph

    def _constraints(self, name, entries) -> list[tuple[str, str]]:
        """What is asked of package `name`: (version constraint, who asked) pairs."""
        result = [(dep.version or "*", origin) for dep, origin, _ in entries]
        overlay = self.profile.overrides.get(name)
        if overlay and overlay.version:
            result.append(
                (overlay.version, f"profile {self.profile.path.resolve()} "
                 f"[packages.override.{name}]")
            )
        return result

    def _candidates(self, name, entries):
        recipe = self._locate_recipe(name, entries).recipe
        wanted = self._constraints(name, entries)
        try:
            rules = [semver.parse_constraint(spec) for spec, _ in wanted]
            keys = sorted((key for key in recipe.versions if key != "default"), reverse=True)
            matching = [key for key in keys if all(semver.satisfies(rule, key) for rule in rules)]
            matching.sort(key=semver.SortKey, reverse=True)
        except ValueError as error:
            raise GnbError(
                f"package {name!r}: {error}; wanted {_describe_constraints(wanted)}"
            ) from error
        if not matching:
            origins = _describe_constraints(wanted)
            raise GnbError(
                f"package {name!r}: no version satisfies {origins}; "
                f"available: {', '.join(sorted(recipe.versions.keys() - {'default'}))}"
            )
        return matching

    def _search(self, chosen):
        requests, graph = self._closure(chosen)
        for name in sorted(requests):
            if name not in chosen:
                continue
            if chosen[name].version not in self._candidates(name, requests[name]):
                raise GnbError(
                    f"package {name!r}: selected version {chosen[name].version!r} does not "
                    f"satisfy {_describe_constraints(self._constraints(name, requests[name]))}"
                )
        try:
            order = _dependency_order(graph)
        except GnbError as error:
            origins = ", ".join(
                f"{name}@{chosen[name].version} "
                f"({self.located[name].directory / tomlparse.GNB_TOML})"
                for name in sorted(graph)
            )
            raise GnbError(f"{error}; selected recipes: {origins}") from error
        unresolved = sorted(requests.keys() - chosen.keys())
        if not unresolved:
            return chosen, requests, graph, order
        name = unresolved[0]
        recipe = self._locate_recipe(name, requests[name]).recipe
        last_error = None
        for key in self._preferred(name, self._candidates(name, requests[name])):
            try:
                pinned = inputs.pin_version(recipe, key, self.profile.target)
                return self._search({**chosen, name: pinned})
            except GnbError as error:
                log.debug(f"{name}@{key} rejected: {error}")
                last_error = error
        raise last_error

    def _preferred(self, name, candidates):
        """The candidates with the version of the earlier plan first; one that no longer
        satisfies the constraints is not among them, and the newest one wins."""
        kept = self.previous.get(name)
        if kept not in candidates:
            return candidates
        log.debug(f"{name}@{kept} tried first, the version of the earlier plan")
        return [kept, *(key for key in candidates if key != kept)]

    def _depths(self, graph):
        """Distance of each package from the project (direct dependencies are 0)."""
        depths = {}
        queue = deque((name, 0) for name, _, _ in self._roots())
        while queue:
            name, depth = queue.popleft()
            if name in depths and depths[name] <= depth:
                continue
            depths[name] = depth
            queue.extend((child, depth + 1) for child in graph[name])
        return depths

    def _node(self, name, selected, entries, deps, depths) -> PackageNode:
        recipe, directory = self.located[name]
        overlay = self.profile.overrides.get(name)
        consumers = sorted(
            ((dep, origin, 0 if parent is None else depths[parent] + 1)
             for dep, origin, parent in entries),
            key=lambda item: (-item[2], item[1]),
        )
        configs = _merge_configs(
            self.profile.configs, selected.configs or {},
            [(dep.configs, origin) for dep, _, origin in consumers],
            overlay.configs if overlay else None,
        )
        options = _merge_options(
            name, consumers, overlay, selected.options,
            strict=self.profile.strict_options,
        )
        values = {
            "project_dir": str(self.root), "pkgdir": str(directory),
            "srcdir": str(self.cache.package_dir(name, selected.version)),
            "version": selected.version,
        }
        url = utils.expand_variables(selected.url, values)
        source_root = sources.local_dir(url, directory, Path(values["srcdir"]), name)
        values["srcdir"] = str(source_root)
        url = utils.expand_variables(selected.url, values)
        entry = ""  # a binary package has none: nothing builds or describes it here
        if selected.entry:
            path = Path(utils.expand_variables(selected.entry, values))
            entry = str((path if path.is_absolute() else source_root / path).resolve())
        scripts = [
            str((directory / utils.expand_variables(item, values)).resolve())
            for item in selected.scripts or []
        ]
        return PackageNode(
            recipe=str(directory / tomlparse.GNB_TOML),
            kind=recipe.kind,
            license=recipe.license,
            version=selected.version,
            url=url,
            hash=selected.hash,
            root=str(source_root),
            out=str(self.out / "packages" / name / "build"),
            entry=entry,
            exports=deepcopy(selected.exports if selected.exports is not None else {}),
            configs=utils.expand_variables(configs, values),
            options=utils.expand_variables(options, values),
            deps=deps,
            scripts=scripts,
        )
