"""Build MonitorApp.exe: one file that holds Python, MonitorApp, its UI and curl_cffi.

    py -m pip install -r requirements.txt -r packaging/requirements.txt
    py packaging/build_exe.py            -> dist/MonitorApp.exe

The release workflow runs this on a Windows runner and attaches the .exe to each release
(.github/workflows/release.yml); .github/workflows/exe.yml builds and checks it on every
push that could change it. It also builds on Linux and macOS (dist/MonitorApp, no .exe),
which is how the cloud sessions check that everything gets bundled.

A windowed build (no console window, like run.bat's pythonw.exe): main.py sends what
would be printed to data/logs/console.log. The data folder is next to the .exe
(monitorapp/app.py default_data_dir).

No UPX: packed executables are flagged by antivirus far more often. The version
resource (company, product, version) is there for the same reason, and so that Windows
shows it under Properties > Details.
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
NAME = "MonitorApp"
ICON = ROOT / "monitorapp" / "web" / "icons" / "icon-512.png"


def app_version() -> str:
    tree = ast.parse((ROOT / "monitorapp" / "__init__.py").read_text("utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "__version__"):
            return node.value.value
    raise SystemExit("no __version__ in monitorapp/__init__.py")


def version_resource(version: str) -> Path:
    """The Windows version resource (Properties > Details of the .exe)."""
    nums = tuple(int(n) for n in version.split(".")) + (0,)
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'rossalv'),
      StringStruct('FileDescription', '{NAME}'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', '{NAME}'),
      StringStruct('LegalCopyright', 'rossalv'),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', '{NAME}'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path = BUILD / "version_info.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def pyinstaller_args(version: str) -> list[str]:
    args = [
        str(ROOT / "main.py"),
        "--name", NAME,
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--noupx",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "pyinstaller"),
        "--specpath", str(BUILD),
        # The UI is served from monitorapp/web next to server.py, and every module in
        # monitorapp/monitors is a plugin found with pkgutil at startup.
        "--add-data", f"{ROOT / 'monitorapp' / 'web'}{os.pathsep}monitorapp/web",
        "--collect-submodules", "monitorapp",
        "--collect-all", "curl_cffi",
        "--exclude-module", "tkinter",
        "--exclude-module", "pytest",
    ]
    if sys.platform == "win32":
        args += ["--version-file", str(version_resource(version)), "--icon", str(ICON)]
    return args


def main() -> int:
    import PyInstaller.__main__  # packaging/requirements.txt

    version = app_version()
    print(f"Building {NAME} {version} with Python {sys.version.split()[0]}", flush=True)
    sys.path.insert(0, str(ROOT))  # so --collect-submodules finds monitorapp
    PyInstaller.__main__.run(pyinstaller_args(version))
    exe = DIST / (NAME + (".exe" if sys.platform == "win32" else ""))
    print(f"Built {exe} ({exe.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
