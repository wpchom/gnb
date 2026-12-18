"""Fetch from the network with whichever tools are installed.

Files: aria2c, curl or wget, else urllib (axel only when asked for). Git sources: git.
Each backend is given only what the tool supports natively; nothing is emulated.

A failed download is an error: nothing is retried, neither by gnb nor by the tools. A
transfer is abandoned when it stalls (the tools' own idle or low-speed timeouts), never
because it took long in total, so large packages on a slow link still finish.

    tool     resume  stall detection            parallel connections
    aria2c   yes     speed below 1 KiB/s        yes (-x/-s)
    curl     yes     speed below 1 KiB/s, 30 s  no
    wget     yes     no data for 30 s           no
    builtin  no      no data for 60 s           no
    axel     yes     (see below)                yes (-n)
    git      -       -                          submodules (--jobs)

axel retries forever once a transfer has started, so it can hang a build; it is only
used with GNB_DOWNLOADER=axel. The sha256 check of files is always ours.
GNB_DOWNLOADER forces a file backend.
"""

import os
import re
import shutil
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .. import GnbError, __version__, log, utils


# Sent by the file downloads (urllib, aria2c, axel, curl, wget): an honest tool name. A
# browser string is worse than none: some hosts (gitlab.arm.com) answer it with an empty
# 202 challenge instead of the file. Git is left alone.
USER_AGENT = f"gnb/{__version__}"
# Parallel connections per download (aria2c, axel) and parallel submodule updates (git).
DEFAULT_JOBS = 8
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
GIT_COMMIT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclass(frozen=True)
class DownloadSettings:
    """How to download: a proxy, and parallel connections (for the backends that support them)."""

    proxy: str | None = None
    jobs: int = DEFAULT_JOBS

    def __post_init__(self) -> None:
        if self.jobs < 1:
            raise GnbError(f"jobs must be at least 1, got {self.jobs}")


def open_url(url: str, *, proxy: str | None = None, timeout: float = 60):
    """Open a URL with urllib, the proxy and the shared User-Agent."""
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


class Downloader:
    """A network tool found on PATH."""

    name = ""

    def __init__(self) -> None:
        self.executable = utils.find_tool(self.name)

    @property
    def available(self) -> bool:
        return self.executable is not None


class FileDownloader(Downloader):
    """Fetches one URL into one file."""

    resumes = True  # keeps and continues a partial file
    segments = False  # honours `jobs` parallel connections
    leftovers: tuple[str, ...] = ()  # control-file suffixes next to the partial file
    automatic = True  # may be picked without GNB_DOWNLOADER
    unresumable: tuple[str, ...] = ()  # error text meaning "the server cannot continue this file"

    def prepare(self, part: Path) -> None:
        """Called before a transfer: drop a partial file this tool is unable to continue."""

    def build_command(
        self, url: str, part: Path, settings: DownloadSettings, verbose: bool
    ) -> list[str]:
        raise NotImplementedError

    def build_env(self, settings: DownloadSettings) -> dict | None:
        return None

    def transfer(
        self, url: str, part: Path, where: str, settings: DownloadSettings, verbose: bool
    ) -> None:
        command = self.build_command(url, part, settings, verbose)
        utils.run_command(command, where, env=self.build_env(settings), stream=verbose)


class Aria2Downloader(FileDownloader):
    name = "aria2c"
    segments = True
    leftovers = (".aria2",)

    def build_command(
        self, url: str, part: Path, settings: DownloadSettings, verbose: bool
    ) -> list[str]:
        cmd = [
            self.executable, "-c", "--max-tries=1", "--connect-timeout=15",
            # aria2c itself refuses -x outside 1-16, so more `jobs` only adds segments
            "--lowest-speed-limit=1K", f"-x{min(settings.jobs, 16)}", f"-s{settings.jobs}",
            "--allow-overwrite=true",
            "--auto-file-renaming=false", "--file-allocation=none", f"--user-agent={USER_AGENT}",
            "-d", str(part.parent), "-o", part.name,
        ]
        # keep aria2c's colours on a terminal (and honour NO_COLOR / TERM=dumb, as gnb does)
        cmd.append(f"--enable-color={str(log.use_color()).lower()}")
        if not verbose:
            cmd += ["--console-log-level=warn", "--download-result=hide", "--summary-interval=0"]
            cmd.append("--show-console-readout=false")
        if settings.proxy:
            cmd.append(f"--all-proxy={settings.proxy}")
        return [*cmd, url]


class AxelDownloader(FileDownloader):
    name = "axel"
    automatic = False  # retries forever mid-transfer: only used when named explicitly
    segments = True
    leftovers = (".st",)

    def prepare(self, part: Path) -> None:
        # axel refuses to touch a partial file that has no state file of its own
        if part.exists() and not part.with_name(part.name + ".st").exists():
            log.debug(f"{part.name} has no axel state file: starting over")
            part.unlink()

    def build_command(
        self, url: str, part: Path, settings: DownloadSettings, verbose: bool
    ) -> list[str]:
        cmd = [self.executable, "-n", str(settings.jobs), "-T", "30", "-U", USER_AGENT]
        cmd += ["-o", str(part)]
        return [*cmd, *([] if verbose else ["-q"]), url]

    def build_env(self, settings: DownloadSettings) -> dict | None:
        # axel has no proxy option; it reads the standard variables
        proxy = settings.proxy
        return {**os.environ, "http_proxy": proxy, "https_proxy": proxy} if proxy else None


class CurlDownloader(FileDownloader):
    name = "curl"
    unresumable = ("(33)",)  # exit status 33: the server does not support byte ranges

    def build_command(
        self, url: str, part: Path, settings: DownloadSettings, verbose: bool
    ) -> list[str]:
        cmd = [
            self.executable, "-fSL", "--connect-timeout", "15",
            "--speed-time", "30", "--speed-limit", "1024", "-C", "-", "-A", USER_AGENT,
            "-o", str(part),
        ]
        if settings.proxy:
            cmd += ["-x", settings.proxy]
        return [*cmd, *([] if verbose else ["-s"]), url]


class WgetDownloader(FileDownloader):
    name = "wget"

    def build_command(
        self, url: str, part: Path, settings: DownloadSettings, verbose: bool
    ) -> list[str]:
        cmd = [self.executable, "-c", "--tries=1", "--connect-timeout=15", "--read-timeout=30"]
        cmd += ["-U", USER_AGENT]
        cmd += ["-O", str(part)]
        if settings.proxy:
            cmd += ["-e", "use_proxy=yes", "-e", f"http_proxy={settings.proxy}"]
            cmd += ["-e", f"https_proxy={settings.proxy}"]
        return [*cmd, *([] if verbose else ["-nv"]), url]


class UrllibDownloader(FileDownloader):
    name = "builtin"
    resumes = False

    @property
    def available(self) -> bool:
        return True

    def transfer(
        self, url: str, part: Path, where: str, settings: DownloadSettings, verbose: bool
    ) -> None:
        try:
            with open(part, "wb") as w, open_url(url, proxy=settings.proxy) as r:
                shutil.copyfileobj(r, w, 1 << 20)
        except (OSError, ValueError) as e:
            raise GnbError(f"{where}: cannot download {url}: {e}") from e


class GitDownloader(Downloader):
    name = "git"

    def checkout(
        self,
        url: str,
        dest: Path,
        where: str,
        rev: str | None = None,
        settings: DownloadSettings = DownloadSettings(),
    ) -> str:
        """Copy `rev` (a tag or full commit ID; default HEAD) with submodules, drop Git metadata.

        Returns the checked-out commit ID.
        """
        if not self.available:
            raise GnbError(f"{where}: Git is required to resolve Git sources")
        base = [self.executable]  # keeps its own User-Agent: servers recognise git clients by it
        if settings.proxy:
            base += ["-c", f"http.proxy={settings.proxy}"]
        verbose = log.is_verbose()
        quiet = [] if verbose else ["-q"]

        def git(*args: str, in_repo: bool = True, show: bool = False) -> str:
            command = [*base, *(["-C", str(dest)] if in_repo else []), *args]
            return utils.run_command(command, where, stream=show and verbose)

        git("clone", *quiet, "--depth", "1", "--no-checkout", url, str(dest),
            in_repo=False, show=True)
        if rev:
            # qualify tags so a branch with the same name can never be checked out
            ref = rev if GIT_COMMIT_RE.fullmatch(rev) else f"refs/tags/{rev}"
            try:
                git("fetch", *quiet, "--depth", "1", "origin", ref, show=True)
            except GnbError as e:
                raise GnbError(f"{e}; rev must be a tag or a full commit ID") from e
            git("checkout", "-q", "--detach", "FETCH_HEAD")
        else:
            git("checkout", "-q", "--detach", "HEAD")
        git("submodule", "update", "--init", "--recursive", "--depth", "1",
            "--jobs", str(settings.jobs), show=True)
        identity = git("rev-parse", "HEAD").lower()
        if not GIT_COMMIT_RE.fullmatch(identity):
            raise GnbError(f"{where}: invalid Git commit ID {identity!r}")
        if rev and GIT_COMMIT_RE.fullmatch(rev) and identity != rev:
            raise GnbError(f"{where}: checked out {identity}, expected {rev}")
        utils.remove_tree(dest / ".git")
        for metadata in dest.rglob(".git"):
            metadata.unlink()
        return identity


def select_file_downloader() -> FileDownloader:
    """The first installed backend in preference order, or the one named by GNB_DOWNLOADER."""
    backends = [
        Aria2Downloader(), AxelDownloader(), CurlDownloader(), WgetDownloader(),
        UrllibDownloader(),
    ]
    wanted = os.environ.get("GNB_DOWNLOADER")
    if not wanted:
        return next(b for b in backends if b.automatic and b.available)
    for backend in backends:
        if backend.name == wanted:
            if not backend.available:
                raise GnbError(f"GNB_DOWNLOADER={wanted}: {wanted} is not installed")
            return backend
    raise GnbError(
        f"GNB_DOWNLOADER={wanted!r} is unknown; use one of "
        f"{', '.join(b.name for b in backends)}"
    )


def _discard(backend: FileDownloader, part: Path) -> None:
    for path in (part, *(part.with_name(part.name + suffix) for suffix in backend.leftovers)):
        path.unlink(missing_ok=True)


def download_file(
    url: str,
    sha: str,
    dest: Path,
    where: str,
    settings: DownloadSettings = DownloadSettings(),
) -> Path:
    """Fetch `url` to `dest` unless a file with this sha256 is already there.

    One attempt only. Resumable backends keep `<dest>.part` after a failure so that running
    the command again continues it; a partial file that turns out to be corrupt is removed.
    """
    if not SHA256_RE.fullmatch(sha):
        raise GnbError(f"{where}: sha256 must be 64 hexadecimal digits, got {sha!r}")
    sha = sha.lower()
    try:
        if dest.is_file() and utils.sha256_of_file(dest) == sha:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise GnbError(f"{where}: cannot download {url}: {e}") from e
    backend = select_file_downloader()
    verbose = log.is_verbose()
    connections = f" ({settings.jobs} connections)" if backend.segments else ""
    log.debug(f"downloader {backend.name}{connections}")
    part = dest.with_name(dest.name + ".part")
    backend.prepare(part)
    resumed = backend.resumes and part.exists()
    if resumed:
        log.debug(f"partial file {part.name} ({part.stat().st_size} bytes) found")
    mismatch = False
    try:
        backend.transfer(url, part, where, settings, verbose)
        got = utils.sha256_of_file(part)
        if got == sha:
            os.replace(part, dest)
            _discard(backend, part)
            return dest
        mismatch = True
        hint = "; the resumed partial file was corrupt, it is removed: run again" if resumed else ""
        error = GnbError(f"{where}: sha256 mismatch for {url}: expected {sha}, got {got}{hint}")
    except OSError as e:
        error = GnbError(f"{where}: cannot download {url}: {e}")
        error.__cause__ = e
    except GnbError as e:
        error = e
        if resumed and any(marker in str(e) for marker in backend.unresumable):
            _discard(backend, part)
            error = GnbError(f"{e}; the partial file is removed, run again")
    if mismatch or not backend.resumes or not part.exists() or part.stat().st_size == 0:
        _discard(backend, part)  # nothing worth resuming from
    raise error
