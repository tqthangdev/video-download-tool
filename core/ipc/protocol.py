"""User-level registration for the videodownloadtool:// URL scheme."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

PROTOCOL_SCHEME = "videodownloadtool"
PROTOCOL_ACTION = "open"
PROTOCOL_URL = f"{PROTOCOL_SCHEME}://{PROTOCOL_ACTION}"
DESKTOP_FILENAME = "videodownloadtool.desktop"
MANAGED_MARKER = "X-VDT-Managed=true"
WINDOWS_KEY = r"Software\Classes\videodownloadtool"


def parse_protocol_url(value: str) -> str | None:
    """Return the supported action, or None for anything outside the contract."""
    try:
        parsed = urlsplit(str(value or "").strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != PROTOCOL_SCHEME:
        return None
    if parsed.netloc.lower() != PROTOCOL_ACTION:
        return None
    if parsed.username or parsed.password or port is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    return PROTOCOL_ACTION


def _source_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _launch_argv() -> list[str]:
    """Arguments that launch this app and hand it the protocol URL."""
    if getattr(sys, "frozen", False):
        executable = str(Path(sys.executable))
        argv = [executable]
    else:
        argv = [sys.executable, str(_source_root() / "run.py")]
    return [*argv, "--background", "--url"]


def _desktop_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _desktop_exec() -> str:
    args = []
    for item in _launch_argv():
        if item.startswith("--") or item == "%u":
            args.append(item)
        else:
            args.append(_desktop_quote(item))
    return " ".join([*args, "%u"])


def _desktop_path() -> Path:
    return Path.home() / ".local" / "share" / "applications" / DESKTOP_FILENAME


def _desktop_contents() -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Video Download Tool\n"
        f"Exec={_desktop_exec()}\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "MimeType=x-scheme-handler/videodownloadtool;\n"
        f"{MANAGED_MARKER}\n"
    )


def _remove_mimeapps_association(path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    out = []
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() == "x-scheme-handler/videodownloadtool":
            entries = [
                entry
                for entry in value.split(";")
                if entry and entry != DESKTOP_FILENAME
            ]
            if entries:
                out.append(f"{key}={';'.join(entries)};")
            continue
        out.append(line)
    try:
        path.write_text("\n".join(out) + ("\n" if out else ""), encoding="utf-8")
    except OSError:
        pass


def _register_linux() -> tuple[bool, str]:
    xdg_mime = shutil.which("xdg-mime")
    if not xdg_mime:
        return False, "xdg-mime is not installed"
    desktop = _desktop_path()
    try:
        desktop.parent.mkdir(parents=True, exist_ok=True)
        desktop.write_text(_desktop_contents(), encoding="utf-8")
    except OSError as exc:
        return False, str(exc)
    try:
        completed = subprocess.run(
            [xdg_mime, "default", DESKTOP_FILENAME, "x-scheme-handler/videodownloadtool"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if completed.returncode != 0:
        return False, (completed.stderr or completed.stdout or "xdg-mime failed").strip()
    return True, ""


def _unregister_linux() -> tuple[bool, str]:
    desktop = _desktop_path()
    try:
        if desktop.is_file():
            content = desktop.read_text(encoding="utf-8", errors="ignore")
            if MANAGED_MARKER in content:
                desktop.unlink()
    except OSError as exc:
        return False, str(exc)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    _remove_mimeapps_association(config_home / "mimeapps.list")
    return True, ""


def _is_registered_linux() -> bool:
    desktop = _desktop_path()
    if not desktop.is_file():
        return False
    try:
        if MANAGED_MARKER not in desktop.read_text(encoding="utf-8", errors="ignore"):
            return False
    except OSError:
        return False
    xdg_mime = shutil.which("xdg-mime")
    if not xdg_mime:
        return True
    try:
        completed = subprocess.run(
            [xdg_mime, "query", "default", "x-scheme-handler/videodownloadtool"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.stdout.strip() == DESKTOP_FILENAME


def _windows_command() -> str:
    argv = [*_launch_argv(), "%1"]
    return subprocess.list2cmdline(argv)


def _register_windows() -> tuple[bool, str]:
    try:
        import winreg
    except ImportError:
        return False, "Windows registry is unavailable"
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WINDOWS_KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Video Download Tool")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
            winreg.SetValueEx(key, "VDTManaged", 0, winreg.REG_SZ, "1")
            with winreg.CreateKey(key, r"shell\open\command") as command:
                winreg.SetValueEx(
                    command,
                    "",
                    0,
                    winreg.REG_SZ,
                    _windows_command(),
                )
    except OSError as exc:
        return False, str(exc)
    return True, ""


def _is_registered_windows() -> bool:
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_KEY) as key:
            marker, _ = winreg.QueryValueEx(key, "VDTManaged")
            return str(marker) == "1"
    except OSError:
        return False


def _unregister_windows() -> tuple[bool, str]:
    try:
        import winreg
    except ImportError:
        return False, "Windows registry is unavailable"
    if not _is_registered_windows():
        return True, ""
    for path in (
        WINDOWS_KEY + r"\shell\open\command",
        WINDOWS_KEY + r"\shell\open",
        WINDOWS_KEY + r"\shell",
        WINDOWS_KEY,
    ):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return False, str(exc)
    return True, ""


def register_protocol() -> tuple[bool, str]:
    if os.name == "nt":
        return _register_windows()
    return _register_linux()


def unregister_protocol() -> tuple[bool, str]:
    if os.name == "nt":
        return _unregister_windows()
    return _unregister_linux()


def is_protocol_registered() -> bool:
    if os.name == "nt":
        return _is_registered_windows()
    return _is_registered_linux()
