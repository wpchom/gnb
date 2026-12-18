"""Console output: results go to stdout, messages to stderr by level; all flushed at once.

    result(text)     what the command produces, for scripts to capture (stdout)
    info/debug       progress and details on stderr; debug is indented, shown with -v
    warn/error       prefixed `gnb: warning: ` / `gnb: error: `
    progress(label)  one long step: a spinner on a terminal, then `label ✓` or `label x`
    stage(label)     the heading of a step whose tool prints its own progress
    tag(name)        `[name]`, for the closing line of a command

gnb's own lines are colored on a terminal so that they stand out from the tools' output,
and each kind of step has a color of its own (fetching blue, configuring magenta, building
cyan, cleaning yellow): in a long run the phases are told apart at a glance, and the closing
`[build]`/`[clean]` line is colored like the steps it closes. `NO_COLOR` turns colors off.

The messages are ordinary `logging` records on the "gnb" logger, so embedding programs
can attach their own handlers. The stderr handler looks the stream up at emit time.
"""

import contextlib
import io
import itertools
import logging
import os
import sys
import threading

STYLES = {
    "stage": "1;36", "ok": "32", "fail": "31", "warn": "1;33", "error": "1;31", "dim": "2",
    "fetch": "1;34", "configure": "1;35", "build": "1;36", "clean": "1;33",
}
# one color per phase, under both the word its steps start with and the tag its command
# closes with: `configuring lvgl (cmake)` and `[build] 1.2s` are colored as their phase
STEP_STYLES = {"fetching": "fetch", "fetch": "fetch", "configuring": "configure",
               "configure": "configure", "building": "build", "build": "build",
               "cleaning": "clean", "clean": "clean"}

logger = logging.getLogger("gnb")
info, debug, warn, error = logger.info, logger.debug, logger.warning, logger.error

# where a message goes when the process has no stderr at all (fd 2 closed, so Python made
# sys.stderr None): diagnostics are best effort, and losing them must not crash a build
_NOWHERE = io.StringIO()


def stream():
    """The stream for our own messages: sys.stderr, or a sink when there is none."""
    return sys.stderr if sys.stderr is not None else _NOWHERE


def _emit(text: str, end: str = "\n") -> None:
    """Write one diagnostic line, best effort: a stream that cannot take it (a full disk, a
    closed fd) drops it. Losing a progress line must never fail a build."""
    try:
        print(text, file=stream(), end=end, flush=True)
    except OSError:
        pass


def use_color() -> bool:
    """Colors only on a terminal, and never when NO_COLOR is set (https://no-color.org).
    On Windows only terminals known to render ANSI sequences get them (Windows Terminal
    sets WT_SESSION, a POSIX emulator sets TERM; a plain conhost would print `^[[…`)."""
    if os.name == "nt" and not (os.environ.get("WT_SESSION") or os.environ.get("TERM")):
        return False
    return (
        stream().isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    )


def paint(text: str, style: str) -> str:
    return f"\033[{STYLES[style]}m{text}\033[0m" if use_color() else text


def step_style(label: str) -> str:
    """The style of a step, by the first word of its label (`fetching mylib (archive)`,
    `[clean]`): its own color, else the plain stage color."""
    return STEP_STYLES.get(label.split(" ", 1)[0], "stage")


class _Handler(logging.Handler):
    PREFIX = {
        logging.DEBUG: "  ", logging.WARNING: "gnb: warning: ", logging.ERROR: "gnb: error: ",
    }
    STYLE = {logging.WARNING: "warn", logging.ERROR: "error"}

    def emit(self, record: logging.LogRecord) -> None:
        prefix, message = self.PREFIX.get(record.levelno, ""), record.getMessage()
        if record.levelno == logging.DEBUG:  # a command line: not ours to emphasise
            text = paint(prefix + message, "dim")
        else:
            style = self.STYLE.get(record.levelno)
            text = (paint(prefix, style) if style else prefix) + message
        _emit(text)


if not logger.handlers:
    logger.addHandler(_Handler())
    logger.propagate = False
    logger.setLevel(logging.INFO)


def configure(verbose: bool) -> None:
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)


def is_verbose() -> bool:
    return logger.isEnabledFor(logging.DEBUG)


def result(text: str = "") -> None:
    """A command's result, for scripts to capture: stdout, one line, rescanned by nothing.

    A stdout that cannot take it is an error worth reporting (a full disk must not look
    like success), but a reader that went away is not: `| head` closes the pipe, and that
    is the shell's business, handled by `main`.
    """
    from . import GnbError  # here: log is imported before GnbError exists

    try:
        print(text, flush=True)
    except BrokenPipeError:
        raise
    except OSError as error:
        raise GnbError(f"cannot write the result: {error}") from error


def tag(name: str) -> str:
    """`[name]` for a command's closing line, colored like the steps it closes."""
    return paint(f"[{name}]", step_style(name))


def stage(label: str) -> None:
    """The heading of a step that is not wrapped in `progress` because its tool shows its own
    progress (ninja's status line would fight a spinner)."""
    info(paint(label, step_style(label)))


@contextlib.contextmanager
def progress(label: str):
    """Report one long step and end it with `label ✓` or `label x`.

    On a terminal (unless verbose) the label spins while the step runs; otherwise
    only the closing line is printed, preceded by the label itself when verbose so
    that detail lines have a heading.
    """
    animate = stream().isatty() and not is_verbose()
    style = step_style(label)
    done = threading.Event()

    def spin() -> None:
        for frame in itertools.cycle("|/-\\"):
            _emit(f"\r{paint(label, style)} {frame}", end="")
            if done.wait(0.1):
                return

    thread = threading.Thread(target=spin, daemon=True) if animate else None
    if thread:
        thread.start()
    elif is_verbose():
        stage(label)
    mark = paint("x", "fail")
    try:
        yield
        mark = paint("✓", "ok")
    finally:
        if thread:
            done.set()
            thread.join()
        closing = f"{paint(label, style)} {mark}"
        _emit(f"\r{closing}" if animate else closing)
