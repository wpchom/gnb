# gnb

English reference. The Chinese reference is `README_CN.md`, included in this repository and the source distribution.

gnb is a package build tool based on GN and Ninja: it resolves package versions into a build plan, fetches and configures each package with the build system it names, and wires the whole thing into one Ninja build that ends with your project. Packages may be built by GN, CMake or meson, or not built at all (prebuilt toolchains and vendor libraries). It requires Python >= 3.11 and the standard library only. Version: 0.1.10.

## Requirements

- Python >= 3.11 (standard library only; the `./gnb.py` launcher writes no `.pyc` files).
- `gn` and `ninja` on `PATH`; `cmake` 4.3 or newer for CMake packages, `meson` for meson packages; a C/C++ compiler (the profile's toolchain).
- Downloads use the first installed of `aria2c`, `curl`, `wget`, else a built-in urllib client; `git` for Git sources; `bsdtar` (optional) for extended archive formats.
- Optional: `sccache` or `ccache`, found automatically and used as the compiler launcher.

A missing tool produces `gnb: error: <tool> not found on PATH; ...` and exit code 2.

## Commands

```text
gnb config OUTDIR [-b DIR] [-p FILE] [--configs KEY=TOML] [--options KEY=TOML]
               [-x PROXY] [-j N] [--skip] [-v]   # alias: f
gnb build OUTDIR [-j N] [-c] [-v]                        # alias: b
gnb clean OUTDIR [-v]                                    # alias: c
gnb package list|fetch|clean|remove ... [-b DIR]      # alias: p
```

All commands support `--help`; the top-level entry supports `--version`.

- `gnb config OUTDIR` plans, fetches every package source into the cache (dependencies first; `-x` names a proxy, default `$GNB_URL_PROXY`; `-j N` connections per download, default 8), configures each package and runs `gn gen`. `-b DIR` is the project directory (default: the current one), `-p FILE` the profile. `--skip` fetches nothing (sources must already be cached). The package cache is what the project's `gnb.toml` names with `cache`, a path relative to that file; `~/.gnb` when it says nothing. An entry the cache lacks is looked up in `~/.gnb` before anything is downloaded, and used in place.
- `gnb build OUTDIR` builds. `-j N` jobs; `-c` plans again from the recorded arguments and reconfigures first; without `-c` the inputs must be unchanged since `config`.
- `gnb clean OUTDIR` removes build products, keeping the configuration.
- `gnb package ...` manages one project's own package cache: the one its `gnb.toml` names with `cache` (`-b DIR` picks the project, default the current directory). It never acts on the global `~/.gnb`: a project whose `gnb.toml` names no `cache`, or a directory with no `gnb.toml`, is refused rather than guessed at. `list`, `clean` and `remove` act on that one cache only. `fetch NAME [VERSION] --repos DIR_OR_URL ...` takes the recipe repositories only from `--repos`, and, like a build, uses what `~/.gnb` already holds. `clean`/`remove` need an exact version or `--all`, never a constraint: `clean` deletes extracted sources and keeps downloads, `remove` deletes downloads and keeps sources.

Downloads are never retried: a failed download is an error at once. Two commands that fetch the same package into one cache take turns (a lock per entry under the cache's `.locks`), so the second finds it published instead of failing. Partial files of resumable tools are kept, so running the command again continues them; time out on stalls, never on total time. Downloads stall-check through each tool's own idle timeout (`curl --speed-limit/--speed-time`, aria2c `--lowest-speed-limit`, wget `--read-timeout`), so a large package on a slow link still finishes. `GNB_DOWNLOADER=<name>` forces one downloader (axel only this way: it retries forever once a transfer has started, so it is never chosen automatically).

Errors are printed as `gnb: error: <message>` on stderr with exit code 2; Ctrl+C exits 130. Results go to stdout, everything else to stderr — so `gnb build out > log.txt` writes an empty file (a build has no result); keep a run's log with `gnb build out 2> log.txt` or `gnb build out > log.txt 2>&1`, which also captures the tools' own output. Every stage of a command is one line (`configuring X (cmake) ✓`) with a spinner on a terminal, colored by phase (fetching blue, configuring magenta, building cyan, cleaning yellow; `NO_COLOR` turns colors off); the tools' own output is captured and printed on failure (a ninja failure from its first `FAILED:` line on). With `-v` commands and live tool output are shown. The final project build always shows ninja's own output.

## How a build is wired

The project itself is always built by GN. Each package is handled by the backend its recipe `entry` selects, and every package is a black box with a build directory of its own under `packages/<name>/build/`. One GN action per target runs that package's own ninja; its depfile lists everything the package's build read, so editing a package source rebuilds it. A package's own build directory answers only for that package: its generated registration files name other packages' files by absolute path, and the project's full registrations live under `packages/<name>/` while package `gn gen` imports interface-only ones under `interfaces/<name>/` (`gnb_package_dir`), so no `packages/` tree appears inside `packages/<name>/build/`. Package interfaces travel as CPS files (`.cps`), the standard package description: the package's own backend writes what using it needs (include directories, defines, flags, libraries), and `gnb config` folds the linked closure together when it writes the registration a consumer's `BUILD.gn` sees.

`gnb_package("mylib") { ... }` (from the `package.gni` template every `BUILD.gn` can use without importing anything) is one exported library, or the `default` group of everything the package exports:

```gn
gnb_package("mylib") {
}                                     # everything the package exports

gnb_package("mylib") {
  deps = [ "a" ]                      # only the exported target "a"
  configs = [ "b_public" ]            # also its config b_public (public_configs)
}

executable("app") {
  sources = [ "main.c" ]
  deps = [ ":mylib" ]
}
```

A static library the linker finds no reference to is dropped, so a library that only
registers itself (a constructor, a font table, a plugin list) disappears from the link.
`gnb_whole_config` names such libraries and links them in full — by `<package>:<target>`,
never a path, and whether or not the package exports the target:

```gn
gnb_whole_config("whole_lvgl") {
  libs = [ "lvgl:lvgl_demos" ]
}

executable("app") {
  sources = [ "main.c" ]
  deps = [ ":lvgl" ]
  configs += [ ":whole_lvgl" ]        # `+=`: a default config is already there
}
```

The table it reads is `gnb_pkg_archives`, which one `exec_script` call per `gn gen`
builds from the packages' `.cps` files (every static library, so one exists whether or not
the package exports it); the linker spelling stays in the toolchain style (`gnb_style_whole`: gcc is
`-Wl,--whole-archive` … `-Wl,--no-whole-archive`, Apple ld is `-Wl,-force_load` per
archive). One `gnb_whole_config` links a library named twice once; naming it from two
configs links it twice (constructors run twice, symbols clash).

### Cross builds

A profile names the platform it builds for in GN's own vocabulary and gnb translates it for every backend (GN `target_os`/`target_cpu`, CMake `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR`, a generated meson cross file):

```toml
[profile]
toolchain = "@arm-none-eabi-gcc"   # which tools to run: a builtin name, a toolchain .toml or @package

[platform]                        # what they build for; omitted: this host
os      = "none"                  # linux win mac android none (bare metal) wasm (Emscripten); with cpu, or neither
cpu     = "arm"                   # x86 x64 arm arm64 mipsel mips64el s390x riscv32 riscv64 loong64 wasm32
triple  = "thumbv7m-none-eabi"    # optional, clang-style compilers only: passed as --target=
```

The sysroot — where libraries and pkg-config files of the target are searched — is a property of the toolchain, not of the profile: the sysroot the toolchain declares, else the one the compiler reports with `-print-sysroot`, else nothing is found.

## gnb.toml: one grammar for projects and recipes

A project is a directory with a `BUILD.gn`; a recipe lives at `<repo>/<p>/<pkgname>/gnb.toml` where `<p>` is the first letter of the package name (`packages/l/lvgl/gnb.toml`). Both are the same file: top-level identity keys plus `[versions.*]` tables. Only the reading differs — a project is the last package on the tree (nothing fetches it: its source is the project directory, its entry defaults to the root `BUILD.gn`), it has one version (the top-level `version` key, never a `[versions."x"]` pin), and its `repos` lists the recipe repositories (a recipe may write `repos` too; it is ignored).

A project's `gnb.toml`:

```toml
name = "demo"                  # required; a package name (lowercase letters, digits, _ . -)
version = ""                   # the one version a project has
repos = ["packages/"]          # recipe repositories, searched in order
cache = ".gnb"                  # package cache: a path relative to this file; ~/.gnb when omitted
description = "..."            # optional, recorded
license = "MIT"                # optional, recorded

[versions.default]             # the project's own table
entry = "BUILD.gn"             # optional; the root BUILD.gn when omitted

[versions.default.deps.mylib]  # a package the project uses
version = "^1.2"               # semver constraint; "" = the recipe's default pin, else newest stable
options = { MYLIB_LEVEL = 2 }  # package options; ${project_dir} expands
configs = { defines = ["FEATURE"] }
platform = "linux"            # only for some targets: <os> (every cpu of it), <os>-<cpu>, or a list

[versions.default.configs]     # project-only compile flags
cflags = ["-O2"]
[versions.default.options]     # project-only options (GN arguments)
DEBUG = true
```

A package recipe's `gnb.toml`:

```toml
name = "mylib"                 # must match the directory name
kind = "source"                # or "binary" (tools), "library" (prebuilt libraries)
version = "1.2.0"              # optional: the pin a plain dependency ("" spec) selects
license = "MIT"                # optional, free text; description likewise

[versions.default]             # template for every version
url = "https://example.org/mylib-${version}.tar.gz"
entry = "CMakeLists.txt"       # required: BUILD.gn, CMakeLists.txt or meson.build

[versions."1.2.0"]             # a pin, merged over default field by field
hash = "..."                   # sha256 (archive) or tag/full commit ID (Git)

[versions.default.exports]
libs = ["mylib"]               # the library targets `default` exposes (optional for CMake)
```

- The URL decides the source kind: a Git URL (`git://`, `ssh://`, `git+...` or ending in `.git`) is shallow-cloned and detached at the pinned revision (a tag or full commit ID — branch names are never accepted); a local directory (bare path or `file://`) is used in place; anything else is an archive that is downloaded and sha256-checked. `${version}` expands in `url`.
- `[versions.default.options]` declares a package's options with their default values: a boolean is `or`ed with what consumers ask (a feature, maximized), a list is unioned, anything else must be equal in every request — a conflict names the profile's `[packages.override.<name>]` as the arbiter. A profile's `[packages] strict = true` makes an undeclared option an error.
- `exports` holds `libs`, `include_dirs`, `defines`, `cflags`, `ldflags`, `frameworks` and `system_libs` (a binary package's `bindirs`); each backend uses the keys it can and ignores the rest. These are the requirements of someone *using* the package. CMake reports them itself (through an injected export module), so a CMake recipe needs no `exports` at all; meson's are read from `declare_dependency()` in its build files, with the table as the fallback; GN packages and prebuilt libraries name their targets with `libs`.
- A package finds its gnb dependencies the way its build system looks for any package, and only that way — nothing of a dependency is put on its command line: `gnb_package("<name>")` for GN, `find_package(<name>)` and the imported target for CMake, `dependency('<name>')` for meson (every package gets a `.cps` for CMake and a `.pc` for meson).
- `kind = "binary"` means gnb does not build the package, it only fetches it. A **tool** lists `exports.bindirs` (put on `PATH` while gnb runs); a **toolchain** is a binary package with a `toolchain.toml` beside its recipe, used by a profile with `toolchain = "@name"`. A version of a tool may carry one `platform` table per **host** (`[versions."15.3.2".platform."linux-x64"]` with `url`/`hash`), because tools ship per platform.
- `kind = "library"` is a prebuilt library: nothing builds it, so it names no `entry`. A `BUILD.gn` beside its recipe is the description (`${srcdir}`, `${pkgdir}`, `${version}` and `${project_dir}` are replaced when it is written): its `default` group says what the package exports, and a config's `libs`, `include_dirs` and `defines` say what using it takes. A per-target split goes in a `platform` table, which picks the `url`/`hash` for each `<os>-<cpu>` (the profile's **target**, the host when it builds natively):

```gn
# <recipe dir>/BUILD.gn
config("vendor_public") {
  include_dirs = [ "${srcdir}/include" ]
  defines = [ "VENDOR_STATIC" ]
  libs = [ "${srcdir}/lib/libvendor.a" ]
}
group("vendor") { public_configs = [ ":vendor_public" ] }
group("default") { public_deps = [ ":vendor" ] }
```

```toml
[versions."1.0.0".platform."linux-x64"]
url = "https://example.org/vendor-1.0.0-linux-x64.tar.gz"
hash = "..."
```

- A recipe may list GN files its ships as templates, `scripts = ["${pkgdir}/lvgl_image.gni"]`; `BUILDCONFIG.gn` imports each of them (dependencies first), so every `BUILD.gn` can call them without importing anything. What a template runs is the package's own business: gnb passes nothing through and checks nothing.

Configuration scopes, low to high precedence:

| Output | Inputs |
|---|---|
| `project.configs` | shared profile configs → project configs → CLI configs |
| `project.options` | project options → profile options → CLI options |
| `packages.<name>.configs` | shared profile configs → selected recipe configs → dependency configs → profile's override |
| `packages.<name>.options` | dependency options (nearer to the project wins) → profile's override |

A profile's `[packages.override.<name>]` overlays any reachable package (including transitive ones) without adding unused dependencies: its `options`/`configs` replace keys whole, its `version` joins the constraints. Config lists merge per key (deduplicated); option values follow their declared types.

## Profiles

A profile is a TOML file chosen with `gnb config -p FILE` (default: the bundled `gnbuild/profiles/none.toml`, the host toolchain):

```toml
[profile]
name = "size"                  # default: the file name
toolchain = "gcc"              # builtin: host gcc clang emscripten; a .toml path; or @package
launcher = "sccache"           # omitted: sccache, else ccache, else none; "": none

[platform]                     # optional, see Cross builds
os = "none"
cpu = "arm"

[configs]                      # compile flags for the project and every package
cflags = ["-Os", "-g"]         # also cflags_c, cflags_cc, asmflags, ldflags, defines, include_dirs

[options]                      # project options only (GN arguments)
APP_DEBUG = true

[packages]                     # the package tree's policies
strict = true                  # options must be declared by the recipe

[packages.override.mylib.options]   # the arbiter, on this reachable package only
FEATURE = true
```

A toolchain says which tools to run: `prefix`, the names `cc`, `cxx` and `ar` (required), an optional `sysroot` and an optional `style` (default `gcc`). It is always a flat TOML file, found in one of three places:

- a builtin one by name: `gnbuild/toolchains/<name>.toml` (`host`, `gcc`, `clang`, `emscripten`);
- a `.toml` file of your own, named by path (a relative `sysroot` is relative to the file);
- `@name`: the `toolchain.toml` beside the recipe of package `name` (which must be `kind = "binary"`); `${srcdir}`, `${pkgdir}` and `${version}` expand as in the recipe, and the sysroot must stay inside the package. The profile then depends on that package, so no `[versions.default.deps]` entry is needed.

```toml
# packages/a/arm-none-eabi-gcc/toolchain.toml
prefix = "arm-none-eabi-"
cc = "gcc"
cxx = "g++"
ar = "ar"
sysroot = "arm-none-eabi"   # optional

# only when the linker spells whole-archive differently from the style (Apple ld, MSVC):
# [whole_archive]
# begin = ["-Wl,-force_load"]      # a linker with a bracket form
# each = []                        # or one flag per archive instead of begin/end
# end = []
```

Only GN needs the `style`: `gnbuild/backends/gn/templates/styles/<style>.gni` knows the compiler's command lines and how it names files. Built-in styles are `gcc` and `darwin` (clang with Apple ld); another compiler family (MSVC, IAR) is another style file.

The `gcc` style serves GCC, clang and Emscripten. `--whole-archive` … `--no-whole-archive` is GCC's own spelling, and every linker it reaches (GNU ld, gold, lld, wasm-ld) takes it, so one style covers them all. A toolchain whose linker differs from its style spells it out with `[whole_archive]`: `begin`, then every archive (`each` before it, for a linker without a bracket form), then `end`. Apple ld is `-force_load` per archive, MSVC `link` is `/WHOLEARCHIVE`.

## Output and cache layout

```text
<outdir>/                              # the output directory (GN's build directory)
  .gn  args.gn  build.json          # GN dotfile (written by gnb), GN's args.gn, the plan
  build.ninja  toolchain.ninja  obj/ ...
  packages/<name>/info.gni           # what the GN templates ask about one package
  packages/<name>/BUILD.gn          # full registration (project graph: action + outputs)
  interfaces/<name>/BUILD.gn        # interface-only registration (imported by packages' gn gen)
  packages/<name>/build/.gn         # the .gn of a GN package's own build
  packages/<name>/build/            # the package's own build directory
  packages/<name>/build/gen/        # the depfiles of its GN actions and GN-generated files
  packages/<name>/cps/              # the package's CPS files (its interface)

~/.gnb/  (or the directory `cache` names)   # the package cache, fixed at config time
  downloads/<pkg>/<version>/<sha256>.<ext>   # downloaded archives (.part while downloading)
  packages/<pkg>/<version>/         # extracted or checked-out source
  repos/<sha256(url)>/              # cloned remote recipe repositories
  .locks/<sha256(entry)>            # one per entry being fetched; the lock file stays
```

Only complete content with a matching identity is reused; an identity conflict at the same version in the project cache is an error asking you to delete the cache entry (an entry of another identity in the shared `~/.gnb` is simply skipped: the project cache downloads its own). Archive members are validated against symlink escapes and path traversal before extraction; repositories are cloned once at HEAD and cached by URL.

Selected versions are recorded in `build.json`, and `gnb build -c` keeps them (a newer release of a recipe does not move a build). `build.json` is written atomically with mode `0600`; a newly created output directory gets a `.gitignore` containing `*`. It may hold sensitive URLs/options and should not be committed.

Known placeholders: `${project_dir}`, `${pkgdir}`, `${srcdir}` and `${version}`, expanded with node-specific origins; unknown literal variables are preserved.

## Demos

Only in the source repository (not in the wheel or the source distribution); run them from the
repository root. Their recipes all live in the repository's `packages/` tree, which each demo
names with `repos = ["../../packages"]`, and they share the repository's `.gnb` package cache
(`cache = "../../.gnb"`), so the toolchain and LVGL are fetched once for all of them.

- `demos/hello`: pure local build, no packages — `gnb config outdir -b demos/hello`, then `gnb build outdir`.
- `demos/pkg_app`: GN-native (`gnlib`) and CMake (`multi`, selective `deps = ["a"]`) packages mixed.
- `demos/meson_app`: meson package with a recipe `exports` table and a package option.
- `demos/host_app`: CMake package with a configure-time generated header (the exported include directories cover the build directory).
- `demos/arm_fw`: firmware lib using a CMake package; `-p demos/arm_fw/profiles/arm.toml` cross-builds it for bare-metal ARM with Arm's GCC toolchain package.
- `demos/lvgl_sdl`: real LVGL 9.6.0 acceptance demo (507-target scale). `-p demos/lvgl_sdl/profiles/debug.toml` builds the native SDL2 app (needs cmake and SDL2 dev files); `-p demos/lvgl_sdl/profiles/html.toml` builds one `lvgl_demo.html` with Emscripten. Its recipe (`packages/l/lvgl`) ships `lvgl_image`/`lvgl_font` templates (images and fonts turned
into LVGL C files).

## Known limitations

- gnb does not keep backward compatibility: an old input (a `gnb.toml` shape, a `build.json`) stops working, and the error says what to write instead; nothing translates it.
- The tools around a toolchain (objcopy, objdump for bin/hex/disassembly) have no toolchain-independent way to be named yet; a `BUILD.gn` that needs them spells the tool out.
- meson interfaces are read from `declare_dependency()` literals its build files spell out; a dependency computed in meson's language (loops, `if`, variables from `run_command`) falls back to the recipe's `exports` table.
- A source archive is used exactly as downloaded: a recipe cannot apply patches, and an archive has one `url` (no mirror fallback list).
- axel resume across runs, and Git over a real network protocol, are not covered by the offline test suite.

## License

MIT.
