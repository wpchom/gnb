"""Find a package's recipe in the recipe repositories, and fetch one package by name."""

from pathlib import Path

from .. import GnbError, utils
from ..package import repos, sources
from ..package.cache import Cache
from ..package.download import DownloadSettings
from . import inputs, tomlparse
from .target import Target


def find_recipe_dir(directories: list[Path], name: str) -> Path | None:
    """The recipe directory of package `name` in the first repository that has one: a
    repository keeps `<first letter>/<name>/gnb.toml` (and nothing else)."""
    if not isinstance(name, str) or not utils.PACKAGE_NAME_RE.fullmatch(name):
        raise GnbError(f"invalid package name {name!r}")
    for directory in directories:
        path = directory / name[0] / name
        if (path / tomlparse.GNB_TOML).is_file():
            return path.resolve()
    return None


def fetch_package(
    name: str, constraint: str, repo_values: list[str], base: Path, cache: Cache,
    settings: DownloadSettings, profile_target: Target = Target(),
) -> tuple[str, Path]:
    """Fetch the newest version of `name` satisfying `constraint` ("" = any) from the recipe
    repositories `repo_values`; returns the version and the source directory.
    `profile_target` picks a library package's platform (default: this host)."""
    if not isinstance(name, str) or not utils.PACKAGE_NAME_RE.fullmatch(name):
        raise GnbError(f"invalid package name {name!r}")
    directories = repos.local_dirs(repo_values, base, cache, settings)
    recipe_dir = find_recipe_dir(directories, name)
    if recipe_dir is None:
        raise GnbError(
            f"package {name!r} not found in repos: {', '.join(repo_values)} "
            f"(a recipe is <repo>/{name[0]}/{name}/gnb.toml)"
        )
    selected = inputs.select_version(
        tomlparse.load_recipe(recipe_dir), constraint, profile_target
    )
    variables = {
        "pkgdir": utils.posix(recipe_dir), "version": selected.version,
        "srcdir": utils.posix(cache.package_dir(name, selected.version)),
    }
    url = utils.expand_variables(selected.url, variables)
    path = sources.fetch(name, selected.version, url, selected.hash, cache, recipe_dir, settings)
    return selected.version, path
