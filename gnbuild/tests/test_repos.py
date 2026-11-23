import hashlib
import io
import json
import os
import zipfile

import pytest

from gnbuild import GnbError
from gnbuild.package import repos
from gnbuild.plan import Plan
from gnbuild.package.cache import Cache
from gnbuild.package.download import DownloadSettings, GitDownloader

from .conftest import needs_git, write_project


def snapshot_zip(files: dict[str, str], symlink: tuple[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
        if symlink:
            info = zipfile.ZipInfo(symlink[0])
            info.external_attr = 0o120777 << 16
            z.writestr(info, symlink[1])
    return buffer.getvalue()


def publish(server, archive: bytes, **manifest):
    """Serve /m/gnbrepo.json pointing at /m/snap.zip; returns the repository URL."""
    server.files["/m/snap.zip"] = archive
    body = {"url": "snap.zip", "sha256": hashlib.sha256(archive).hexdigest(), "strip": 0}
    body.update(manifest)
    server.files["/m/gnbrepo.json"] = json.dumps(body).encode()
    return server.url + "/m/"


class TestParse:
    @pytest.mark.parametrize(
        "value, cls",
        [
            ("packages", repos.LocalRepo),
            ("./packages/../packages", repos.LocalRepo),
            ("/abs/path", repos.LocalRepo),
            ("file:///abs/path", repos.LocalRepo),
            ("git://host/x", repos.GitRepo),
            ("ssh://host/x", repos.GitRepo),
            ("https://host/x.git", repos.GitRepo),
            ("https://host/repo/", repos.ManifestRepo),
            ("http://host/gnbrepo.json", repos.ManifestRepo),
        ],
    )
    def test_classification(self, tmp_path, value, cls):
        assert type(repos.parse_repo(value, tmp_path)) is cls

    def test_relative_paths_anchor_at_the_base(self, tmp_path):
        assert repos.parse_repo("a/b", tmp_path).path == (tmp_path / "a" / "b").resolve()

    @pytest.mark.parametrize(
        "value, message",
        [
            ("", "non-empty string"),
            ("/a#rev", "take no revision"),
            ("https://host/x#rev", "take no revision"),
            ("git@host:org/x.git", "explicit ssh://"),
            ("host:path/x.git", "unsupported repository URL"),
            ("ftp://host/x", "unsupported repository URL"),
            ("file://remote/x", "invalid local repository URI"),
            ("file:///x?q=1", "invalid local repository URI"),
            ("http://[bad", "invalid URL"),
            ("http:///x", "unsupported repository URL"),
        ],
    )
    def test_rejections(self, tmp_path, value, message):
        with pytest.raises(GnbError, match=message):
            repos.parse_repo(value, tmp_path)


def test_resolve_keeps_order_and_duplicates(tmp_path):
    for name in "ab":
        (tmp_path / name).mkdir()
    paths = repos.local_dirs(["b", "a", "b"], tmp_path, Cache(tmp_path / "c"))
    assert [p.name for p in paths] == ["b", "a", "b"]


def test_local_repositories_never_touch_the_cache(tmp_path):
    (tmp_path / "r").mkdir()
    repos.local_dirs(["r"], tmp_path, Cache(tmp_path / "cache"))
    assert not (tmp_path / "cache").exists()


def test_the_read_only_lookup_returns_local_repositories_in_order(tmp_path):
    assert repos.existing_dirs(["b", "a"], tmp_path) == [
        (tmp_path / "b").resolve(), (tmp_path / "a").resolve()
    ]


def test_a_plan_does_not_fetch_remote_repositories_but_fetch_repos_does(server, tmp_path):
    recipe = (
        '[package]\nname = "lib"\n[version.default]\nurl = "."\nentry = "BUILD.gn"\n'
        '[version."1.0.0"]\n'
    )
    url = publish(server, snapshot_zip({"l/lib/gnb.toml": recipe}))
    root = write_project(tmp_path / "app", "[deps.lib]\n", repos=(url,))
    cache = tmp_path / "cache"
    with pytest.raises(GnbError, match="remote repository is not fetched"):
        Plan.create(root, tmp_path / "out", cache=cache)
    assert server.requests == [] and not cache.exists()
    directories = Plan.fetch_repos(root, cache)
    plan = Plan.create(root, tmp_path / "out", cache=cache, directories=directories)
    assert plan.packages["lib"].version == "1.0.0"


class TestManifest:
    def test_snapshot_is_downloaded_extracted_and_reused(self, server, tmp_path):
        url = publish(server, snapshot_zip({"pkg/gnb.toml": "x"}))
        cache = Cache(tmp_path / "c")
        (path,) = repos.local_dirs([url], tmp_path, cache)
        assert (path / "pkg" / "gnb.toml").read_text() == "x"
        assert (cache.root / ".gitignore").read_text() == "*\n"
        before = len(server.requests)
        assert repos.local_dirs([url], tmp_path, cache) == [path]
        assert len(server.requests) == before  # served from the cache

    def test_same_url_twice_is_resolved_once(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}))
        a, b = repos.local_dirs([url, url], tmp_path, Cache(tmp_path / "c"))
        assert a == b
        assert [r[0] for r in server.requests].count("/m/gnbrepo.json") == 1

    def test_strip_is_honoured(self, server, tmp_path):
        url = publish(server, snapshot_zip({"top/pkg/gnb.toml": "x"}), strip=1)
        (path,) = repos.local_dirs([url], tmp_path, Cache(tmp_path / "c"))
        assert (path / "pkg" / "gnb.toml").is_file()

    def test_wrong_checksum_is_rejected_and_nothing_is_cached(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}), sha256="0" * 64)
        cache = Cache(tmp_path / "c")
        with pytest.raises(GnbError, match="sha256 mismatch"):
            repos.local_dirs([url], tmp_path, cache)
        assert not list((cache.root / "repos").rglob("snapshots/*"))

    @pytest.mark.parametrize(
        "manifest, message",
        [
            ({"url": "s.zip"}, "sha256"),
            ({"url": "s.zip", "sha256": "z" * 64}, "64-digit"),
            ({"url": "", "sha256": "0" * 64}, "url must be"),
            ({"url": "s.zip", "sha256": "0" * 64, "strip": -1}, "strip"),
            ({"url": "s.zip", "sha256": "0" * 64, "strip": True}, "strip"),
            ({"url": "s.zip", "sha256": "0" * 64, "extra": 1}, "must contain"),
            ({"url": "ftp://x/s.zip", "sha256": "0" * 64}, "HTTP or HTTPS"),
            ({"url": "s.zip#frag", "sha256": "0" * 64}, "HTTP or HTTPS"),
        ],
    )
    def test_invalid_manifests(self, server, tmp_path, manifest, message):
        server.files["/m/gnbrepo.json"] = json.dumps(manifest).encode()
        with pytest.raises(GnbError, match=message):
            repos.local_dirs([server.url + "/m/"], tmp_path, Cache(tmp_path / "c"))

    def test_missing_manifest(self, server, tmp_path):
        with pytest.raises(GnbError, match="cannot read repository manifest"):
            repos.local_dirs([server.url + "/nope/"], tmp_path, Cache(tmp_path / "c"))

    def test_downloads_send_the_shared_user_agent(self, server, tmp_path):
        from gnbuild.package.download import USER_AGENT

        repos.local_dirs(
            [publish(server, snapshot_zip({"a": "1"}))], tmp_path, Cache(tmp_path / "c")
        )
        assert {ua for _, ua, _ in server.requests} == {USER_AGENT}


class TestCacheSafety:
    def cached(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}))
        cache = Cache(tmp_path / "c")
        repos.local_dirs([url], tmp_path, cache)
        return url, cache

    def test_corrupt_refs_ask_for_the_cache_to_be_deleted(self, server, tmp_path):
        url, cache = self.cached(server, tmp_path)
        (cache.repo_dir(url) / "refs.json").write_text("{bad")
        with pytest.raises(GnbError, match="delete its repository cache"):
            repos.local_dirs([url], tmp_path, cache)

    @pytest.mark.parametrize("refs", ['{"head": "zz"}', '["x"]', '{"head": 3}'])
    def test_invalid_refs(self, server, tmp_path, refs):
        url, cache = self.cached(server, tmp_path)
        (cache.repo_dir(url) / "refs.json").write_text(refs)
        with pytest.raises(GnbError, match="invalid repository cache"):
            repos.local_dirs([url], tmp_path, cache)

    def test_symlinked_cache_ancestor_is_refused(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}))
        cache = Cache(tmp_path / "c")
        cache.root.mkdir()
        os.symlink(tmp_path, cache.root / "repos")
        with pytest.raises(GnbError, match="unsafe repository cache ancestor symlink"):
            repos.local_dirs([url], tmp_path, cache)

    def test_symlink_escaping_the_snapshot_is_refused(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}, symlink=("l", "../../out")))
        with pytest.raises(GnbError):
            repos.local_dirs([url], tmp_path, Cache(tmp_path / "c"))

    def test_escaping_symlink_planted_in_a_cached_snapshot_is_caught(self, server, tmp_path):
        url, cache = self.cached(server, tmp_path)
        (snapshot,) = (cache.repo_dir(url) / "snapshots").iterdir()
        os.symlink("/etc", snapshot / "escape")
        with pytest.raises(GnbError, match="unsafe repository symlink"):
            repos.local_dirs([url], tmp_path, cache)


@needs_git
class TestGit:
    def test_head_snapshot_has_no_git_metadata_and_is_cached(self, git_repo, tmp_path, monkeypatch):
        git_repo.commit("one")
        cache = Cache(tmp_path / "c")
        snapshot = repos.GitRepo(git_repo.url).local_dir(cache, DownloadSettings())
        assert (snapshot / "a.txt").read_text() == "one"
        assert not (snapshot / ".git").exists()

        git_repo.commit("two")  # upstream moves on; the cache is not refreshed
        monkeypatch.setattr(GitDownloader, "checkout", lambda *a, **k: pytest.fail("cache miss"))
        assert repos.GitRepo(git_repo.url).local_dir(cache, DownloadSettings()) == snapshot

    def test_deleting_the_repository_cache_refreshes(self, git_repo, tmp_path):
        git_repo.commit("one")
        cache = Cache(tmp_path / "c")
        old = repos.GitRepo(git_repo.url).local_dir(cache, DownloadSettings())
        git_repo.commit("two")
        import shutil

        shutil.rmtree(cache.repo_dir(git_repo.url))
        new = repos.GitRepo(git_repo.url).local_dir(cache, DownloadSettings())
        assert (new / "a.txt").read_text() == "two" and new != old


def test_verbose_says_whether_a_repository_came_from_the_cache(server, tmp_path, capsys):
    from gnbuild import log

    url = publish(server, snapshot_zip({"a": "1"}))
    cache = Cache(tmp_path / "c")
    log.configure(True)
    repos.local_dirs([url, "."], tmp_path, cache)
    first = capsys.readouterr().err
    repos.local_dirs([url], tmp_path, cache)
    second = capsys.readouterr().err
    assert f"  repository {url}: fetching a snapshot" in first and "local, used in place" in first
    assert f"  repository {url}: cached snapshot" in second and "fetching" not in second


DEAD_PROXY = DownloadSettings(proxy="http://127.0.0.1:9")


class TestProxy:
    """-x applies to fetching recipe repositories too, not only package sources."""

    def test_manifest_repository_goes_through_the_proxy(self, server, tmp_path):
        url = publish(server, snapshot_zip({"a": "1"}))
        with pytest.raises(GnbError, match="cannot read repository manifest"):
            repos.local_dirs([url], tmp_path, Cache(tmp_path / "c"), DEAD_PROXY)
        assert server.requests == []

    def test_manifest_snapshot_download_goes_through_the_proxy(self, server, tmp_path, monkeypatch):
        url = publish(server, snapshot_zip({"a": "1"}))
        monkeypatch.setenv("GNB_DOWNLOADER", "builtin")
        seen = []
        real = repos.download.open_url
        monkeypatch.setattr(
            repos.download, "open_url",
            lambda u, *, proxy=None, timeout=60: seen.append(proxy) or real(u, proxy=None),
        )
        repos.local_dirs(
            [url], tmp_path, Cache(tmp_path / "c"), DownloadSettings(proxy="http://p:1")
        )
        assert seen == ["http://p:1", "http://p:1"]  # the manifest, then the snapshot archive

    @needs_git
    def test_git_repository_goes_through_the_proxy(self, tmp_path):
        with pytest.raises(GnbError, match="127.0.0.1:9"):
            repos.local_dirs(
                ["http://127.0.0.1:1/x.git"], tmp_path, Cache(tmp_path / "c"), DEAD_PROXY
            )
