import io
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from gnbuild import GnbError
from gnbuild.package import archive as archives

from .conftest import needs_bsdtar

# member spec: (name, kind, payload)  kind: file | exec | dir | sym | fifo | hard
Member = tuple


def make_tar(path: Path, members: list[Member], mode="w") -> Path:
    with tarfile.open(path, mode) as tar:
        for name, kind, *rest in members:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            elif kind == "sym":
                info.type, info.linkname = tarfile.SYMTYPE, rest[0]
                tar.addfile(info)
            elif kind == "hard":
                info.type, info.linkname = tarfile.LNKTYPE, rest[0]
                tar.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
            else:
                data = rest[0].encode()
                info.size, info.mode = len(data), 0o755 if kind == "exec" else 0o644
                tar.addfile(info, io.BytesIO(data))
    return path


def make_zip(path: Path, members: list[Member]) -> Path:
    encrypted = False
    with zipfile.ZipFile(path, "w") as z:
        for name, kind, *rest in members:
            info = zipfile.ZipInfo(name)
            if kind == "dir":
                info.external_attr = (0o40755 << 16) | 0x10
                z.writestr(info, "")
            elif kind == "sym":
                info.external_attr = 0o120777 << 16
                z.writestr(info, rest[0])
            elif kind == "enc":
                z.writestr(info, rest[0])
                encrypted = True
            elif kind == "device":
                info.external_attr = 0o20644 << 16
                z.writestr(info, "")
            else:
                info.external_attr = (0o100755 if kind == "exec" else 0o100644) << 16
                z.writestr(info, rest[0])
    if encrypted:  # zipfile cannot write encrypted members; set the flag in both headers
        data = bytearray(path.read_bytes())
        for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            at = data.find(signature)
            while at != -1:
                data[at + offset] |= 1
                at = data.find(signature, at + 1)
        path.write_bytes(data)
    return path


def tree(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = f"-> {os.readlink(p)}"
        elif p.is_dir():
            out[rel] = "dir"
        else:
            out[rel] = (p.read_text(), p.stat().st_mode & 0o777)
    return out


MAKERS = pytest.mark.parametrize("make", [make_tar, make_zip], ids=["tar", "zip"])


@MAKERS
def test_single_top_directory_is_stripped_by_default(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("top/", "dir"), ("top/f", "file", "1"), ("top/sub/g", "file", "2"),
    ])
    archives.extract(archive, tmp_path / "out")
    assert tree(tmp_path / "out") == {"f": ("1", 0o644), "sub": "dir", "sub/g": ("2", 0o644)}


@MAKERS
def test_explicit_strip_and_no_strip(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("top/", "dir"), ("top/f", "file", "1"),
    ])
    archives.extract(archive, tmp_path / "keep", 0)
    assert "top/f" in tree(tmp_path / "keep")
    archives.extract(archive, tmp_path / "strip", 1)
    assert list(tree(tmp_path / "strip")) == ["f"]


@MAKERS
def test_multiple_top_level_entries_are_not_stripped(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("a", "file", "1"), ("b/c", "file", "2"),
    ])
    archives.extract(archive, tmp_path / "out")
    assert sorted(tree(tmp_path / "out")) == ["a", "b", "b/c"]


@MAKERS
def test_modes_are_normalised_to_644_or_755(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("x", "exec", "run"), ("y", "file", "data"),
    ])
    archives.extract(archive, tmp_path / "out")
    assert tree(tmp_path / "out") == {"x": ("run", 0o755), "y": ("data", 0o644)}


@MAKERS
def test_safe_internal_symlinks_are_recreated(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("t/", "dir"), ("t/f", "file", "1"), ("t/l", "sym", "f"), ("t/d/", "dir"),
        ("t/d/up", "sym", "../f"),
    ])
    archives.extract(archive, tmp_path / "out")
    result = tree(tmp_path / "out")
    assert result["l"] == "-> f" and result["d/up"] == "-> ../f"


UNSAFE = [
    ("../f", "file", "x"),
    ("a/../../f", "file", "x"),
    ("/abs", "file", "x"),
    ("a\\b", "file", "x"),
    ("C:/x", "file", "x"),
]


@MAKERS
@pytest.mark.parametrize(
    "member", UNSAFE, ids=["parent", "nested-parent", "absolute", "backslash", "drive"]
)
def test_unsafe_member_paths_are_refused_before_anything_is_written(tmp_path, make, member):
    archive = make(
        tmp_path / ("a.tar" if make is make_tar else "a.zip"), [("ok", "file", "1"), member]
    )
    with pytest.raises(GnbError, match="unsafe archive member path"):
        archives.extract(archive, tmp_path / "out")
    assert not (tmp_path / "out").exists() and not (tmp_path / "f").exists()


@MAKERS
@pytest.mark.parametrize(
    "link, message",
    [("../../x", "outside the extraction root"), ("/etc", "empty or absolute")],
)
def test_escaping_symlinks_are_refused(tmp_path, make, link, message):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("t/", "dir"), ("t/l", "sym", link),
    ])
    with pytest.raises(GnbError, match=message):
        archives.extract(archive, tmp_path / "out")


def test_a_symlink_to_itself_is_a_loop(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [("t/", "dir"), ("t/a", "sym", "a")])
    with pytest.raises(GnbError, match="symlink loop"):
        archives.extract(archive, tmp_path / "out")


@pytest.mark.parametrize("length", [17, 30, 3000])
def test_long_symlink_chains_are_not_loops(tmp_path, length):
    members = [("t/", "dir")] + [("t/l%d" % i, "sym", "l%d" % (i + 1)) for i in range(length)]
    archive = make_tar(tmp_path / "a.tar", members + [("t/l%d" % length, "file", "end")])
    archives.extract(archive, tmp_path / "out")
    assert os.path.islink(tmp_path / "out" / "l0")
    if length < 40:  # the operating system itself refuses to follow much longer chains
        assert (tmp_path / "out" / "l0").read_text() == "end"


def test_a_link_used_twice_in_one_path_is_not_a_loop(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [
        ("t/", "dir"), ("t/real/", "dir"), ("t/real/f", "file", "1"), ("t/d", "sym", "real"),
        ("t/x", "sym", "d/../d/f"),
    ])
    archives.extract(archive, tmp_path / "out")
    assert (tmp_path / "out" / "x").read_text() == "1"


def test_symlink_loops_are_refused(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar", [("t/", "dir"), ("t/a", "sym", "b"), ("t/b", "sym", "a")]
    )
    with pytest.raises(GnbError, match="symlink loop"):
        archives.extract(archive, tmp_path / "out")


def test_writing_through_an_archive_symlink_is_refused(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [
        ("t/", "dir"), ("t/l", "sym", "../.."), ("t/l/pwned", "file", "x"),
    ])
    with pytest.raises(GnbError):
        archives.extract(archive, tmp_path / "out")
    assert not (tmp_path / "pwned").exists()


@MAKERS
@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_duplicate_members_are_refused(tmp_path, make):
    archive = make(tmp_path / ("a.tar" if make is make_tar else "a.zip"), [
        ("f", "file", "1"), ("f", "file", "2"),
    ])
    with pytest.raises(GnbError, match="duplicate archive member"):
        archives.extract(archive, tmp_path / "out")


def test_a_safe_internal_symlink_falls_back_to_a_copy_when_the_os_refuses_it(tmp_path, monkeypatch):
    archive = make_tar(tmp_path / "a.tar", [
        ("t/", "dir"), ("t/f", "file", "1"), ("t/l", "sym", "f"),
    ])

    def no_symlink(*args, **kwargs):
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(os, "symlink", no_symlink)
    archives.extract(archive, tmp_path / "out")
    assert (tmp_path / "out" / "l").read_text() == "1"


def test_a_symlink_to_a_symlink_falls_back_to_a_copy_when_the_os_refuses_it(
    tmp_path, monkeypatch
):
    archive = make_tar(tmp_path / "a.tar", [
        ("t/", "dir"), ("t/f", "file", "1"), ("t/l1", "sym", "f"), ("t/l2", "sym", "l1"),
    ])

    def no_symlink(*args, **kwargs):
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(os, "symlink", no_symlink)
    archives.extract(archive, tmp_path / "out")
    assert (tmp_path / "out" / "l2").read_text() == "1"


def test_a_safe_internal_hard_link_falls_back_to_a_copy_when_the_os_refuses_it(
    tmp_path, monkeypatch
):
    archive = make_tar(tmp_path / "a.tar", [("t/f", "file", "1"), ("t/h", "hard", "t/f")])

    def no_link(*args, **kwargs):
        raise OSError("hard links not supported")

    monkeypatch.setattr(os, "link", no_link)
    archives.extract(archive, tmp_path / "out")
    assert (tmp_path / "out" / "h").read_text() == "1"


def test_member_below_a_file_is_refused(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [("t", "file", "1"), ("t/u", "file", "2")])
    with pytest.raises(GnbError, match="inside non-directory"):
        archives.extract(archive, tmp_path / "out")


def test_fifos_in_a_tar_are_refused(tmp_path):
    with pytest.raises(GnbError, match="special file"):
        archives.extract(make_tar(tmp_path / "a.tar", [("f", "fifo")]), tmp_path / "out")


def test_hard_links_become_links_to_the_extracted_file(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [
        ("top/", "dir"), ("top/bin/ld", "exec", "1"), ("top/arm/bin/", "dir"),
        ("top/arm/bin/ld.bfd", "hard", "top/bin/ld"),
    ])
    archives.extract(archive, tmp_path / "out")
    link, target = tmp_path / "out" / "arm/bin/ld.bfd", tmp_path / "out" / "bin/ld"
    assert link.read_text() == "1" and link.stat().st_mode & 0o777 == 0o755
    assert os.path.samefile(link, target)


@pytest.mark.parametrize(
    "members, message",
    [
        ([("f", "hard", "missing")], "does not name a file"),
        ([("d/", "dir"), ("f", "hard", "d")], "does not name a file"),
        ([("s", "sym", "x"), ("f", "hard", "s")], "does not name a file"),
        ([("a", "file", "1"), ("f", "hard", "../a")], "unsafe archive member"),
        ([("a", "file", "1"), ("f", "hard", "/a")], "unsafe archive member"),
    ],
)
def test_hard_links_must_name_a_file_of_the_archive(tmp_path, members, message):
    with pytest.raises(GnbError, match=message):
        archives.extract(make_tar(tmp_path / "a.tar", members), tmp_path / "out")
    assert not (tmp_path / "f").exists()


@pytest.mark.parametrize(
    "kind, message", [("enc", "encrypted ZIP"), ("device", "special file")]
)
def test_special_zip_members_are_refused(tmp_path, kind, message):
    with pytest.raises(GnbError, match=message):
        archives.extract(make_zip(tmp_path / "a.zip", [("f", kind, "x")]), tmp_path / "out")


@pytest.mark.parametrize(
    "name, mode",
    [("a.tar.gz", "w:gz"), ("a.tgz", "w:gz"), ("a.tar.bz2", "w:bz2"), ("a.tar.xz", "w:xz")],
)
def test_compressed_tar_variants(tmp_path, name, mode):
    archive = make_tar(tmp_path / name, [("r/f", "file", "1")], mode)
    archives.extract(archive, tmp_path / "out")
    assert tree(tmp_path / "out") == {"f": ("1", 0o644)}


@pytest.mark.parametrize("name", ["a.tar", "a.zip"])
def test_corrupt_archives_become_gnb_errors(tmp_path, name):
    (tmp_path / name).write_bytes(b"not an archive")
    with pytest.raises(GnbError, match="cannot extract"):
        archives.extract(tmp_path / name, tmp_path / "out")


def test_missing_archive_is_a_gnb_error(tmp_path):
    with pytest.raises(GnbError, match="cannot extract"):
        archives.extract(tmp_path / "nope.zip", tmp_path / "out")


@pytest.mark.parametrize("name", ["a.exe", "a.tar.gz.txt", "a"])
def test_unsupported_extensions(tmp_path, name):
    with pytest.raises(GnbError, match="unsupported archive type"):
        archives.extension_of(name)


@pytest.mark.parametrize(
    "name, ext", [("X.ZIP", "zip"), ("a.tar.gz", "tar.gz"), ("a.tgz", "tgz"), ("a.7z", "7z")]
)
def test_extension_of(name, ext):
    assert archives.extension_of(name) == ext


def test_bsdtar_formats_need_bsdtar(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "a.7z").write_bytes(b"x")
    with pytest.raises(GnbError, match="requires bsdtar"):
        archives.extract(tmp_path / "a.7z", tmp_path / "out")


@needs_bsdtar
class TestBsdtar:
    """Formats the standard library cannot read are converted with bsdtar, then validated."""

    def bsdtar(self, tmp_path, name, *flags, members=("top",)):
        subprocess.run(["bsdtar", "-cf", name, *flags, *members], cwd=tmp_path, check=True)
        return tmp_path / name

    def source(self, tmp_path):
        (tmp_path / "top" / "sub").mkdir(parents=True)
        (tmp_path / "top" / "sub" / "f.txt").write_text("hi")
        (tmp_path / "top" / "run.sh").write_text("#!/bin/sh")
        (tmp_path / "top" / "run.sh").chmod(0o755)
        os.symlink("sub/f.txt", tmp_path / "top" / "l")

    @pytest.mark.parametrize(
        "name, flags",
        [("a.7z", ["--format", "7zip"]), ("a.tar.zst", ["--zstd"]), ("a.tar.lz4", ["--lz4"])],
    )
    def test_extraction(self, tmp_path, name, flags):
        self.source(tmp_path)
        try:
            archive = self.bsdtar(tmp_path, name, *flags)
        except subprocess.CalledProcessError:
            pytest.skip(f"this bsdtar cannot write {name}")
        archives.extract(archive, tmp_path / "out")
        result = tree(tmp_path / "out")
        assert result["sub/f.txt"] == ("hi", 0o644) and result["run.sh"][1] == 0o755
        assert result["l"] == "-> sub/f.txt"

    def test_the_conversion_leaves_nothing_next_to_the_archive(self, tmp_path):
        self.source(tmp_path)
        archive = self.bsdtar(tmp_path, "a.7z", "--format", "7zip")
        before = sorted(p.name for p in tmp_path.iterdir())
        archives.extract(archive, tmp_path / "out")
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*before, "out"])

    def test_a_read_only_archive_directory_still_extracts(self, tmp_path):
        self.source(tmp_path)
        archive = self.bsdtar(tmp_path, "a.7z", "--format", "7zip")
        source = tmp_path / "ro"
        source.mkdir()
        frozen = source / "a.7z"
        shutil.move(str(archive), frozen)
        source.chmod(0o555)
        try:
            archives.extract(frozen, tmp_path / "out")
        finally:
            source.chmod(0o755)
        assert (tmp_path / "out" / "sub" / "f.txt").read_text() == "hi"

    def test_unsafe_members_are_still_refused(self, tmp_path):
        make_tar(tmp_path / "evil.tar", [("ok", "file", "1"), ("../escape", "file", "x")])
        archive = tmp_path / "evil.tar.zst"
        subprocess.run(
            ["bsdtar", "-cf", str(archive), "--zstd", "@" + str(tmp_path / "evil.tar")],
            cwd=tmp_path, check=True,
        )
        with pytest.raises(GnbError, match="unsafe archive member path"):
            archives.extract(archive, tmp_path / "out")
        assert not (tmp_path / "escape").exists() and not (tmp_path / "out").exists()

    def test_a_corrupt_archive_is_a_gnb_error(self, tmp_path):
        (tmp_path / "a.7z").write_bytes(b"not a 7z archive")
        with pytest.raises(GnbError):
            archives.extract(tmp_path / "a.7z", tmp_path / "out")
