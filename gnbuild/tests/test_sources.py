import hashlib
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from gnbuild import GnbError
from gnbuild.package import sources
from gnbuild.package.cache import Cache

from .conftest import needs_git, tarball, write_files


@pytest.fixture
def lib(server):
    """A served archive: (url, sha256)."""
    data = tarball({"src.c": "int x;"})
    server.files["/lib-1.0.0.tar.gz"] = data
    return server.url + "/lib-1.0.0.tar.gz", hashlib.sha256(data).hexdigest()


@pytest.fixture
def cache(tmp_path):
    return Cache(tmp_path / "cache")


@pytest.mark.parametrize(
    "url, kind",
    [
        ("src", "path"), ("./a/b", "path"), ("/abs/dir", "path"), ("file:///abs/dir", "path"),
        ("git://h/x", "git"), ("ssh://h/x", "git"), ("git+https://h/x", "git"),
        ("https://h/x.git", "git"), ("git@h:org/x.git", "git"),
        ("https://h/x.tar.gz", "archive"), ("http://h/x.zip", "archive"),
    ],
)
def test_kind_of(url, kind):
    assert sources.kind_of(url) == kind


class TestLocalDir:
    def test_relative_paths_resolve_against_the_base(self, tmp_path):
        (tmp_path / "base" / "src").mkdir(parents=True)
        planned = tmp_path / "planned"
        expected = (tmp_path / "base" / "src").resolve()
        assert sources.local_dir("src", tmp_path / "base", planned, "p") == expected
        assert sources.local_dir(f"file://{tmp_path}/base/src", tmp_path, planned, "p") == (
            tmp_path / "base" / "src"
        ).resolve()

    def test_remote_sources_return_the_planned_directory(self, tmp_path):
        planned = tmp_path / "planned"
        for url in ("https://h/x.zip", "git+https://h/x", "git@h:org/x.git"):
            assert sources.local_dir(url, tmp_path, planned, "p") == planned

    @pytest.mark.parametrize(
        "url, message",
        [("missing", "not found"), ("file://remote/x", "nonlocal"), ("http://[bad", "invalid URL")],
    )
    def test_errors(self, tmp_path, url, message):
        with pytest.raises(GnbError, match=message):
            sources.local_dir(url, tmp_path, tmp_path / "planned", "p")


class TestArchive:
    def test_fetch_extracts_and_writes_the_identity_marker(self, lib, cache, tmp_path):
        url, sha = lib
        path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        assert path == cache.package_dir("lib", "1.0.0")
        assert (path / "src.c").read_text() == "int x;"
        assert sources.read_marker(path) == {"url": url, "hash": sha, "version": "1.0.0"}
        assert (cache.root / ".gitignore").read_text() == "*\n"

    def test_second_fetch_is_a_cache_hit(self, lib, server, cache, tmp_path, capsys):
        url, sha = lib
        sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        before = len(server.requests)
        sources.fetch("lib", "1.0.0", url, sha.upper(), cache, tmp_path)
        assert len(server.requests) == before
        assert "cached lib 1.0.0" in capsys.readouterr().err

    def test_same_version_with_other_content_is_an_identity_conflict(
        self, lib, server, cache, tmp_path
    ):
        url, sha = lib
        sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        other = tarball({"src.c": "changed"})
        server.files["/other.tar.gz"] = other
        with pytest.raises(GnbError, match="identity differs"):
            sources.fetch(
                "lib", "1.0.0", server.url + "/other.tar.gz", hashlib.sha256(other).hexdigest(),
                cache, tmp_path,
            )
        assert (cache.package_dir("lib", "1.0.0") / "src.c").read_text() == "int x;"

    @pytest.mark.parametrize("damage", ["delete", "garbage"])
    def test_an_incomplete_entry_is_fetched_again(self, lib, cache, tmp_path, damage):
        url, sha = lib
        path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        if damage == "delete":
            (path / sources.MARKER_FILE).unlink()
        else:
            (path / sources.MARKER_FILE).write_text("not toml [")
        (path / "stray").write_text("leftover")
        assert sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path) == path
        assert not (path / "stray").exists() and sources.read_marker(path)["hash"] == sha

    def test_cleaned_sources_are_rebuilt_from_the_kept_download(self, lib, server, cache, tmp_path):
        import shutil

        url, sha = lib
        sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        shutil.rmtree(cache.package_root("lib"))
        server.requests.clear()
        sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        assert server.requests == []  # the archive under downloads/ was reused

    def test_failures_leave_no_empty_directories(self, server, cache, tmp_path):
        server.files["/x.tar.gz"] = tarball({"a": "1"})
        for sha, url in (("0" * 64, "/x.tar.gz"), ("0" * 64, "/missing.tar.gz")):
            with pytest.raises(GnbError):
                sources.fetch("lib", "1.0.0", server.url + url, sha, cache, tmp_path)
        assert not list(cache.root.glob("packages/*/*"))  # no <name> or <version> directories

    def test_an_interrupted_fetch_leaves_no_empty_directories(
        self, lib, cache, tmp_path, monkeypatch
    ):
        url, sha = lib

        def interrupt(*args):
            raise KeyboardInterrupt

        monkeypatch.setattr(sources, "_populate", interrupt)
        with pytest.raises(KeyboardInterrupt):
            sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
        assert not list(cache.root.glob("packages/*/*"))

    def test_a_source_that_ships_the_reserved_marker_is_refused(self, server, cache, tmp_path):
        data = tarball({sources.MARKER_FILE: "mine"})
        server.files["/m.tar.gz"] = data
        with pytest.raises(GnbError, match="reserved cache marker"):
            sources.fetch(
                "lib", "1.0.0", server.url + "/m.tar.gz", hashlib.sha256(data).hexdigest(),
                cache, tmp_path,
            )
        assert not cache.package_dir("lib", "1.0.0").exists()

    @pytest.mark.parametrize("digest", ["", "abc", "z" * 64])
    def test_archives_need_a_full_sha256(self, cache, tmp_path, digest):
        with pytest.raises(GnbError, match="64 hexadecimal digits"):
            sources.fetch("lib", "1.0.0", "https://h/x.tar.gz", digest, cache, tmp_path)

    @pytest.mark.parametrize("version", ["", ".", ".."])
    def test_unusable_versions_never_reach_the_filesystem(self, cache, tmp_path, version):
        with pytest.raises(GnbError, match="invalid cache-managed version"):
            sources.fetch("lib", version, "https://h/x.tar.gz", "0" * 64, cache, tmp_path)
        assert not cache.root.exists()


class TestLocal:
    def test_local_directories_are_used_in_place(self, cache, tmp_path):
        (tmp_path / "src").mkdir()
        expected = (tmp_path / "src").resolve()
        assert sources.fetch("lib", "1.0.0", "src", "", cache, tmp_path) == expected
        assert not cache.root.exists()


@needs_git
class TestGit:
    def test_checkout_by_tag_and_commit(self, git_repo, cache, tmp_path):
        first = git_repo.commit("one", tag="v1")
        git_repo.commit("two")
        url = "git+" + git_repo.url
        by_tag = sources.fetch("lib", "1.0.0", url, "v1", cache, tmp_path)
        by_commit = sources.fetch("lib", "1.1.0", url, first, cache, tmp_path)
        assert (by_tag / "a.txt").read_text() == (by_commit / "a.txt").read_text() == "one"
        assert not (by_tag / ".git").exists()
        assert sources.read_marker(by_tag) == {"url": url, "hash": "v1", "version": "1.0.0"}

    def test_a_revision_is_mandatory(self, git_repo, cache, tmp_path):
        git_repo.commit("one")
        with pytest.raises(GnbError, match="git rev must be"):
            sources.fetch("lib", "1.0.0", "git+" + git_repo.url, "", cache, tmp_path)

    def test_cache_hit_needs_no_git(self, git_repo, cache, tmp_path, monkeypatch):
        git_repo.commit("one", tag="v1")
        url = "git+" + git_repo.url
        path = sources.fetch("lib", "1.0.0", url, "v1", cache, tmp_path)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert sources.fetch("lib", "1.0.0", url, "v1", cache, tmp_path) == path

    def test_a_moved_tag_is_an_identity_conflict(self, git_repo, cache, tmp_path):
        git_repo.commit("one", tag="v1")
        url = "git+" + git_repo.url
        sources.fetch("lib", "1.0.0", url, "v1", cache, tmp_path)
        with pytest.raises(GnbError, match="identity differs"):
            sources.fetch("lib", "1.0.0", url, "v2", cache, tmp_path)


@pytest.mark.parametrize(
    "url", ['http://h/a"b', "http://h/a\\b", "http://h/a\x01b\x7fc", "http://h/é😀"]
)
def test_marker_text_round_trips_awkward_values(url):
    fields = {"url": url, "hash": "x", "version": "1.0.0"}
    assert tomllib.loads(sources._marker_text(fields)) == fields


def test_read_marker_of_a_directory_without_one(tmp_path):
    assert sources.read_marker(tmp_path) is None


class TestCache:
    def test_layout(self, cache):
        assert cache.package_dir("lib", "1.0.0") == cache.root / "packages" / "lib" / "1.0.0"
        assert cache.download_path("lib", "1.0.0", "ab", "zip") == (
            cache.root / "downloads" / "lib" / "1.0.0" / "ab.zip"
        )

    def test_awkward_versions_stay_a_single_path_component(self, cache):
        assert cache.package_dir("lib", "1/../x").parent == cache.package_root("lib")
        assert cache.package_dir("lib", "1+b").name == "1%2Bb"

    @pytest.mark.parametrize("name", ["../x", "a/b", "", "Upper", ".hidden", "a b"])
    def test_package_names_are_validated(self, cache, name):
        with pytest.raises(GnbError, match="invalid package name"):
            cache.package_root(name)
        with pytest.raises(GnbError, match="invalid package name"):
            cache.download_root(name)

    def test_a_symlinked_package_directory_is_refused(self, tmp_path):
        cache = Cache(tmp_path / "cache")
        (cache.root / "packages").mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, cache.root / "packages" / "lib")
        with pytest.raises(GnbError, match="unsafe cache symlink"):
            sources.fetch("lib", "1.0.0", "https://h/x.tar.gz", "0" * 64, cache, tmp_path)

    def test_the_global_cache_is_the_fallback_of_any_other(self, tmp_path):
        project = tmp_path / "project" / ".gnb"
        assert Cache.with_fallback(project).fallback.root == (Path.home() / ".gnb").resolve()
        assert Cache.with_fallback(Path.home() / ".gnb").fallback is None  # the global one has none

    def test_repo_dir_is_keyed_by_the_url(self, cache):
        assert cache.repo_dir("http://a") != cache.repo_dir("http://b")
        assert cache.repo_dir("http://a") == cache.repo_dir("http://a")



def test_a_damaged_cache_entry_is_reported_before_it_is_fetched_again(lib, cache, tmp_path, capsys):
    url, sha = lib
    path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
    (path / sources.MARKER_FILE).unlink()
    capsys.readouterr()
    sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
    err = capsys.readouterr().err
    assert f"gnb: warning: lib 1.0.0: incomplete cache entry {path}" in err
    assert "fetching lib 1.0.0 (archive) ✓" in err


def test_a_source_in_the_other_cache_is_used_and_not_downloaded_again(
    lib, server, cache, tmp_path
):
    url, sha = lib
    placed = tmp_path / "other" / "packages" / "lib" / "1.0.0"
    write_files(placed, {"src.c": "int x;"})
    (placed / sources.MARKER_FILE).write_text(
        sources._marker_text({"url": url, "hash": sha, "version": "1.0.0"})
    )
    cache.fallback = Cache(tmp_path / "other")
    path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
    assert path == placed
    assert server.requests == [] and not cache.package_dir("lib", "1.0.0").exists()


def test_an_archive_in_the_other_cache_is_extracted_not_downloaded_again(
    lib, server, cache, tmp_path
):
    url, sha = lib
    archive = tmp_path / "other" / "downloads" / "lib" / "1.0.0" / f"{sha}.tar.gz"
    write_files(archive.parent, {archive.name: "placeholder"})
    archive.write_bytes(server.files["/lib-1.0.0.tar.gz"])
    cache.fallback = Cache(tmp_path / "other")
    path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
    assert path == cache.package_dir("lib", "1.0.0") and (path / "src.c").is_file()
    assert server.requests == []


def test_a_fallback_entry_of_another_identity_is_not_an_error(lib, server, cache, tmp_path):
    """A shared ~/.gnb entry of the same version with another hash is skipped; the primary
    cache downloads its own instead (and the fallback stays untouched)."""
    url, sha = lib
    placed = tmp_path / "other" / "packages" / "lib" / "1.0.0"
    write_files(placed, {"src.c": "other"})
    (placed / sources.MARKER_FILE).write_text(
        sources._marker_text({"url": url, "hash": "0" * 64, "version": "1.0.0"})
    )
    cache.fallback = Cache(tmp_path / "other")
    path = sources.fetch("lib", "1.0.0", url, sha, cache, tmp_path)
    assert path == cache.package_dir("lib", "1.0.0")
    assert (placed / "src.c").read_text() == "other"


def test_a_first_fetch_is_not_a_warning(lib, cache, tmp_path, capsys):
    sources.fetch("lib", "1.0.0", *lib, cache, tmp_path)
    assert "warning" not in capsys.readouterr().err


def test_two_processes_fetching_the_same_entry_at_once_both_succeed(lib, tmp_path):
    """A shared cache: a second process waits for the entry's lock and then finds it
    published, instead of racing the first one's download file."""
    url, sha = lib
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(sources.__file__).resolve().parents[2])!r})\n"
        "from gnbuild.package import sources\n"
        "from gnbuild.package.cache import Cache\n"
        f"sources.fetch('lib', '1.0.0', {url!r}, {sha!r}, Cache(Path({str(tmp_path / 'cache')!r})), Path({str(tmp_path)!r}))\n"
    )
    processes = [
        subprocess.Popen([sys.executable, "-B", "-c", script]) for _ in range(3)
    ]
    assert [process.wait() for process in processes] == [0, 0, 0]
    entry = tmp_path / "cache" / "packages" / "lib" / "1.0.0"
    assert sources.read_marker(entry)["hash"] == sha
