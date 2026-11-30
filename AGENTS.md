# AGENTS.md

gnb is a package build tool based on GN and Ninja. Current code is `gnbuild/` (Python >= 3.11, standard library only). Earlier versions were removed; they stay in git history.

## Layout and dependency direction

```
gnbuild/
  __init__.py   GnbError, __version__, builtin_commands(), main()
  utils.py      small helpers: files, hashing, URLs, tool lookup, processes, variable expansion
  log.py        all console output
  commands/     CLI only: argparse and one call into the library (Command subclasses)
  plan/         Plan (build.json); nodes (plan nodes), solver; inputs read from TOML:
                tomlparse (loaders), inputs (Project/Profile/Recipe models, version selection),
                validate (table checks), semver (version constraints)
  package/      package sources: cache (layout), repos (recipe repositories), download
                (downloaders), archive (safe extraction), sources (fetch one package source)
  backends/     BuildBackend and its GN/CMake/meson subclasses; project.py (OutputDir) drives them;
                external/runner/interface: shared black-box package build
  profiles/     bundled profile TOML
  tests/        offline pytest suite
```

Dependencies only point downward: `commands` -> `plan` -> `package` -> `utils`/`log` -> `GnbError`. `package/` must not import `plan/`; `utils.py` and `log.py` must not import anything above them. Keep the CLI thin: logic belongs in the library, and `commands/*` only declare arguments and call it.

## Where things live

Put code where a reader would look for it, and keep each module about one subject.

- **Layout knowledge has one owner.** Cache paths are built only in `package/cache.py` (`Cache.packages_dir`, `package_dir`, `download_path`, `repo_dir`, `subdirectories`); commands never spell `"packages"` or `"downloads"`. The plan file name and schema are only in `plan/__init__.py`. The recipe repository layout (`<repo>/<first letter>/<name>/gnb.toml`) is only in `plan/recipes.py`.
- **Data models are separate from loading and checking.** Typed models and version selection are in `plan/inputs.py`; reading files is `plan/tomlparse.py`; shape checks are `plan/validate.py`. A new field means touching all three, in that order.
- **Recipe vs node.** `inputs.Recipe`/`RecipeVersion` describe a package definition; `nodes.PackageNode` is one chosen version in a plan. Do not mix them.
- **Where a helper goes.** Used by one module: keep it there, private. Used by several modules of one package: put it in the module that owns the subject (`download.py` owns `USER_AGENT`, `DEFAULT_JOBS`, `SHA256_RE`, `GIT_COMMIT_RE`, `open_url`). Used across packages and about nothing in particular: `utils.py`. `utils.py` stays free of gnb concepts (the one exception is `PACKAGE_NAME_RE`, which `package/` and `plan/` both need and `package/` may not import from `plan/`).
- **Constants and types sit at the top of their module**, grouped (constants, then data classes, then helpers, then the main classes, then the public entry functions last).
- **Test helpers used by more than one test module** (`tarball`, `write_recipe`, `write_project`, the server and Git fixtures) live in `tests/conftest.py`; a test module never imports from another test module.
- **Tools are found on `PATH` only through `utils.find_tool(name)`** (path or `None`); the caller decides whether a missing tool is an error and words the message. Never call `shutil.which` elsewhere.
- Default values are owned by one definition: build them with a static method or constant on the owning class (`Cache.default_root()`, `DEFAULT_JOBS`), not by repeating the expression.

## Naming

- **Call across modules as `module.name(...)`**, never import a bare function from another module (`utils.run_command(...)`, `sources.fetch(...)`, `semver.satisfies(...)`, `tomlparse.load_recipe(...)`, `log.debug(...)`). Importing classes and constants by name is fine (`from .nodes import PackageNode`); a function that needs a home besides its module becomes a static method of the class that owns it (`Cache.default_root()`). The reader must see where a function lives.
- **Names carry their qualifier** so they stay unambiguous when modules sit side by side: `sha256_of_file`, `parse_url`, `expand_variables`, `local_dirs`/`local_dir`, `kind_of`, `extension_of`, `select_file_downloader`, `default_cache_root`. Avoid one-word verbs (`run`, `resolve`, `fetch`, `match`) for public functions unless the module name already says everything and no other module has the same word.
- **Do not shadow a module with a variable** (a variable named `archive` next to `from . import archive`). Rename the variable (`file`, `parsed`).
- **Role suffixes/prefixes**: command classes `*Command`; download backends `*Downloader`; repository kinds `*Repo`; plan nodes `*Node`; recipe models `Recipe`/`RecipeVersion` (a recipe is the package definition in `gnb.toml`; a node is a package in the plan: never use `Package` for either).
- **Do not reuse words that mean something in gnb.toml.** `options` and `configs` are the TOML tables passed to cmake/GN; settings for downloading are `DownloadSettings`/`settings`.
- Public names have no leading underscore; underscore names are private to their module and never imported elsewhere.
- Constants are `UPPER_CASE` and carry their domain (`PLAN_SCHEMA`, `MARKER_FILE`, `GIT_COMMIT_RE`, `DEFAULT_JOBS`). Define a default value once, in the module that owns it.

## Code style

- Lines at most 100 characters. Type hints on public functions. Use `X | None`, built-in generics, `pathlib.Path`.
- Wrap and rename instead of squeezing: shorten a long line by introducing a clear local, not by abbreviating.
- Every `except ... as e: raise GnbError(...)` must chain with `from e`.
- User-visible failures raise `GnbError` with a message naming what failed and where (path, package, URL). Never leak raw `OSError`, `ValueError`, `tarfile.TarError` and the like to the user.
- Validate at trust boundaries (TOML, `build.json`, archives, URLs, package names), and keep the checks when moving code. Package names must pass `utils.PACKAGE_NAME_RE` before they build a path.
- Prefer small classes with one job over long functions with closures (`Solver`, `Archive`, `Repo`, `Plan`). Use inheritance only where behaviour really differs (`Archive`, `Repo`, `Downloader`, `Command`); keep stateless helpers as functions.
- No dead code, no compatibility aliases, no "for later" parameters. When an API is renamed, update every caller, the tests and the docs in the same change.

## Output

All output goes through `gnbuild/log.py`; never call `print` or write to `sys.stdout`/`sys.stderr` elsewhere.

- `log.result(text)`: what the command produces, for scripts to capture (stdout).
- `log.info`, `log.debug`, `log.warn`, `log.error`: stderr, flushed on every line. `debug` is indented and shown only with `-v`. `warn`/`error` get `gnb: warning: ` / `gnb: error: ` prefixes. `main` prints the final `GnbError` through `log.error` and exits with status 2.
- `log.progress(label)`: one long step (spinner on a terminal, then `label ✓` or `label x`).
- Do not pass `verbose` as a parameter; call `log.is_verbose()` where it matters. `main` sets it once from `args.verbose`.
- External tools that print (`-v`) are routed to stderr so stdout stays clean for results.

## Downloads and sources

- Downloads go through `package/download.py`: `download_file` for files (aria2c, curl, wget, else urllib; `GNB_DOWNLOADER` forces one, and is the only way to get axel) and `GitDownloader` for Git. Each backend gets only what the tool supports natively (resume, stall detection, parallel connections); do not emulate missing features.
- **No retries.** A failed download is an error, reported at once; neither gnb nor the tools are told to retry. Partial files of resumable tools are kept so that running the command again continues them (a partial file that is corrupt, or that the server cannot continue, is removed and the message says to run again).
- **Time out on stalls, never on total time.** Use each tool's idle or low-speed timeout (curl `--speed-limit/--speed-time`, aria2c `--lowest-speed-limit`, wget `--read-timeout`, urllib socket timeout); never `--max-time`/`-m`, so large packages on slow links still finish.
- File downloads send the shared `USER_AGENT` (`gnb/<version>`): a browser string makes some hosts (gitlab.arm.com) answer with an empty 202 challenge instead of the file. Git keeps its own. The sha256 check is always gnb's own and happens before the file is renamed from `<dest>.part`.
- `DownloadSettings(proxy, jobs)` is the single carrier for download options; `DEFAULT_JOBS` is defined only in `download.py`.
- Package source layout under the cache: `downloads/<name>/<version>/`, `packages/<name>/<version>/` (with the `.gnb` marker holding url, hash and version), `repos/<sha256(url)>/`. Only `package/cache.py` builds these paths. The cache location is fixed at `config` time and recorded in `build.json`; later stages read it from there.
- Delete commands (`package clean`/`remove`) need an exact version or `--all`, never a constraint.

## Plan and generated files

- `build.json` is written only by `Plan.write()` (atomic, mode 0600, `.gitignore` containing `*` in new output directories) and read only through `Plan.load()`/`Plan.from_json()`, which validate it. Refuse symlinks, hard links and files belonging to another project.
- `Plan.create()` has no side effects: remote recipe repositories are fetched before it (`Plan.fetch_repos`, whose result is passed as `directories`), package sources after the plan is written (`Plan.fetch_sources`).

## No bytecode files

Never leave `__pycache__` directories or `.pyc` files behind, and never create `.pytest_cache`.

- Always run Python with `-B` (or `PYTHONDONTWRITEBYTECODE=1`): `python -B -m pytest`, `python -B -c ...`, `python -B -m pyflakes`. The first module imported cannot protect itself, so the flag must come from the command line.
- The `./gnb` launcher sets `sys.dont_write_bytecode` before importing the package, and `gnbuild/__init__.py` sets it again so that every submodule and test imported after it is not compiled to disk. Do not remove either.
- `pyproject.toml` passes `-p no:cacheprovider` to pytest. Do not add a conftest or plugin that writes caches.
- After running anything unusual, check with `find . -name __pycache__` and delete what you find. `__pycache__/` stays in `.gitignore` as a safety net only.

## Tests

- Run: `python -B -m pytest` (needs pytest). All tests are offline: a local HTTP server with Range support, `git+file://` repositories, and fake downloader scripts. Never touch the network.
- The autouse fixtures isolate git config, proxy variables, `GNB_*` and `HOME`; keep that so tests do not depend on the machine.
- Tests for aria2c, axel, curl and wget skip when the tool is missing (`needs_*` marks in `conftest.py`).
- Test behaviour a user can observe (results, errors, files on disk, requests the server saw), not implementation wiring. Hand-built plans/archives belong in the helpers in `conftest.py`.
- Replace `sys.stdout`/`sys.stderr` inside the test body, not in a fixture (pytest re-installs its capture in between).
- After any refactor also check that `gnb config --skip` on every `demos/*` still produces the same `build.json`.
- Tests that need bsdtar skip when it is missing. Interrupted-transfer tests use the server `budget` (it drops the connection after N bytes, then stops answering) and cover curl, wget and aria2c; axel is not covered because it retries forever when the server stops answering.
- Not covered yet: axel resume across runs, and Git over a real network protocol.

## Compatibility

gnb does not keep backward compatibility yet, and code is kept strictly clean. A change replaces the old way: migrate every caller, test, demo and document in the same change, and leave no alias, fallback, deprecated path, legacy lookup, or "accepts both" branch behind. Old inputs and old generated files (`build.json`, a recipe repository layout) may stop working; the error says what to do, and nothing translates them. The recipe repository layout is one of these: a recipe is only at `<repo>/<first letter of the name>/<name>/gnb.toml`, and a recipe directly under `<repo>/<name>/` is not found.

## Documentation

`README.md`, `README_CN.md` and `UPDATE.adoc` describe the current package. Keep the English and Chinese READMEs in step, and update `UPDATE.adoc` for every behaviour or API change.
