"""Проверка и установка обновлений boCut Studio из GitHub Releases.

Обновления берутся из личного форка. Для приватного репозитория можно задать
токен в переменной окружения ``BOCUT_UPDATE_TOKEN`` (или ``GITHUB_TOKEN``).
Публичному репозиторию токен не нужен.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from core import runtime

UPDATE_REPO = "cherebuhh/boCut-fork"
RELEASES_URL = f"https://github.com/{UPDATE_REPO}/releases"
_LATEST_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
_CHECK_TTL_SEC = 300.0
_CHUNK = 256 * 1024


def _update_token() -> str:
    for name in ("BOCUT_UPDATE_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _user_agent() -> str:
    return f"boCut-Studio/{runtime.APP_VERSION}"


def parse_version(raw: str | None) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", str(raw or ""))
    if not match:
        return (0, 0, 0)
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def is_newer(latest: str | None, current: str | None) -> bool:
    return parse_version(latest) > parse_version(current)


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Не передаёт Authorization на сторонние хосты (CDN GitHub)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = urlparse(req.full_url).hostname
            new_host = urlparse(newurl).hostname
            if old_host != new_host:
                new_req.remove_header("Authorization")
        return new_req


def _build_opener():
    handlers: list[Any] = [_SafeRedirectHandler()]
    proxy = ""
    try:
        from core import network

        proxy = network.resolve_active_proxy() or ""
    except Exception:
        proxy = ""
    if proxy and not proxy.lower().startswith("socks"):
        handlers.append(ProxyHandler({"http": proxy, "https": proxy}))
    else:
        # Явно отключаем переменные окружения: прокси уже разрешён выше.
        handlers.append(ProxyHandler({}))
    return build_opener(*handlers)


def _api_get(url: str, timeout: float) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": _user_agent(),
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _update_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    try:
        with _build_opener().open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(
                "Релиз не найден. Если репозиторий приватный, задайте BOCUT_UPDATE_TOKEN."
            ) from exc
        if exc.code in (401, 403):
            raise RuntimeError("GitHub отклонил запрос: проверьте токен или лимит API.") from exc
        raise RuntimeError(f"GitHub API вернул HTTP {exc.code}.") from exc
    except URLError as exc:
        raise RuntimeError(f"Нет связи с GitHub: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError("GitHub не ответил вовремя.") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("GitHub вернул некорректный ответ.") from exc
    if not isinstance(data, dict):
        raise RuntimeError("GitHub вернул неожиданный ответ.")
    return data


def _has_launcher(folder: Path) -> bool:
    return (folder / "boCut.vbs").is_file() or (folder / "START.bat").is_file()


def install_root() -> Path | None:
    """Папка установки: рядом с app/ есть лаунчер.

    Для dev-копии с маркером установки (``.bocut_install.json``) лаунчера может
    ещё не быть — тогда считаем корнем родительскую папку, чтобы первый же
    апдейт создал ``runtime`` и ``boCut.vbs``.
    """
    base = runtime.app_dir()
    parent = base.parent
    if _has_launcher(parent):
        return parent
    if runtime.is_frozen() and _has_launcher(base):
        return base
    try:
        marker = base / ".bocut_install.json"
        if marker.is_file():
            info = json.loads(marker.read_text(encoding="utf-8"))
            install_dir = str((info or {}).get("install_dir") or "").strip()
            if install_dir and Path(install_dir).resolve(strict=False) == base.resolve(strict=False):
                return parent
    except (OSError, ValueError):
        pass
    return None


def install_supported() -> bool:
    return install_root() is not None


def _release_info(data: dict) -> dict:
    tag = str(data.get("tag_name") or "")
    latest = tag.lstrip("vV")
    assets = data.get("assets") or []
    asset = None
    expected = f"boCut-Setup-{latest}.exe"
    for item in assets:
        if str(item.get("name") or "") == expected:
            asset = item
            break
    if asset is None:
        for item in assets:
            if re.match(r"^boCut-Setup-.*\.exe$", str(item.get("name") or ""), re.IGNORECASE):
                asset = item
                break
    digest = str((asset or {}).get("digest") or "")
    sha256 = digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else ""
    asset_payload = None
    if asset is not None:
        asset_payload = {
            "name": str(asset.get("name") or ""),
            "size": int(asset.get("size") or 0),
            "url": str(asset.get("browser_download_url") or ""),
            "api_url": str(asset.get("url") or ""),
            "sha256": sha256,
        }
    return {
        "current_version": runtime.APP_VERSION,
        "latest_version": latest or tag,
        "update_available": bool(latest) and is_newer(latest, runtime.APP_VERSION),
        "release_url": str(data.get("html_url") or RELEASES_URL),
        "release_name": str(data.get("name") or tag),
        "notes": str(data.get("body") or "").strip(),
        "published_at": str(data.get("published_at") or ""),
        "asset": asset_payload,
        "install_supported": install_supported(),
    }


def check_for_update(timeout: float = 15.0) -> dict:
    data = _api_get(_LATEST_API, timeout)
    info = _release_info(data)
    if info["update_available"] and info["asset"] is None:
        raise RuntimeError("В последнем релизе нет файла установщика boCut-Setup-*.exe.")
    return info


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _format_bytes(value: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.1f} {unit}" if unit != "Б" else f"{int(value)} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


class UpdateManager:
    """Фоновое скачивание установщика и запуск обновления."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._info: dict | None = None
        self._checked_at = 0.0
        self._state = "idle"
        self._error = ""
        self._downloaded = 0
        self._total = 0
        self._speed = 0.0
        self._file: Path | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ состояние
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "error": self._error,
                "downloaded": self._downloaded,
                "total": self._total,
                "progress": (self._downloaded / self._total * 100.0) if self._total else 0.0,
                "speed_bps": self._speed,
                "file": str(self._file) if self._file else "",
                "info": self._info,
                "install_supported": install_supported(),
                "install_root": str(install_root() or ""),
            }

    def _set_state(self, state: str, error: str = "") -> None:
        with self._lock:
            self._state = state
            self._error = error

    # --------------------------------------------------------------- проверка
    def check(self, force: bool = False) -> dict:
        if not force:
            with self._lock:
                cached = self._info
                fresh = (time.monotonic() - self._checked_at) < _CHECK_TTL_SEC
            if cached is not None and fresh:
                return cached
        info = check_for_update()
        with self._lock:
            self._info = info
            self._checked_at = time.monotonic()
            if self._state in ("idle", "up_to_date", "error"):
                self._state = "update_available" if info["update_available"] else "up_to_date"
                self._error = ""
        return info

    # ------------------------------------------------------------ скачивание
    def start_download(self) -> dict:
        with self._lock:
            info = self._info
            if info is None:
                raise RuntimeError("Сначала проверьте обновления.")
            if not info.get("update_available"):
                raise RuntimeError("Установлена последняя версия.")
            asset = info.get("asset") or {}
            if not asset.get("name"):
                raise RuntimeError("В релизе нет установщика.")
            if self._thread is not None and self._thread.is_alive():
                return self.snapshot()
            dest = runtime.user_data_dir() / "updates" / asset["name"]
            self._state = "downloading"
            self._error = ""
            self._downloaded = 0
            self._total = int(asset.get("size") or 0)
            self._speed = 0.0
            self._file = dest
            thread = threading.Thread(
                target=self._download_worker,
                args=(dict(asset), dest),
                name="bocut-update-download",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return self.snapshot()

    def _download_worker(self, asset: dict, dest: Path) -> None:
        part = dest.with_name(dest.name + ".part")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            token = _update_token()
            url = asset.get("api_url") if token else asset.get("url")
            if not url:
                raise RuntimeError("У релиза нет ссылки на скачивание.")
            headers = {
                "User-Agent": _user_agent(),
                "Accept": "application/octet-stream",
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"
            request = Request(str(url), headers=headers)
            started = time.monotonic()
            with _build_opener().open(request, timeout=60) as response:
                length = int(response.headers.get("Content-Length") or 0)
                if length:
                    with self._lock:
                        self._total = length
                with part.open("wb") as handle:
                    while True:
                        chunk = response.read(_CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
                        with self._lock:
                            self._downloaded += len(chunk)
                            elapsed = max(time.monotonic() - started, 0.001)
                            self._speed = self._downloaded / elapsed
            if part.stat().st_size <= 0:
                raise RuntimeError("Скачался пустой файл.")
            if self._total and part.stat().st_size != self._total:
                raise RuntimeError("Размер скачанного файла не совпал с ожидаемым.")
            expected_sha = str(asset.get("sha256") or "").lower()
            if expected_sha and _sha256_file(part) != expected_sha:
                raise RuntimeError("Контрольная сумма установщика не совпала.")
            if dest.exists():
                dest.unlink()
            part.replace(dest)
            with self._lock:
                self._file = dest
                self._state = "ready"
                self._speed = 0.0
                if not self._total:
                    self._total = dest.stat().st_size
                    self._downloaded = self._total
        except Exception as exc:  # noqa: BLE001
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            self._set_state("error", str(exc) or "Не удалось скачать обновление.")
        finally:
            try:
                os.remove(part)
            except OSError:
                pass

    # -------------------------------------------------------------- установка
    def install(self) -> dict:
        with self._lock:
            setup = self._file
            state = self._state
        if state != "ready" or setup is None or not setup.is_file():
            raise RuntimeError("Обновление ещё не скачано.")
        root = install_root()
        if root is None:
            raise RuntimeError("Автоустановка недоступна: рядом с приложением нет boCut.vbs или START.bat.")
        helper = _write_install_script(setup, root)
        flags = 0
        if sys.platform == "win32":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(helper),
            ],
            creationflags=flags,
            close_fds=True,
        )
        self._set_state("installing")
        threading.Timer(1.5, lambda: os._exit(0)).start()
        return {"ok": True, "message": "Приложение закроется, установит обновление и запустится снова."}


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _write_install_script(setup: Path, root: Path) -> Path:
    log_path = Path(tempfile.gettempdir()) / "bocut-update-install.log"
    helper_log = Path(tempfile.gettempdir()) / "bocut-update-helper.log"
    vbs = root / "boCut.vbs"
    start_bat = root / "START.bat"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$appPid = {os.getpid()}",
        f"$setup = {_ps_quote(str(setup))}",
        f"$root = {_ps_quote(str(root))}",
        f"$log = {_ps_quote(str(log_path))}",
        f"$helperLog = {_ps_quote(str(helper_log))}",
        "Start-Transcript -Path $helperLog -Force | Out-Null",
        "try {",
        "  while (Get-Process -Id $appPid -ErrorAction SilentlyContinue) { Start-Sleep -Milliseconds 400 }",
        "  Start-Sleep -Seconds 2",
        "  $args = @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/CLOSEAPPLICATIONS','/RESTARTAPPLICATIONS',('/DIR=' + $root),('/LOG=' + $log))",
        "  $proc = Start-Process -FilePath $setup -ArgumentList $args -Wait -PassThru",
        "  if ($proc.ExitCode -ne 0) { throw \"Установщик завершился с кодом $($proc.ExitCode)\" }",
        f"  if (Test-Path {_ps_quote(str(vbs))}) {{",
        f"    Start-Process -FilePath (Join-Path $env:WINDIR 'System32\\wscript.exe') -ArgumentList ('\"' + {_ps_quote(str(vbs))} + '\"')",
        f"  }} elseif (Test-Path {_ps_quote(str(start_bat))}) {{",
        f"    Start-Process -FilePath {_ps_quote(str(start_bat))} -WorkingDirectory $root",
        "  }",
        "  Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue",
        "} catch {",
        "  $_ | Out-String | Add-Content -Path $helperLog -Encoding UTF8",
        "} finally {",
        "  Stop-Transcript | Out-Null",
        "  Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue",
        "}",
    ]
    helper = Path(tempfile.gettempdir()) / f"bocut-update-{os.getpid()}.ps1"
    helper.write_text("\ufeff" + "\r\n".join(lines) + "\r\n", encoding="utf-8")
    return helper
