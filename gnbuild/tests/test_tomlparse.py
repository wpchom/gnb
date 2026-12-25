"""Parse gnb.toml (identity keys, version tables) and profiles."""

import tomllib
from pathlib import Path

import pytest

from gnbuild import GnbError
from gnbuild import resources
from gnbuild.plan import inputs, tomlparse as tp
from gnbuild.plan.target import Target

from .conftest import write_recipe


def toml(tmp_path, text, name="gnb.toml"):
    path = tmp_path / name
    path.write_text(text)
    return path


PLATFORM_HEAD = 'name = "lib"\n[versions.default]\nurl = "."\n'


class TestProject:
    def test_missing_file_is_an_empty_project(self, tmp_path):
        directory = tmp_path / "myapp"
        directory.mkdir()
        project = tp.load_project(directory)
        assert (project.name, project.repos, project.deps) == ("myapp", ["packages"], {})
        assert tp.load_project(tmp_path / "Not A Name").name == "project"

    def test_full_project(self, tmp_path):
        toml(tmp_path, '''name = "app"
version = "1.0"
repos = ["packages"]
cache = "build/cache"
[versions.default.deps.lib]
version = "^1"
options = { LEVEL = 2 }
configs = { defines = ["X"] }
[versions.default.configs]
cflags = ["-O2"]
[versions.default.options]
DEBUG = true
''')
        project = tp.load_project(tmp_path)
        assert project.repos == ["packages"]
        assert project.deps["lib"].version == "^1"
        assert project.deps["lib"].options == {"LEVEL": 2}
        assert project.configs == {"cflags": ["-O2"]}
        assert project.options == {"DEBUG": True}
        assert project.cache == "build/cache"
        assert project.cache_root() == tmp_path.resolve() / "build" / "cache"
        assert tp.load_project(tmp_path / "nowhere").cache_root() == (Path.home() / ".gnb").resolve()

    @pytest.mark.parametrize("value", ["cache = 3\n", "cache = true\n", "cache = ''\n"])
    def test_cache_must_be_a_non_empty_path(self, tmp_path, value):
        toml(tmp_path, f'name = "a"\n{value}')
        with pytest.raises(GnbError, match="cache must be a path"):
            tp.load_project(tmp_path)

    @pytest.mark.parametrize(
        "text, message",
        [
            ("version = '1'\n", "name is required"),
            ("name = 'Bad Name'\n", "invalid package name"),
            ("name = 'a'\nbogus = 1\n", "unknown field"),
            ("name = 'a'\nrepos = 'x'\n", "list of paths"),
            ("name = 'a'\n[versions.default.deps.Lib]\n", "invalid package name"),
            ("name = 'a'\n[versions.default.deps.lib]\nbogus = 1\n", "unknown field"),
            ("name = 'a'\n[versions.default.options]\n'bad key' = 1\n", "invalid option key"),
            ("name = 'a'\n[versions.default.options]\nK = { x = 1 }\n", "nested tables"),
            ("name = 'a'\n[versions.default.configs]\ncflags = 'x'\n", "list of scalars"),
            ("[versions.default]\n", "name is required"),
        ],
    )
    def test_rejects(self, tmp_path, text, message):
        toml(tmp_path, text)
        with pytest.raises(GnbError, match=message):
            tp.load_project(tmp_path)


class TestProfile:
    def test_default_is_the_bundled_none_profile(self):
        profile = tp.load_profile(None)
        assert (profile.name, profile.toolchain) == ("none", "host")
        assert profile.path == resources.bundled_profile().resolve()

    def test_name_defaults_to_the_file_stem(self, tmp_path):
        path = toml(tmp_path, "[profile]\ntoolchain = 'gcc'\n", "size.toml")
        assert tp.load_profile(path).name == "size"

    def test_launcher_is_tri_state(self, tmp_path):
        auto = toml(tmp_path, "[profile]\nname='a'\n", "a.toml")
        off = toml(tmp_path, "[profile]\nname='b'\nlauncher = ''\n", "b.toml")
        ccache = toml(tmp_path, "[profile]\nname='c'\nlauncher = 'ccache'\n", "c.toml")
        assert [tp.load_profile(p).launcher for p in (auto, off, ccache)] == [None, "", "ccache"]

    def test_dependency_overlay(self, tmp_path):
        path = toml(tmp_path, '''
[profile]
name = "p"
[packages.override.lib]
version = "1.0.0"
[packages.override.lib.options]
FEATURE = true
''', "p.toml")
        overlay = tp.load_profile(path).overrides["lib"]
        assert (overlay.version, overlay.options) == ("1.0.0", {"FEATURE": True})

    @pytest.mark.parametrize(
        "text, message",
        [
            ("[configs]\nx = []\n", r"\[profile\] table is required"),
            ("[profile]\ntoolchain = 'bad toolchain!'\n", "invalid toolchain"),
            ("[profile]\ntoolchain = '@Bad Name'\n", "invalid toolchain"),
            ("[profile]\nlauncher = 'Bad Cmd'\n", "invalid launcher"),
            ("[profile]\nbogus = 1\n", "unknown field"),
            ("[profile]\nname='x'\n[bogus]\n", "unknown field"),
        ],
    )
    def test_rejects(self, tmp_path, text, message):
        with pytest.raises(GnbError, match=message):
            tp.load_profile(toml(tmp_path, text, "p.toml"))

    def test_missing_file_is_an_error(self, tmp_path):
        with pytest.raises(GnbError, match="file not found"):
            tp.load_profile(tmp_path / "nope.toml")


class TestPackage:
    def test_pin_overlays_default_field_by_field(self, tmp_path):
        directory = tmp_path / "lib"
        directory.mkdir()
        (directory / "gnb.toml").write_text('''
name = "lib"
[versions.default]
url = "https://x/lib-${version}.zip"
entry = "CMakeLists.txt"
[versions.default.exports]
libs = ["lib"]
defines = ["FROM_DEFAULT"]
[versions."1.0.0"]
hash = "abc"
[versions."1.0.0".exports]
defines = ["FROM_PIN"]
''')
        package = tp.load_recipe(directory)
        version = inputs.pin_version(package, "1.0.0")
        assert version.url == "https://x/lib-1.0.0.zip"
        assert (version.hash, version.entry) == ("abc", "CMakeLists.txt")
        assert version.exports == {"libs": ["lib"], "defines": ["FROM_PIN"]}

    def test_pin_does_not_alias_the_recipe(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": ""}, url=".")
        package = tp.load_recipe(tmp_path / "l" / "lib")
        first = inputs.pin_version(package, "1.0.0")
        first.configs["X"] = 1
        assert inputs.pin_version(package, "1.0.0").configs == {}

    def test_entry_defaults_to_build_gn(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": ""})
        version = inputs.pin_version(tp.load_recipe(tmp_path / "l" / "lib"), "1.0.0")
        assert version.entry == "BUILD.gn"

    def test_resolve_version_picks_highest_match(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": "", "1.4.0": "", "2.0.0": ""})
        package = tp.load_recipe(tmp_path / "l" / "lib")
        assert inputs.select_version(package, "^1").version == "1.4.0"
        assert inputs.select_version(package, "").version == "2.0.0"

    def test_resolve_version_without_match_is_a_gnb_error(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": ""})
        with pytest.raises(GnbError, match="no version matching"):
            inputs.select_version(tp.load_recipe(tmp_path / "l" / "lib"), "^9")

    def test_resolve_version_reports_a_broken_default_pin(self, tmp_path):
        """A recipe's top-level `version` is a pin a plain dependency selects; one naming no
        version is an error here, as it is in the solver."""
        write_recipe(tmp_path, "lib", {"1.0.0": "", "2.0.0": ""})
        path = tmp_path / "l" / "lib" / "gnb.toml"
        path.write_text(
            path.read_text().replace('name = "lib"\n', 'name = "lib"\nversion = "3.0.0"\n', 1)
        )
        with pytest.raises(GnbError, match="default version pin '3.0.0'"):
            inputs.select_version(tp.load_recipe(tmp_path / "l" / "lib"), "")

    def test_the_license_is_read_and_defaults_to_none(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": ""})
        assert tp.load_recipe(tmp_path / "l" / "lib").license == ""
        path = tmp_path / "l" / "lib" / "gnb.toml"
        path.write_text(path.read_text().replace("[version", 'license = "MIT"\n[version', 1))
        assert tp.load_recipe(tmp_path / "l" / "lib").license == "MIT"

    def test_pin_rejects_unknown_keys_and_default(self, tmp_path):
        write_recipe(tmp_path, "lib", {"1.0.0": ""})
        package = tp.load_recipe(tmp_path / "l" / "lib")
        for key in ("9.9.9", "default"):
            with pytest.raises(GnbError, match="unknown version pin"):
                inputs.pin_version(package, key)

    @pytest.mark.parametrize(
        "text, message",
        [
            ('name = "lib"\n', r"\[versions.default\] is required"),
            ('name = "other"\n[versions.default]\nurl = "."\n', "directory name"),
            (
                'name = "lib"\nkind = "weird"\n[versions.default]\nurl = "."\n',
                "source, binary or library",
            ),
            (
                'name = "lib"\n[versions.default]\nurl = "."\nplatform = 1\n',
                "must be a table",
            ),
            (PLATFORM_HEAD + 'scripts = "x.gni"\n', "must be a list of paths"),
            (PLATFORM_HEAD + '[versions.default.platform.beos-x64]\n', r"not <os>-<cpu>"),
            (
                PLATFORM_HEAD + '[versions.default.platform.linux-x64]\nentry = "x"\n',
                "unknown field",
            ),
            (PLATFORM_HEAD + '[versions.default.platform.linux-x64]\nurl = 1\n', "must be a string"),
            ('name = "lib"\n[versions.default]\nurl = "."\nbogus = 1\n', "unknown field"),
            (
                'name = "lib"\n[versions.default]\nurl = "."\noptions = { K = 1.5 }\n',
                "a declared option is a bool, int, string or list",
            ),
            ('name = "lib"\n[versions.default]\nurl = "."\nexports = [1]\n', "exports"),
            ('[versions.default]\nurl = "."\n', "name is required"),
            ('name = "lib"\nlicense = 7\n[versions.default]\nurl = "."\n', "license"),
        ],
    )
    def test_rejects(self, tmp_path, text, message):
        directory = tmp_path / "lib"
        directory.mkdir()
        (directory / "gnb.toml").write_text(text)
        with pytest.raises(GnbError, match=message):
            tp.load_recipe(directory)


class TestPlatform:
    """A version's `platform` table replaces url/hash for the host gnb runs on."""

    RECIPE = (
        'name = "lib"\nkind = "binary"\n'
        '[versions.default]\nhash = "base"\n'
        '[versions."1.0.0".platform.linux-x64]\nurl = "https://x/linux.tar.xz"\nhash = "aa"\n'
        '[versions."1.0.0".platform.win-x64]\nurl = "https://x/win.zip"\n'
    )

    def pin(self, tmp_path, monkeypatch, host):
        directory = tmp_path / "lib"
        directory.mkdir()
        (directory / "gnb.toml").write_text(self.RECIPE)
        monkeypatch.setattr("gnbuild.plan.target.host_key", lambda: host)
        return inputs.pin_version(tp.load_recipe(directory), "1.0.0")

    def test_the_hosts_entry_replaces_url_and_hash(self, tmp_path, monkeypatch):
        version = self.pin(tmp_path, monkeypatch, "linux-x64")
        assert (version.url, version.hash) == ("https://x/linux.tar.xz", "aa")

    def test_a_field_the_entry_omits_keeps_the_versions_own(self, tmp_path, monkeypatch):
        version = self.pin(tmp_path, monkeypatch, "win-x64")
        assert (version.url, version.hash) == ("https://x/win.zip", "base")

    @pytest.mark.parametrize("host", ["mac-arm64", None])
    def test_a_host_without_an_entry_is_an_error(self, tmp_path, monkeypatch, host):
        with pytest.raises(GnbError, match="no platform entry.*linux-x64, win-x64"):
            self.pin(tmp_path, monkeypatch, host)

    def test_a_version_without_any_url_is_an_error(self, tmp_path):
        directory = tmp_path / "lib"
        directory.mkdir()
        (directory / "gnb.toml").write_text(
            'name = "lib"\n[versions.default]\nhash = "x"\n[versions."1.0.0"]\n'
        )
        with pytest.raises(GnbError, match="has no url"):
            inputs.pin_version(tp.load_recipe(directory), "1.0.0")


class TestExportsShape:
    """`exports` is a plain list of targets or a table of string lists; which keys a backend
    uses is its own business, and a key it does not use is ignored."""

    def test_an_exports_value_must_be_a_list_of_strings(self, tmp_path):
        directory = tmp_path / "lib"
        directory.mkdir(exist_ok=True)
        (directory / "gnb.toml").write_text(
            'name = "lib"\n[versions.default]\nurl = "x"\nentry = "CMakeLists.txt"\n'
            '[versions.default.exports]\nlibs = 1\n'
        )
        with pytest.raises(GnbError, match="libs must be a list of strings"):
            tp.load_recipe(directory)


class TestSourceEntry:
    """A source package says which build file builds it; the backend is never guessed."""

    def test_a_source_package_without_an_entry_is_an_error(self, tmp_path):
        directory = tmp_path / "lib"
        directory.mkdir()
        (directory / "gnb.toml").write_text(
            'name = "lib"\n[versions.default]\nurl = "https://x/lib.tar.gz"\n'
            'hash = "aa"\n[versions."1.0.0"]\n'
        )
        with pytest.raises(GnbError, match="has no entry"):
            inputs.pin_version(tp.load_recipe(directory), "1.0.0")


class TestLibraryPlatform:
    """A library is linked into what the profile builds for, so its `platform` table is
    selected by the target, not by the host."""

    RECIPE = (
        'name = "lib"\nkind = "library"\n'
        '[versions.default]\nurl = "https://x/sdk.tar.gz"\n'
        '[versions.default.exports]\ninclude_dirs = ["include"]\ndefines = ["BASE"]\n'
        '[versions."1.0.0".platform.none-arm]\nhash = "aa"\n'
        '[versions."1.0.0".platform.linux-x64]\nurl = "https://x/host.tar.gz"\nhash = "bb"\n'
    )

    def pin(self, tmp_path, monkeypatch, wanted: Target, host="linux-x64"):
        directory = tmp_path / "l" / "lib"
        directory.mkdir(parents=True)
        (directory / "gnb.toml").write_text(self.RECIPE)
        monkeypatch.setattr("gnbuild.plan.target.host_key", lambda: host)
        return inputs.pin_version(tp.load_recipe(directory), "1.0.0", wanted)

    def test_a_cross_target_picks_its_entry_whatever_the_host_is(self, tmp_path, monkeypatch):
        version = self.pin(tmp_path, monkeypatch, Target("none", "arm"), host="mac-arm64")
        assert (version.url, version.hash) == ("https://x/sdk.tar.gz", "aa")
        assert version.exports == {"include_dirs": ["include"], "defines": ["BASE"]}

    def test_without_a_cross_target_the_host_entry_is_used(self, tmp_path, monkeypatch):
        version = self.pin(tmp_path, monkeypatch, Target())
        assert (version.url, version.hash) == ("https://x/host.tar.gz", "bb")

    def test_a_target_without_an_entry_names_the_target_and_the_choices(
        self, tmp_path, monkeypatch
    ):
        with pytest.raises(GnbError, match=r"for the target \(wasm-wasm32\).*linux-x64, none-arm"):
            self.pin(tmp_path, monkeypatch, Target("wasm", "wasm32"))


class TestLibraryEntry:
    """A library is described by its recipe: nothing builds it, so it names no entry."""

    def load(self, tmp_path, text):
        directory = tmp_path / "l" / "lib"
        directory.mkdir(parents=True)
        (directory / "gnb.toml").write_text(text)
        return tp.load_recipe(directory)

    def test_a_library_without_an_entry_is_fine(self, tmp_path):
        recipe = self.load(
            tmp_path,
            'name = "lib"\nkind = "library"\n[versions.default]\n'
            'url = "https://x/sdk.tar.gz"\n[versions."1.0.0"]\n',
        )
        assert inputs.pin_version(recipe, "1.0.0").entry == ""

    def test_a_library_with_an_entry_is_an_error(self, tmp_path):
        recipe = self.load(
            tmp_path,
            'name = "lib"\nkind = "library"\n[versions.default]\n'
            'url = "https://x/sdk.tar.gz"\nentry = "BUILD.gn"\n[versions."1.0.0"]\n',
        )
        with pytest.raises(GnbError, match="a library package names no entry"):
            inputs.pin_version(recipe, "1.0.0")

    def test_a_platform_entry_may_carry_the_files_of_that_target(self, tmp_path):
        recipe = self.load(
            tmp_path,
            'name = "lib"\nkind = "library"\n[versions.default]\n'
            'url = "https://x/sdk.tar.gz"\n[versions.default.exports]\ndefines = ["BASE"]\n'
            '[versions."1.0.0".platform.none-arm.exports]\nlibs = ["lib/libarm.a"]\n',
        )
        version = inputs.pin_version(recipe, "1.0.0", Target("none", "arm"))
        assert version.exports == {"defines": ["BASE"], "libs": ["lib/libarm.a"]}


class TestToolchainFile:
    def load(self, tmp_path, text, **kwargs):
        path = tmp_path / "t.toml"
        path.write_text(text)
        return tp.load_toolchain(path, **kwargs)

    def test_the_file_is_the_table_and_a_relative_sysroot_is_relative_to_it(self, tmp_path):
        table = self.load(tmp_path, 'cc = "gcc"\nsysroot = "sr"\n')
        assert table == {"cc": "gcc", "sysroot": str((tmp_path / "sr").resolve())}

    def test_a_package_gives_variables_and_the_base_of_a_relative_sysroot(self, tmp_path):
        base = tmp_path / "unpacked"
        table = self.load(
            tmp_path, 'cc = "gcc-${version}"\nsysroot = "x"\n',
            variables={"version": "1.2"}, base=base,
        )
        assert table == {"cc": "gcc-1.2", "sysroot": str(base / "x")}

    @pytest.mark.parametrize(
        "text, message",
        [
            ('objcopy = "x"\n', "unknown field.*objcopy"),
            ("cc = 1\n", "cc must be a string"),
            ("[cc]\nx = 1\n", "cc must be a string"),
        ],
    )
    def test_rejects(self, tmp_path, text, message):
        with pytest.raises(GnbError, match=message):
            self.load(tmp_path, text)
