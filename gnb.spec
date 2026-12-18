# PyInstaller spec for the single-file gnb binary:
#   pyinstaller --clean gnb.spec
# The bundled files are what `gnbuild/resources.py` copies to the stable cache; the script
# launcher writes no .pyc, and the target machine still needs python3 >= 3.11 for GN scripts.

from pathlib import Path

ROOT = Path(SPECPATH).resolve()

a = Analysis(
    [str(ROOT / "gnb.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "gnbuild" / item), f"gnbuild/{item}")
        for item in ("backends", "profiles", "toolchains")
    ],
    excludes=["gnbuild.tests"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="gnb", console=True)
