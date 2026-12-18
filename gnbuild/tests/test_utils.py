import hashlib
import os
import sys

import pytest

from gnbuild import GnbError, utils


class TestExpand:
    def test_known_variables_only(self):
        assert utils.expand_variables("${a}/${b}", {"a": "1"}) == "1/${b}"

    def test_recurses_without_mutating_the_input(self):
        value = {"k": ["${a}", {"n": "${a}"}, 3, True, None]}
        assert utils.expand_variables(value, {"a": "x"}) == {"k": ["x", {"n": "x"}, 3, True, None]}
        assert value["k"][0] == "${a}"

    @pytest.mark.parametrize("text", ["$a", "${}", "${a", "{a}", "$${a"[:3]])
    def test_malformed_references_are_left_alone(self, text):
        assert utils.expand_variables(text, {"a": "x", "": "y"}) == text


def test_atomic_write_replaces_and_leaves_no_temporaries(tmp_path):
    path = tmp_path / "f.json"
    path.write_text("old")
    utils.atomic_write(path, "new")
    assert path.read_text() == "new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_atomic_write_failure_keeps_the_old_file(tmp_path):
    path = tmp_path / "f.json"
    path.write_text("old")
    with pytest.raises(UnicodeEncodeError):
        utils.atomic_write(path, "\ud800")  # lone surrogate cannot be encoded
    assert path.read_text() == "old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]


def test_remove_tree_deletes_a_tree(tmp_path):
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "f").write_text("x")
    utils.remove_tree(tree)
    assert not tree.exists()


def test_posix_spells_a_path_with_forward_slashes(tmp_path):
    assert utils.posix(tmp_path / "a" / "b") == (tmp_path / "a" / "b").as_posix()


def test_gn_label_path_leaves_a_safe_path_alone(tmp_path):
    target = tmp_path / "safe"
    target.mkdir()
    assert utils.gn_label_path(target) == target.resolve()


def test_gn_label_path_aliases_a_path_whose_label_would_break_ninja(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    target = tmp_path / "space dir"
    target.mkdir()
    alias = utils.gn_label_path(target)
    assert alias != target.resolve() and os.path.samefile(alias, target)
    assert " " not in alias.as_posix()
    assert utils.gn_label_path(target) == alias  # stable


def test_ensure_ignored_dir(tmp_path):
    target = tmp_path / "a" / "b"
    utils.ensure_ignored_dir(target)
    assert (target / ".gitignore").read_text() == "*\n"
    (target / ".gitignore").write_text("mine\n")
    utils.ensure_ignored_dir(target)
    assert (target / ".gitignore").read_text() == "mine\n"


def test_sha256_of_a_large_file(tmp_path):
    data = os.urandom(3 * (1 << 20) + 17)
    (tmp_path / "f").write_bytes(data)
    assert utils.sha256_of_file(tmp_path / "f") == hashlib.sha256(data).hexdigest()


class TestRun:
    def test_returns_stripped_stdout(self):
        assert utils.run_command([sys.executable, "-c", "print(' hi ')"], "w") == "hi"

    def test_failure_carries_the_tool_name_and_stderr(self):
        with pytest.raises(GnbError, match=r"^w: .*python.* failed: boom"):
            utils.run_command(
                [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"], "w"
            )

    def test_stream_mode_reports_the_exit_status(self):
        with pytest.raises(GnbError, match="exit status 3"):
            utils.run_command([sys.executable, "-c", "raise SystemExit(3)"], "w", stream=True)

    def test_missing_program(self):
        with pytest.raises(GnbError, match="cannot run"):
            utils.run_command(["definitely-not-installed-xyz"], "w")

    def test_environment_is_passed(self):
        env = {**os.environ, "GNB_TEST": "yes"}
        code = "import os; print(os.environ['GNB_TEST'])"
        out = utils.run_command([sys.executable, "-c", code], "w", env=env)
        assert out == "yes"


class TestSplitUrl:
    def test_valid(self):
        assert utils.parse_url("https://h:8080/p?q=1", "w").port == 8080

    @pytest.mark.parametrize("url", ["http://[bad", "http://h:99999999/x", "http://h:abc/x"])
    def test_malformed_hosts_and_ports(self, url):
        with pytest.raises(GnbError, match="^w: invalid URL"):
            utils.parse_url(url, "w")


def test_run_stream_shows_child_output_on_stderr_and_keeps_stdout_clean(capfd):
    code = "print('to-stdout'); import sys; print('to-stderr', file=sys.stderr)"
    utils.run_command([sys.executable, "-c", code], "w", stream=True)
    captured = capfd.readouterr()
    assert "to-stdout" in captured.err and "to-stderr" in captured.err
    assert captured.out == ""


def test_run_stream_with_a_non_file_stderr_still_keeps_stdout_clean(capsys, monkeypatch):
    """stderr replaced by an object with no fileno (embedded use; tests): the child's output
    is captured and forwarded to stderr, never stdout."""
    import io

    class Stream(io.StringIO):
        def isatty(self):
            return False

    stream = Stream()
    monkeypatch.setattr(sys, "stderr", stream)
    code = "print('to-stdout'); import sys; print('to-stderr', file=sys.stderr)"
    assert utils.run_command([sys.executable, "-c", code], "w", stream=True) == ""
    assert "to-stdout" in stream.getvalue() and "to-stderr" in stream.getvalue()
    assert capsys.readouterr().out == ""


def test_run_logs_the_command_at_debug_level(capsys):
    from gnbuild import log

    utils.run_command([sys.executable, "-c", "pass"], "w")
    assert capsys.readouterr().err == ""
    log.configure(True)
    utils.run_command([sys.executable, "-c", "pass"], "w")
    err = capsys.readouterr().err
    assert err.startswith("  $ ") and err.rstrip().endswith("-c pass")


def test_a_silent_failure_still_reports_the_exit_status():
    with pytest.raises(GnbError, match="exit status 4"):
        utils.run_command([sys.executable, "-c", "raise SystemExit(4)"], "w")


def test_find_tool_searches_path_only(tmp_path, monkeypatch):
    tool = tmp_path / "mytool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    (tmp_path / "plain").write_text("not executable")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert utils.find_tool("mytool") == str(tool)
    assert utils.find_tool("plain") is None
    assert utils.find_tool("absent") is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigint_sent_to_gnb_alone_reaches_the_command_it_runs(tmp_path):
    """The child gets the chance to stop its own children instead of being killed."""
    import signal
    import subprocess
    import time

    marker, ready = tmp_path / "marker", tmp_path / "ready"
    child = tmp_path / "child.py"
    child.write_text(
        "import pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGINT, "
        f"lambda *a: (pathlib.Path({str(marker)!r}).touch(), sys.exit(130)))\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        "time.sleep(30)\n"
    )
    code = (
        "from gnbuild import utils; "
        f"utils.run_command([{sys.executable!r}, {str(child)!r}], 'x', stream=True)"
    )
    parent = subprocess.Popen([sys.executable, "-B", "-c", code], stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    parent.send_signal(signal.SIGINT)
    parent.wait(timeout=20)
    assert marker.exists()


def test_output_is_captured_by_default_and_streamed_with_v(capfd):
    from gnbuild import log

    command = [sys.executable, "-c", "print('hello')"]
    try:
        log.configure(False)
        assert utils.run_command(command, "w") == "hello"
        assert capfd.readouterr().err == ""
        log.configure(True)
        assert utils.run_command(command, "w") == ""  # shown on stderr instead
        assert "hello" in capfd.readouterr().err
        assert utils.run_command(command, "w", stream=False) == "hello"  # a result, never shown
    finally:
        log.configure(False)
