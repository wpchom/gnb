# gnb

中文参考。英文参考是 `README.md`，随仓库与源码发行包提供。

gnb 是一个基于 GN 与 Ninja 的包构建工具：把包的版本解析成构建计划、按各包自己声明的构建系统获取并配置每一个包、再把整体接成一个 Ninja 构建、最后构建工程本身。包可以由 GN、CMake 或 meson 构建，也可以完全不构建（预编译工具链与厂商库）。要求 Python >= 3.11，只用标准库。版本：0.1.10。

## 环境要求

- Python >= 3.11（只用标准库；`./gnb.py` 启动器不产生 `.pyc` 文件）。
- `PATH` 上的 `gn` 与 `ninja`；CMake 包需要 `cmake` 4.3 或更新版本、meson 包需要 `meson`；C/C++ 编译器（profile 的工具链）。
- 下载用已安装者中靠前的 `aria2c`、`curl`、`wget`，都没有则用内置 urllib 客户端；Git 源码需要 `git`；扩展归档格式需要可选的 `bsdtar`。
- 可选：`sccache` 或 `ccache`，自动发现并用作编译启动器。

工具缺失时输出 `gnb: error: <tool> not found on PATH; ...`，退出码 2。

## 命令

```text
gnb config OUTDIR [-b DIR] [-p FILE] [--configs KEY=TOML] [--options KEY=TOML]
               [-x PROXY] [-j N] [--skip] [-v]   # 别名: f
gnb build OUTDIR [-j N] [-c] [-v]                        # 别名: b
gnb clean OUTDIR [-v]                                    # 别名: c
gnb package list|fetch|clean|remove ... [-b DIR]      # 别名: p
```

所有命令支持 `--help`；顶层入口支持 `--version`。

- `gnb config OUTDIR` 制定计划、把每个包的源码取进缓存（依赖优先；`-x` 指定代理，缺省 `$GNB_URL_PROXY`；`-j N` 每个下载的连接数，缺省 8）、配置每个包并运行 `gn gen`。`-b DIR` 工程目录（缺省当前目录），`-p FILE` profile。`--skip` 不取源码（源码必须已在缓存）。包缓存由工程 `gnb.toml` 的 `cache` 指定，是相对该文件的路径；不写则为 `~/.gnb`。缓存缺少的条目先到 `~/.gnb` 查找，命中则就地使用、不再下载。
- `gnb build OUTDIR` 构建。`-j N` 并行数；`-c` 按记录的参数重新计划并先重新配置；不带 `-c` 时输入自 `config` 起不得变化。
- `gnb clean OUTDIR` 删除构建产物，保留配置。
- `gnb package ...` 只管理某个工程自己的包缓存，即其 `gnb.toml` 用 `cache` 指定的那一份（`-b DIR` 指定工程，缺省当前目录）。它绝不作用于全局 `~/.gnb`：工程的 `gnb.toml` 没写 `cache`、或目录里没有 `gnb.toml`，都直接报错而不是去猜。`list`、`clean`、`remove` 只作用于这一份。`fetch NAME [VERSION] --repos DIR_OR_URL ...` 的配方仓库只来自 `--repos`，并且和构建一样复用 `~/.gnb` 里已有的内容。`clean`/`remove` 需要精确版本或 `--all`，绝不接受约束：`clean` 删解压源码保留下载，`remove` 删下载保留源码。

下载从不重试：失败立即报错。两个命令同时把同一个包取进一份缓存时排队进行（缓存 `.locks` 下每个条目一把锁），第二个读到的就是已发布的条目，不会失败。可续传工具的部分文件保留，再次运行命令即续传；只对停滞超时、绝不限制总时长（走各工具自己的空闲超时：curl `--speed-limit/--speed-time`、aria2c `--lowest-speed-limit`、wget `--read-timeout`），慢链路上的大包仍能完成。`GNB_DOWNLOADER=<name>` 强制指定下载器（axel 只能这样用：它开传后无限重试，不会被自动选中）。

错误以 `gnb: error: <message>` 输出到 stderr、退出码 2；Ctrl+C 退出码 130。结果走 stdout，其余走 stderr——所以 `gnb build out > log.txt` 得到空文件（构建没有结果值）；要留日志用 `gnb build out 2> log.txt` 或 `gnb build out > log.txt 2>&1`，后者也包含子工具自己的输出。命令的每个阶段一行（`configuring X (cmake) ✓`），终端上有转圈、按阶段着色（抓取蓝、配置品红、构建青、清理黄；`NO_COLOR` 关闭颜色）；子工具输出被捕获、失败时打印（ninja 失败从第一条 `FAILED:` 起）。`-v` 显示命令与实时工具输出。最后的工程构建始终显示 ninja 自己的输出。

## 构建如何接线

工程本身永远由 GN 构建。每个包由其配方 `entry` 选择的后端处理，且每个包都是黑盒、在 `packages/<name>/build/` 下有自己的构建目录。每个目标一个 GN action 运行该包自己的 ninja；其 depfile 记录该包构建读入的一切，改包内源码即触发重建。包的构建目录只对应它自己：注册文件对其他包的文件一律用绝对路径；工程使用 `packages/<name>/` 下的完整注册，包自己的 `gn gen` 通过 `gnb_package_dir` 使用 `interfaces/<name>/` 下的纯接口注册，所以不会在 `packages/<name>/build/` 下再生成 `packages/`。包间接口以 CPS 文件（`.cps`，标准包描述格式）传递：包自己的后端写出使用它所需的一切（头文件目录、宏定义、flags、库），`gnb config` 在写消费者 `BUILD.gn` 看到的注册文件时把链接闭包折叠在一起。

`gnb_package("mylib") { ... }`（来自每个 `BUILD.gn` 无需 import 即可使用的 `package.gni` 模板）对应一个导出库，或包导出全部目标的 `default` 组：

```gn
gnb_package("mylib") {
}                                     # 包导出的全部内容

gnb_package("mylib") {
  deps = [ "a" ]                      # 只取导出目标 "a"
  configs = [ "b_public" ]            # 另加它的 config b_public（public_configs）
}

executable("app") {
  sources = [ "main.c" ]
  deps = [ ":mylib" ]
}
```

链接器找不到引用的静态库会被丢弃，所以“只做注册”的库（构造函数、字体表、插件表）会从链接里消失。`gnb_whole_config` 点名这些库并整链它们——写 `"<包>:<目标>"`、从不写路径，且无论该包是否导出此目标：

```gn
gnb_whole_config("whole_lvgl") {
  libs = [ "lvgl:lvgl_demos" ]
}

executable("app") {
  sources = [ "main.c" ]
  deps = [ ":lvgl" ]
  configs += [ ":whole_lvgl" ]        # 用 `+=`：默认已有一个 config
}
```

它查的表是 `gnb_pkg_archives`，每次 `gn gen` 由一次 `exec_script` 从各包的 `.cps` 文件现查（每个静态库，所以无论该包是否导出它都在表里）；链接器拼写留在 toolchain style 的 `gnb_style_whole` 里（gcc 是 `-Wl,--whole-archive` … `-Wl,--no-whole-archive`，Apple ld 是每个归档前一个 `-Wl,-force_load`）。一个 `gnb_whole_config` 里重复点名的库只整链一次；从两个不同 config 点名同一库会整链两次（构造函数跑两次、符号冲突）。

### 交叉构建

profile 以 GN 自己的词汇声明构建目标平台，gnb 为每个后端翻译（GN `target_os`/`target_cpu`、CMake `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR`、生成的 meson 交叉文件）：

```toml
[profile]
toolchain = "@arm-none-eabi-gcc"   # 运行哪些工具：内置名、工具链 .toml 或 @package

[platform]                        # 为谁构建；省略：本机
os      = "none"                  # linux win mac android none（裸机）wasm（Emscripten）；与 cpu 同进同出
cpu     = "arm"                   # x86 x64 arm arm64 mipsel mips64el s390x riscv32 riscv64 loong64 wasm32
triple  = "thumbv7m-none-eabi"    # 可选，仅 clang 系编译器：作为 --target= 传递
```

sysroot——目标的库与 pkg-config 文件的搜索处——属于工具链而非 profile：先取工具链声明的，否则编译器 `-print-sysroot` 报告的，再没有就什么都找不到。

## gnb.toml：工程与配方同一语法

工程是有 `BUILD.gn` 的目录；配方在 `<repo>/<首字母>/<包名>/gnb.toml`。两者是同一种文件：顶层身份键加 `[versions.*]` 表。只是读取不同——工程是树上最后一个包（没有谁获取它：源码就是工程目录，entry 缺省根 `BUILD.gn`），只有一个版本（顶层 `version` 键，不允许 `[versions."x"]` pin），且它的 `repos` 列出配方仓库（配方也可以写 `repos`；被忽略）。

工程的 `gnb.toml`：

```toml
name = "demo"                  # 必填；包名字（小写字母、数字、_ . -）
version = ""                   # 工程唯一的版本
repos = ["packages/"]          # 配方仓库，按序搜索
cache = ".gnb"                  # 包缓存：相对本文件的路径；省略则为 ~/.gnb
description = "..."            # 可选，仅记录
license = "MIT"                # 可选，仅记录

[versions.default]             # 工程自己的表
entry = "BUILD.gn"             # 可选；缺省根 BUILD.gn

[versions.default.deps.mylib]  # 工程使用的包
version = "^1.2"               # semver 约束；"" = 配方默认 pin，否则最新稳定版
options = { MYLIB_LEVEL = 2 }  # 包的 options；展开 ${project_dir}
configs = { defines = ["FEATURE"] }
platform = "linux"            # 仅对部分目标生效：<os>（其所有 cpu）、<os>-<cpu>，或二者的列表

[versions.default.configs]     # 仅工程的编译 flags
cflags = ["-O2"]
[versions.default.options]     # 仅工程的 options（GN 参数）
DEBUG = true
```

包配方的 `gnb.toml`：

```toml
name = "mylib"                 # 必须与目录名一致
kind = "source"                # 或 "binary"（工具）、"library"（预编译库）
version = "1.2.0"              # 可选：普通依赖（"" 约束）选中的 pin
license = "MIT"                # 可选，自由文本；description 同

[versions.default]             # 所有版本的模板
url = "https://example.org/mylib-${version}.tar.gz"
entry = "CMakeLists.txt"       # 必填：BUILD.gn、CMakeLists.txt 或 meson.build

[versions."1.2.0"]             # pin，逐字段覆盖 default
hash = "..."                   # sha256（归档）或 tag/完整 commit ID（Git）

[versions.default.exports]
libs = ["mylib"]               # `default` 暴露的库目标（CMake 可省）
```

- URL 形状决定源码种类：Git URL（`git://`、`ssh://`、`git+...` 或 `.git` 结尾）浅克隆并 detach 到 pin 的版本（tag 或完整 commit ID——绝不接受分支名）；本地目录（裸路径或 `file://`）原地使用；其余是归档，下载并校验 sha256。`url` 里展开 `${version}`。
- `[versions.default.options]` 声明包的 options 及默认值：bool 与消费者的请求取 `or`（特性最大化）、list 取并集、其余所有请求必须全等——冲突时报错指路 profile 的 `[packages.override.<name>]`。profile 的 `[packages] strict = true` 使未声明的 option 成为错误。
- `exports` 含 `libs`、`include_dirs`、`defines`、`cflags`、`ldflags`、`frameworks` 与 `system_libs`（binary 包的 `bindirs`）；各后端用自己认识的键、忽略其余。这些是*使用*该包的要求。CMake 自己报告（经注入的导出模块），CMake 配方可以完全不写 `exports`；meson 的从其构建文件的 `declare_dependency()` 字面量读取、表是回退；GN 包与预编译库用 `libs` 报目标名。
- 包按其构建系统查找任何包的方式查找 gnb 依赖，且只用这种方式——依赖的任何东西都不会被放到包的命令行上：GN 用 `gnb_package("<name>")`，CMake 用 `find_package(<name>)` 及其导入目标，meson 用 `dependency('<name>')`（每个包都得到给 CMake 的 `.cps` 和给 meson 的 `.pc`）。
- 依赖条目的 `platform` 指定它生效的目标：`<os>`（其所有 cpu）、`<os>-<cpu>`，或二者的列表（名字与 `[platform]` 一致）。不为 profile 的目标（原生构建时为本机）生效的依赖不进入计划，所以一个包可以按平台声明不同的依赖。
- `kind = "binary"` 表示 gnb 不构建该包、只获取。**工具**列 `exports.bindirs`（gnb 运行期间置于 `PATH`）；**工具链**是配方旁带 `toolchain.toml` 的 binary 包，由 profile 的 `toolchain = "@name"` 使用。工具的版本可按**宿主**带 `platform` 表（`[versions."15.3.2".platform."linux-x64"]` 含 `url`/`hash`），工具按平台分发。
- `kind = "library"` 是预编译库：没有任何构建，所以不写 `entry`。配方旁的 `BUILD.gn` 就是其描述（写入时替换 `${srcdir}`、`${pkgdir}`、`${version}`、`${project_dir}`）：它的 `default` 组声明包导出什么，config 里的 `libs`、`include_dirs`、`defines` 声明使用它需要什么。按目标区分时放进 `platform` 表，为每个 `<os>-<cpu>`（按 profile 的**目标**，本机构建时按本机）选 `url`/`hash`：

```gn
# <配方目录>/BUILD.gn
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

- 配方可列出随包分发的 GN 模板文件 `scripts = ["${pkgdir}/lvgl_image.gni"]`；`BUILDCONFIG.gn` 逐个 import（依赖优先），所有 `BUILD.gn` 无需 import 即可调用。模板运行什么完全是包自己的事：gnb 不传递、不检查。

配置作用域，从低到高：

| 输出 | 输入 |
|---|---|
| `project.configs` | profile 共享 configs → 工程 configs → CLI configs |
| `project.options` | 工程 options → profile options → CLI options |
| `packages.<name>.configs` | profile 共享 configs → 选定配方 configs → 依赖 configs → profile override |
| `packages.<name>.options` | 依赖 options（离工程近者胜）→ profile override |

profile 的 `[packages.override.<name>]` 叠加任意可达包（含传递的）而不引入未使用的依赖：其 `options`/`configs` 整 key 替换，其 `version` 并入约束。configs 列表按 key 归并（去重）；options 按声明的类型处理。

## Profile

profile 是一个 TOML 文件，由 `gnb config -p FILE` 选择（缺省内置的 `gnbuild/profiles/none.toml`，本机工具链）：

```toml
[profile]
name = "size"                  # 缺省：文件名
toolchain = "gcc"              # 内置：host gcc clang emscripten；.toml 路径；或 @package
launcher = "sccache"           # 省略：sccache，否则 ccache，再否则无；""：无

[platform]                     # 可选，见交叉构建
os = "none"
cpu = "arm"

[configs]                      # 工程与所有包的编译 flags
cflags = ["-Os", "-g"]         # 还有 cflags_c、cflags_cc、asmflags、ldflags、defines、include_dirs

[options]                      # 仅工程的 options（GN 参数）
APP_DEBUG = true

[packages]                     # 包树的策略
strict = true                  # options 必须由配方声明

[packages.override.mylib.options]   # 裁决者，作用于这个可达的包
FEATURE = true
```

工具链声明运行哪些工具：`prefix`、`cc`/`cxx`/`ar`（必需）、可选 `sysroot` 与 `style`（缺省 `gcc`）。它永远是平铺的 TOML 文件，三种来源：

- 内置名：`gnbuild/toolchains/<name>.toml`（`host`、`gcc`、`clang`、`emscripten`）；
- 自己的 `.toml` 文件，按路径给出（相对 `sysroot` 相对该文件）；
- `@name`：包 `name` 的配方旁的 `toolchain.toml`（该包必须是 `kind = "binary"`）；`${srcdir}`、`${pkgdir}`、`${version}` 与配方一致地展开，sysroot 必须留在包内。profile 随之依赖该包，无需 `[versions.default.deps]` 条目。

```toml
# packages/a/arm-none-eabi-gcc/toolchain.toml
prefix = "arm-none-eabi-"
cc = "gcc"
cxx = "g++"
ar = "ar"
sysroot = "arm-none-eabi"   # 可选

# 只有当链接器的整链拼写与 style 不同时才写（Apple ld、MSVC）：
# [whole_archive]
# begin = ["-Wl,-force_load"]      # 有括号形式的链接器
# each = []                        # 没有的话就是每个归档前一个 flag
# end = []
```

只有 GN 需要 `style`：`gnbuild/backends/gn/templates/styles/<style>.gni` 认得编译器的命令行与文件命名。内置样式：`gcc` 与 `darwin`（Apple ld 的 clang）；别的编译器家族（MSVC、IAR）就是另一个样式文件。

`gcc` 样式服务于 GCC/clang/Emscripten。`--whole-archive` … `--no-whole-archive` 就是 GCC 自己的拼写，它背后的链接器（GNU ld、gold、lld、wasm-ld）都接受，所以一个样式足够。链接器与样式不同的工具链用 `[whole_archive]` 自行写出：`begin`，然后每个归档（链接器没有成对形式时用 `each` 放在归档前），最后 `end`。Apple ld 是每个归档前一个 `-force_load`，MSVC `link` 是 `/WHOLEARCHIVE`。

## 输出与缓存布局

```text
<outdir>/                              # 输出目录（GN 的构建目录）
  .gn  args.gn  build.json          # GN dotfile（gnb 写）、GN 的 args.gn、计划
  build.ninja  toolchain.ninja  obj/ ...
  packages/<name>/info.gni           # GN 模板所需：该包的信息（源目录、配方目录、选项）
  packages/<name>/BUILD.gn          # 完整注册（工程图：action + 输出）
  interfaces/<name>/BUILD.gn        # 仅接口注册（包的 gn gen 导入）
  packages/<name>/build/.gn         # GN 包自己构建的 .gn
  packages/<name>/build/            # 该包自己的构建目录
  packages/<name>/build/gen/        # 该包各 GN action 的 depfile 及 GN 生成文件
  packages/<name>/cps/              # 该包的 CPS 文件（其接口）

~/.gnb/ （或 `cache` 指定的目录）   # 包缓存，config 时固定
  downloads/<pkg>/<version>/<sha256>.<ext>   # 下载的归档（下载中为 .part）
  packages/<pkg>/<version>/         # 解压或检出的源码
  repos/<sha256(url)>/              # 克隆的远端配方仓库
  .locks/<sha256(条目)>             # 正在拉取的条目各一把；锁文件保留
```

只有身份匹配的完整内容被复用；工程缓存里同版本身份冲突是要求删除缓存条目的错误（`~/.gnb` 里身份不同的条目直接跳过，工程缓存下载自己的）。归档成员解压前校验符号链接逃逸与路径穿越；仓库按 URL 克隆一次并缓存。

选定的版本记入 `build.json`，`gnb build -c` 保持它们（配方的新版本不会移动一个已有构建）。`build.json` 以 `0600` 权限原子写入；新建输出目录自动写入含 `*` 的 `.gitignore`。它可能含敏感 URL/options，不应提交。

已知的占位符：`${project_dir}`、`${pkgdir}`、`${srcdir}` 与 `${version}`，按节点各自的来源展开；未识别的按字面保留。

## Demo

只在源码仓库（wheel 与源码发行包不含）；在仓库根运行。全部 demo 的配方都在仓库根部的
`packages/` 下，每个 demo 以 `repos = ["../../packages"]` 指向它；它们共用仓库根的 `.gnb`
包缓存（`cache = "../../.gnb"`），工具链与 LVGL 只取一次。

- `demos/hello`：纯本地构建、无包——`gnb config outdir -b demos/hello`，然后 `gnb build outdir`。
- `demos/pkg_app`：GN 原生（`gnlib`）与 CMake（`multi`、选择性 `deps = ["a"]`）包混合。
- `demos/meson_app`：带配方 `exports` 表与包 option 的 meson 包。
- `demos/host_app`：含 configure 时生成头文件的 CMake 包（导出的头文件目录覆盖构建目录）。
- `demos/arm_fw`：使用 CMake 包的固件库；`-p demos/arm_fw/profiles/arm.toml` 用 Arm 的 GCC 工具链包交叉构建裸机 ARM。
- `demos/lvgl_sdl`：真实 LVGL 9.6.0 验收 demo（507 目标规模）。`-p demos/lvgl_sdl/profiles/debug.toml` 构建本机 SDL2 应用（需要 cmake 与 SDL2 开发文件）；`-p demos/lvgl_sdl/profiles/html.toml` 用 Emscripten 构建单个 `lvgl_demo.html`。其配方（`packages/l/lvgl`）带 `lvgl_image`/`lvgl_font` 模板（图片与字体转成 LVGL C 文件）。

## 已知限制

- gnb 不保留向后兼容：旧输入（`gnb.toml` 形态、`build.json`）停止工作，报错说明该写什么；没有任何翻译。
- 工具链周边的工具（产出 bin/hex/反汇编的 objcopy、objdump）尚无工具链无关的命名方式；需要它们的 `BUILD.gn` 只能自己拼写工具。
- meson 的接口从其构建文件里拼写出的 `declare_dependency()` 字面量读取；用 meson 语言计算出的依赖（循环、`if`、`run_command` 的变量）回退到配方的 `exports` 表。
- 源码归档按下载到的原样使用：配方不能打补丁；归档只有一个 `url`（没有镜像回退列表）。
- axel 跨运行续传、真实网络协议上的 Git，不在离线测试套件覆盖内。

## 许可

MIT。
