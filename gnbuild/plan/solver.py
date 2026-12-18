"""Solve package versions into source-free package nodes in dependency order."""

from collections import deque
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

from .. import GnbError, log, utils
from ..package import sources
from ..package.cache import Cache
from . import inputs, recipes, semver, tomlparse
from .inputs import Dependency, Profile, Project, Recipe
from .nodes import PackageNode


class LocatedRecipe(NamedTuple):
    recipe: Recipe
    directory: Path


def _dependency_order(graph):
    """Dependency-first order of the names in `graph`; a cycle is a package dependency
    error."""
    try:
        return utils.dependency_order(sorted(graph), lambda name: graph.get(name, []))
    except ValueError as error:
        raise GnbError(f"package dependency cycle: {error}") from error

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


def _declared_type_matches(declared, value) -> bool:
    """Whether one requested value has the type of its declared recipe default."""
    if isinstance(declared, bool):
        return isinstance(value, bool)
    if isinstance(declared, list):
        if not isinstance(value, list):
            return False
        if declared:
            return all(
                any(_declared_type_matches(template, item) for template in declared)
                for item in value
            )
        return all(isinstance(item, (str, bool, int)) for item in value)
    return type(declared) is type(value)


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
        if key in (declared or {}):
            declared_value = declared[key]
            for value, origin in asked:
                if not _declared_type_matches(declared_value, value):
                    raise GnbError(
                        f"package {name!r}: option {key!r}: {value!r} (from {origin}) "
                        f"does not match its recipe's declared type "
                        f"{type(declared_value).__name__}"
                    )
        value = _option_value(name, key, asked, default)
        merged[key] = value
    for key, value in final.items():
        merged[key] = deepcopy(value)
    return merged


def _check_option(name, key, value, first, origin, first_origin):
    """Refuse one key asked for two values that cannot coexist: booleans (a feature,
    maximized by `or`) and two lists (a union) always can."""
    if isinstance(value, bool) and isinstance(first, bool):
        return
    if isinstance(value, list) and isinstance(first, list):
        return  # lists merge as a union
    same_kind = type(value) is type(first)  # bool is an int in Python: True would equal 1
    if not same_kind or value != first:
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
        self, project: Project, profile: Profile, outdir: Path, cache: Cache,
        directories: list[Path], previous: dict[str, str] | None = None,
        config_overrides: dict | None = None, option_overrides: dict | None = None,
    ):
        self.project, self.profile, self.cache = project, profile, cache
        self.root, self.outdir = project.root.resolve(), outdir.resolve()
        self.directories = directories
        # package -> version the earlier plan chose, preferred while the constraints allow it
        self.previous = previous or {}
        self.located: dict[str, LocatedRecipe] = {}
        # (name, version key) -> why `pin_version` refuses that key; asked once
        self._refused: dict[tuple[str, str], GnbError] = {}
        # (name, version key) -> the pinned RecipeVersion, so one pin is built once
        self._pinned: dict[tuple[str, str], object] = {}
        # (name, constraint specs) -> candidate keys: a recipe's versions do not change
        # during one solve, so each constraint set is asked once
        self._candidates_cache: dict[tuple[str, tuple[str, ...]], list[str]] = {}
        # package -> (the selected recipe object, its dependency requests): a package's own
        # table is read once, however many search branches reach it
        self._children_cache: dict[str, tuple] = {}
        # the project node's configs/options: the profile's shared configs, then the
        # project's own, then the overrides (which replace a key whole), expanded the
        # way ProjectNode.from_inputs does
        values = {"project_dir": utils.posix(self.root), "srcdir": utils.posix(self.root),
                  "version": project.version}
        configs = _merge_configs(profile.configs, project.configs, [], config_overrides)
        options = {**profile.options, **project.options, **(option_overrides or {})}
        self.project_configs = utils.expand_variables(configs, values)
        self.project_options = utils.expand_variables(options, values)

    def solve(self) -> tuple[dict[str, PackageNode], list[str]]:
        """Return the selected packages by name and their dependency-first order; the
        project itself is the last one, synthesized as the source package GN builds."""
        chosen, requests, graph, order = self._search()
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
        values = {"srcdir": utils.posix(self.root)}
        entry = utils.expand_variables(self.project.entry, values) or "BUILD.gn"
        entry_path = Path(entry)
        source_root = sources.local_dir(
            utils.expand_variables(self.project.url, values) or ".",
            self.root, self.root, name,
        )
        return PackageNode(
            recipe="",
            kind="source",
            version=self.project.version,
            url="",
            hash="",
            root=str(source_root),
            builddir=str(self.outdir),
            entry=str(entry_path if entry_path.is_absolute() else source_root / entry_path),
            exports={},
            configs=deepcopy(self.project_configs),
            options=deepcopy(self.project_options),
            deps=sorted(name for name, dep in self.project.deps.items() if dep.applies_to(self.profile.target.key())),
            scripts=[],
            license=self.project.license,
            description=self.project.description,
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
        wanted = self.profile.target.key()
        roots = [
            (name, dep, f"project {self.root / tomlparse.GNB_TOML} [versions.default.deps.{name}]")
            for name, dep in sorted(self.project.deps.items())
            if dep.applies_to(wanted)
        ]
        if self.profile.toolchain_package:
            name = self.profile.toolchain_package
            roots.append((name, Dependency(name, ""), f"profile {self.profile.path} toolchain"))
        return roots

    def _closure(self, chosen):
        """The requests every reachable package receives (who asked, with what constraint)
        and the dependency graph of the selected ones."""
        queue = deque((name, dep, origin, None) for name, dep, origin in self._roots())
        requests, graph = {}, {}
        expanded = set()
        while queue:
            name, dep, origin, parent = queue.popleft()
            requests.setdefault(name, []).append((dep, origin, parent))
            if name not in chosen or name in expanded:
                continue
            expanded.add(name)
            children = self._children(name, chosen[name])
            graph[name] = sorted(children)
            queue.extend(children.values())
        return requests, graph

    def _children(self, name, selected):
        """{child: (child, request, origin, name)} for one selected package: its own table,
        read once (the selected recipe object identifies the cache entry)."""
        cached = self._children_cache.get(name)
        if cached is None or cached[0] is not selected:
            prefix = (
                f"package {name}@{selected.version} "
                f"{self.located[name].directory / tomlparse.GNB_TOML} [deps."
            )
            children = {
                child: (child, request, f"{prefix}{child}]", name)
                for child, request in sorted((selected.deps or {}).items())
                if request.applies_to(self.profile.target.key())
            }
            cached = self._children_cache[name] = (selected, children)
        return cached[1]

    def _constraints(self, name, entries) -> list[tuple[str, str]]:
        """What is asked of package `name`: (version constraint, who asked) pairs; an
        unspecified constraint is `""`."""
        result = [(dep.version, origin) for dep, origin, _ in entries]
        overlay = self.profile.overrides.get(name)
        if overlay and overlay.version:
            result.append(
                (overlay.version, f"profile {self.profile.path.resolve()} "
                 f"[packages.override.{name}]")
            )
        return result

    def _candidates(self, name, entries):
        """The versions satisfying every request; asked once per constraint set, which the
        search revisits on every branch that reaches the same package."""
        wanted = self._constraints(name, entries)
        cache_key = (name, tuple(spec for spec, _ in wanted))
        cached = self._candidates_cache.get(cache_key)
        if cached is not None:
            return cached
        recipe = self._locate_recipe(name, entries).recipe
        # a recipe's top-level `version` is the pin a plain dependency ("" spec) selects
        plain = all(spec == "" for spec, _ in wanted)
        try:
            rules = [semver.parse_constraint(spec or "*") for spec, _ in wanted]
            matching = sorted(
                (
                    key
                    for key in recipe.versions
                    if key != "default" and all(semver.satisfies(rule, key) for rule in rules)
                ),
                key=semver.SortKey,
                reverse=True,
            )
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
        if plain and recipe.version:
            if recipe.version in matching:
                matching = [recipe.version, *(key for key in matching if key != recipe.version)]
            else:
                raise GnbError(
                    f"package {name!r}: default version pin {recipe.version!r} does not "
                    f"satisfy {_describe_constraints(wanted)}"
                )
        self._candidates_cache[cache_key] = matching
        return matching

    def _search(self):
        """Depth-first over the pins, on an explicit stack: a path that fails (a rejected
        candidate, a cycle, a broken constraint) pops back to the nearest package with a
        candidate left, so a deep chain never exhausts the interpreter's recursion."""
        chosen: dict = {}
        # one per pinned package: [name, its remaining candidates, recipe, the pin, last error]
        frames: list[list] = []
        pending = None  # why the deepest path died; None: it is alive
        while True:
            if pending is None:
                try:
                    step, solution = self._inspect(chosen)
                except GnbError as error:
                    pending = error
                else:
                    if solution is not None:
                        return solution
                    frames.append([step[0], iter(step[1]), step[2], None, None])
                    if self._pin(chosen, frames[-1]):
                        continue
                    pending = frames[-1][4]
            while frames:  # the path died: next candidate of the deepest choice
                frame = frames[-1]
                if frame[3] is not None:  # it had pinned one, and it led nowhere
                    log.debug(f"{frame[0]}@{frame[3]} rejected: {pending}")
                    chosen.pop(frame[0])
                if self._pin(chosen, frame):
                    pending = None
                    break
                frames.pop()  # out of candidates: the failure below it stands
            if pending is not None:
                raise pending

    def _inspect(self, chosen):
        """The finished `(chosen, requests, graph, order)`, or the next package to pin
        `(name, its candidates, its recipe)`; raises when this partial choice is dead."""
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
            return None, (chosen, requests, graph, order)
        name = unresolved[0]
        recipe = self._locate_recipe(name, requests[name]).recipe
        return (name, self._preferred(name, self._candidates(name, requests[name])), recipe), None

    def _pin(self, chosen, frame) -> bool:
        """Pin `frame`'s next candidate into `chosen`; False when it has none left (the why of
        the last pin that was refused is kept on the frame, for the eventual error)."""
        name, candidates, recipe, _, _ = frame
        for key in candidates:
            pinned = self._pin_version(name, key, recipe)
            if isinstance(pinned, GnbError):
                log.debug(f"{name}@{key} rejected: {pinned}")
                frame[4] = pinned
                continue
            chosen[name] = pinned
            frame[3] = key
            return True
        return False

    def _pin_version(self, name, key, recipe):
        """The `RecipeVersion` of one pin, or the GnbError that refuses it; one of each.

        shortcut: a rejected candidate is only rejected for itself, so a dead branch is
        re-explored through every combination of pins above it (2^n on a graph where each
        level offers two versions and the leaf is broken). At the depth real dependency
        trees reach, and with the per-candidate pins cached, that stays fast; give the
        solver a failure memo keyed by the failing subtree if that ever stops holding."""
        refused = self._refused.get((name, key))
        if refused is not None:
            return refused
        cached = self._pinned.get((name, key))
        if cached is not None:
            return cached
        try:
            pinned = inputs.pin_version(recipe, key, self.profile.target)
        except GnbError as error:  # an unusable pin is one more rejected candidate
            self._refused[(name, key)] = error
            return error
        self._pinned[(name, key)] = pinned
        return pinned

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
            "project_dir": utils.posix(self.root), "pkgdir": utils.posix(directory),
            "srcdir": utils.posix(self.cache.package_dir(name, selected.version)),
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
            builddir=str(self.outdir / "packages" / name / "build"),
            entry=entry,
            exports=deepcopy(selected.exports if selected.exports is not None else {}),
            configs=utils.expand_variables(configs, values),
            options=utils.expand_variables(options, values),
            deps=deps,
            scripts=scripts,
            description=recipe.description,
        )
