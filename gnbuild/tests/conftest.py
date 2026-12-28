"""Shared fixtures: offline HTTP server, throwaway Git repositories, recipe helpers."""

import http.server
import io
import os
import re
import shutil
import subprocess
import tarfile
import threading
from pathlib import Path

import pytest

from gnbuild import log

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
needs_axel = pytest.mark.skipif(shutil.which("axel") is None, reason="axel not installed")
needs_aria2c = pytest.mark.skipif(shutil.which("aria2c") is None, reason="aria2c not installed")
needs_bsdtar = pytest.mark.skipif(shutil.which("bsdtar") is None, reason="bsdtar not installed")
needs_clang = pytest.mark.skipif(shutil.which("clang") is None, reason="clang not installed")
needs_gn = pytest.mark.skipif(shutil.which("gn") is None, reason="gn not installed")
needs_ninja = pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja not installed")


def _cmake_supported() -> bool:
    """CMake 4.3 and newer import CPS packages in `find_package`; gnb refuses older ones."""
    if shutil.which("cmake") is None:
        return False
    version = subprocess.run(
        ["cmake", "--version"], capture_output=True, text=True
    ).stdout.split()[2]
    major, minor = (int(part) for part in version.split(".")[:2])
    return (major, minor) >= (4, 3)


needs_cmake = pytest.mark.skipif(
    not _cmake_supported(), reason="CMake 4.3 or newer is required"
)
needs_meson = pytest.mark.skipif(shutil.which("meson") is None, reason="meson not installed")
needs_cc = pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler (cc)")
needs_arm_gcc = pytest.mark.skipif(
    shutil.which("arm-none-eabi-gcc") is None, reason="arm-none-eabi-gcc not installed"
)
needs_emcc = pytest.mark.skipif(shutil.which("emcc") is None, reason="emscripten not installed")
needs_wget = pytest.mark.skipif(shutil.which("wget") is None, reason="wget not installed")


@pytest.fixture(autouse=True)
def quiet_log():
    """Every test starts and ends at the default (non-verbose) log level."""
    log.configure(False)
    yield
    log.configure(False)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path_factory):
    """Keep user and machine settings (git config, proxies, gnb variables, colours) out of
    the tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GNB_DOWNLOADER", "GNB_URL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("NO_COLOR", "1")  # the colour tests unset it


class Server:
    """Serves `files` (path -> bytes) over HTTP with Range support; records every request."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.requests: list[tuple[str, str | None, str | None]] = []  # path, User-Agent, Range
        self.ranges = True
        self.budget: int | None = None  # bytes left to serve; at zero connections are dropped
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                server.requests.append(
                    (self.path, self.headers.get("User-Agent"), self.headers.get("Range"))
                )
                data = server.files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                if server.budget == 0:
                    self.close_connection = True  # nothing more is served: no response at all
                    return
                start, rng = 0, self.headers.get("Range")
                if rng and server.ranges:
                    start = int(re.match(r"bytes=(\d+)-", rng).group(1))
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header(
                        "Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}"
                    )
                else:
                    self.send_response(200)
                body = data[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if server.budget is not None:
                    sent, server.budget = body[: server.budget], max(0, server.budget - len(body))
                    self.wfile.write(sent)  # shorter than Content-Length: an interrupted transfer
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"


@pytest.fixture
def server():
    srv = Server()
    yield srv
    srv.httpd.shutdown()
    srv.httpd.server_close()


class TempGitRepo:
    def __init__(self, path: Path):
        self.path = path
        self.url = f"file://{path}"
        self._git("init", "-q")

    def _git(self, *args) -> str:
        cmd = ["git", "-C", str(self.path), "-c", "user.email=t@t", "-c", "user.name=t", *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, content: str, tag: str | None = None) -> str:
        (self.path / "a.txt").write_text(content)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", content)
        if tag:
            self._git("tag", tag)
        return self._git("rev-parse", "HEAD")


@pytest.fixture
def git_repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    path = tmp_path / "gitsrc"
    path.mkdir()
    return TempGitRepo(path)


def tarball(files: dict[str, str], top: str = "lib") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def write_recipe(
    repo: Path, name: str, versions: dict, url: str = ".", *, kind: str = "source",
    entry: str = "BUILD.gn", extra: str = "", **default,
) -> Path:
    """Write <repo>/<first letter>/<name>/gnb.toml.

    `versions` maps a version to extra TOML lines (str), or to a dict with "body" (lines) and
    "deps" (package -> constraint, or (constraint, extra TOML lines for that dependency)).
    `default` adds string fields and `extra` raw lines to [versions.default].
    """
    directory = repo / name[0] / name
    directory.mkdir(parents=True, exist_ok=True)
    text = (
        f'name = "{name}"\nkind = "{kind}"\n[versions.default]\nurl = "{url}"\n'
        f'entry = "{entry}"\n'
    )
    for key, value in default.items():
        text += f'{key} = "{value}"\n'
    text += extra
    for version, spec in versions.items():
        spec = dict(spec) if isinstance(spec, dict) else {"body": spec}
        text += f'[versions."{version}"]\n{spec.pop("body", "")}'
        for dep, constraint in spec.pop("deps", {}).items():
            constraint, more = constraint if isinstance(constraint, tuple) else (constraint, "")
            text += f'[versions."{version}".deps.{dep}]\nversion = "{constraint}"\n{more}'
    (directory / "gnb.toml").write_text(text)
    return directory


def write_project(root: Path, deps: str = "", repos=("packages",), name: str = "app") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    listed = ", ".join(f'"{r}"' for r in repos)
    deps = deps.replace("[deps.", "[versions.default.deps.")
    (root / "gnb.toml").write_text(
        f'name = "{name}"\nrepos = [{listed}]\n[versions.default]\n{deps}'
    )
    return root


# ---- native projects: a GN project whose packages are built by GN, CMake or meson

def write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


CMAKE_CALC = {
    "CMakeLists.txt": """cmake_minimum_required(VERSION 3.19)
project(calc C)
option(CALC_BONUS "adds a public define" OFF)
add_library(base STATIC base.c)
target_include_directories(base PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include)
target_compile_definitions(base PUBLIC BASE_PUB=1 PRIVATE BASE_PRIV=1)
add_library(calc STATIC calc.c)
target_link_libraries(calc PUBLIC base)
target_compile_definitions(calc PUBLIC CALC_PUB=2 PRIVATE CALC_PRIV=3)
if(CALC_BONUS)
  target_compile_definitions(calc PUBLIC BONUS=100)
endif()
""",
    "include/base.h": "int base_value(void);\n",
    "base.c": "#include \"base.h\"\nint base_value(void) { return BASE_PRIV + 1; }\n",
    "calc.c": (
        "#include \"base.h\"\nint calc(void) { return base_value() * 10 + CALC_PRIV + CALC_PUB; }\n"
    ),
}
CALC_MAIN = """#include <stdio.h>
#include "base.h"
int calc(void);
#ifdef BASE_PRIV
#error "a private define of base leaked to the consumer"
#endif
#ifdef CALC_PRIV
#error "a private define of calc leaked to the consumer"
#endif
#if !defined(BASE_PUB) || !defined(CALC_PUB)
#error "a public define did not reach the consumer"
#endif
#ifndef BONUS
#define BONUS 0
#endif
int main(void) { printf("%d\\n", calc() + BONUS); return 0; }
"""
MESON_MESH = {
    "meson.build": """project('mesh', 'c')
greeting = get_option('greeting')
mesh = static_library('mesh', 'mesh.c', include_directories: include_directories('include'),
  c_args: ['-DGREETING="' + greeting + '"', '-DMESH_PRIV=1'])
""",
    "meson_options.txt": "option('greeting', type: 'string', value: 'hi')\n",
    "include/mesh.h": "const char *mesh_greeting(void);\n",
    "mesh.c": "#include \"mesh.h\"\nconst char *mesh_greeting(void) { return GREETING; }\n",
}
MESH_MAIN = """#include <stdio.h>
#include "mesh.h"
#ifndef MESH_PUB
#error "the recipe's public define did not reach the consumer"
#endif
#ifdef MESH_PRIV
#error "a private define of the meson target leaked to the consumer"
#endif
int main(void) { printf("%s\\n", mesh_greeting()); return 0; }
"""
GN_STAR = {
    "BUILD.gn": """declare_args() { star_level = 1 }
config("star_public") { include_dirs = [ "include" ]  defines = [ "STAR_LEVEL=$star_level" ] }
source_set("star") { sources = [ "star.c" ]  public_configs = [ ":star_public" ] }
""",
    "include/star.h": "int star_level(void);\n",
    "star.c": "#include \"star.h\"\nint star_level(void) { return STAR_LEVEL; }\n",
}
STAR_MAIN = (
    '#include <stdio.h>\n#include "star.h"\n'
    'int main(void) { printf("%d\\n", star_level()); return 0; }\n'
)


def write_native_project(
    root: Path, packages: dict[str, dict], main_c: str, deps: str = ""
) -> Path:
    """A GN project `app` (main.c) that uses `packages`: name -> {"files": {...}, "entry": ...,
    "exports": TOML lines inside [version.default.exports]}. Sources live beside the project."""
    root.mkdir(parents=True, exist_ok=True)
    write_project(root, deps or "".join(f"[versions.default.deps.{name}]\n" for name in packages))
    gn = "".join(f'gnb_package("{name}") {{}}\n' for name in packages)
    gn += 'executable("app") {\n  sources = [ "main.c" ]\n  deps = [ %s ]\n}\n' % ", ".join(
        f'":{name}"' for name in packages
    )
    write_files(root, {"BUILD.gn": gn, "main.c": main_c})
    for name, spec in packages.items():
        source = root / "third_party" / name
        write_files(source, spec["files"])
        recipe = write_recipe(
            root / "packages", name, {"1.0.0": ""}, url=str(source),
            entry=spec.get("entry", "BUILD.gn"),
        )
        (recipe / "gnb.toml").write_text(
            (recipe / "gnb.toml").read_text()
            + f"[versions.default.exports]\n{spec.get('exports', f'libs = [{name!r}]')}\n".replace(
                "'", '"'
            )
        )
    return root
