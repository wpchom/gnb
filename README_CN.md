# gnb

中文参考。英文参考为 `README.md`，随本仓库与源码发行包一并提供。

gnb 是基于 GN 和 Ninja 的包构建工具。当前 `gnbuild` 包提供 TOML 解析、语义版本选择、把依赖求解为构建计划，以及负责配置、构建、清理输出目录的构建后端（`GNBackend`、`CMakeBackend`、`MesonBackend`）。要求 Python >= 3.11，仅依赖标准库。版本保持 0.1.4。

`gnbuild.plan.tomlparse` 提供加载函数 `load_project(root)`、`load_profile(path)`、`load_recipe(root)`；数据类型 `Dependency`、`Project`、`Profile`、`Recipe`、`RecipeVersion` 及 `select_version(recipe, spec)`、`pin_version(recipe, key)` 位于 `gnbuild.plan.inputs`；表结构校验位于 `gnbuild.plan.validate`。`gnbuild.plan.semver` 提供 `Constraint(parts, op)`、`SortKey`、`parse_constraint(spec)`、`satisfies(rule, version)`、`highest_satisfying(spec, versions)`。

当前代码位于 `gnbuild/`；测试位于 `gnbuild/tests/`（离线：本地 HTTP 服务和 Git 仓库；用 `python -B -m pytest` 运行，需要 pytest；aria2c、axel、curl、wget 的用例在工具缺失时自动跳过）。目录：`utils.py`（通用助手）、`log.py`（全部控制台输出）、`package/`（包来源：含 `LocalRepo`/`GitRepo`/`ManifestRepo` 的 `repos`、含各 `*Downloader` 后端的 `download`、含 `TarArchive`/`ZipArchive` 的 `archive`、`sources`（取单个包源码）、`cache`）、`backends/`（`__init__.py` 放 `BuildBackend` 基类，另有 `gn/`、`cmake/`、`meson/`、含 `OutputDir` 的 `project.py`，以及共用的 `external.py`/`runner.py`/`interface.py`、做目标检查的 `toolchain.py`、生成 GN 文本的 `gntext.py`）、`commands/`（CLI）、`plan/`（`Plan`；输入解析 `tomlparse`、`inputs`、`validate`、`semver`；平台与 toolchain 模型 `target`、`toolchain`；含 `Solver` 的 `solver.py`；查找配方并按名取包的 `recipes.py`；类型化节点 `nodes.py`）、`profiles/`（内置 profile）、`toolchains/`（内置 toolchain）。`gnb config` 把输入解析为统一的 JSON 计划、取包并配置输出目录；`gnb build`、`gnb clean` 运行各后端；包源码也可由 `gnb package fetch` 获取。

## 命令入口

仓库内可直接执行 `./gnb`；它与安装后的 `gnb` 共用同一入口 `gnbuild.main`。

```text
gnb config OUT [-b DIR] [-p FILE] [--configs KEY=TOML] [--options KEY=TOML]
               [-g] [-x PROXY] [-j N] [--skip] [-v]   # 别名：f
gnb build OUT [-j N] [-c] [-v]            # 别名：b；构建已配置的输出目录
gnb clean OUT [-v]                        # 别名：c；清除构建产物
gnb package list|fetch|clean|remove ...   # 别名：p
```

各子命令支持 `--help`，顶层支持 `--version`。`config` 先生成并写入计划，再把所有包源码取入缓存（依赖优先，与 `gnb package fetch` 同一代码路径；`-x/--proxy` 缺省取 `$GNB_URL_PROXY`；`-j/--jobs N` 为每个下载的连接数，默认 8），然后配置输出目录。下载使用已安装的第一个 aria2c、curl、wget，都没有则用内置 urllib；`GNB_DOWNLOADER=<名称>` 可强制指定（axel 只能这样用：传输开始后它会无限重试）。每个后端只提供其原生支持的能力：断点续传（所有外部工具）、多连接（aria2c、axel；其余忽略 `-j`）。不做任何重试：下载失败即报错，再次运行命令会续传保留的残片；只有传输停滞才放弃（curl 速率低于 1 KiB/s 持续 30 秒，aria2c 低于 1 KiB/s，wget 30 秒无数据，内置 60 秒无数据），不看总时长；sha256 校验始终由 gnb 自己完成。取包失败时退出码为 2，但已写入的 `build.json` 保留；重跑 `config` 只补取缺失的包。`config --skip` 只生成计划：不取包、不配置后端，但仍写出 `out/toolchain.json` 与 `out/templates.json`；`config -v` 打印解析后的计划概览。每个命令是 `gnbuild.commands.Command` 的子类（`ConfigCommand`、`BuildCommand`、`CleanCommand`、`PackageCommand`）；`gnbuild.main(argv, commands)` 注册传入的命令实例，带 `subcommands` 的命令即为命令组。

## 构建后端

工程本身始终由 GN 构建。每个包由其配方 `entry` 选定的后端处理（预编译库的 `entry` 也是 `BUILD.gn`，用来描述那些没人构建的文件）：每个包都是黑盒，在 `packages/<包名>/build/` 下有自己独立的构建目录：`BUILD.gn` 由它自己的 `gn gen` 配置、再用 `gn desc` 回读（消费者拿到的是它的 `public_configs`，链接的是它的 `outputs`，所以 `output_name` 是如实报告而不是靠猜）；`CMakeLists.txt` 通过注入的导出模块回读；`meson.build` 通过 introspection 加配方的 `exports` 表（meson 分不出公开与私有选项）。一个 GN action 运行包自己的 ninja，其公开编译选项、头文件目录与库最终注册成 GN configs。`gnb config` 先配置各包，再执行 `gn gen`，在 OUT 中写入 `.gn` 和 `packages/<name>/BUILD.gn`；`--skip` 只写计划。`gnb build` 先刷新这些注册文件，再依次用每个包自己的 ninja 构建（输出实时显示；GN、CMake、meson 一致），最后运行工程的 ninja；`-j N` 传给它启动的每个 ninja（缺省用 ninja 自己的默认值）。`-c` 先清理，再按 `gnb config` 记录在 `build.json` 里的参数（工程目录、profile、缓存、`--configs`/`--options`，以及下载用的 `-x`/`-j`）重新规划并重新配置，所以对 `gnb.toml`、profile、配方的修改会生效；输入有误时在清理之前就报错。不带 `-c` 时，`gnb build` 发现 `gnb.toml`、profile、配方或 toolchain 文件自 `gnb config` 以来变过，就报错，需要重新运行 `gnb config`。`gnb clean` 清除产物但保留配置。gn、ninja、cmake、meson 都从 `PATH` 查找，缺失时报错并指明工具名。

### 交叉编译

profile 用 GN 自己的取值描述目标平台，gnb 为各后端翻译：

```toml
[profile]
toolchain = "@arm-none-eabi-gcc"   # 用哪些工具：内置名、toolchain .toml 或 @包名

[platform]                        # 为哪个平台构建；省略即本机
os      = "none"                  # linux win mac android none（裸机）wasm（Emscripten）；与 cpu 同时给出，或都不给
cpu     = "arm"                   # x86 x64 arm arm64 mipsel mips64el s390x riscv32 riscv64 loong64 wasm32
triple  = "thumbv7m-none-eabi"    # 可选，仅 clang 风格编译器：作为 --target= 传入
```

`[platform]` 里同时给出 `os` 和 `cpu` 即交叉构建。GN 得到自己的 `target_os`/`target_cpu`（不给时 GN 自己的值默认取宿主机），CMake 得到 `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR`（并把 try-compile 设为静态库），meson 得到生成的 `gnb-cross.ini` 交叉文件（`pkg_config_libdir` 和 `sys_root` 指向 sysroot，绝不使用宿主机的 `.pc`；`needs_exe_wrapper` 为 true）。sysroot 是搜索目标的库和 pkg-config 文件的地方（CMake 的 `find_*`、pkg-config、meson）：取 toolchain 声明的 sysroot，否则取编译器 `-print-sysroot` 报告的（Arm 等 GCC 交叉工具链），都没有则什么都找不到。它是 toolchain 的属性而不是 profile 的，所以 profile 里没有 `sysroot`。只有声明的才会作为 `--sysroot` 传给编译器（GN 的 toolchain 风格从 build.json 取，没有对应的 GN 参数）；没声明时编译器用它自己的，所以 GN 不需要探测值。toolchain 说明运行哪些工具（以及可选的 sysroot）。`config` 对不匹配直接报错，不会为错误的机器构建：triple 与 `os`/`cpu` 矛盾、只给其一、取值不支持、sysroot 不存在，以及编译器的 `-dumpmachine`（设了 triple 时带 `--target=<triple>`）所属 cpu 或 os 与 profile 目标（无目标时与本机）不一致。不支持 `ppc64`：GN 的取值无法表示字节序。交叉构建也不会找到宿主机的文件：CMake 的 `CMAKE_FIND_ROOT_PATH` 设为 sysroot，库、头文件和包只在其中搜索，程序只在宿主机搜索（没有时用编译器 `-print-sysroot` 报告的 sysroot，Arm 等 GCC 交叉工具链会报告；编译器没有报告时为一个空目录，什么都找不到）；CMake 和 meson 都只看到 sysroot 里的 pkg-config 文件。

## 配置解析

下面和 [demo](#demo) 一节用到的 `demos/` 只在源码仓库里；安装的包和 wheel 都不含它们。

```bash
./gnb config out/debug -b demos/pkg_app
./gnb config out/debug -b demos/pkg_app --profile demos/pkg_app/profiles/default.toml
```

安装后也可使用 `gnb` 命令。包缓存（`gnbuild.package.cache.Cache`）默认为执行 `gnb config` 时当前目录下的 `.gnb`（不一定是工程目录）；`-g/--global` 改用 `~/.gnb`。位置在 config 阶段锁定，记录于 `build.json` 的 `cache`，后续阶段必须读取该值，不得按各自工作目录重新推导。库调用可通过 `Plan.create(..., cache=Path)` 指定任意位置。不传 `--profile` 时读取内置 `gnbuild/profiles/none.toml`；显式指定的文件不存在时直接报错，不回退。`--configs KEY=TOML`、`--options KEY=TOML` 只覆盖 project 的配置。

Python API 为 `gnbuild.plan.Plan`：`Plan.create(root, out, profile=None, *, configs=None, options=None, cache=None, directories=None, settings=DownloadSettings())` 生成计划（只读：`Plan.fetch_repos(root, cache=None, settings=DownloadSettings())` 才是把远端配方仓库取到缓存并返回 `directories` 的那一步；不传 `directories` 时只能用本地仓库），`plan.write()` 发布，`Plan.load(out)` 读取并校验已有 `build.json`（供后续 build/clean 使用）。节点类型为 `ProfileNode`、`ProjectNode`、`PackageNode`。只输出 `out/build.json`，其中收纳 project 配置和依赖计划：选定版本、依赖优先顺序、配方声明、路径及输入指纹。远端包的源码路径是缓存位置，由 `gnb config` 填充（除非 `--skip`）。

作用域及优先级（从低到高）：

| JSON 字段 | 配置来源 |
|---|---|
| `project.configs` | profile 共享 configs → project 自身 configs → CLI configs |
| `project.options` | project 自身 options → profile 顶层 options → CLI options |
| `packages.<name>.configs` | profile 共享 configs → 选定版本配方 configs → 依赖声明 configs → profile 同名依赖 configs |
| `packages.<name>.options` | 依赖声明 options（离 project 越近越优先）→ profile 同名依赖 options |

profile 顶层 `configs` 是共享编译默认值，展开到每个节点；顶层 `options` 不传给 package。工程自身的 configs/options 写在 `[versions.default.configs/options]`；配方可带 `versions.default.configs`（具体版本按 key 覆盖）：options 是输入给包的，写在依赖它的一侧，即工程或其他配方的 `[versions.default.deps.<name>.options]`，或 profile 的 `[packages.override.<name>.options]`。依赖表支持 `configs/options`，profile 的 `packages.override.<name>` 只覆盖依赖图中同名的包，也适用于传递依赖，不新增未使用的包。依赖声明离 project 越近，优先级越高；同深度且无法被更高优先级覆盖的标量 option 冲突会报错。configs 列表按 key 替换；options 列表按高优先级在前的顺序拼接并去重。

options 只到它被设置的那个包（工程自身的 `[options]` 只进工程的 `.gn`，不传给任何包），各后端按各自构建系统的规则原样传递，未声明的也一样：meson 对未知 option 报错，CMake 对工程从未读取的变量给出告警，GN 丢弃没有任何 `declare_args()` 声明的键。列表类型的 option 在每种构建系统里仍是列表（`-DA=a;b`、meson 的 `['a', 'b']`、GN 的 `[ "a", "b" ]`）。

```toml
[profile]
name = "debug"
toolchain = "gcc"

[configs]                 # 共享编译默认值
cflags = ["-g"]
[options]                 # 只给 project
APP_DEBUG = true
[deps.foo.configs]        # 只给 package foo
cflags = ["-Os"]
[deps.foo.options]
FEATURE = true
```

`[profile] launcher`（编译器启动器，如 `ccache`）在 `gnb config` 时解析并记入 `build.json`：省略则在 `PATH` 中依次找 `sccache`、`ccache`，都没有则不用；`""` 表示禁用；指定的启动器不在 `PATH` 中时 `config` 失败。gnb.toml 顶层有 `name`、`kind`（`source`、`binary` 或 `library`，默认 `source`）、`version`、`repos` 和可选的 `license`、`description`（自由文本，gnb 不解释；`gnb config -v` 和 `build.json` 会显示）；配方写的 `repos` 被忽略。

选定的版本记录在 `build.json` 里，`gnb build -c` 重新规划时会保留它们：只要约束仍允许，包就保持原版本，所以配方出了新版本不会改变只是清理重建的构建。要升级，就在 `gnb.toml` 里抬高约束，或重新运行 `gnb config`（它选最新的）。

已知 `${project_dir}`、`${pkgdir}`、`${srcdir}`、`${version}` 按节点来源展开，未知字面变量保持原样。仓库支持本地/file 路径、Git 和带校验的 HTTP manifest；远程仓库缓存在包缓存的 `repos/` 下；包源码由 `gnb config`（除非 `--skip`）和 `gnb package fetch` 取入缓存。Git 仓库需要 Git，扩展归档格式需要可选的 `bsdtar`。

JSON 原子写入，权限为 `0600`；新建的输出目录会写入内容为 `*` 的 `.gitignore`（已有则保留）；拒绝覆盖损坏、链接或属于其他工程的已有快照。JSON 可能包含敏感 URL/options，不应提交到版本控制。


## 环境要求

- Python >= 3.11（仅标准库；运行时不生成 `.pyc`）。
- `gn` 和 `ninja`（在 `PATH` 中）；CMake 包需要 `cmake`，meson 包需要 `meson`；C/C++ 编译器（profile 的工具链，见下）。
- 下载使用已安装的第一个 `aria2c`、`curl`、`wget`，都没有则用内置 urllib；Git 仓库和包需要 `git`；扩展归档格式需要 `bsdtar`（可选）。
- 可选：`sccache` 或 `ccache`，自动发现并作为编译器 launcher。

缺少工具时报 `gnb: error: <tool> not found on PATH; ...`，退出码 2。

## 命令

- `gnb config OUT`（别名 `f`）：生成计划、取包、配置每个包并运行 `gn gen`（见[命令入口](#命令入口)）；`-b DIR` 工程目录（缺省为当前目录），`-p FILE` profile，`-v` 打印计划概览。
- `gnb build OUT`（别名 `b`）：`-j N` 并行数，`-c` 先清理、按已记录的参数重新规划并重新配置，`-v` 显示命令。目录必须已配置；不带 `-c` 时输入自配置以来不能有变化。
- `gnb clean OUT`（别名 `c`）：清除构建产物，保留配置。
- `gnb package list|fetch|clean|remove`（别名 `p`）：管理包缓存；都支持 `-g`（使用 `~/.gnb`）。`fetch NAME [VERSION] --repos DIR_OR_URL ...` 不读工程的 `gnb.toml`：配方仓库只来自 `--repos`（必需，可重复，按序搜索）。`clean`/`remove` 需要精确版本或 `--all`，不接受版本约束：`clean` 删除解压的源码、保留下载，`remove` 删除下载的归档、保留源码。
- `gnb --version`。

错误以 `gnb: error: <message>` 打印到 stderr，退出码 2；Ctrl+C 退出码 130。结果走 stdout，其余走 stderr。命令的每个阶段只占一行（`configuring X (cmake) ✓`、`generating build files (gn) ✓`，终端下带转圈），子工具自己的输出被捕获：失败时打印，ninja 失败从第一条 `FAILED:` 开始。加 `-v` 时每个阶段先打印标题，再打印命令（`$ ...`）和子工具的实时输出。最后的 project 构建例外：始终直接显示 ninja 自己的输出（终端下带它的状态行），`-v` 只让它打印完整命令。终端下 gnb 自己的行带颜色（阶段标题青色、`✓` 绿色、`x` 和错误红色、警告黄色、命令暗色），以便和工具输出区分；设置 `NO_COLOR` 可关闭。

## Profile

profile 是 TOML 文件，用 `gnb config -p FILE` 指定（缺省为内置 `gnbuild/profiles/none.toml`，即本机工具链）：

```toml
[profile]
name = "size"                  # 缺省为文件名
toolchain = "gcc"              # 内置：host gcc clang emscripten；.toml 路径（相对本文件）；或 @包名
launcher = "sccache"           # 省略：sccache，否则 ccache，否则无；""：不用

[platform]                     # 可选，见交叉编译
os = "none"
cpu = "arm"

[configs]                      # 工程和所有包的编译选项
cflags = ["-Os", "-g"]         # 另有 cflags_c、cflags_cc、asmflags、ldflags、defines、include_dirs

[options]                      # 仅工程选项（GN 参数）
APP_DEBUG = true

[deps.mylib.options]           # 叠加到某个可达的包
FEATURE = true
```

toolchain 说明运行哪些工具：`prefix`、名字 `cc`/`cxx`/`ar`（必需）、所构建目标的可选 `sysroot`（只能配交叉 profile）和可选的 `style`（缺省 `gcc`）。它永远是带这些键的平铺 TOML 文件，在三个地方之一：

- 内置名：`gnbuild/toolchains/<名>.toml`（`host`、`gcc`、`clang`、`emscripten`）；
- 自己的 `.toml` 文件，用路径指定；相对的 `sysroot` 相对该文件；
- `@name`：包 `name` 配方旁的 `toolchain.toml`，其中 `${srcdir}`、`${pkgdir}`、`${version}` 与配方里一样展开，相对的 `sysroot` 相对解压后的包目录，且 sysroot 不能越出包。该包必须是 `kind = "binary"`。profile 因此依赖该包（不必写 `[deps]`，其他 profile 也不会下载它），`kind = "binary"` 的包会把 `exports.bindirs` 放到 `PATH`，所以文件里写 `prefix = "arm-none-eabi-"` 加 `cc = "gcc"` 即可：

```toml
# packages/a/arm-none-eabi-gcc/toolchain.toml
prefix = "arm-none-eabi-"
cc = "gcc"
cxx = "g++"
ar = "ar"
sysroot = "arm-none-eabi"   # 可选
```

CMake 和 meson 从这份定义取得工具（它们自己认识编译器）。只有 GN 需要 `style`：GN 文件 `gnbuild/backends/gn/templates/styles/<style>.gni`，它知道该编译器的命令行和文件命名（`libx.a`、`x.elf`；Windows 目标为 `x.exe`，Emscripten 为 `x.wasm`）。文件名不属于 toolchain 的配置。内置风格有 `gcc`（GCC、clang、Emscripten 配 GNU ld 或 lld）和 `darwin`（clang 配 Apple ld：整链库用 `-force_load`，共享库为 `.dylib`，可执行文件无扩展名）；别的编译器系列（MSVC、IAR）就是另一个风格文件。

各作用域及优先级见[配置解析](#配置解析)。

## 工程文件：gnb.toml

工程是含 `BUILD.gn` 的目录，可选的 `gnb.toml` 与包配方是同一种文件——同样的顶层
身份键、同样的 `[versions.*]` 表——只是读法不同：工程是树上最后一个包（不需要取
源码：源码就是工程目录，`entry` 缺省为根目录的 `BUILD.gn`）；它只有一个版本
（顶层 `version` 键，不允许 `[versions."x"]` 锁定）；它的 `repos` 列出配方仓库
（配方也可以写 `repos`，但会被忽略）：

```toml
name = "demo"                  # 必需；包名（小写字母、数字、_ . -）
version = ""                   # 工程仅有的一个版本
repos = ["packages/"]          # 配方仓库，按序搜索
description = "..."            # 可选，仅记录
license = "MIT"                # 可选，仅记录

[versions.default]             # 工程自己的表
entry = "BUILD.gn"             # 可选；缺省即根 BUILD.gn

[versions.default.deps.mylib]  # 工程使用的包
version = "^1.2"               # semver 约束；"" = 最新稳定版
options = { MYLIB_LEVEL = 2 }  # 包选项；展开 ${project_dir}
configs = { defines = ["FEATURE"] }

[versions.default.configs]     # 仅工程的编译选项
cflags = ["-O2"]
[versions.default.options]     # 仅工程的选项
DEBUG = true
```

`kind` 隐式为 `source` 且必须是（工程由 GN 自建）；`[versions.default]` 接受
配方同款字段（`url` 可指本地源码目录，`scripts` 指工程自带的 GN 文件）。旧写法
一律报错指路新写法：`[package]`（或 `[project]`）包裹表、单数的 `[version.*]`
表、顶层 `[deps]`/`[configs]`/`[options]` 表（迁到
`[versions.default.deps/configs/options]`）。

仓库条目可以是相对路径（相对工程目录）、绝对路径、`file://` URI、Git URL（`git://`、`ssh://`、`https://...git`）或带校验的 HTTP manifest。Git 仓库按 HEAD 克隆一次进缓存；仓库 URL 不带版本，不可变的锁定写在各包自己的配方里。

## 包配方：gnb.toml

配方位于 `<repo>/<p>/<pkgname>/gnb.toml`，`<p>` 是包名的首字母（`packages/l/lvgl/gnb.toml`）；直接放在 `<repo>/<pkgname>/` 下的配方找不到：

```toml
name = "mylib"                 # 必须与目录名一致
kind = "source"                # 或 "binary"（工具）、"library"（预编译库）
version = "1.2.0"              # 可选：普通依赖（"" 约束）选中的版本
license = "MIT"                # 可选，自由文本；description 同理

[versions.default]             # 所有版本的模板
url = "https://example.org/mylib-${version}.tar.gz"
entry = "CMakeLists.txt"       # 必填：由 BUILD.gn、CMakeLists.txt 或 meson.build 构建

[versions."1.2.0"]             # 具体版本，逐字段覆盖 default
hash = "..."                   # sha256（归档）或 tag/完整 commit ID（Git）

[versions.default.exports]
libs = ["mylib"]               # `default` 暴露的库目标（CMake 可省略）
```

- url 的形状决定来源：Git URL（`git://`、`ssh://`、`git+...` 或以 `.git` 结尾）浅克隆并 detach 到固定的 rev；本地目录（裸路径或 `file://`）原地使用，不探测 `.git`；其余为归档，下载后校验 sha256。`url` 中可用 `${version}`。
- 本地目录没有版本语义：只有一份固定检出；需要多份时用每版本的 `url` 覆盖。
- Git 只接受 tag 或完整 commit ID，不认分支名，因此分支永远无法劫持 tag 检出。
- 包可用 `[versions.default.deps.<name>]` 依赖其他包（与工程的 `[versions.default.deps]` 同一张表）。
- `kind = "binary"` 表示 gnb 不构建这个包，只获取：没有后端，也不注册 `BUILD.gn`。它的用途取决于被如何引用。**工具**（编译器、`ninja`、`cmake`）写 `exports.bindirs`（相对解压后包目录的目录，如 `["bin"]`），这些目录在 `gnb config`、`gnb build`、`gnb clean` 运行期间放到 `PATH` 最前，把包写进某个 `[versions.default.deps]` 即可。**工具链**是在配方旁带 `toolchain.toml` 文件的包，由 profile 用 `toolchain = "@name"` 引用。
- `kind = "library"` 是预编译库：头文件加库文件，没有人构建它，例如供应商 SDK。它不写 `entry`、不跑任何东西——配方本身就是完整描述，`gnb config` 直接渲染成 config 与 group：

```toml
[versions.default.exports]
include_dirs = ["include"]                # 相对源码目录
defines = ["VENDOR_STATIC"]
system_libs = ["m"]                       # 链接为 `-lm`

[versions."1.0.0".platform."linux-x64".exports]
libs = ["lib/libvendor.a", "lib/libhelper.a"]  # 该 target 的文件，按链接顺序
```

  `libs` 是文件（相对源码目录或绝对路径），每个都成为一个目标，名字去掉 `lib` 前缀与扩展名（`vendor`、`helper`）。同一个 SDK 视为一体：使用其中任何一个都会链接全部文件，而 GN 在 group 内链接静态库，所以顺序无关。

- 与工具不同，库按 profile 的**目标平台**选择（`[platform]`，省略时为宿主），因为它要链接进 profile 所构建的东西。它的 `platform` 表给出每个目标的文件，以及各自的 `url`/`hash`：

```toml
[versions."1.0.0".platform.none-arm]
url = "https://example.org/sdk-arm.tar.xz"
hash = "..."
```

  目标没有条目时报错，并列出目标和配方里已有的条目。
- 工具的版本可带按**宿主**（运行 gnb 的机器）划分的 `platform` 表，其中的 `url` 和 `hash` 替换该版本自己的值，因为工具按平台发布。键是 profile `[platform]` 词汇的 `<os>-<cpu>`（`linux-x64`、`mac-arm64`、`win-x64` 等）。带 `platform` 表的包必须有当前宿主的条目，否则 `gnb config` 报错并列出已有的宿主。这里是宿主，不是 profile `[platform]` 的目标。

```toml
[versions."15.3.2".platform."linux-x64"]
url = "https://example.org/toolchain-linux-x64.tar.xz"
hash = "..."
```
- `exports`：CMake 自己报告库目标、include 目录、defines、编译和链接选项（经注入的导出模块），所以 CMake 配方完全不用写 `exports`。不写 `libs` 时导出工程定义的、`all` 会构建的全部静态库和 header-only 库（不含直接或经所在目录被 `EXCLUDE_FROM_ALL` 的，也不含导入目标）；需要其他目标或要限定范围时用 `libs`。哪些目标存在由 options 决定。使用方可以按名字选任一导出目标：`gnb_package("p") { deps = [ "t" ] }`。meson 分不出公开与私有 flag，也不列出目标，所以配方必须声明 `libs` 并在旁边写出公开 flag：

```toml
[versions.default.exports]
libs = ["mylib"]                          # meson 目标名，按链接顺序
include_dirs = ["include", "${builddir}"] # 相对源码目录；也可用 ${srcdir}
defines = ["MYLIB_STATIC"]
cflags = ["-pthread"]
system_libs = ["m"]
```

GN 包与预编译库（entry 为 `BUILD.gn`）用普通的 `exports = ["gnlib"]` 目标名列表，或如上在 `exports` 表里写 `libs`。

`exports` 表可用 `libs`、`include_dirs`、`defines`、`cflags`、`ldflags`、`system_libs`（二进制包另有 `bindirs`）；各后端只用它能用的键，其余忽略。这些是**使用**这个包的人所需的要求——它的头文件要什么才能编译、它的库要什么才能链接——不是它自己构建时用的 flags（那些已经烘进归档里）。头文件需要 `-pthread` 或 `-std=c++17`、静态库需要 `-Wl,-z,defs` 的包，都在这里声明。

## 包携带的脚本

配方可以列出其脚本的 GN 文件：`scripts = ["${pkgdir}/lvgl_image.gni"]`（写在 `[versions.default]` 或具体版本里；路径可用 `${pkgdir}`、`${srcdir}`、`${version}`），每个文件围绕包自己的脚本定义模板。`BUILDCONFIG.gn` 导入静态的 `gnbuild/backends/gn/templates/package.gni`，由它逐个导入这些文件（依赖优先），所以所有 `BUILD.gn` 不用 import 就能调用这些模板；这一步不生成任何文件。模板调用哪个脚本、传什么参数是包自己的事：gnb 不透传也不检查。

模板用 `gnb_action`（来自 `package.gni`）运行包里的脚本：它是 `action`，`package = "lvgl"` 指明包，`script = "scripts/LVGLImage.py"` 相对包源码目录，其余都是 `action` 自己的参数。GN 知道的只有两个文件：`<out>/toolchain.json` 由 `templates/BUILD.gn` 读一次（它是唯一读者），就在那里构建 `gnb_toolchain`；`<out>/templates.json` 由 `BUILDCONFIG.gn` 读一次，变量名 `gnb_packages_info`。两者都随计划在配置包之前写好；包名如 `arm-none-eabi-gcc` 不是 GN 标识符，所以包是一个列表。其他 GN 文件都不碰这两个文件，开销也不随包数量增长。它是计划的数据形式：`project`（name、version、root）、`profile`（name、path）、`target`（`os`/`cpu`/`triple`）、`scripts` 和 `packages`；工具链在另一个文件里。包里有计划知道的一切——`name`、`kind`、`version`、`license`、`deps`、`entry`、`url`、`hash`、`srcdir`、`pkgdir`、`out`、`gen_dir`（= `<out>/packages/<包名>/gen`，包给自己生成内容的地方）、`configs`、`options`（`[键, 值]` 列表）——以及 `targets`：它的构建目标，每项有 `name`、`artifact`、`exported`、`link_deps` 和消费者拿到的要求（`include_dirs`、`defines`、`cflags`、`ldflags`、`lib_dirs`、`libs`、`frameworks`、`weak_frameworks`、`framework_dirs`）。两处形状由 GN 决定：键是包名或 option 名时用列表而非表（GN 拒绝非标识符的 JSON 键），浮点和超出 32 位的整数写成文本（GN 的 `read_file` 遇到它们会让整份文件不可读）。GN 没有返回值的函数，所以模板不能写成 `x = gnb_package(...)`；工程目标写在 `$target_gen_dir/$target_name` 下（根 `BUILD.gn` 是 `<out>/gen/<target>/`），与 GN 目标一致。

demo `demos/lvgl_sdl` 的 `lvgl` 配方带两个模板，任何有 lvgl 包的工程都可以照用：`lvgl_image` 和 `lvgl_font`。它们把图片和字体转成 LVGL 的 C 文件并参与编译，与 `lvgl_platform` 用的是同一批文件（`lvgl_image.gni`、`lvgl_font.gni`，以及旁边的包装脚本 `lvgl_image.py`、`lvgl_font.py`、`lvconf.py`）。`lvgl_image` 运行 LVGL 自己的 `scripts/LVGLImage.py`（运行 GN 的 Python 需要 `pypng` 和 `lz4`，真彩 PNG 转索引格式还需要 `pngquant`）；`lvgl_font` 通过 `npx` 运行 `lv_font_conv`（版本固定在 `lvgl_font.py` 里），需要 Node.js。两者都经一个小的包装脚本，因为 GN 用 Python 执行动作的脚本。

```gn
gnb_package("lvgl") {
  deps = [ "lvgl" ]               # 核心目标，下面的 `:lvgl` 指它
}

lvgl_image("assets") {
  inputs = [
    {
      src = "src/img/a.png"
      name = "img_a"              # C 符号名，文件为 <name>.c（必需）
    },
    {
      src = "src/img/b.png"
      name = "img_b"
      format = "I8"               # 这里的键只覆盖这一张图的默认值
    },
  ]
  args = {                        # 每张图的默认值，转发给转换脚本
    format = "RGB565"             # --cf（默认 ARGB8888）
    premultiply = true
  }
  deps = [ ":lvgl" ]              # 生成的源码要 include lvgl.h
}

lvgl_font("fonts") {
  inputs = [
    {
      src = "src/fonts/ui.ttf"
      name = "ui"                 # 符号是 <name>_<size>
      size = 32                   # 160 DPI 基准的逻辑尺寸
    },
  ]
  args = {
    bpp = 4
    range = "0x20-0x7F"
  }
  deps = [ ":lvgl" ]
}
```

工程的 `lv_conf.h`（lvgl 包的 `LV_BUILD_CONF_PATH` 选项）决定两件事，它变化时会重新转换。没写 `compress` 的图片在 `LV_BIN_DECODER_RAM_LOAD` 开启时用 LZ4 压缩，否则用 RLE，没有解码器就不压缩；显式写了解码器没有的 `compress` 会让构建失败。字体按 `LV_DPI_DEF` 栅格化，像素为 `max(1, (dpi * size + 80) / 160)`，所以 DPI 260 时 `size = 32` 生成 52 px；在 `args` 或某一项里写 `dpi = 160` 则按给定尺寸。没有 `lv_conf.h` 时用 LVGL 的默认值（160 DPI、不压缩）。同一目标内两项符号相同会让 `gn gen` 失败，名字不是 C 标识符则让转换失败。键就是转换器的（图片：`format`、`compress`、`align`、`background`、`premultiply`、`rgb565dither`、`nemagfx`；字体：`bpp`、`range`、`symbols`、`dpi`、`compress`、`prefilter`、`kerning`、`autohint`、`force_fast_kern_format`、`fallback`），两个 `.gni` 开头的注释列出了它们。

## 在 BUILD.gn 中引用包

```gn
gnb_package("mylib") {
}                                     # 包导出的全部目标

gnb_package("mylib") {
  deps = [ "a" ]                      # 只要导出目标 "a"
  configs = [ "b_public" ]            # 另加它的 config b_public（public_configs）
}

executable("app") {
  sources = [ "main.c" ]
  deps = [ ":mylib" ]
}
```

`gnb_package`（来自 `gnbuild/backends/gn/templates/package.gni`）指向 `gnb config` 生成的 `out/packages/<name>/BUILD.gn`。对 CMake 或 meson 包，该文件含一个 GN action（包构建出库时）、每个导出库三个 `config` 和一个 `group`，以及含全部导出目标的 `default` 组；`gnb_package("x") {}` 就是这个组，所以包自己不必再写一个。action 的输出是库文件，depfile 列出包自己的构建读过的全部文件，所以修改包的源码或头文件会触发重建。包的构建方式见[构建后端](#构建后端)。

## 输出与缓存布局

```text
<out>/                              # 输出目录（即 GN 的构建目录）
  .gn  args.gn  build.json          # GN dotfile（gnb 写入）、GN 自己的 args.gn、计划
  build.ninja  toolchain.ninja  obj/ ...
  toolchain.json                    # profile 的工具链
  templates.json                    # GN 模板要的东西：包、脚本
                                    #   （gnb config 随计划一起写）
  packages/<name>/BUILD.gn          # 一个包在 GN 构建中的注册文件
  packages/<name>/package.gn        # GN 包自己那次 gn gen 的 .gn
  packages/<name>/build/            # 包自己的构建目录（gn ninja、cmake、meson）
  packages/<name>/gen/              # 该包 GN action 的 depfile

./.gnb/（加 -g 为 ~/.gnb）          # 包缓存，config 时固定
  downloads/<pkg>/<version>/<sha256>.<ext>   # 已下载归档（下载中为 .part）
  packages/<pkg>/<version>/         # 解压或检出的源码
  packages/<pkg>/<version>/.gnb     # 身份标记（TOML：url、hash、version）
  repos/<sha256(url)>/              # 克隆的远程配方仓库
    snapshots/<commit>/  refs.json
```

只复用内容完整且身份（`.gnb` 标记：url + hash）一致的条目；同版本身份冲突会报错并要求删除缓存条目。归档成员在解压前校验符号链接逃逸和路径穿越；硬链接只在指向同一归档内的普通文件时接受（工具链常这样打包），设备文件和 fifo 一律拒绝。仓库按 HEAD 克隆一次并按 URL 缓存；上游推送新提交不会更新缓存，需先删除。

## demo

只在源码仓库里（wheel 和源码发行包都不含）；在仓库根目录运行。

- `demos/hello`：纯本地构建、无包——`gnb config out -b demos/hello`，再 `gnb build out`；`-p demos/hello/profiles/debug.toml` 或 `size.toml` 选择 profile。
- `demos/pkg_app`：GN 原生（`gnlib`）与 CMake（`multi`，`deps = ["a"]` 选择性导出）混用。
- `demos/meson_app`：meson 包，含配方 `exports` 表与包选项。
- `demos/host_app`：CMake 包含 configure 期生成头（导出的 include 目录覆盖 build 目录）。
- `demos/arm_fw`：固件库使用 CMake 包；`-p demos/arm_fw/profiles/arm.toml` 用 Arm 的 GCC 工具链包（`toolchain = "@arm-none-eabi-gcc"`、`[platform]`）为裸机 ARM 交叉构建。
- `demos/lvgl_sdl`：真实 LVGL 9.6.0 验收 demo（507 目标规模，用含 demos 的完整源码归档，选项如 `LV_BUILD_CONF_PATH`）。`-p demos/lvgl_sdl/profiles/debug.toml` 构建原生 SDL2 程序（需要 cmake 与 SDL2 开发文件）；`-p demos/lvgl_sdl/profiles/html.toml` 用 Emscripten 构建单文件 `lvgl_demo.html`（`[platform] os = "wasm"`、`cpu = "wasm32"`，SDL2 来自 `-sUSE_SDL=2`；首次运行 emscripten 会先构建它的系统库）。`gnb package fetch lvgl --repos demos/lvgl_sdl/packages` 可独立使用。

## 许可

MIT。
