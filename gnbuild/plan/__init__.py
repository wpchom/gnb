"""Build plan: parse inputs (tomlparse, semver), solve packages (solver), publish build.json."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import GnbError, log, resources, utils
from ..package import repos, sources
from ..package.cache import Cache
from ..package.download import DownloadSettings
from . import tomlparse, validate
from .inputs import Profile
from .nodes import PackageNode, ProfileNode, ProjectNode
from .solver import Solver
from .toolchain import Toolchain

PLAN_FILE = "build.json"

# compiler launchers tried, in order, when a profile omits `launcher`
LAUNCHER_CANDIDATES = ("sccache", "ccache")


def _package_toolchain(
    name: str, node: PackageNode, project_dir: Path, profile: Path
) -> tuple[Toolchain, Path]:
    """The `toolchain.toml` beside the package's recipe. Its relative sysroot is relative to the
    unpacked package, and it must stay inside the package (that or the recipe directory)."""
    if node.kind != "binary":  # only a binary package has its bindirs on PATH
        raise GnbError(
            f"{profile}: package {name!r} is kind {node.kind!r}; a toolchain package must be "
            'kind = "binary"'
        )
    directory = Path(node.recipe).parent
    file = directory / tomlparse.TOOLCHAIN_FILE
    if not file.is_file():
        raise GnbError(
            f"{profile}: package {name!r} has no {file.name} beside its recipe, so it cannot be "
            "the profile's toolchain"
        )
    variables = {
        "project_dir": utils.posix(project_dir), "pkgdir": utils.posix(directory),
        "srcdir": utils.posix(node.root), "version": node.version,
    }
    table = tomlparse.load_toolchain(file, variables, Path(node.root))
    sysroot = table.get("sysroot")
    if sysroot and not any(
        Path(sysroot).is_relative_to(Path(root).resolve()) for root in (node.root, directory)
    ):
        raise GnbError(f"{file}: sysroot {sysroot!r} is outside the package")
    return Toolchain.from_table(f"@{name}", table), file


def _resolve_toolchain(
    profile: Profile, packages: dict[str, PackageNode], project_dir: Path
) -> tuple[Toolchain, Path | None]:
    """The profile's toolchain, and the file to fingerprint unless it is a builtin one: that
    builtin by name, a toml of its own, or the `toolchain.toml` of a package (`@name`)."""
    wanted = profile.toolchain or tomlparse.HOST_TOOLCHAIN
    if profile.toolchain_package:
        name = profile.toolchain_package
        return _package_toolchain(name, packages[name], project_dir, profile.path)
    if wanted.endswith(".toml") or "/" in wanted:
        file = Path(wanted)
        file = (file if file.is_absolute() else profile.path.parent / file).resolve()
        return Toolchain.from_table(str(file), tomlparse.load_toolchain(file)), file
    file = resources.builtin_toolchains() / f"{wanted}.toml"
    if not file.is_file():
        builtin = ", ".join(
            sorted(p.stem for p in resources.builtin_toolchains().glob("*.toml"))
        )
        raise GnbError(
            f"{profile.path}: toolchain {wanted!r} is neither a builtin ({builtin}), a .toml "
            "file nor a package (@name)"
        )
    return Toolchain.from_table(wanted, tomlparse.load_toolchain(file)), None


def _find_launcher(requested: str | None, where: Path) -> str:
    """The launcher command to record: "" for none; None auto-detects on PATH."""
    if requested is None:
        found = (name for name in LAUNCHER_CANDIDATES if utils.find_tool(name))
        name = next(found, "")
        log.debug(f"launcher: {name or 'none found'}")
        return name
    if requested and not utils.find_tool(requested):
        raise GnbError(f"{where}: launcher {requested!r} not found on PATH")
    return requested


def _validate_digest(value: object, where: str) -> None:
    if value is not None and (
        not isinstance(value, str) or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise GnbError(f"invalid generated input fingerprints in {where}")


def _digest_of(path: Path) -> str | None:
    """The sha256 of a configuration input, None when it does not exist."""
    try:
        return utils.sha256_of_file(path) if path.exists() else None
    except OSError as error:
        raise GnbError(f"cannot read configuration input {path}: {error}") from error


@dataclass
class Plan:
    cache: str  # package cache root, fixed at config time
    profile: ProfileNode
    project: ProjectNode
    packages: dict[str, PackageNode]
    order: list[str]  # dependency-first package names
    inputs: dict[str, str | None]  # input file -> sha256 (None: missing)
    download: DownloadSettings  # how sources are fetched; `gnb build -c` plans again with it

    @property
    def path(self) -> Path:
        return Path(self.project.builddir) / PLAN_FILE

    @staticmethod
    def fetch_repos(
        root: Path, cache: Path, settings: DownloadSettings = DownloadSettings(),
        *, fetch: bool = True,
    ) -> list[Path]:
        """The recipe repositories of the project at `root` as local directories, in lookup
        order. This is the step that may fetch remote ones into the cache (on first use);
        `Plan.create` only reads. `fetch=False` uses only repositories already local or
        cached."""
        root = Path(root).resolve()
        return repos.local_dirs(
            tomlparse.load_project(root).repos, root, Cache.with_fallback(cache), settings,
            fetch=fetch,
        )

    @classmethod
    def create(
        cls,
        root: Path,
        outdir: Path,
        profile: Path | None = None,
        *,
        configs: dict | None = None,
        options: dict | None = None,
        cache: Path | None = None,
        directories: list[Path] | None = None,
        settings: DownloadSettings = DownloadSettings(),
        previous: dict[str, str] | None = None,
    ) -> "Plan":
        """Parse project, profile and recipes into a plan; nothing is written or fetched.

        `directories` are the recipe repositories as `Plan.fetch_repos` returns them; without
        them the project's local repositories are used, and a remote one is an error.
        `previous` maps packages to the versions an earlier plan chose, which are
        preferred while the constraints still allow them (see `replan`).
        """
        root, outdir = Path(root).resolve(), Path(outdir).resolve()
        if not root.is_dir():
            raise GnbError(f"project directory not found: {root}")
        if outdir.exists() and not outdir.is_dir():
            raise GnbError(f"output path is not a directory: {outdir}")
        if outdir == root:
            raise GnbError(
                f"{outdir} is the project directory; an output directory must be another one "
                "(GN cannot build where the sources are)"
            )
        project = tomlparse.load_project(root)
        selected = tomlparse.load_profile(
            Path(profile).resolve() if profile is not None else None
        )
        config_file = root / tomlparse.GNB_TOML
        extra_configs = validate.configs(config_file, "config overrides", configs or {})
        extra_options = validate.options(config_file, "option overrides", options or {})
        cache = Cache.with_fallback(cache if cache is not None else project.cache_root())
        log.debug(f"project {root}, profile {selected.name}, cache {cache.root}")
        if directories is None:
            directories = repos.existing_dirs(project.repos, root)
        packages, order = Solver(
            project, selected, outdir, cache, directories, previous,
            extra_configs, extra_options,
        ).solve()
        toolchain, toolchain_file = _resolve_toolchain(selected, packages, root)
        inputs = {config_file, selected.path.resolve()}
        inputs.update(Path(node.recipe) for node in packages.values() if node.recipe)
        if toolchain_file is not None:
            inputs.add(toolchain_file)
        if not toolchain.builtin_style:
            inputs.add(Path(toolchain.style))
        stamps = {str(path): _digest_of(path) for path in sorted(inputs)}
        return cls(
            cache=str(cache.root),
            profile=ProfileNode(
                path=str(selected.path.resolve()), name=selected.name,
                toolchain=toolchain,
                launcher=_find_launcher(selected.launcher, selected.path),
                target=selected.target,
            ),
            project=ProjectNode.from_inputs(root, outdir, project, extra_configs, extra_options),
            packages=packages,
            order=order,
            inputs=stamps,
            download=settings,
        )

    @classmethod
    def load(cls, outdir: Path) -> "Plan":
        """Read `<out>/build.json`, as written by `gnb config`.

        One written by another gnb shape is refused like a corrupt one, with the command
        that fixes it: a newer gnb does not read an older plan (README: no backward
        compatibility), and the fields a plan must now have are what says so.
        """
        path = Path(outdir).resolve() / PLAN_FILE
        try:
            plan = _read_plan(path)
        except (OSError, UnicodeError) as error:
            raise GnbError(f"cannot read configuration {path}: {error}") from error
        if plan is None:
            raise GnbError(f"{path} not found; run `gnb config` first")
        return plan

    def replan(self) -> "Plan":
        """The plan `gnb config` would make now from the arguments recorded in this one (project
        directory, profile, overrides, download settings; the cache is read again from the
        project's gnb.toml, as at `config` time): edited inputs are read again. Remote recipe
        repositories are fetched, as `gnb config` does before `create`. A package keeps its
        selected version while the constraints allow it: a newer release of a recipe does not
        move a build that is only cleaned; raising a constraint does."""
        root = Path(self.project.root)
        return Plan.create(
            root, Path(self.project.builddir), Path(self.profile.path),
            configs=self.project.config_overrides, options=self.project.option_overrides,
            directories=Plan.fetch_repos(root, tomlparse.load_project(root).cache_root(), self.download),
            settings=self.download,
            previous={
                name: node.version for name, node in self.packages.items()
                if not node.is_project
            },
        )

    def check_inputs(self) -> None:
        """Refuse a plan whose inputs (gnb.toml, profile, recipes, toolchain file) changed
        since `gnb config`: the packages and their versions are fixed at that time."""
        changed = [
            name for name, digest in self.inputs.items() if _digest_of(Path(name)) != digest
        ]
        if changed:
            more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
            raise GnbError(
                f"{self.path}: changed since `gnb config`: {', '.join(changed[:3])}{more}; "
                "run `gnb config` again"
            )

    @classmethod
    def from_json(cls, data: object, path: Path) -> "Plan":
        """Validate decoded build.json; malformed or foreign data raises GnbError.

        There is no version field: every node below requires each of its fields, present
        and of its type (`_Node.from_json`), so a plan written by another gnb shape fails
        here by what it lacks. A field that merely changed meaning would not — that is a
        change to say out loud, not to version.
        """
        if not isinstance(data, dict):
            raise GnbError(f"invalid generated configuration: {path}")
        for key, kind in (
            ("cache", str), ("profile", dict), ("project", dict), ("packages", dict),
            ("order", list), ("inputs", dict), ("download", dict),
        ):
            if not isinstance(data.get(key), kind):
                raise GnbError(f"invalid generated configuration: {path}")
        order, packages = data["order"], data["packages"]
        if (
            not all(isinstance(name, str) for name in order)
            or len(order) != len(packages) or set(order) != set(packages)
        ):
            raise GnbError(f"invalid generated dependency order in {path}")
        for name, digest in data["inputs"].items():
            if not isinstance(name, str):
                raise GnbError(f"invalid generated input fingerprints in {path}")
            _validate_digest(digest, str(path))
        proxy, jobs = data["download"].get("proxy"), data["download"].get("jobs")
        if (
            set(data["download"]) != {"proxy", "jobs"}
            or not (proxy is None or isinstance(proxy, str)) or type(jobs) is not int
        ):
            raise GnbError(f"invalid generated download settings in {path}")
        return cls(
            cache=data["cache"],
            profile=ProfileNode.from_json(data["profile"], f"profile in {path}"),
            project=ProjectNode.from_json(data["project"], f"project in {path}"),
            packages={
                name: PackageNode.from_json(node, f"package {name!r} in {path}")
                for name, node in packages.items()
            },
            order=order,
            inputs=data["inputs"],
            download=DownloadSettings(proxy, jobs),
        )

    def to_json(self) -> dict:
        return asdict(self)

    def dumps(self) -> str:
        try:
            return json.dumps(
                self.to_json(), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False
            ) + "\n"
        except (TypeError, ValueError) as error:
            raise GnbError(f"configuration is not JSON-compatible: {error}") from error

    def fetch_sources(self) -> bool:
        """Make every package source available, dependencies first; the synthesized project
        node has no url, so nothing fetches it. Returns whether a source was found in the
        fallback cache, at a path other than the one this plan recorded: the plan is
        corrected in memory then (`write` publishes it)."""
        cache = Cache.with_fallback(Path(self.cache))
        moved = False
        for name in self.order:
            node = self.packages[name]
            if not node.url:
                continue
            path = sources.fetch(
                name, node.version, node.url, node.hash, cache, Path(node.recipe).parent,
                self.download,
            )
            if str(path) == node.root:
                continue
            # the source was found in the fallback: what was planned relative to the
            # planned source directory moves with it
            if cache.fallback is None or path != cache.fallback.package_dir(name, node.version):
                raise GnbError(f"{name}: fetched to {path}, but the plan expects {node.root}")
            if name == self.profile.toolchain.package:
                self.profile.toolchain = self.profile.toolchain.moved_source(node, Path(path))
            node.move_source(Path(path))
            moved = True
        return moved

    def write(self) -> Path:
        """Atomically publish the plan (mode 0600); refuse foreign or corrupt files.

        The file already there is only asked which project it belongs to: a plan written by
        another gnb shape is upgraded in place (its own fields are not read), while one that
        is not a plan at all, or names another output directory, is never overwritten.
        """
        path, outdir = self.path, Path(self.project.builddir)
        text = self.dumps()
        try:
            identity = _plan_identity(path)
            if identity is not None:
                if identity != (self.project.root, self.project.builddir):
                    raise GnbError(f"{outdir} belongs to another project or output directory")
                if path.read_text(encoding="utf-8") == text:
                    path.chmod(0o600)
                    return path
            utils.ensure_ignored_dir(outdir)
            utils.atomic_write(path, text)
        except (OSError, UnicodeError) as error:
            raise GnbError(f"cannot write configuration {path}: {error}") from error
        return path


def _refuse_links(path: Path) -> bool:
    """True when `path` holds a plan to read; links are refused (a shared file is not ours)."""
    if path.is_symlink():
        raise GnbError(f"refusing symlink configuration: {path}")
    if not path.exists():
        return False
    if path.stat().st_nlink > 1:
        raise GnbError(f"refusing hard link configuration: {path}")
    return True


def _decode(path: Path) -> object:
    """The JSON at `path`: a file that is not JSON is refused as corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise GnbError(f"invalid generated configuration {path}: {error}") from error


def _plan_identity(path: Path) -> tuple[str, str] | None:
    """The `(project root, build directory)` a plan at `path` claims, None if absent.

    That pair is all a plan says about *which* output directory it belongs to, so it is
    what decides whether another plan may replace it — a plan whose fields this gnb does
    not know can still be recognized as this directory's and upgraded. A plan older than
    the `builddir` field is at its build directory by construction.
    """
    if not _refuse_links(path):
        return None
    data = _decode(path)
    project = data.get("project") if isinstance(data, dict) else None
    if not isinstance(project, dict) or not isinstance(project.get("root"), str):
        raise GnbError(f"invalid generated configuration: {path}")
    # a plan sits in its own build directory, and always said which project it is for
    builddir = project.get("builddir")
    if builddir is not None and not isinstance(builddir, str):
        raise GnbError(f"invalid generated configuration: {path}")
    return project["root"], builddir or str(path.parent.resolve())


def _read_plan(path: Path) -> Plan | None:
    """The validated plan at `path`, or None if absent; links are refused."""
    if not _refuse_links(path):
        return None
    data = _decode(path)
    try:
        return Plan.from_json(data, path)
    except GnbError as error:
        raise GnbError(f"{error}; run `gnb config` to write this gnb's plan again") from error
