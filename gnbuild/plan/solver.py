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


def _merge_options(name, consumers, overlay):
    final = overlay.options if overlay else {}
    keys = {key for dep, _, _ in consumers for key in dep.options}
    for key in sorted(keys - final.keys()):
        values = [(dep.options[key], origin, depth)
                  for dep, origin, depth in consumers if key in dep.options]
        nearest = min(depth for _, _, depth in values)
        peers = [(value, origin) for value, origin, depth in values if depth == nearest]
        first = peers[0][0]
        if not all(isinstance(value, list) for value, _ in peers) and any(
            type(value) is not type(first) or value != first for value, _ in peers
        ):
            origins = ", ".join(f"{value!r} (from {origin})" for value, origin in peers)
            raise GnbError(f"package {name!r}: option {key!r} conflict: {origins}")
    merged: dict = {}
    for options in [*(dep.options for dep, _, _ in consumers), final]:
        for key, value in options.items():
            if isinstance(value, list) and isinstance(merged.get(key), list):
                unique = []
                for item in [*value, *merged[key]]:
                    if item not in unique:
                        unique.append(item)
                merged[key] = unique
            else:
                merged[key] = deepcopy(value)
    return merged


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
        """The project as a package: kind "source" with a BUILD.gn entry, built by GN itself
        into the output directory; no recipe, url or hash, so nothing fetches it."""
        name = self.project.name
        if name in self.located or name in self.previous:
            raise GnbError(
                f"the project name {name!r} is also a package name; rename one of them"
            )
        return PackageNode(
            recipe="",
            kind="source",
            version=self.project.version,
            url="",
            hash="",
            root=str(self.root),
            out=str(self.out),
            entry=str(self.root / "BUILD.gn"),
            exports={},
            configs=deepcopy(self.project_configs),
            options=deepcopy(self.project_options),
            deps=sorted(self.project.deps),
            scripts=[],
            license="",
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
            (name, dep, f"project {self.root / tomlparse.GNB_TOML} [deps.{name}]")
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
        overlay = self.profile.deps.get(name)
        if overlay and overlay.version:
            result.append(
                (overlay.version, f"profile {self.profile.path.resolve()} [deps.{name}]")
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
        overlay = self.profile.deps.get(name)
        consumers = sorted(
            ((dep, origin, 0 if parent is None else depths[parent] + 1)
             for dep, origin, parent in entries),
            key=lambda item: (-item[2], item[1]),
        )
        configs = deepcopy(self.profile.configs)
        configs.update(deepcopy(selected.configs or {}))
        for dep, _, _ in consumers:
            configs.update(deepcopy(dep.configs))
        if overlay:
            configs.update(deepcopy(overlay.configs))
        options = _merge_options(name, consumers, overlay)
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
