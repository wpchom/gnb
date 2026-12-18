"""Safe archive extraction: every member is validated against the stripped root before any write.

Members are directories, regular files, symlinks and hard links; a hard link must name a
regular file of the same archive (toolchains ship their tools that way), and is created as a
link between two files inside the extraction root. Devices and fifos are refused."""

import os
import re
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

from .. import GnbError, utils

STDLIB_EXTENSIONS = ("tar.gz", "tgz", "tar.xz", "tar.bz2", "zip", "tar")
BSDTAR_EXTENSIONS = ("tar.zst", "tar.lz4", "7z", "rar", "cab", "iso", "cpio", "tar.lz", "lzma")

# (name, kind: dir | file | symlink | hardlink, link target | None, source object)
ArchiveEntry = tuple[str, str, str | None, object]
PlannedMember = tuple[tuple[str, ...], str, object, object]


def extension_of(name: str) -> str:
    lower = name.lower()
    for ext in STDLIB_EXTENSIONS + BSDTAR_EXTENSIONS:
        if lower.endswith("." + ext):
            return ext
    raise GnbError(
        f"unsupported archive type: {name} (expected "
        f".{', .'.join(STDLIB_EXTENSIONS + BSDTAR_EXTENSIONS)})"
    )


def _copy_member(reader, path: Path, mode: int) -> None:
    with reader as r, open(path, "xb") as w:
        shutil.copyfileobj(r, w, 1 << 20)
    os.chmod(path, 0o755 if mode & 0o111 else 0o644)


class Archive:
    """An opened archive.

    Subclasses list members (`entries`) and copy file contents (`copy`); this
    base class validates paths, links and duplicates, then writes.
    """

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self) -> "Archive":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Release the underlying file."""

    def entries(self) -> list[ArchiveEntry]:
        raise NotImplementedError

    def copy(self, source: object, path: Path) -> None:
        """Write the contents of an entry's source object to `path`."""
        raise NotImplementedError

    def extract_into(self, dest: Path, strip: int | None = None) -> None:
        """Extract into `dest`, dropping `strip` leading components (None: a lone top directory)."""
        self._materialize(self._plan(self.entries(), strip), dest)

    def _parts(self, name: str) -> tuple[str, ...]:
        parts = tuple(p for p in name.split("/") if p not in ("", "."))
        # a backslash or drive prefix is a separator or a root on Windows: refusing them
        # everywhere keeps an extraction from escaping its root on any host.
        if (
            "\x00" in name or name.startswith("/") or ".." in parts
            or "\\" in name or re.match(r"^[A-Za-z]:", name)
        ):
            raise GnbError(f"{self.path}: unsafe archive member path {name!r}")
        return parts

    def _follow(
        self,
        parts: tuple[str, ...],
        links: dict[tuple[str, ...], tuple[str, ...]],
        member: str,
    ) -> tuple[str, ...]:
        """Resolve parts through archive symlinks without leaving the root.

        A link is replaced by its target in place. Reaching a link again while it is still
        being expanded is a loop; chains of any other length are fine.
        """
        out: list[str] = []
        active: set[tuple[str, ...]] = set()
        stack = [(iter(parts), None)]  # (remaining components, the link they came from)
        while stack:
            remaining, origin = stack[-1]
            for part in remaining:
                if part == "..":
                    if not out:
                        raise GnbError(
                            f"{self.path}: symlink {member} points outside the extraction root"
                        )
                    out.pop()
                    continue
                out.append(part)
                link = tuple(out)
                if link in links:
                    if link in active:
                        raise GnbError(f"{self.path}: symlink loop at {member}")
                    out.pop()
                    active.add(link)
                    stack.append((iter(links[link]), link))
                    break
            else:
                stack.pop()
                active.discard(origin)
        return tuple(out)

    def _resolve_link(self, out: tuple[str, ...], link: str) -> Path:
        """Where a relative symlink at `out` points, inside the extraction root (a path,
        not resolved through the filesystem)."""
        parts = list(out[:-1])
        for part in link.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                parts.pop()
            else:
                parts.append(part)
        return Path(*parts)

    def _plan(self, entries: list[ArchiveEntry], strip: int | None) -> list[PlannedMember]:
        """Validate every member against the stripped root before writing."""
        parsed = [
            (p, kind, link, src)
            for name, kind, link, src in entries
            for p in [self._parts(name)]
            if p
        ]
        if strip is None:
            tops = {p[0] for p, *_ in parsed}
            strip = int(
                len(tops) == 1
                and any(len(p) > 1 for p, *_ in parsed)
                and all(kind == "dir" for p, kind, *_ in parsed if len(p) == 1)
            )
        plan: list[PlannedMember] = []
        kinds: dict[tuple[str, ...], str] = {}
        for parts, kind, link, src in parsed:
            out = parts[strip:]
            if not out:
                continue
            if kind == "hardlink":  # the target is named from the archive root, like a member
                link = "/".join(self._parts(link)[strip:])
            if out in kinds:
                if kind == "dir" and kinds[out] == "dir":
                    continue
                raise GnbError(f"{self.path}: duplicate archive member {'/'.join(parts)}")
            kinds[out] = kind
            plan.append((out, kind, link, src))
        links: dict[tuple[str, ...], tuple[str, ...]] = {}
        for out, kind, link, _ in plan:
            for i in range(1, len(out)):
                if kinds.get(out[:i], "dir") != "dir":
                    raise GnbError(
                        f"{self.path}: member {'/'.join(out)} lies inside non-directory "
                        f"member {'/'.join(out[:i])}"
                    )
            if kind == "hardlink" and kinds.get(tuple(link.split("/"))) != "file":
                raise GnbError(
                    f"{self.path}: hard link {'/'.join(out)} does not name a file of the "
                    f"archive ({link!r})"
                )
            if kind == "symlink" and link is not None:
                if (
                    not link or "\x00" in link or link.startswith("/")
                    or "\\" in link or re.match(r"^[A-Za-z]:", link)
                ):
                    raise GnbError(
                        f"{self.path}: symlink {'/'.join(out)} has an empty or absolute "
                        f"(or non-POSIX) target {link!r}"
                    )
                links[out] = tuple(p for p in link.split("/") if p not in ("", "."))
        for out, kind, link, _ in plan:
            if kind == "symlink" and link is not None:
                self._follow(out[:-1] + links[out], links, "/".join(out))
        return plan

    def _materialize(self, plan: list[PlannedMember], dest: Path) -> None:
        # Links come last; no member lies below a link, so writes never follow links.
        dest.mkdir(parents=True, exist_ok=True)
        for out, kind, _, src in plan:
            path = dest.joinpath(*out)
            if kind == "dir":
                path.mkdir(parents=True, exist_ok=True)
            elif kind == "file":
                path.parent.mkdir(parents=True, exist_ok=True)
                self.copy(src, path)
        for out, kind, link, _ in plan:
            if kind in ("symlink", "hardlink"):
                path = dest.joinpath(*out)
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == "symlink":
                    try:
                        os.symlink(link, path)
                    except OSError:
                        # Windows without symlink privilege: materialise the target instead
                        target = dest / self._resolve_link(out, link)
                        if target.is_file() or target.is_symlink() and target.resolve().is_file():
                            shutil.copyfile(target, path)
                        else:
                            raise
                else:
                    try:
                        os.link(dest / link, path)
                    except OSError:
                        shutil.copyfile(dest / link, path)


class TarArchive(Archive):
    def __init__(self, path: Path):
        super().__init__(path)
        self._tar = tarfile.open(path, "r:*")

    def close(self) -> None:
        self._tar.close()

    def entries(self) -> list[ArchiveEntry]:
        entries: list[ArchiveEntry] = []
        for m in self._tar.getmembers():
            if m.isdir():
                entries.append((m.name, "dir", None, m))
            elif m.issym():
                entries.append((m.name, "symlink", m.linkname, m))
            elif m.isreg():
                entries.append((m.name, "file", None, m))
            elif m.islnk():
                entries.append((m.name, "hardlink", m.linkname, m))
            else:
                raise GnbError(f"{self.path}: special file in archive: {m.name}")
        return entries

    def copy(self, source: tarfile.TarInfo, path: Path) -> None:
        _copy_member(self._tar.extractfile(source), path, source.mode)


class ZipArchive(Archive):
    def __init__(self, path: Path):
        super().__init__(path)
        self._zip = zipfile.ZipFile(path)

    def close(self) -> None:
        self._zip.close()

    def entries(self) -> list[ArchiveEntry]:
        entries: list[ArchiveEntry] = []
        for info in self._zip.infolist():
            if info.flag_bits & 1:
                raise GnbError(f"{self.path}: encrypted ZIP member is unsupported: {info.filename}")
            mode = (info.external_attr >> 16) & 0o170000
            if info.is_dir():
                entries.append((info.filename, "dir", None, info))
            elif mode == 0o120000:
                target = self._zip.read(info).decode("utf-8", "surrogateescape")
                entries.append((info.filename, "symlink", target, info))
            elif mode in (0, 0o100000):
                entries.append((info.filename, "file", None, info))
            else:
                raise GnbError(f"{self.path}: special file in archive: {info.filename}")
        return entries

    def copy(self, source: zipfile.ZipInfo, path: Path) -> None:
        _copy_member(self._zip.open(source), path, source.external_attr >> 16)


def extract(archive: Path, dest: Path, strip: int | None = None) -> None:
    ext = extension_of(archive.name)
    try:
        if ext in BSDTAR_EXTENSIONS:
            bsdtar = utils.find_tool("bsdtar")
            if not bsdtar:
                raise GnbError(f"cannot extract {archive}: extracting .{ext} requires bsdtar")
            # Convert without extracting, then apply the same member/link validation.
            # the conversion goes next to the output, not beside the archive: the
            # archive's directory may be read-only (a frozen cache, a read-only mount)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="archive.tmp-", dir=dest.parent
            ) as temporary:
                converted = Path(temporary) / "snapshot.tar"
                utils.run_command(
                    [bsdtar, "-cf", str(converted), "@" + str(archive.resolve())], str(archive)
                )
                extract(converted, dest, strip)
        else:
            with (ZipArchive if ext == "zip" else TarArchive)(archive) as opened:
                opened.extract_into(dest, strip)
    except (
        tarfile.TarError, zipfile.BadZipFile, EOFError, OSError, ValueError, RuntimeError,
    ) as e:
        raise GnbError(f"cannot extract {archive}: {e}") from e
