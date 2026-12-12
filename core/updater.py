"""Auto-Update über eine version.json auf einem Webserver.

Format der version.json:
{
  "version": "1.1.0",
  "notes": "Was ist neu ...",
  "packages": {
    "source":  {"url": "https://.../modlauncher-source-1.1.0.zip", "sha256": "..."},
    "windows": {"url": "https://.../ModLauncher.exe",             "sha256": "..."},
    "macos":   {"url": "https://.../ModLauncher-mac.zip",         "sha256": "..."},
    "linux":   {"url": "https://.../ModLauncher-linux",           "sha256": "..."}
  }
}

- Läuft der Launcher aus dem Quellcode ("source"), wird das ZIP über den
  Programmordner entpackt und der Launcher neu gestartet.
- Läuft er als PyInstaller-Binary, wird unter Windows die EXE per Hilfsskript
  ausgetauscht. Unter macOS/Linux wird die heruntergeladene Datei geöffnet
  (manuelle Installation).
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.i18n import tr
from core import net
from core.version import APP_ID, APP_VERSION, UPDATE_MANIFEST_URL

FROZEN = getattr(sys, "frozen", False)
APP_ROOT = Path(__file__).resolve().parent.parent


class NoReleaseYet(Exception):
    """Auf dem Server liegt noch keine version.json (es wurde noch nichts veröffentlicht)."""


@dataclass
class UpdateInfo:
    version: str
    notes: str
    url: str
    sha256: str


def parse_version(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def platform_key() -> str:
    if not FROZEN:
        return "source"
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _open(url: str, timeout: float = 10):
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_ID}/{APP_VERSION}"})
    return net.urlopen(req, timeout=timeout)


def check() -> UpdateInfo | None:
    """Gibt UpdateInfo zurück, wenn eine neuere Version existiert, sonst None."""
    try:
        with _open(UPDATE_MANIFEST_URL) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):                 # Supabase meldet eine fehlende Datei als 400
            raise NoReleaseYet(tr("No version has been published yet.")) from None
        raise
    pkg = data.get("packages", {}).get(platform_key())
    if not pkg:
        if parse_version(data["version"]) <= parse_version(APP_VERSION):
            return None
        raise RuntimeError(tr("No update package for '{p}' in version.json", p=platform_key()))
    # Jedes Paket kann eine eigene Version haben (Windows und Mac werden unabhängig veröffentlicht).
    version = str(pkg.get("version") or data["version"])
    if parse_version(version) == parse_version(APP_VERSION):
        return None
    if parse_version(version) < parse_version(APP_VERSION) and not pkg.get("rollback"):
        return None          # nur ein bewusst zurückgestelltes Paket ("rollback") darf eine ältere Version anbieten
    return UpdateInfo(version, data.get("notes", ""), pkg["url"], pkg.get("sha256", ""))


def download(info: UpdateInfo, progress=None, max_kbps: float = 0) -> Path:
    """Lädt das Paket herunter (optional gedrosselt auf max_kbps KB/s) und prüft die SHA-256-Summe.
    Ohne gültige Prüfsumme oder ohne HTTPS wird nichts geladen (Schutz vor manipulierten Updates)."""
    if not str(info.url).lower().startswith("https://"):
        raise RuntimeError(tr("Update refused: download address is not HTTPS."))
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(info.sha256 or "")):
        raise RuntimeError(tr("Update refused: missing or invalid checksum."))
    tmp = Path(tempfile.mkdtemp(prefix="launcher_update_"))
    target = tmp / (info.url.rsplit("/", 1)[-1] or "update.bin")
    sha = hashlib.sha256()
    limit = max(0.0, float(max_kbps or 0)) * 1024      # Bytes pro Sekunde, 0 = unbegrenzt
    with _open(info.url, timeout=30) as resp, open(target, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        t0 = time.monotonic()
        chunk_size = 8 * 1024 if 0 < limit < 256 * 1024 else 64 * 1024
        while chunk := resp.read(chunk_size):
            fh.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            if limit:
                ahead = done / limit - (time.monotonic() - t0)
                if ahead > 0:
                    time.sleep(ahead)
            if progress and total:
                progress(done / total)
    if sha.hexdigest().lower() != info.sha256.lower():
        target.unlink(missing_ok=True)
        raise RuntimeError(tr("Checksum mismatch – update cancelled."))
    return target


def _apply_source_zip(path: Path) -> None:
    root = APP_ROOT.resolve()
    with zipfile.ZipFile(path) as zf:
        for member in zf.namelist():
            dest = (root / member).resolve()
            if root not in dest.parents and dest != root:
                raise RuntimeError(f"Unsicherer Pfad im Update-Archiv: {member}")
        zf.extractall(root)


def _apply_windows_exe(path: Path) -> None:
    exe = Path(sys.executable)
    bat = path.parent / "update.bat"
    bat.write_text(
        "@echo off\r\n"
        "set /a n=0\r\n"
        ":retry\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        f'move /y "{path}" "{exe}" >nul 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        "  set /a n+=1\r\n"
        "  if %n% lss 30 goto retry\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "set _MEIPASS2=\r\n"
        "set PYINSTALLER_RESET_ENVIRONMENT=1\r\n"
        f'start "" "{exe}"\r\n'
        'del "%~f0"\r\n',
        encoding="utf-8",
    )
    from core import relaunch
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=flags, close_fds=True, env=relaunch.clean_env())


def apply(path: Path) -> bool:
    """Installiert das Update. True = Launcher muss sich jetzt beenden/neu starten."""
    key = platform_key()
    if key == "source":
        _apply_source_zip(path)
        from core import relaunch
        subprocess.Popen([sys.executable, *sys.argv], cwd=str(APP_ROOT), env=relaunch.clean_env())
        return True
    if key == "windows":
        _apply_windows_exe(path)
        return True
    # macOS / Linux: Datei öffnen (macOS: DMG wird eingebunden), Nutzer ersetzt die App manuell
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            webbrowser.open(path.parent.as_uri())
    except Exception:
        webbrowser.open(path.parent.as_uri())
    return False
