#!/usr/bin/env python3
r"""Build a standalone Video Download Tool executable with PyInstaller.

Works on both Windows and Linux. Run it with the project's virtual environment
Python so PyInstaller builds against the app's dependencies:

    .venv/bin/python scripts/build.py           # Linux / macOS
    .venv\Scripts\python scripts/build.py       # Windows
    python scripts/build.py --onefile           # single-file executable
    python scripts/build.py --name MyApp        # custom name
    python scripts/build.py --console           # keep a console window on Windows

Install the dependencies (declared in pyproject.toml) first — `scripts/setup.sh`
on Linux/macOS or `scripts/setup.ps1` on Windows. PyInstaller is installed into
the *current* environment on first use, but only when that environment is a
virtualenv: build tools are never installed into the system Python.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# The script lives in scripts/, so the project root is one level up: every path
# below (assets, data, pyproject.toml, vendor, dist) is relative to it.
ROOT = Path(__file__).resolve().parent.parent

APP_NAME = "VideoDownloadTool"

# Libraries that must come from the host, not from the bundle. The Qt/GTK/
# Wayland/X11 libraries are tied to the target system's driver stack, so a copy
# built on another distribution can break startup; PyInstaller bundles them by
# default and they are stripped back out after the build.
_UNBUNDLED_LIBS = (
    "libxkbcommon",
    "libwayland-client",
    "libwayland-cursor",
    "libwayland-egl",
    "libX11",
    "libX11-xcb",
    "libxcb",
)

# The GUI stylesheets reference these indicator icons by absolute path, so they
# must be present inside the bundle or the checkboxes/radio buttons would
# silently render without their custom icons.
_REQUIRED_ASSETS = (
    "icons/checkbox/checkbox-checked.svg",
    "icons/checkbox/checkbox-unchecked.svg",
    "icons/radio/radio-checked.svg",
    "icons/radio/radio-unchecked.svg",
)


def remove_unbundled_libs(dist_dir: Path) -> list[str]:
    """Drop libraries that must come from the host; returns the names removed."""
    internal = dist_dir / "_internal"
    if not internal.is_dir():
        return []

    removed = []
    for library in sorted(internal.glob("lib*.so*")):
        if library.name.startswith(_UNBUNDLED_LIBS):
            library.unlink()
            removed.append(library.name)
    return removed


def verify_no_unbundled_libs(dist_dir: Path) -> None:
    """Fail the build if a host-only GUI library is still inside the bundle."""
    internal = dist_dir / "_internal"
    if not internal.is_dir():
        return

    leftover = [
        library.name
        for library in sorted(internal.glob("lib*.so*"))
        if library.name.startswith(_UNBUNDLED_LIBS)
    ]
    if leftover:
        raise SystemExit(
            "System GUI libraries are still bundled:\n  " + "\n  ".join(leftover)
        )


def verify_assets(dist_dir: Path) -> None:
    """Fail the build if a required indicator icon is missing from the bundle."""
    asset_dir = dist_dir / "_internal" / "assets"
    missing = [name for name in _REQUIRED_ASSETS if not (asset_dir / name).is_file()]
    if missing:
        raise SystemExit("Missing bundled asset(s): " + ", ".join(missing))


def _exe_suffix() -> str:
    return ".exe" if sys.platform == "win32" else ""


# (vendor folder, file name) of the external binaries bundled next to the app.
# FFmpeg merges video+audio and makes MP3; Deno is the JavaScript runtime yt-dlp
# uses for YouTube's JS challenges.
_BUNDLED_BINARIES = (
    ("ffmpeg", "ffmpeg"),
    ("ffmpeg", "ffprobe"),
    ("deno", "deno"),
)


def vendor_binaries() -> list[Path]:
    """Binaries fetched by `tools/fetch_vendor.py`, when present."""
    paths = []
    for tool, name in _BUNDLED_BINARIES:
        path = ROOT / "vendor" / tool / f"{name}{_exe_suffix()}"
        if path.is_file():
            paths.append(path)
    return paths


def tor_binaries() -> list[Path]:
    """Tor ships as a folder: binary, its OpenSSL/libevent libraries and geoip."""
    tor_dir = ROOT / "vendor" / "tor"
    if not tor_dir.is_dir():
        return []
    return [path for path in sorted(tor_dir.iterdir()) if path.is_file()]


def verify_bundle(dist_dir: Path, binaries: list[Path], tor_files: list[Path]) -> None:
    """Fail the build if a fetched binary or yt-dlp's JS solver is missing."""
    internal = dist_dir / "_internal"

    missing = [binary.name for binary in binaries if not (internal / binary.name).is_file()]
    missing += [
        path.name for path in tor_files if not (internal / "tor" / path.name).is_file()
    ]
    if missing:
        raise SystemExit(
            "Missing from the bundle: "
            + ", ".join(missing)
            + " (run: python tools/fetch_vendor.py)."
        )

    solver = (
        internal / "yt_dlp" / "extractor" / "youtube" / "jsc"
        / "_builtin" / "vendor" / "yt.solver.core.js"
    )
    if not solver.is_file():
        raise SystemExit(
            "yt-dlp's JavaScript solver scripts are missing from the bundle."
        )


def in_virtualenv() -> bool:
    """True when this interpreter belongs to a virtual environment."""
    if os.environ.get("VIRTUAL_ENV"):
        return True
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def pyinstaller_available() -> bool:
    return importlib.util.find_spec("PyInstaller") is not None


def _venv_executable() -> str:
    if sys.platform == "win32":
        return r".venv\Scripts\python.exe"
    return "./.venv/bin/python"


def _venv_hint() -> str:
    lines = [
        "PyInstaller is not available in the Python running this script:",
        f"    {sys.executable}",
        "",
        "Build inside the project's virtual environment — do not install build",
        "tools into the system Python.",
        "",
    ]
    if (ROOT / ".venv").is_dir():
        lines += [
            "The project venv exists, so run the build with it directly:",
            f"    {_venv_executable()} scripts/build.py",
            "",
        ]
    lines += ["or activate the virtual environment first:"]
    if sys.platform == "win32":
        lines.append(r"    .venv\Scripts\activate   then   python scripts/build.py")
    else:
        lines.append("    source .venv/bin/activate   then   python scripts/build.py")
    return "\n".join(lines)


def ensure_pyinstaller() -> None:
    """Make sure PyInstaller is usable, installing it only into a virtualenv."""
    if pyinstaller_available():
        return

    if not in_virtualenv():
        print(_venv_hint(), file=sys.stderr)
        raise SystemExit(1)

    print("PyInstaller not found — installing it into the current environment ...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])
    except subprocess.CalledProcessError as exc:
        print(
            f"\nCould not install PyInstaller (pip exited with {exc.returncode}).",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def _entry_point(dist_dir: Path, name: str, onefile: bool) -> Path:
    exe_name = f"{name}.exe" if sys.platform == "win32" else name
    return (ROOT / "dist" / exe_name) if onefile else (dist_dir / exe_name)


def write_legacy_version_file(folder: Path) -> Path:
    """Generate version.json from pyproject.toml.

    Installs up to 1.6.1 refuse an update package that has no version.json, so
    releases keep shipping it until those installs no longer matter.
    """
    sys.path.insert(0, str(ROOT))
    from core.updater.version import read_project_version

    path = folder / "version.json"
    version = read_project_version(ROOT / "pyproject.toml")
    path.write_text(json.dumps({"version": version}) + "\n", encoding="utf-8")
    return path


def build(name: str, onefile: bool, console: bool) -> int:
    ensure_pyinstaller()

    dist_dir = ROOT / "dist" / name

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--paths",
        str(ROOT),
        "--onefile" if onefile else "--onedir",
        "--hidden-import",
        "qasync",
        "--hidden-import",
        "yt_dlp",
        # requests imports PySocks lazily, so PyInstaller needs to be told.
        "--hidden-import",
        "socks",
    ]

    if sys.platform == "win32" and not console:
        command.append("--windowed")
        icon = ROOT / "assets" / "app" / "icon.ico"
        if icon.exists():
            command += ["--icon", str(icon)]

    # The app resolves its resources relative to the bundle root
    # (core.utils.get_resource_path), so each one keeps its bundled path.
    assets = ROOT / "assets"
    if assets.is_dir():
        command += ["--add-data", f"{assets}{os.pathsep}assets"]

    # pyproject.toml is read at runtime (core/updater/version.py).
    command += ["--add-data", f"{ROOT / 'pyproject.toml'}{os.pathsep}."]
    legacy_dir = tempfile.TemporaryDirectory()
    legacy_file = write_legacy_version_file(Path(legacy_dir.name))
    command += ["--add-data", f"{legacy_file}{os.pathsep}."]

    # FFmpeg + Deno are bundled next to the app (core.download.ytdlp finds them).
    binaries = vendor_binaries()
    for binary in binaries:
        command += ["--add-binary", f"{binary}{os.pathsep}."]
    if not binaries:
        print(
            "WARNING: no FFmpeg/Deno in vendor/ — run python tools/fetch_vendor.py "
            "so the release runs without extra installs.",
            file=sys.stderr,
        )

    # Keep Tor out of the bundle root: its libssl/libcrypto may clash with the
    # ones Python/FFmpeg load. core.network.tor points LD_LIBRARY_PATH here.
    tor_files = tor_binaries()
    for binary in tor_files:
        command += ["--add-binary", f"{binary}{os.pathsep}tor"]
    if not tor_files:
        print(
            "WARNING: no Tor in vendor/ — Proxy → On will need a system tor.",
            file=sys.stderr,
        )

    # yt-dlp reads its .js solver scripts from the package directory at runtime.
    command += ["--collect-data", "yt_dlp"]

    # Browser fallback: the browser binary itself comes from the host
    # (Chrome/Chromium/Edge), so only the Python package is bundled.
    if importlib.util.find_spec("playwright") is not None:
        command += ["--collect-all", "playwright"]
    else:
        print(
            "WARNING: playwright is not installed — its browser fallback will "
            "be unavailable in this build.",
            file=sys.stderr,
        )
    if importlib.util.find_spec("nodriver") is not None:
        command += ["--collect-all", "nodriver"]
    else:
        print(
            "WARNING: nodriver is not installed — only Playwright will be used.",
            file=sys.stderr,
        )
    if importlib.util.find_spec("Xlib") is not None:
        command += ["--collect-all", "Xlib"]
    else:
        print(
            "WARNING: python-xlib is not installed — the nodriver window cannot be hidden.",
            file=sys.stderr,
        )

    command.append(str(ROOT / "run.py"))

    print("Running:", " ".join(command))
    exit_code = subprocess.call(command, cwd=str(ROOT))
    legacy_dir.cleanup()
    if exit_code != 0:
        return exit_code

    if not onefile:
        if sys.platform != "win32":
            for library in remove_unbundled_libs(dist_dir):
                print(f"Removed bundled {library} (must come from the host)")
            verify_no_unbundled_libs(dist_dir)
        verify_assets(dist_dir)
        verify_bundle(dist_dir, binaries, tor_files)

    entry_point = _entry_point(dist_dir, name, onefile)
    if not entry_point.is_file():
        print(f"\nBuild failed: {entry_point} was not created.", file=sys.stderr)
        return 1

    # Temporary PyInstaller files.
    shutil.rmtree(ROOT / "build", ignore_errors=True)
    for leftover in (f"{name}.spec", "run.spec"):
        (ROOT / leftover).unlink(missing_ok=True)

    return 0


def _size(dist_dir: Path) -> int:
    if dist_dir.is_file():
        return dist_dir.stat().st_size
    return sum(path.stat().st_size for path in dist_dir.rglob("*") if path.is_file())


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a standalone Video Download Tool executable with PyInstaller."
    )
    parser.add_argument(
        "--onefile", action="store_true", help="build a single-file executable"
    )
    parser.add_argument("--name", default=APP_NAME, help="executable name")
    parser.add_argument(
        "--console",
        action="store_true",
        help="keep a console window on Windows (default: windowed)",
    )
    args = parser.parse_args()

    exit_code = build(args.name, args.onefile, args.console)
    if exit_code == 0:
        output = _entry_point(ROOT / "dist" / args.name, args.name, args.onefile)
        size_mb = _size(output) / (1024 * 1024)
        print(f"\nBuild finished ({size_mb:.2f} MB). Output is in: {ROOT / 'dist'}")
    else:
        print(f"\nBuild failed with exit code {exit_code}.", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
