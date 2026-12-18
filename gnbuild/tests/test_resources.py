import shutil
import sys
from pathlib import Path

import pytest

from gnbuild import GnbError, resources


def test_normal_mode_uses_the_package_directory():
    assert not resources.frozen()
    assert resources.templates() == resources.root() / "backends" / "gn" / "templates"
    assert resources.runner().is_file()
    assert resources.cmake_module().is_file()
    assert resources.bundled_profile().is_file()
    assert resources.builtin_toolchains().is_dir()
    assert resources.script_executable() == sys.executable


def test_frozen_resources_are_copied_once_to_a_stable_cache(tmp_path, monkeypatch):
    source = tmp_path / "meipass" / "gnbuild"
    shutil.copytree(resources.root() / "backends", source / "backends")
    shutil.copytree(resources.root() / "profiles", source / "profiles")
    shutil.copytree(resources.root() / "toolchains", source / "toolchains")
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)

    root = resources.root()
    assert root.is_relative_to(cache / "gnb" / "resources")
    assert (resources.templates() / "BUILDCONFIG.gn").is_file()
    assert resources.runner().is_file()
    assert resources.cmake_module().is_file()
    assert resources.bundled_profile().is_file()
    assert (resources.builtin_toolchains() / "host.toml").is_file()
    assert (root / ".complete").read_text() == root.name + "\n"

    # a new process unpacks to another per-run directory with the same content: it reuses
    # the published copy instead of extracting again
    unpacked = tmp_path / "meipass"
    unpacked.rename(tmp_path / "second-run")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "second-run"), raising=False)
    assert resources.root() == root
    assert sorted(p.name for p in (cache / "gnb" / "resources").iterdir()) == [root.name]


def test_frozen_scripts_run_with_a_supported_python_from_path(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)
    found = resources.script_executable()
    assert Path(found).name.startswith("python")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(GnbError, match="python"):
        resources.script_executable()
