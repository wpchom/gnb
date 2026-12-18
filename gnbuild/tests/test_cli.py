import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import gnbuild
from gnbuild.backends.project import OutputDir
from gnbuild.commands import Command
from gnbuild.package.cache import Cache
from gnbuild.package.download import DownloadSettings
from gnbuild.plan import Plan, target

from .conftest import (
    needs_aria2c, needs_axel, needs_git, needs_wget, tarball, write_files, write_project,
    write_recipe,
)

ROOT = Path(gnbuild.__file__).resolve().parent.parent


def gnb(capsys, *argv):
    code = gnbuild.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestEntryPoint:
    def test_version(self, capsys):
        with pytest.raises(SystemExit) as exit_:
            gnbuild.main(["--version"])
        assert exit_.value.code == 0 and gnbuild.__version__ in capsys.readouterr().out

    @pytest.mark.parametrize("argv", [[], ["bogus"], ["config"], ["package"], ["package", "bogus"]])
    def test_usage_errors_exit_with_status_2(self, capsys, argv):
        with pytest.raises(SystemExit) as exit_:
            gnbuild.main(argv)
        assert exit_.value.code == 2

    @pytest.mark.parametrize(
        "argv", [["build", "out"], ["b", "out", "-c", "-v"], ["clean", "out"], ["c", "out"]]
    )
    def test_build_and_clean_of_an_unconfigured_directory_fail_cleanly(self, capsys, work, argv):
        code, _, err = gnb(capsys, *argv)
        assert code == 2 and err.startswith("gnb: error: ") and "run `gnb config` first" in err
        assert not (work / "out").exists()

    def test_commands_are_injected(self, capsys):
        class Hello(Command):
            name = "hello"
            alias = "h"

            def run(self, args):
                print("hello")

        assert gnbuild.main(["h"], commands=[Hello()]) == 0
        assert capsys.readouterr().out == "hello\n"

    def test_ctrl_c_exits_with_130_and_no_traceback(self, capsys):
        class Slow(Command):
            name = "slow"

            def run(self, args):
                raise KeyboardInterrupt

        assert gnbuild.main(["slow"], commands=[Slow()]) == 130
        assert capsys.readouterr().err == "gnb: error: interrupted\n"

    def test_a_reader_closing_stdout_is_not_a_traceback(self, work):
        for name in ("alpha", "beta", "gamma"):
            (Path.home() / ".gnb" / "packages" / name / "1.0.0").mkdir(parents=True)
        process = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "gnb.py"), "package", "list"],
            cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        process.stdout.close()  # what `| head -1` does once it has its line
        err = process.stderr.read()
        assert process.wait() == 2
        assert "BrokenPipe" not in err and "Traceback" not in err

    def test_launcher_script_runs(self, tmp_path):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "gnb.py"), "--version"], capture_output=True, text=True
        )
        assert result.returncode == 0 and gnbuild.__version__ in result.stdout


@pytest.fixture(autouse=True)
def no_backends(monkeypatch):
    """These tests cover planning and fetching; configuring real build systems is test_backends."""
    monkeypatch.setattr(OutputDir, "configure", lambda self: None)


@pytest.fixture
def project(work, server):
    """work/app depends on `lib` (served archive) and on a local package."""
    data = tarball({"CMakeLists.txt": "project(lib)"})
    server.files["/lib-1.0.0.tar.gz"] = data
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    root = work / "app"
    write_project(root, "[deps.lib]\n[deps.loc]\n")
    write_recipe(
        root / "packages", "lib", {"1.0.0": f'hash = "{sha}"\n'},
        url=server.url + "/lib-${version}.tar.gz", entry="CMakeLists.txt",
    )
    write_recipe(root / "packages", "loc", {"1.0.0": ""}, url="src")
    (root / "packages" / "l" / "loc" / "src").mkdir()
    return root


class TestConfig:
    def test_plans_then_fetches_into_the_global_cache_by_default(self, capsys, work, project):
        code, out, err = gnb(capsys, "config", "out", "-b", str(project))
        assert code == 0
        assert out.startswith("[plan] ") and "packages=3" in out
        assert "fetching lib 1.0.0 (archive) ✓" in err
        plan = Plan.load(work / "out")
        assert plan.cache == str(Path.home() / ".gnb")
        assert (Path(plan.packages["lib"].root) / "CMakeLists.txt").is_file()
        local = project / "packages" / "l" / "loc" / "src"
        assert plan.packages["loc"].root == str(local.resolve())
        assert not (work / ".gnb").exists()

    def test_skip_makes_only_the_plan(self, capsys, work, project, server):
        code, out, _ = gnb(capsys, "config", "out", "-b", str(project), "--skip")
        assert code == 0 and (work / "out" / "build.json").is_file()
        assert not (work / ".gnb").exists() and server.requests == []

    def test_skip_does_not_fetch_a_remote_recipe_repository(self, capsys, work, server):
        import json

        write_project(work / "app", repos=(server.url + "/m/",))
        server.files["/m/gnbrepo.json"] = json.dumps(
            {"url": "s.zip", "sha256": "0" * 64}
        ).encode()
        code, _, err = gnb(capsys, "config", "out", "-b", str(work / "app"), "--skip")
        assert code == 2 and "not cached" in err
        assert server.requests == []

    def test_skip_uses_a_cached_remote_recipe_repository_without_the_network(
        self, capsys, work, server
    ):
        import hashlib
        import io
        import json
        import zipfile

        from gnbuild.package import repos

        recipe = (
            'name = "lib"\n[versions.default]\nurl = "."\nentry = "BUILD.gn"\n'
            '[versions."1.0.0"]\n'
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("l/lib/gnb.toml", recipe)
        data = buffer.getvalue()
        server.files["/m/snap.zip"] = data
        server.files["/m/gnbrepo.json"] = json.dumps({
            "url": "snap.zip", "sha256": hashlib.sha256(data).hexdigest(), "strip": 0,
        }).encode()
        root = write_project(
            work / "app", "[versions.default.deps.lib]\n", repos=(server.url + "/m/",)
        )
        (root / "gnb.toml").write_text(
            (root / "gnb.toml").read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1)
        )
        assert repos.local_dirs([server.url + "/m/"], root, Cache.with_fallback(root / ".gnb"))
        server.requests.clear()
        code, _, err = gnb(capsys, "config", "out", "-b", str(root), "--skip")
        assert code == 0, err
        assert server.requests == []

    def test_proxy_also_applies_to_remote_recipe_repositories(self, capsys, work, server):
        import json

        write_project(work / "app", repos=(server.url + "/m/",))
        server.files["/m/gnbrepo.json"] = json.dumps({"url": "s.zip", "sha256": "0" * 64}).encode()
        code, _, err = gnb(
            capsys, "config", "out", "-b", str(work / "app"), "-x", "http://127.0.0.1:9"
        )
        assert code == 2 and "cannot read repository manifest" in err
        assert server.requests == []

    def test_zero_jobs_is_a_clean_error(self, capsys, work, project):
        code, _, err = gnb(capsys, "config", "out", "-b", str(project), "-j", "0")
        assert code == 2 and "jobs must be at least 1" in err

    def test_there_is_no_short_skip_flag(self, capsys, work, project):
        with pytest.raises(SystemExit):
            gnbuild.main(["config", "out", "-b", str(project), "-s"])

    @pytest.mark.parametrize("setting, expected", [(".gnb", "project"), ("../shared", "shared"), (None, "home")])
    def test_the_cache_is_the_path_gnb_toml_names_relative_to_itself(
        self, capsys, work, project, setting, expected
    ):
        path = project / "gnb.toml"
        if setting is not None:  # a top-level key, before the first table
            path.write_text(path.read_text().replace("name = ", f'cache = "{setting}"\nname = ', 1))
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0
        chosen = {"home": Path.home() / ".gnb", "project": project / ".gnb", "shared": work / "shared"}
        assert Plan.load(work / "out").cache == str(chosen[expected].resolve())
        assert (chosen[expected] / "packages" / "lib" / "1.0.0").is_dir()
        others = [root for key, root in chosen.items() if key != expected]
        assert not any(root.exists() for root in others)

    def test_a_cache_that_is_not_a_path_is_rejected(self, capsys, work, project):
        path = project / "gnb.toml"
        path.write_text(path.read_text().replace("name = ", "cache = 3\nname = ", 1))
        code, _, err = gnb(capsys, "config", "out", "-b", str(project))
        assert code == 2 and "cache must be a path" in err

    def test_a_source_cached_globally_is_not_downloaded_again_for_a_project_cache(
        self, capsys, work, project
    ):
        path = project / "gnb.toml"
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # into ~/.gnb
        cached = Path.home() / ".gnb" / "packages" / "lib" / "1.0.0"
        assert cached.is_dir()
        path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # the project cache now
        plan = Plan.load(work / "out")
        assert plan.cache == str(project.resolve() / ".gnb")
        assert plan.packages["lib"].root == str(cached)  # used in place, not downloaded
        assert plan.packages["lib"].entry == str(cached / "CMakeLists.txt")  # moved with it
        assert not (project / ".gnb" / "packages").exists()

    def test_settings_naming_the_source_move_with_it_when_it_is_found_in_the_fallback_cache(
        self, capsys, work, project
    ):
        """`configs` and `options` expanded `${srcdir}` against the planned directory."""
        recipe = project / "packages" / "l" / "lib" / "gnb.toml"
        recipe.write_text(recipe.read_text().replace(
            '[versions."1.0.0"]',
            '[versions.default.configs]\ninclude_dirs = [ "${srcdir}/inc" ]\n'
            '[versions.default.options]\nCONF = "${srcdir}/conf.h"\n[versions."1.0.0"]',
            1,
        ))
        path = project / "gnb.toml"
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # into ~/.gnb
        path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # the project cache now
        cached = Path.home() / ".gnb" / "packages" / "lib" / "1.0.0"
        node = Plan.load(work / "out").packages["lib"]
        assert node.configs == {"include_dirs": [str(cached / "inc")]}
        assert node.options == {"CONF": str(cached / "conf.h")}

    def test_the_sysroot_of_a_toolchain_package_follows_its_source_into_the_fallback_cache(
        self, capsys, work, project, server
    ):
        """The profile's toolchain is a package (`@name`): its sysroot was resolved against
        the planned source directory, where nothing is when `~/.gnb` holds the package."""
        data = tarball({"sys/root/keep": "", "bin/cc": "#!/bin/sh\\n"})
        server.files["/cc-1.0.0.tar.gz"] = data
        import hashlib

        sha = hashlib.sha256(data).hexdigest()
        directory = write_recipe(
            project / "packages", "cc", {"1.0.0": f'hash = "{sha}"\n'}, kind="binary",
            url=server.url + "/cc-${version}.tar.gz",
            extra='[versions.default.exports]\nbindirs = ["bin"]\n',
        )
        (directory / "toolchain.toml").write_text(
            'cc = "cc"\ncxx = "cc"\nar = "cc"\nsysroot = "sys/root"\n'
        )
        profile = work / "cross.toml"
        profile.write_text(
            '[profile]\nname = "cross"\ntoolchain = "@cc"\n\n[platform]\nos = "none"\ncpu = "arm"\n'
        )
        path = project / "gnb.toml"
        assert gnb(capsys, "config", "out", "-b", str(project), "-p", str(profile))[0] == 0
        path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
        assert gnb(capsys, "config", "out", "-b", str(project), "-p", str(profile))[0] == 0
        cached = Path.home() / ".gnb" / "packages" / "cc" / "1.0.0"
        assert Plan.load(work / "out").profile.toolchain.sysroot == str(cached / "sys" / "root")

    def test_what_the_recipe_names_stays_put_when_the_source_is_found_in_the_fallback_cache(
        self, capsys, work, project
    ):
        """`entry` and `scripts` may name files beside the recipe (`${pkgdir}/...`): only the
        source moves."""
        recipe = project / "packages" / "l" / "lib" / "gnb.toml"
        write_files(recipe.parent, {"BUILD.gn": "", "tools.gni": 'tool("x") {}\n'})
        recipe.write_text(recipe.read_text().replace(
            'entry = "CMakeLists.txt"',
            'entry = "${pkgdir}/BUILD.gn"\nscripts = ["${pkgdir}/tools.gni"]', 1,
        ))
        path = project / "gnb.toml"
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # into ~/.gnb
        path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0  # the project cache now
        node = Plan.load(work / "out").packages["lib"]
        assert node.root.startswith(str(Path.home() / ".gnb"))
        assert node.entry == str(recipe.parent / "BUILD.gn")
        assert node.scripts == [str(recipe.parent / "tools.gni")]

    def test_fetch_failure_keeps_the_written_plan_and_retry_continues(
        self, capsys, work, project, server
    ):
        good = server.files.pop("/lib-1.0.0.tar.gz")
        code, _, err = gnb(capsys, "config", "out", "-b", str(project))
        assert code == 2 and "gnb: error: lib 1.0.0:" in err
        assert (work / "out" / "build.json").is_file()
        server.files["/lib-1.0.0.tar.gz"] = good
        assert gnb(capsys, "config", "out", "-b", str(project))[0] == 0

    def test_second_run_reports_cached_sources(self, capsys, work, project):
        gnb(capsys, "config", "out", "-b", str(project))
        _, _, err = gnb(capsys, "config", "out", "-b", str(project))
        assert "cached lib 1.0.0" in err

    def test_verbose_shows_download_details_and_plain_runs_do_not(self, capsys, work, project):
        _, _, quiet = gnb(capsys, "config", "out", "-b", str(project))
        shutil.rmtree(Path.home() / ".gnb")  # fetch again so that the details are printed again
        _, _, loud = gnb(capsys, "config", "out", "-b", str(project), "-v")
        assert "downloader" not in quiet and "  archive " not in quiet
        assert "  downloader " in loud and "  extracting " in loud

    def test_verbose_summarises_the_plan(self, capsys, work, project):
        _, _, err = gnb(capsys, "config", "out", "-b", str(project), "--skip", "-v")
        assert "package  lib@1.0.0 kind=source backend=cmake" in err
        assert "package  loc@1.0.0" in err

    def test_the_plan_summary_never_reaches_stdout(self, capsys, work, project):
        quiet = gnb(capsys, "config", "out", "-b", str(project), "--skip")[1]
        loud = gnb(capsys, "config", "out", "-b", str(project), "--skip", "-v")[1]
        assert loud == quiet  # stdout carries results only, whatever -v says
        assert "package  lib@1.0.0" not in loud

    def test_overrides_apply_to_the_project(self, capsys, work, project):
        code, _, _ = gnb(
            capsys, "config", "out", "-b", str(project), "--skip",
            "--configs", 'cflags=["-g"]', "--options", "DEBUG=true",
        )
        plan = Plan.load(work / "out")
        assert code == 0 and plan.packages["app"].configs == {"cflags": ["-g"]}
        assert plan.packages["app"].options == {"DEBUG": True}

    @pytest.mark.parametrize("flag, value", [("--configs", "novalue"), ("--options", "K=[")])
    def test_malformed_overrides_are_usage_errors(self, work, project, flag, value):
        with pytest.raises(SystemExit) as exit_:
            gnbuild.main(["config", "out", "-b", str(project), flag, value])
        assert exit_.value.code == 2

    def test_an_unreadable_input_file_is_a_clean_error(self, capsys, work, project):
        code, _, err = gnb(capsys, "config", "out", "-b", str(project), "-p", str(work))
        assert code == 2 and err.startswith("gnb: error: ")
        assert "Is a directory" in err and "Traceback" not in err

    def test_unknown_profile_is_a_clean_error(self, capsys, work, project):
        code, _, err = gnb(capsys, "config", "out", "-b", str(project), "-p", "nope.toml")
        assert code == 2 and "file not found" in err


class TestBuild:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []
        monkeypatch.setattr(OutputDir, "clean", lambda self: calls.append("clean"))
        monkeypatch.setattr(OutputDir, "build", lambda self, jobs=None: calls.append("build"))
        return calls

    @pytest.mark.parametrize("edited", ["gnb.toml", "packages/l/loc/gnb.toml"])
    def test_an_input_changed_since_config_asks_for_config_again(
        self, capsys, work, project, edited
    ):
        gnb(capsys, "config", "out", "-b", str(project), "--skip")
        file = project / edited
        file.write_text(file.read_text() + "\n")
        code, _, err = gnb(capsys, "build", "out")
        assert code == 2 and str(file) in err and "run `gnb config` again" in err

    def test_clean_plans_again_from_the_arguments_config_recorded(
        self, capsys, work, project, calls
    ):
        gnb(capsys, "config", "out", "-b", str(project), "--configs", 'cflags=["-DX"]')
        (work / "out" / "build.ninja").write_text("")
        write_recipe(project / "packages", "extra", {"1.0.0": ""}, url="src")
        (project / "packages" / "e" / "extra" / "src").mkdir()
        file = project / "gnb.toml"
        file.write_text(file.read_text() + "[versions.default.deps.extra]\n")
        code, _, _ = gnb(capsys, "build", "out", "-c")
        plan = Plan.load(work / "out")
        assert code == 0 and calls == ["clean", "build"]
        assert "extra" in plan.packages and plan.packages["app"].configs["cflags"] == ["-DX"]
        assert gnb(capsys, "build", "out")[0] == 0  # the new plan matches the inputs

    def test_clean_plans_again_with_the_download_settings_config_recorded(
        self, capsys, work, calls
    ):
        root = write_project(work / "local", "[deps.loc]\n")
        write_recipe(root / "packages", "loc", {"1.0.0": ""}, url="src")
        (root / "packages" / "l" / "loc" / "src").mkdir()
        gnb(capsys, "config", "out", "-b", str(root), "-x", "http://127.0.0.1:9", "-j", "3")
        (work / "out" / "build.ninja").write_text("")
        assert gnb(capsys, "build", "out", "-c")[0] == 0
        assert Plan.load(work / "out").download == DownloadSettings("http://127.0.0.1:9", 3)

    def test_clean_keeps_the_versions_until_a_constraint_moves_past_them(
        self, capsys, work, calls
    ):
        root = write_project(work / "local", "[deps.loc]\n")
        write_recipe(root / "packages", "loc", {"1.0.0": ""}, url="src")
        (root / "packages" / "l" / "loc" / "src").mkdir()
        gnb(capsys, "config", "out", "-b", str(root))
        (work / "out" / "build.ninja").write_text("")
        write_recipe(root / "packages", "loc", {"1.0.0": "", "2.0.0": ""}, url="src")
        assert gnb(capsys, "build", "out", "-c")[0] == 0
        assert Plan.load(work / "out").packages["loc"].version == "1.0.0"  # 2.0.0 exists
        gnb_toml = root / "gnb.toml"
        gnb_toml.write_text(
            gnb_toml.read_text().replace(
                "[versions.default.deps.loc]", '[versions.default.deps.loc]\nversion = "2"'
            )
        )
        assert gnb(capsys, "build", "out", "-c")[0] == 0
        assert Plan.load(work / "out").packages["loc"].version == "2.0.0"

    def test_clean_with_an_invalid_input_cleans_nothing(self, capsys, work, project, calls):
        gnb(capsys, "config", "out", "-b", str(project), "--skip")
        (work / "out" / "build.ninja").write_text("")
        (project / "gnb.toml").write_text("[project\n")
        code, _, err = gnb(capsys, "build", "out", "-c")
        assert code == 2 and "gnb.toml" in err and calls == []

    def test_a_removed_input_is_a_change_too(self, capsys, work, project):
        gnb(capsys, "config", "out", "-b", str(project), "--skip")
        (project / "packages" / "l" / "loc" / "gnb.toml").unlink()
        code, _, err = gnb(capsys, "build", "out")
        assert code == 2 and "changed since `gnb config`" in err

    def test_unchanged_inputs_get_as_far_as_the_configured_check(self, capsys, work, project):
        gnb(capsys, "config", "out", "-b", str(project), "--skip")
        code, _, err = gnb(capsys, "build", "out")
        assert code == 2 and "is not configured; run `gnb config` first" in err


@pytest.fixture
def app_cache(project):
    """`project`, whose gnb.toml names a cache of its own (`app/.gnb`): the only cache
    `gnb package` acts on."""
    path = project / "gnb.toml"
    path.write_text(path.read_text().replace("name = ", 'cache = ".gnb"\nname = ', 1))
    return project


@pytest.fixture
def cached(capsys, app_cache):
    """lib 1.0.0 fetched through `package fetch` into the project's own cache."""
    code, _, err = gnb(
        capsys, "package", "fetch", "lib", "-b", str(app_cache), "--repos",
        str(app_cache / "packages"),
    )
    assert code == 0, err
    return app_cache / ".gnb"


class TestPackage:
    def test_fetch_prints_the_source_directory(self, capsys, work, app_cache):
        code, out, err = gnb(
            capsys, "p", "fetch", "lib", "^1", "-b", str(app_cache),
            "--repos", str(app_cache / "packages"),
        )
        source = app_cache / ".gnb" / "packages" / "lib" / "1.0.0"
        assert code == 0, err
        assert out.strip() == f"lib 1.0.0 -> {source}"

    def test_fetch_picks_a_librarys_platform_by_the_profile_target(
        self, capsys, work, app_cache
    ):
        """A library table is chosen by what the profile builds for, not the host."""
        host = target.host_key()
        if host is None:
            pytest.skip("unrecognised host")
        other = "none-arm" if host != "none-arm" else "none-x64"
        repo = app_cache / "packages"
        recipe = write_recipe(
            repo, "sdk", {"1.0.0": {"body": (
                f'[versions."1.0.0".platform.{host}]\nurl = "hostsrc"\n'
                f'[versions."1.0.0".platform.{other}]\nurl = "othersrc"\n'
            )}},
            kind="library", entry="",
        ).resolve()
        (recipe / "hostsrc").mkdir()
        (recipe / "othersrc").mkdir()
        args = ("p", "fetch", "sdk", "-b", str(app_cache), "--repos", str(repo))

        code, out, err = gnb(capsys, *args)
        assert code == 0, err
        assert out.strip() == f"sdk 1.0.0 -> {recipe / 'hostsrc'}"

        os_name, cpu = other.split("-")
        profile = work / "cross.toml"
        profile.write_text(
            f'[profile]\nname = "cross"\n[platform]\nos = "{os_name}"\ncpu = "{cpu}"\n'
        )
        code, out, err = gnb(capsys, *args, "-p", str(profile))
        assert code == 0, err
        assert out.strip() == f"sdk 1.0.0 -> {recipe / 'othersrc'}"

    def test_fetch_proxy_applies_to_the_repository_too(self, capsys, work, server, app_cache):
        code, _, err = gnb(
            capsys, "p", "fetch", "lib", "-b", str(app_cache),
            "--repos", server.url + "/m/", "-x", "http://127.0.0.1:9",
        )
        assert code == 2 and "cannot read repository manifest" in err and server.requests == []

    def test_fetch_requires_repos_and_a_known_package(self, capsys, work, app_cache):
        assert "--repos" in gnb(capsys, "p", "fetch", "lib", "-b", str(app_cache))[2]
        code, _, err = gnb(
            capsys, "p", "fetch", "ghost", "-b", str(app_cache),
            "--repos", str(app_cache / "packages"),
        )
        assert code == 2 and "'ghost' not found" in err

    def test_fetch_of_a_local_package_creates_no_cache(self, capsys, work, app_cache):
        code, out, err = gnb(
            capsys, "p", "fetch", "loc", "-b", str(app_cache),
            "--repos", str(app_cache / "packages"),
        )
        assert code == 0, err
        assert "src" in out and not (app_cache / ".gnb").exists()

    def test_the_global_cache_is_never_the_target(self, capsys, work, project):
        """A gnb.toml that names no cache leaves `gnb package` nothing to act on: it
        tells the project cache from `~/.gnb` by the gnb.toml, never by the cwd."""
        (work / ".gnb").mkdir()
        code, _, err = gnb(capsys, "p", "list", "-b", str(project))
        assert code == 2 and "overlaps the global cache" in err and 'cache = ".gnb"' in err

    @pytest.mark.parametrize(
        "written", ["{home}/.gnb", "{home}", "{home}/.gnb/packages"]
    )
    def test_a_cache_that_is_or_contains_the_global_one_is_refused(
        self, capsys, work, project, written
    ):
        """An absolute path can name `~/.gnb`, or a directory above it: deleting through
        such a cache still deletes the shared one."""
        home = Path.home() / ".gnb"
        home.mkdir(parents=True, exist_ok=True)
        (home / "packages" / "lib" / "1.0.0").mkdir(parents=True, exist_ok=True)
        path = project / "gnb.toml"
        given = written.format(home=Path.home())
        path.write_text(
            path.read_text().replace("name = ", f'cache = "{given}"\nname = ', 1)
        )
        code, _, err = gnb(capsys, "p", "clean", "lib", "-b", str(project), "--all")
        assert code == 2 and "overlaps the global cache" in err
        assert (home / "packages" / "lib" / "1.0.0").is_dir()

    def test_a_directory_without_a_project_is_refused(self, capsys, work):
        code, _, err = gnb(capsys, "p", "list")
        assert code == 2 and "has no gnb.toml" in err and "-b DIR" in err

    def test_list(self, capsys, cached, app_cache):
        code, out, _ = gnb(capsys, "p", "list", "-b", str(app_cache))
        assert out == "lib 1.0.0\n"
        assert "url=" in gnb(capsys, "p", "list", "-v", "-b", str(app_cache), "lib")[1]
        code, _, err = gnb(capsys, "p", "list", "-b", str(app_cache), "ghost")
        assert code == 2 and "not found" in err

    def test_list_of_an_empty_cache(self, capsys, work, app_cache):
        assert "no packages cached" in gnb(capsys, "p", "list", "-b", str(app_cache))[1]

    def test_delete_commands_demand_a_version_or_all(self, capsys, cached, app_cache):
        for action in ("clean", "remove"):
            code, _, err = gnb(capsys, "p", action, "lib", "-b", str(app_cache))
            assert code == 2 and "name a version or pass --all (cached: 1.0.0)" in err
            code, _, err = gnb(
                capsys, "p", action, "lib", "-b", str(app_cache), "1.0.0", "--all"
            )
            assert code == 2 and "not both" in err
        assert (cached / "packages" / "lib" / "1.0.0").is_dir()

    def test_clean_keeps_downloads_and_remove_keeps_sources(self, capsys, cached, app_cache):
        code, out, _ = gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "1.0.0")
        assert code == 0 and "cleaned lib" in out
        assert not (cached / "packages" / "lib").exists()  # last version: empty parent gone
        assert any((cached / "downloads" / "lib" / "1.0.0").iterdir())
        gnb(capsys, "p", "fetch", "lib", "-b", str(app_cache),
            "--repos", str(app_cache / "packages"))
        code, out, _ = gnb(capsys, "p", "remove", "lib", "-b", str(app_cache), "--all")
        assert code == 0 and "removed lib: 1 version(s)" in out
        assert not (cached / "downloads" / "lib").exists()
        assert (cached / "packages" / "lib" / "1.0.0").is_dir()

    def test_only_the_named_version_is_deleted(self, capsys, cached, app_cache):
        (cached / "packages" / "lib" / "2.0.0").mkdir()
        assert gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "1.0.0")[0] == 0
        assert [p.name for p in (cached / "packages" / "lib").iterdir()] == ["2.0.0"]

    def test_unknown_version_lists_what_is_cached(self, capsys, cached, app_cache):
        code, _, err = gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "9.9.9")
        assert code == 2 and "9.9.9 not found" in err and "cached: 1.0.0" in err

    def test_constraints_are_not_accepted_when_deleting(self, capsys, cached, app_cache):
        assert gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "^1")[0] == 2
        assert (cached / "packages" / "lib" / "1.0.0").is_dir()

    @pytest.mark.parametrize("version", [".", ".."])
    def test_a_version_that_names_a_directory_above_is_refused(
        self, capsys, cached, app_cache, version
    ):
        (cached / "packages" / "other" / "1.0.0").mkdir(parents=True)
        code, _, err = gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), version)
        assert code == 2 and "not found in" in err
        assert (cached / "packages" / "lib" / "1.0.0").is_dir()
        assert (cached / "packages" / "other" / "1.0.0").is_dir()

    def test_package_names_cannot_escape_the_cache(self, capsys, work, cached, app_cache):
        (app_cache / "victim").mkdir()
        code, _, err = gnb(capsys, "p", "clean", "../victim", "-b", str(app_cache), "--all")
        assert code == 2 and "invalid package name" in err
        assert (app_cache / "victim").is_dir()

    def test_clean_refuses_a_symlinked_package(self, capsys, work, app_cache):
        cached = app_cache / ".gnb"
        victim = work / "victim"
        (victim / "1.0.0").mkdir(parents=True)
        (victim / "1.0.0" / "precious.txt").write_text("keep")
        (cached / "packages").mkdir(parents=True)
        os.symlink(victim, cached / "packages" / "lib")
        code, _, err = gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "--all")
        assert code == 2 and "symlink" in err
        assert (victim / "1.0.0" / "precious.txt").is_file()

    def test_remove_refuses_a_symlinked_download(self, capsys, work, app_cache):
        cached = app_cache / ".gnb"
        victim = work / "victim"
        (victim / "1.0.0").mkdir(parents=True)
        (victim / "1.0.0" / "precious.txt").write_text("keep")
        (cached / "downloads").mkdir(parents=True)
        os.symlink(victim, cached / "downloads" / "lib")
        code, _, err = gnb(capsys, "p", "remove", "lib", "-b", str(app_cache), "--all")
        assert code == 2 and "symlink" in err
        assert (victim / "1.0.0" / "precious.txt").is_file()

    def test_fetch_an_empty_package_name_is_a_clean_error(self, capsys, work, app_cache):
        code, _, err = gnb(
            capsys, "p", "fetch", "", "-b", str(app_cache),
            "--repos", str(app_cache / "packages"),
        )
        assert code == 2 and "invalid package name" in err and "Traceback" not in err

    @needs_git
    def test_git_packages_have_no_download_layer(self, capsys, work, git_repo, app_cache):
        git_repo.commit("one", tag="v1")
        write_recipe(work / "recipes", "gp", {"1.0.0": 'hash = "v1"\n'},
                     url="git+" + git_repo.url)
        assert gnb(capsys, "p", "fetch", "gp", "-b", str(app_cache),
                   "--repos", str(work / "recipes"))[0] == 0
        code, _, err = gnb(capsys, "p", "remove", "gp", "-b", str(app_cache), "--all")
        assert code == 2 and "not found" in err
        assert gnb(capsys, "p", "clean", "gp", "-b", str(app_cache), "--all")[0] == 0

    def test_a_package_command_acts_on_the_cache_the_project_names(self, capsys, work, app_cache):
        assert gnb(capsys, "p", "fetch", "lib", "-b", str(app_cache),
                   "--repos", str(app_cache / "packages"))[0] == 0
        assert (app_cache / ".gnb" / "packages" / "lib" / "1.0.0").is_dir()
        assert not (Path.home() / ".gnb").exists()
        assert gnb(capsys, "p", "clean", "lib", "-b", str(app_cache), "--all")[0] == 0
        assert not (app_cache / ".gnb" / "packages" / "lib").exists()


@pytest.mark.parametrize(
    "tool", [pytest.param("axel", marks=needs_axel), pytest.param("aria2c", marks=needs_aria2c),
             pytest.param("wget", marks=needs_wget)],
)
def test_verbose_download_noise_stays_off_stdout(work, app_cache, tool):
    """Results are what a script captures: the downloader's live output must not leak there."""
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "gnb.py"), "package", "fetch", "lib", "-v",
         "-b", str(app_cache), "--repos", str(app_cache / "packages")],
        capture_output=True, text=True, env={**os.environ, "GNB_DOWNLOADER": tool},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        f"lib 1.0.0 -> {app_cache / '.gnb' / 'packages' / 'lib' / '1.0.0'}\n"
    )
    assert f"downloader {tool}" in result.stderr
    assert "fetching lib 1.0.0 (archive) ✓" in result.stderr
