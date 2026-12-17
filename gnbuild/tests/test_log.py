import io
import logging
import sys
import time

import pytest

from gnbuild import log


class Stream(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self.tty, self.flushes = tty, 0

    def isatty(self):
        return self.tty

    def flush(self):
        self.flushes += 1


@pytest.fixture
def streams(monkeypatch):
    """Swap the standard streams for recorders. Returns a function to call inside the test:
    pytest re-installs its own capture between fixture setup and the test body."""

    def install():
        out, err = Stream(), Stream()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        return out, err

    return install


class TestChannels:
    def test_results_go_to_stdout_and_messages_to_stderr(self, streams):
        out, err = streams()
        log.result("result")
        log.info("progress")
        assert (out.getvalue(), err.getvalue()) == ("result\n", "progress\n")

    def test_every_line_is_flushed(self, streams):
        out, err = streams()
        log.result("a")
        log.info("b")
        assert out.flushes >= 1 and err.flushes >= 1

    def test_a_vanished_stderr_is_not_an_error(self, streams, monkeypatch):
        out, err = streams()

        def gone(text, file=None, flush=False, end="\n"):
            raise OSError(9, "Bad file descriptor")  # what a closed fd 2 raises

        monkeypatch.setattr("builtins.print", gone)
        log.error("broken")  # nothing to report to, and nothing to crash on
        assert err.getvalue() == ""

    def test_a_diagnostic_a_stream_cannot_take_does_not_fail_the_step(self, monkeypatch):
        """A full disk on stderr must not turn a good build into a failure: the step's own
        line is dropped, and the step still reports success."""
        class Full(io.StringIO):
            def write(self, text):
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(sys, "stderr", Full())
        with log.progress("building x"):
            pass  # nothing raised

    def test_a_result_a_stream_cannot_take_is_reported(self, monkeypatch):
        """`> log.txt` onto a full disk must not look like success: the result is the
        command's output, and losing it is worth an exit status."""
        from gnbuild import GnbError

        class Full(io.StringIO):
            def write(self, text):
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(sys, "stdout", Full())
        with pytest.raises(GnbError, match="cannot write the result"):
            log.result("[plan] x")

    def test_a_reader_that_went_away_is_left_to_the_entry_point(self, monkeypatch):
        """`| head` closes its end: that is the shell's business, not a message of ours."""
        class Closed(io.StringIO):
            def write(self, text):
                raise BrokenPipeError

        monkeypatch.setattr(sys, "stdout", Closed())
        with pytest.raises(BrokenPipeError):
            log.result("[plan] x")

    def test_levels_and_prefixes(self, streams):
        _, err = streams()
        log.warn("careful")
        log.error("broken")
        assert err.getvalue() == "gnb: warning: careful\ngnb: error: broken\n"

    def test_debug_appears_only_when_verbose(self, streams):
        _, err = streams()
        log.debug("detail")
        assert err.getvalue() == "" and not log.is_verbose()
        log.configure(True)
        log.debug("detail")
        assert err.getvalue() == "  detail\n" and log.is_verbose()  # indented under its heading
        log.configure(False)
        assert not log.is_verbose()

    def test_messages_are_ordinary_logging_records(self, streams):
        streams()
        seen = []

        class Collect(logging.Handler):
            def emit(self, record):
                seen.append((record.levelname, record.getMessage()))

        handler = Collect()
        log.logger.addHandler(handler)
        try:
            log.warn("w")
            log.info("i")
        finally:
            log.logger.removeHandler(handler)
        assert seen == [("WARNING", "w"), ("INFO", "i")]


class TestProgress:
    def test_success_prints_one_closing_line(self, streams):
        _, err = streams()
        with log.progress("fetching x"):
            pass
        assert err.getvalue() == "fetching x ✓\n"

    def test_failure_marks_x_and_propagates(self, streams):
        _, err = streams()
        with pytest.raises(RuntimeError):
            with log.progress("fetching x"):
                raise RuntimeError
        assert err.getvalue() == "fetching x x\n"

    def test_verbose_prints_the_heading_first(self, streams):
        _, err = streams()
        log.configure(True)
        with log.progress("fetching x"):
            log.debug("detail")
        assert err.getvalue() == "fetching x\n  detail\nfetching x ✓\n"

    def test_on_a_terminal_the_label_spins_and_is_overwritten(self, monkeypatch):
        terminal = Stream(tty=True)
        monkeypatch.setattr(sys, "stderr", terminal)
        with log.progress("fetching x"):
            time.sleep(0.25)
        output = terminal.getvalue()
        assert output.count("\rfetching x") >= 3  # animated frames
        assert output.endswith("\rfetching x ✓\n")

    def test_verbose_never_animates_even_on_a_terminal(self, monkeypatch):
        terminal = Stream(tty=True)
        monkeypatch.setattr(sys, "stderr", terminal)
        log.configure(True)
        with log.progress("fetching x"):
            pass
        assert terminal.getvalue() == "fetching x\nfetching x ✓\n"


class TestColor:
    @pytest.fixture
    def terminal(self, monkeypatch):
        """Install a terminal as stderr; call it inside the test (see `streams`)."""
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("TERM", "xterm")

        def install():
            stream = Stream(tty=True)
            monkeypatch.setattr(sys, "stderr", stream)
            return stream

        return install

    def test_windows_plain_console_gets_no_ansi_colour(self, terminal, monkeypatch):
        terminal()
        monkeypatch.setattr("gnbuild.log.os.name", "nt")
        monkeypatch.delenv("WT_SESSION", raising=False)
        monkeypatch.delenv("TERM", raising=False)
        assert not log.use_color()
        monkeypatch.setenv("WT_SESSION", "1")
        assert log.use_color()

    def test_stage_lines_and_marks_are_coloured_on_a_terminal(self, terminal):
        terminal = terminal()
        log.configure(True)  # no spinner: one closing line per step
        with log.progress("building x"):
            pass
        assert terminal.getvalue() == (
            "\033[1;36mbuilding x\033[0m\n\033[1;36mbuilding x\033[0m \033[32m✓\033[0m\n"
        )

    def test_a_failed_step_ends_red(self, terminal):
        terminal = terminal()
        log.configure(True)
        with pytest.raises(RuntimeError):
            with log.progress("building x"):
                raise RuntimeError
        assert terminal.getvalue().endswith(" \033[31mx\033[0m\n")

    def test_prefixes_commands_and_tags(self, terminal):
        terminal = terminal()
        log.configure(True)
        log.warn("w")
        log.error("e")
        log.debug("$ cmd")
        log.info(f"{log.tag('build')} 1.0s")
        lines = terminal.getvalue().splitlines()
        assert lines[0] == "\033[1;33mgnb: warning: \033[0mw"
        assert lines[1] == "\033[1;31mgnb: error: \033[0me"
        assert lines[2] == "\033[2m  $ cmd\033[0m"
        assert lines[3] == "\033[1;36m[build]\033[0m 1.0s"

    @pytest.mark.parametrize(
        "label, code",
        [
            ("fetching lvgl (archive)", "1;34"),   # blue
            ("configuring lvgl (cmake)", "1;35"),  # magenta
            ("building lvgl (cmake)", "1;36"),     # cyan
            ("cleaning lvgl (cmake)", "1;33"),     # yellow
        ],
    )
    def test_every_phase_has_its_own_colour(self, terminal, label, code):
        terminal = terminal()
        log.configure(True)
        with log.progress(label):
            pass
        assert terminal.getvalue() == (
            f"\033[{code}m{label}\033[0m\n"
            f"\033[{code}m{label}\033[0m \033[32m✓\033[0m\n"
        )

    def test_a_commands_tag_is_coloured_like_its_steps(self, terminal):
        terminal = terminal()
        log.configure(True)
        for name in ("fetch", "configure", "build", "clean"):
            log.info(log.tag(name))
        assert terminal.getvalue().splitlines() == [
            "\033[1;34m[fetch]\033[0m",
            "\033[1;35m[configure]\033[0m",
            "\033[1;36m[build]\033[0m",
            "\033[1;33m[clean]\033[0m",
        ]

    def test_an_unknown_step_keeps_the_plain_stage_colour(self, terminal):
        terminal = terminal()
        log.configure(True)
        with log.progress("linking x"):
            pass
        assert terminal.getvalue().startswith("\033[1;36mlinking x\033[0m\n")
        assert log.step_style("linking x") == "stage"
        assert log.step_style("[build]") == "stage"  # a tag is looked up by name, not brackets

    def test_no_colour_when_asked_or_not_on_a_terminal(self, terminal, monkeypatch, streams):
        terminal()
        monkeypatch.setenv("NO_COLOR", "1")
        assert log.paint("x", "stage") == "x"
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("TERM", "dumb")
        assert log.paint("x", "stage") == "x"
        monkeypatch.setenv("TERM", "xterm")
        streams()  # a pipe
        assert log.paint("x", "stage") == "x"
