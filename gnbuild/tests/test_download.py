import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from gnbuild import GnbError, log
from gnbuild.package import download as dl
from gnbuild.package.download import (
    USER_AGENT, Aria2Downloader, DownloadSettings, GitDownloader, download_file,
    select_file_downloader,
)

from .conftest import needs_aria2c, needs_axel, needs_curl, needs_git, needs_wget

PAYLOAD = bytes(range(256)) * 400  # 102400 bytes
SHA = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture
def served(server):
    server.files["/f.bin"] = PAYLOAD
    return server


def use(monkeypatch, name):
    monkeypatch.setenv("GNB_DOWNLOADER", name)


BACKENDS = [
    pytest.param("builtin"),
    pytest.param("curl", marks=needs_curl),
    pytest.param("axel", marks=needs_axel),
    pytest.param("aria2c", marks=needs_aria2c),
    pytest.param("wget", marks=needs_wget),
]


@pytest.mark.parametrize("backend", BACKENDS)
class TestRealBackends:
    def test_download_verifies_and_sends_the_shared_user_agent(
        self, served, tmp_path, monkeypatch, backend
    ):
        use(monkeypatch, backend)
        dest = download_file(served.url + "/f.bin", SHA, tmp_path / "d" / "f.bin", "t")
        assert dest.read_bytes() == PAYLOAD
        # some tools probe before fetching, so there may be several requests
        assert {(path, ua) for path, ua, _ in served.requests} == {("/f.bin", USER_AGENT)}
        assert sorted(p.name for p in dest.parent.iterdir()) == ["f.bin"]

    def test_verified_file_is_not_downloaded_again(self, served, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        dest = tmp_path / "f.bin"
        dest.write_bytes(PAYLOAD)
        download_file(served.url + "/f.bin", SHA.upper(), dest, "t")
        assert served.requests == []

    def test_corrupt_existing_file_is_replaced(self, served, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        dest = tmp_path / "f.bin"
        dest.write_bytes(b"junk")
        download_file(served.url + "/f.bin", SHA, dest, "t")
        assert dest.read_bytes() == PAYLOAD

    def test_checksum_mismatch_fails_and_leaves_nothing(
        self, served, tmp_path, monkeypatch, backend
    ):
        use(monkeypatch, backend)
        with pytest.raises(GnbError, match="sha256 mismatch"):
            download_file(served.url + "/f.bin", "0" * 64, tmp_path / "d" / "f.bin", "t")
        assert list((tmp_path / "d").iterdir()) == []

    def test_http_error(self, served, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        with pytest.raises(GnbError, match=r"(?i)404|not found"):
            download_file(served.url + "/nope", SHA, tmp_path / "f.bin", "t")
        assert not (tmp_path / "f.bin.part").exists()  # an empty partial file is not kept

    def test_unreachable_proxy_is_used(self, served, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        with pytest.raises(GnbError):
            download_file(
                served.url + "/f.bin", SHA, tmp_path / "f.bin", "t",
                DownloadSettings(proxy="http://127.0.0.1:9"),
            )
        assert served.requests == []  # the request never reached the server

    @pytest.mark.parametrize("sha", ["", "abc", "g" * 64])
    def test_malformed_checksum(self, served, tmp_path, monkeypatch, backend, sha):
        use(monkeypatch, backend)
        with pytest.raises(GnbError, match="64 hexadecimal digits"):
            download_file(served.url + "/f.bin", sha, tmp_path / "f.bin", "t")


@pytest.mark.parametrize(
    "backend",
    [pytest.param("curl", marks=needs_curl), pytest.param("wget", marks=needs_wget)],
)
class TestRangeResume:
    """curl and wget continue a bare partial file with a Range request."""

    def test_partial_file_is_continued(self, served, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        (tmp_path / "f.bin.part").write_bytes(PAYLOAD[:30000])
        download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
        assert (tmp_path / "f.bin").read_bytes() == PAYLOAD
        assert [rng for _, _, rng in served.requests] == ["bytes=30000-"]

    def test_a_corrupt_partial_file_fails_once_is_removed_and_the_next_run_succeeds(
        self, served, tmp_path, monkeypatch, backend
    ):
        use(monkeypatch, backend)
        (tmp_path / "f.bin.part").write_bytes(b"x" * 5000)
        with pytest.raises(GnbError, match="resumed partial file was corrupt"):
            download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
        assert [rng for _, _, rng in served.requests] == ["bytes=5000-"]  # no second attempt
        assert not (tmp_path / "f.bin.part").exists()
        download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
        assert (tmp_path / "f.bin").read_bytes() == PAYLOAD

    def test_server_without_range_support_never_leaves_a_stuck_partial_file(
        self, served, tmp_path, monkeypatch, backend
    ):
        """wget starts over by itself; curl refuses, so its partial file is removed and the
        next run (not a hidden second attempt) downloads from the beginning."""
        use(monkeypatch, backend)
        served.ranges = False
        (tmp_path / "f.bin.part").write_bytes(PAYLOAD[:1000])
        try:
            download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
        except GnbError as error:
            assert backend == "curl" and "run again" in str(error)
            assert not (tmp_path / "f.bin.part").exists()
            download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
        assert (tmp_path / "f.bin").read_bytes() == PAYLOAD


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "partial", [PAYLOAD[:30000], PAYLOAD, b""], ids=["good", "complete", "empty"]
)
def test_a_leftover_partial_file_yields_the_right_download(
    served, tmp_path, monkeypatch, backend, partial
):
    """aria2c and axel only resume with their own control files and restart otherwise."""
    use(monkeypatch, backend)
    (tmp_path / "f.bin.part").write_bytes(partial)
    download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
    assert (tmp_path / "f.bin").read_bytes() == PAYLOAD
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.bin"]


def test_builtin_never_resumes(served, tmp_path, monkeypatch):
    use(monkeypatch, "builtin")
    (tmp_path / "f.bin.part").write_bytes(b"x" * 5000)
    download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
    assert [rng for _, _, rng in served.requests] == [None]


@pytest.fixture
def fake_tools(tmp_path, monkeypatch):
    """aria2c, axel and wget stand-ins: log argv, write the payload, create control files."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.jsonl"
    payload = tmp_path / "payload"
    payload.write_bytes(PAYLOAD)
    script = f'''#!{sys.executable}
import json, os, shutil, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open({str(log)!r}, "a") as f:
    entry = {{"tool": name, "args": args, "http_proxy": os.environ.get("http_proxy")}}
    f.write(json.dumps(entry) + "\\n")
if os.environ.get("FAKE_FAIL"):
    sys.exit(3)
if name == "aria2c":
    out = os.path.join(args[args.index("-d") + 1], args[args.index("-o") + 1])
    control = out + ".aria2"
elif name == "axel":
    out = args[args.index("-o") + 1]; control = out + ".st"
else:
    out = args[args.index("-O") + 1]; control = None
shutil.copy({str(payload)!r}, out)
if control:
    open(control, "w").write("x")
'''
    for name in ("aria2c", "axel", "wget"):
        (bin_dir / name).write_text(script)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]

    return calls


class TestSelection:
    def test_preference_order(self, fake_tools, monkeypatch):
        monkeypatch.delenv("GNB_DOWNLOADER", raising=False)
        assert select_file_downloader().name == "aria2c"

    def test_without_external_tools_the_builtin_client_is_used(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GNB_DOWNLOADER", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert select_file_downloader().name == "builtin"

    def test_environment_forces_a_backend(self, fake_tools, monkeypatch):
        use(monkeypatch, "wget")
        assert select_file_downloader().name == "wget"

    def test_forcing_a_missing_tool_fails(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        use(monkeypatch, "aria2c")
        with pytest.raises(GnbError, match="aria2c is not installed"):
            select_file_downloader()

    def test_unknown_name_lists_the_choices(self, monkeypatch):
        use(monkeypatch, "nope")
        with pytest.raises(GnbError, match="aria2c, axel, curl, wget, builtin"):
            select_file_downloader()


class TestCommands:
    """Each tool receives exactly what it supports natively, and its control files are cleaned."""

    def run(self, fake_tools, tmp_path, monkeypatch, tool, **kw):
        use(monkeypatch, tool)
        dest = download_file(
            "http://h/f.bin", SHA, tmp_path / "d" / "f.bin", "t", DownloadSettings(**kw)
        )
        assert dest.read_bytes() == PAYLOAD
        assert sorted(p.name for p in dest.parent.iterdir()) == ["f.bin"]
        (call,) = fake_tools()
        return call["args"], call

    def test_aria2c(self, fake_tools, tmp_path, monkeypatch):
        args, _ = self.run(fake_tools, tmp_path, monkeypatch, "aria2c", jobs=6, proxy="http://p:1")
        expected = {"-c", "-x6", "-s6", "--all-proxy=http://p:1", f"--user-agent={USER_AGENT}"}
        assert expected <= set(args)
        assert args[-1] == "http://h/f.bin" and "f.bin.part" in args

    def test_aria2c_connections_stop_at_sixteen_while_segments_do_not(self):
        """aria2c refuses -x outside 1-16; `jobs` above that only adds segments."""
        cmd = Aria2Downloader().build_command(
            "http://h/f.bin", Path("f.bin.part"), DownloadSettings(jobs=32), verbose=False
        )
        assert "-x16" in cmd and "-s32" in cmd
        assert "-x32" not in cmd

    @pytest.mark.parametrize("terminal, flag", [(False, "false"), (True, "true")])
    def test_aria2c_colours_follow_the_terminal(
        self, fake_tools, tmp_path, monkeypatch, terminal, flag
    ):
        import io

        class Stream(io.StringIO):
            def isatty(self):
                return terminal

        monkeypatch.setattr(sys, "stderr", Stream())
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("TERM", "xterm")
        args, _ = self.run(fake_tools, tmp_path, monkeypatch, "aria2c")
        assert f"--enable-color={flag}" in args

    def test_axel_takes_the_proxy_from_the_environment(self, fake_tools, tmp_path, monkeypatch):
        args, call = self.run(fake_tools, tmp_path, monkeypatch, "axel", jobs=3, proxy="http://p:1")
        assert args[args.index("-n") + 1] == "3" and args[args.index("-U") + 1] == USER_AGENT
        assert "-q" in args and call["http_proxy"] == "http://p:1"

    def test_wget_resumes_and_ignores_jobs(self, fake_tools, tmp_path, monkeypatch):
        args, _ = self.run(fake_tools, tmp_path, monkeypatch, "wget", jobs=9, proxy="http://p:1")
        assert "-c" in args and "http_proxy=http://p:1" in args and "9" not in args

    def test_verbose_streams_the_tool_output(self, fake_tools, tmp_path, monkeypatch):
        log.configure(True)
        args, _ = self.run(fake_tools, tmp_path, monkeypatch, "axel")
        assert "-q" not in args

    def test_a_failing_tool_is_an_error_and_is_not_run_again(
        self, fake_tools, tmp_path, monkeypatch
    ):
        use(monkeypatch, "aria2c")
        monkeypatch.setenv("FAKE_FAIL", "1")
        part = tmp_path / "f.bin.part"
        part.write_bytes(b"half")
        with pytest.raises(GnbError, match="aria2c failed"):
            download_file("http://h/f.bin", SHA, tmp_path / "f.bin", "t")
        assert len(fake_tools()) == 1
        assert part.read_bytes() == b"half"  # kept: running the command again resumes it

    def test_an_empty_partial_file_is_not_kept(self, fake_tools, tmp_path, monkeypatch):
        use(monkeypatch, "wget")
        monkeypatch.setenv("FAKE_FAIL", "1")
        (tmp_path / "f.bin.part").write_bytes(b"")
        with pytest.raises(GnbError):
            download_file("http://h/f.bin", SHA, tmp_path / "f.bin", "t")
        assert not (tmp_path / "f.bin.part").exists()

    def test_no_tool_is_asked_to_retry_and_all_stop_on_a_stall_not_on_total_time(
        self, fake_tools, tmp_path, monkeypatch
    ):
        calls = {}
        for tool in ("aria2c", "wget"):
            use(monkeypatch, tool)
            download_file("http://h/f.bin", SHA, tmp_path / tool / "f.bin", "t")
        for call in fake_tools():
            calls[call["tool"]] = call["args"]
        assert "--max-tries=1" in calls["aria2c"] and "--lowest-speed-limit=1K" in calls["aria2c"]
        assert "--tries=1" in calls["wget"] and "--read-timeout=30" in calls["wget"]
        options = [a for args in calls.values() for a in args if a.startswith("-")]
        assert not any("retry" in a or a in ("--tries=3", "--max-tries=3") for a in options)
        assert not any(a in ("--max-time", "-m", "--timeout=30") for a in options)  # no total cap

    @needs_curl
    def test_curl_stalls_are_detected_by_speed_and_it_does_not_retry(self, tmp_path, monkeypatch):
        use(monkeypatch, "curl")
        command = dl.CurlDownloader().build_command(
            "http://h/f", tmp_path / "p", DownloadSettings(), False
        )
        assert "--retry" not in command and "--max-time" not in command
        assert command[command.index("--speed-time") + 1] == "30"
        assert command[command.index("--speed-limit") + 1] == "1024"

    def test_axel_is_never_picked_automatically(self, fake_tools, monkeypatch):
        monkeypatch.delenv("GNB_DOWNLOADER", raising=False)
        assert select_file_downloader().name != "axel"
        use(monkeypatch, "axel")
        assert select_file_downloader().name == "axel"


@needs_git
class TestGitDownloader:
    def test_head_tag_and_commit(self, git_repo, tmp_path):
        first = git_repo.commit("one", tag="v1")
        second = git_repo.commit("two")
        for name, rev, text, commit in (
            ("head", None, "two", second),
            ("tag", "v1", "one", first),
            ("commit", first, "one", first),
        ):
            dest = tmp_path / name
            assert GitDownloader().checkout(git_repo.url, dest, "t", rev) == commit
            assert (dest / "a.txt").read_text() == text
            assert not (dest / ".git").exists()

    @pytest.mark.parametrize("rev", ["missing-tag", "a" * 40])
    def test_unknown_revisions_are_rejected(self, git_repo, tmp_path, rev):
        git_repo.commit("one")
        with pytest.raises(GnbError, match="rev must be a tag or a full commit ID"):
            GitDownloader().checkout(git_repo.url, tmp_path / "d", "t", rev)

    def test_branch_names_are_not_accepted_as_revisions(self, git_repo, tmp_path):
        git_repo.commit("one")
        branch = git_repo._git("rev-parse", "--abbrev-ref", "HEAD")
        with pytest.raises(GnbError):
            GitDownloader().checkout(git_repo.url, tmp_path / "d", "t", branch)

    def test_git_is_required(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(GnbError, match="Git is required"):
            GitDownloader().checkout("file:///x", tmp_path / "d", "t")

    def test_proxy_reaches_git(self, tmp_path):
        with pytest.raises(GnbError, match="127.0.0.1:9"):
            GitDownloader().checkout(
                "http://127.0.0.1:1/x.git", tmp_path / "d", "t",
                settings=DownloadSettings(proxy="http://127.0.0.1:9"),
            )

    def test_git_keeps_its_own_user_agent(self, server, tmp_path):
        with pytest.raises(GnbError):
            GitDownloader().checkout(server.url + "/x.git", tmp_path / "d", "t")
        agents = {ua for _, ua, _ in server.requests}
        assert agents and USER_AGENT not in agents


def test_download_settings_default_to_the_shared_job_count():
    assert DownloadSettings() == DownloadSettings(None, dl.DEFAULT_JOBS)


@pytest.mark.parametrize("jobs", [0, -3])
def test_download_settings_need_at_least_one_job(jobs):
    with pytest.raises(GnbError, match="jobs must be at least 1"):
        DownloadSettings(jobs=jobs)


@needs_curl
def test_verbose_logs_the_partial_file_it_resumes(served, tmp_path, monkeypatch, capsys):
    use(monkeypatch, "curl")
    log.configure(True)
    (tmp_path / "f.bin.part").write_bytes(PAYLOAD[:1000])
    download_file(served.url + "/f.bin", SHA, tmp_path / "f.bin", "t")
    err = capsys.readouterr().err
    assert "  downloader curl" in err and "  partial file f.bin.part (1000 bytes) found" in err


BIG = os.urandom(400_000)
BIG_SHA = hashlib.sha256(BIG).hexdigest()


@pytest.mark.parametrize(
    "backend, control",
    [
        pytest.param("curl", None, marks=needs_curl),
        pytest.param("wget", None, marks=needs_wget),
        pytest.param("aria2c", ".aria2", marks=needs_aria2c),
    ],
)
class TestInterruptedTransfer:
    """The server drops the connection after 150000 bytes and then stops answering: the
    first run fails and keeps its partial file, the next run continues it."""

    def interrupted(self, server, tmp_path, monkeypatch, backend):
        use(monkeypatch, backend)
        server.files["/big.bin"] = BIG
        server.budget = 150_000
        dest = tmp_path / "big.bin"
        with pytest.raises(GnbError):
            download_file(server.url + "/big.bin", BIG_SHA, dest, "t", DownloadSettings(jobs=1))
        return dest

    def test_the_failed_run_keeps_the_partial_file(
        self, server, tmp_path, monkeypatch, backend, control
    ):
        dest = self.interrupted(server, tmp_path, monkeypatch, backend)
        part = tmp_path / "big.bin.part"
        assert not dest.exists() and part.stat().st_size == 150_000
        if control:  # aria2c records its progress in a control file next to the partial file
            assert (tmp_path / ("big.bin.part" + control)).exists()

    def test_the_next_run_resumes_instead_of_starting_over(
        self, server, tmp_path, monkeypatch, backend, control
    ):
        dest = self.interrupted(server, tmp_path, monkeypatch, backend)
        server.budget = None
        server.requests.clear()
        download_file(server.url + "/big.bin", BIG_SHA, dest, "t", DownloadSettings(jobs=1))
        assert dest.read_bytes() == BIG
        assert sorted(p.name for p in tmp_path.iterdir()) == ["big.bin"]  # control files cleaned up
        ranges = [rng for _, _, rng in server.requests if rng]
        assert ranges and all(int(rng.split("=")[1].split("-")[0]) >= 100_000 for rng in ranges)
