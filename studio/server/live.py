"""Live-нарезка Twitch: метки во время эфира и авто-нарезка после стрима.

Сценарий:
  1. Пользователь вставляет ссылку на идущий стрим.
  2. Жмёт глобальный хоткей в нужные моменты — сохраняется время метки.
  3. Когда эфир заканчивается и появляется VOD, приложение само собирает
     таймкоды, ставит проект в очередь и нарезает только отмеченные куски.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from core import downloader, paths, runtime, splitter
from studio.server.config_bridge import default_studio_config
from studio.server.db import StudioDB
from studio.server.hotkeys import DEFAULT_HOTKEY, GlobalHotkey, HotkeyError, normalize_hotkey
from studio.server.jobs import JobManager

log = logging.getLogger("studio.live")

_TWITCH_HOSTS = ("twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv")
_RESERVED_TWITCH_PATHS = {
    "directory", "videos", "settings", "subscriptions", "inventory",
    "wallet", "drops", "friends", "search", "p", "downloads",
}
_ENDED_VOD_WAIT = timedelta(hours=6)


def hotkey_spec() -> str:
    raw = (os.environ.get("BOCUT_LIVE_HOTKEY") or DEFAULT_HOTKEY).strip() or DEFAULT_HOTKEY
    try:
        return normalize_hotkey(raw)
    except HotkeyError:
        return DEFAULT_HOTKEY


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def twitch_channel(url: str) -> str:
    """Достаёт логин канала из ссылки на Twitch."""
    clean = (url or "").strip()
    if not clean:
        raise ValueError("Укажи ссылку на стрим Twitch")
    if "://" not in clean:
        clean = "https://" + clean
    parsed = urlparse(clean)
    host = (parsed.netloc or "").lower()
    if host not in _TWITCH_HOSTS:
        raise ValueError("Поддерживается только Twitch (twitch.tv)")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or parts[0].lower() in _RESERVED_TWITCH_PATHS:
        raise ValueError(
            "Нужна ссылка на канал/эфир вида https://www.twitch.tv/имя_канала"
        )
    return parts[0].lower()


def _run_ytdlp(
    url: str,
    timeout: float = 45.0,
    extra_args: list[str] | None = None,
    no_playlist: bool = True,
) -> tuple[dict | None, str]:
    """Возвращает (json, error_text). Ошибки не бросает, кроме сетевых таймаутов."""
    proxy = downloader._system_proxy()
    args = ["-J", "--no-warnings", "--skip-download"]
    if no_playlist:
        args.append("--no-playlist")
    if extra_args:
        args.extend(extra_args)
    args.append(url)
    if proxy:
        args = ["--proxy", proxy, *args]

    exe = runtime.find_ytdlp()
    if exe:
        cmd = [exe, *args]
    else:
        cmd = [sys.executable, "-m", "yt_dlp", *args]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **runtime.subprocess_hidden_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"yt-dlp не ответил за {int(timeout)} секунд"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return None, err[-600:] or "yt-dlp вернул ошибку"
    try:
        import json

        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return None, "yt-dlp вернул некорректный JSON"
    if not isinstance(data, dict):
        return None, "yt-dlp не вернул данные о стриме"
    return data, ""


def fetch_channel_videos(channel: str, limit: int = 6) -> list[dict]:
    """Список последних записей канала Twitch (включая запись текущего эфира)."""
    data, error = _run_ytdlp(
        f"https://www.twitch.tv/{channel}/videos",
        timeout=90.0,
        extra_args=["--playlist-end", str(max(1, int(limit)))],
        no_playlist=False,
    )
    if data is None:
        raise RuntimeError(f"Не удалось получить записи канала: {error}")
    entries = data.get("entries")
    if entries is None:
        entries = [data] if data.get("id") else []
    return [e for e in entries if isinstance(e, dict)]


def _entry_start(entry: dict) -> datetime | None:
    raw = entry.get("timestamp") or entry.get("release_timestamp")
    if isinstance(raw, (int, float)) and raw > 0:
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    return _parse_iso(str(entry.get("published_at") or ""))


def _entry_duration(entry: dict) -> float:
    try:
        return max(0.0, float(entry.get("duration") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _entry_to_vod(entry: dict) -> dict[str, str]:
    vod_id = str(entry.get("id") or "").strip()
    url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        url = f"https://www.twitch.tv/videos/{vod_id.lstrip('v')}"
    return {
        "vod_id": vod_id,
        "title": str(entry.get("title") or f"Twitch VOD {vod_id}").strip(),
        "url": url,
        "published_at": str(entry.get("timestamp") or ""),
        "duration": str(_entry_duration(entry) or ""),
    }



def resolve_live(url: str) -> dict[str, Any]:
    """Проверяет эфир и возвращает канал, заголовок и время начала стрима."""
    channel = twitch_channel(url)
    channel_url = f"https://www.twitch.tv/{channel}"
    data, error = _run_ytdlp(channel_url)
    if data is None:
        low = (error or "").lower()
        if "not currently live" in low or "not live" in low or "offline" in low:
            return {
                "is_live": False,
                "channel": channel,
                "channel_url": channel_url,
                "title": "",
                "stream_started_at": "",
            }
        raise RuntimeError(f"Не удалось проверить эфир: {error}")

    live_status = str(data.get("live_status") or "").lower()
    is_live = bool(data.get("is_live")) and live_status in ("is_live", "is_live_now", "")
    started_raw = data.get("timestamp") or data.get("release_timestamp")
    started = ""
    if isinstance(started_raw, (int, float)) and started_raw > 0:
        started = _iso(datetime.fromtimestamp(float(started_raw), tz=timezone.utc))

    return {
        "is_live": is_live,
        "channel": channel,
        "channel_url": channel_url,
        "title": str(data.get("title") or "").strip(),
        "stream_started_at": started,
        "live_id": str(data.get("id") or ""),
    }


_STREAM_RESTART_TOLERANCE = timedelta(minutes=10)


def _session_stream_start(session: dict) -> datetime | None:
    return _parse_iso(str(session.get("stream_started_at") or ""))


def _meta_stream_start(meta: dict) -> datetime | None:
    return _parse_iso(str(meta.get("stream_started_at") or ""))


def _is_new_stream(session: dict, meta: dict) -> bool:
    """Новый эфир на канале, а не продолжение старого после обрыва.

    Twitch отдаёт в timestamp время начала текущего эфира. Если оно уехало
    вперёд относительно сохранённого начала сессии — это уже другой стрим,
    и отсчёт меток должен начаться заново, а не продолжаться с прошлого.
    """
    old = _session_stream_start(session)
    new = _meta_stream_start(meta)
    if old is None or new is None:
        return False
    if new <= old + timedelta(minutes=2):
        return False
    if str(session.get("status") or "") == "ending":
        ended = _parse_iso(str(session.get("ended_at") or ""))
        if ended is not None:
            # Новый эфир начался уже после того, как мы зафиксировали оффлайн.
            return new >= ended - timedelta(seconds=30)
    return new >= old + _STREAM_RESTART_TOLERANCE


def _retire_old_session(db: StudioDB, jobs: JobManager, session: dict, meta: dict) -> None:
    """Старый эфир закончился, а канал уже снова в эфире.

    Пытаемся сразу нарезать старый VOD; если записи ещё нет — оставляем
    сессию в «ending», чтобы поллер дождался её появления. Метки не теряются.
    """
    try:
        project = finalize_session(db, jobs, session)
    except Exception:
        log.exception("Не удалось завершить предыдущий live-эфир %s", session.get("id"))
        project = None
    if project is not None:
        return
    fresh = db.get_live_session(session["id"]) or session
    if fresh.get("status") in ("live", "ending"):
        db.update_live_session(
            session["id"],
            status="ending",
            ended_at=str(fresh.get("ended_at") or "") or _iso(_now()),
        )


def _ensure_new_session(db: StudioDB, old: dict, meta: dict) -> dict | None:
    """Создаёт сессию для нового эфира канала (или возвращает уже созданную)."""
    channel = str(meta.get("channel") or old.get("channel") or "").strip()
    if not channel:
        return None
    new_start = _meta_stream_start(meta)
    for existing in db.list_live_sessions():
        if existing.get("id") == old.get("id"):
            continue
        if str(existing.get("channel") or "").strip() != channel:
            continue
        if existing.get("status") != "live":
            continue
        ex_start = _session_stream_start(existing)
        if new_start is None or ex_start is None:
            return existing
        if abs((ex_start - new_start).total_seconds()) <= 120:
            return existing
    return db.create_live_session(
        url=str(meta.get("channel_url") or old.get("url") or ""),
        channel=channel,
        title=str(meta.get("title") or channel),
        stream_started_at=_iso(new_start) if new_start else _iso(_now()),
        platform=str(old.get("platform") or "twitch"),
        clip_len=float(old.get("clip_len") or 60.0),
        pre_roll=float(old.get("pre_roll") or 0.0),
        config=old.get("config") if isinstance(old.get("config"), dict) else {},
    )


def create_session(
    db: StudioDB,
    url: str,
    clip_len: float = 60.0,
    pre_roll: float = 0.0,
    config: dict | None = None,
) -> dict:
    meta = resolve_live(url)
    channel = str(meta.get("channel") or "").strip()
    is_live = bool(meta.get("is_live"))
    started = meta.get("stream_started_at") or (_iso(_now()) if is_live else "")

    for existing in db.list_live_sessions():
        if str(existing.get("channel") or "") != channel:
            continue
        if is_live:
            if existing.get("status") == "live":
                if _is_new_stream(existing, meta):
                    # Сессия осталась от предыдущего эфира: переводим её в «ending»,
                    # чтобы поллер дождался VOD, и заводим новую с чистым отсчётом.
                    db.update_live_session(
                        existing["id"], status="ending", ended_at=_iso(_now())
                    )
                    continue
                raise ValueError(
                    f"За каналом {channel} уже идёт слежение — "
                    "ставь метки или удали старую сессию"
                )
            if existing.get("status") == "waiting":
                # Канал был добавлен заранее и только что вышел в эфир.
                return db.update_live_session(
                    existing["id"],
                    status="live",
                    url=meta.get("channel_url") or existing.get("url") or "",
                    title=meta.get("title") or existing.get("title") or channel,
                    stream_started_at=started,
                    error_text="",
                ) or existing
        elif existing.get("status") in ("live", "waiting"):
            label = "уже идёт слежение" if existing.get("status") == "live" else "уже ждём эфир"
            raise ValueError(f"За каналом {channel} {label} — удали старую сессию")

    return db.create_live_session(
        url=meta["channel_url"],
        channel=channel,
        title=meta.get("title") or channel,
        stream_started_at=started,
        platform="twitch",
        clip_len=clip_len,
        pre_roll=pre_roll,
        config=config or {},
        status="live" if is_live else "waiting",
    )


def active_session(db: StudioDB) -> dict | None:
    for session in db.list_live_sessions():
        if session.get("status") in ("live", "ending"):
            return session
    return None


def add_mark(
    db: StudioDB,
    session_id: str | None = None,
    note: str = "",
) -> dict:
    if session_id:
        session = db.get_live_session(session_id)
    else:
        session = active_session(db)
    if not session:
        raise ValueError("Нет активной live-сессии — сначала вставь ссылку на стрим")
    if session.get("status") == "waiting":
        raise ValueError("Канал ещё не в эфире — метки станут доступны, когда начнётся стрим")
    if session.get("status") != "live":
        raise ValueError("Эфир уже закончился — метки больше не ставятся")

    now = _now()
    started = _parse_iso(str(session.get("stream_started_at") or ""))
    offset = max(0.0, (now - started).total_seconds()) if started else None
    mark = db.add_live_mark(
        session_id=session["id"],
        marked_at=_iso(now),
        offset_sec=offset,
        note=note,
    )
    log.info(
        "Live-метка: канал=%s offset=%s", session.get("channel"), mark.get("offset_sec")
    )
    return {"mark": mark, "session": session}


def clip_window(offset_sec: float, clip_len: float) -> tuple[float, float]:
    """Окно клипа для метки: последние ``clip_len`` секунд ДО нажатия хоткея.

    Метка — это момент нажатия (конец клипа), а не его начало: стример жмёт
    хоткей, когда событие уже произошло, и хочет получить предыдущие секунды.
    """
    length = max(5.0, float(clip_len))
    end = max(0.0, float(offset_sec))
    start = max(0.0, end - length)
    return start, end


def build_timecodes(
    marks: list[dict],
    clip_len: float,
    duration: float | None = None,
) -> tuple[str, list[tuple[float, float]]]:
    intervals: list[tuple[float, float]] = []
    length = max(5.0, float(clip_len))
    for mark in marks:
        offset = mark.get("offset_sec")
        if offset is None:
            continue
        offset = max(0.0, float(offset))
        if duration:
            # Метка далеко за пределами записи эфира — это не наш фрагмент.
            # Небольшое превышение (стрим оборвался сразу после нажатия)
            # допускаем и прижимаем клип к концу записи.
            if offset > float(duration) + 30.0:
                continue
            end = min(offset, float(duration))
            start = max(0.0, end - length)
        else:
            start, end = clip_window(offset, length)
        if end - start < 1.0:
            continue
        intervals.append((start, end))
    intervals.sort(key=lambda item: item[0])

    # Убираем полностью совпадающие интервалы (двойное нажатие подряд).
    unique: list[tuple[float, float]] = []
    for start, end in intervals:
        if unique and abs(unique[-1][0] - start) < 1.0 and abs(unique[-1][1] - end) < 1.0:
            continue
        unique.append((start, end))

    text = "\n".join(
        f"{splitter.format_ts(start)}-{splitter.format_ts(end)}"
        for start, end in unique
    )
    return text, unique


def _vod_matches_session(entry: dict, session: dict, max_offset: float) -> bool:
    """Проверяет, что запись канала — это VOD именно нашего эфира.

    Twitch создаёт VOD заранее, пока эфир ещё идёт (live_status=is_live),
    а timestamp записи равен времени начала стрима. Поэтому:
      * запись должна быть уже завершена (was_live), а не идти прямо сейчас;
      * её timestamp должен совпадать со временем начала сессии;
      * если время начала неизвестно — длительность должна покрывать метки.
    """
    live_status = str(entry.get("live_status") or "").strip().lower()
    if live_status in ("is_live", "live", "is_upcoming"):
        return False

    vod_start = _entry_start(entry)
    started = _parse_iso(str(session.get("stream_started_at") or ""))
    if started is not None and vod_start is not None:
        return abs((vod_start - started).total_seconds()) <= 1800

    duration = _entry_duration(entry)
    if duration > 0 and max_offset > duration + 300:
        return False
    return True


def find_vod(session: dict) -> dict | None:
    """Ищет запись только что закончившегося эфира, не путая со старыми VOD."""
    channel = str(session.get("channel") or "").strip()
    if not channel:
        return None
    try:
        entries = fetch_channel_videos(channel, limit=6)
    except Exception as exc:
        log.warning("Не удалось получить VOD канала %s: %s", channel, exc)
        return None

    offsets = [
        float(m["offset_sec"])
        for m in (session.get("_marks") or [])
        if m.get("offset_sec") is not None
    ]
    max_offset = max(offsets) if offsets else 0.0
    for entry in entries:
        if _vod_matches_session(entry, session, max_offset):
            return _entry_to_vod(entry)
    return None


_FINALIZE_LOCK = threading.Lock()


def finalize_session(
    db: StudioDB,
    jobs: JobManager,
    session: dict,
    vod: dict | None = None,
) -> dict | None:
    """Создаёт проект по таймкодам меток и ставит в очередь. None = ждём VOD.

    Замок не даёт поллеру и ручной проверке создать два проекта на одну сессию.
    """
    with _FINALIZE_LOCK:
        fresh = db.get_live_session(session["id"]) or session
        return _finalize_session_locked(db, jobs, fresh, vod)


def _finalize_session_locked(
    db: StudioDB,
    jobs: JobManager,
    session: dict,
    vod: dict | None = None,
) -> dict | None:
    """Тело finalize_session под общим замком."""
    if session.get("status") not in ("live", "ending"):
        return None

    marks = db.list_live_marks(session["id"])
    usable = [m for m in marks if m.get("offset_sec") is not None]
    if not usable:
        db.update_live_session(
            session["id"],
            status="done",
            error_text="Меток не было — нарезка не создана",
        )
        return None

    vod = vod or find_vod({**session, "_marks": usable})
    if not vod:
        return None

    vod_len = 0.0
    try:
        vod_len = float(vod.get("duration") or 0.0)
    except (TypeError, ValueError):
        vod_len = 0.0
    timecodes, intervals = build_timecodes(
        usable,
        float(session.get("clip_len") or 60.0),
        duration=vod_len or None,
    )
    if not intervals:
        db.update_live_session(
            session["id"],
            status="done",
            error_text="Метки оказались за пределами записи эфира — нарезать нечего",
        )
        return None

    problems = paths.check_free_space()
    if problems:
        raise RuntimeError("; ".join(problems))

    cfg = default_studio_config()
    preset = session.get("config") if isinstance(session.get("config"), dict) else {}
    if preset:
        cfg.update({k: v for k, v in preset.items() if v is not None})
    cfg.update(
        {
            "source_mode": "stream_vod",
            "mode": "timecodes",
            "timecodes": timecodes,
        }
    )

    started = _parse_iso(str(session.get("stream_started_at") or ""))
    stamp = started.astimezone().strftime("%d.%m %H:%M") if started else _now().astimezone().strftime("%d.%m %H:%M")
    channel = str(session.get("channel") or "twitch")
    desired_title = paths.sanitize_windows_name(
        f"{channel} — Live {stamp}", max_len=65
    )
    existing_titles = [p.get("title", "") for p in db.list_projects()]
    unique_title = paths.unique_project_name(desired_title, existing_titles, max_len=65)
    proj_dir = paths.allocate_project_dir(unique_title)

    project = db.create_project(
        title=unique_title[:120],
        source_url_or_path=str(vod.get("url") or session.get("url") or ""),
        source_mode="stream_vod",
        config=cfg,
        output_dir=str(proj_dir),
    )
    jobs.enqueue_project(project["id"])

    for mark in usable:
        db.update_live_mark(mark["id"], status="queued")
    db.update_live_session(
        session["id"],
        status="processing",
        vod_url=str(vod.get("url") or ""),
        project_id=project["id"],
        error_text="",
    )
    log.info(
        "Live-сессия %s: создан проект %s, клипов=%d",
        session["id"], project["id"], len(intervals),
    )
    return project


class LiveSessionPoller:
    """Фон: следит за эфиром, а после его конца ждёт VOD и запускает нарезку."""

    def __init__(self, db: StudioDB, jobs: JobManager, tick_sec: float = 60.0) -> None:
        self.db = db
        self.jobs = jobs
        self.tick_sec = max(15.0, float(tick_sec))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="studio-live"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        if self._stop.wait(20.0):
            return
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception:
                log.exception("Сбой фоновой проверки live-сессий")
            if self._stop.wait(self.tick_sec):
                break

    def check_once(self) -> None:
        sessions = [
            s for s in self.db.list_live_sessions()
            if s.get("status") in ("live", "ending", "waiting")
        ]
        for session in sessions:
            if self._stop.is_set():
                return
            status = session.get("status")
            if status == "waiting":
                try:
                    meta = resolve_live(session["url"])
                except Exception as exc:
                    log.warning("Проверка эфира %s: %s", session.get("channel"), exc)
                    continue
                if meta.get("is_live"):
                    self.db.update_live_session(
                        session["id"],
                        status="live",
                        url=meta.get("channel_url") or session.get("url") or "",
                        title=meta.get("title") or session.get("title") or "",
                        stream_started_at=meta.get("stream_started_at") or _iso(_now()),
                        error_text="",
                    )
                    log.info(
                        "Канал %s вышел в эфир — сессия %s активирована",
                        session.get("channel"), session.get("id"),
                    )
                continue
            if status == "live":
                try:
                    meta = resolve_live(session["url"])
                except Exception as exc:
                    log.warning("Проверка эфира %s: %s", session.get("channel"), exc)
                    continue
                if meta.get("is_live"):
                    if _is_new_stream(session, meta):
                        # Пока шла проверка, старый эфир сменился новым.
                        _retire_old_session(self.db, self.jobs, session, meta)
                        created = _ensure_new_session(self.db, session, meta)
                        if created:
                            log.info(
                                "Канал %s: начался новый эфир — создана сессия %s",
                                created.get("channel"), created.get("id"),
                            )
                        continue
                    updates: dict[str, Any] = {}
                    if meta.get("title") and meta["title"] != session.get("title"):
                        updates["title"] = meta["title"]
                    if meta.get("stream_started_at") and not session.get("stream_started_at"):
                        updates["stream_started_at"] = meta["stream_started_at"]
                    if updates:
                        self.db.update_live_session(session["id"], **updates)
                    continue
                self.db.update_live_session(
                    session["id"], status="ending", ended_at=_iso(_now())
                )
                continue

            if status == "ending":
                try:
                    meta = resolve_live(session["url"])
                except Exception as exc:
                    log.warning("Проверка эфира %s: %s", session.get("channel"), exc)
                    meta = None
                if meta and meta.get("is_live"):
                    if _is_new_stream(session, meta):
                        # Канал уже в новом эфире: старую сессию дорезаем по её VOD,
                        # а метки нового эфира считаем от нового начала.
                        _retire_old_session(self.db, self.jobs, session, meta)
                        created = _ensure_new_session(self.db, session, meta)
                        if created:
                            log.info(
                                "Канал %s: начался новый эфир — создана сессия %s",
                                created.get("channel"), created.get("id"),
                            )
                        continue
                    # Эфир возобновился после кратковременного обрыва.
                    self.db.update_live_session(session["id"], status="live", ended_at="")
                    continue
                ended_at = _parse_iso(str(session.get("ended_at") or ""))
                if ended_at and _now() - ended_at > _ENDED_VOD_WAIT:
                    self.db.update_live_session(
                        session["id"],
                        status="error",
                        error_text=(
                            "Эфир закончился, но VOD не появился за 6 часов. "
                            "Возможно, на канале отключено сохранение записей."
                        ),
                    )
                    continue
                try:
                    project = finalize_session(self.db, self.jobs, session)
                except Exception as exc:
                    log.exception("Не удалось запустить нарезку live-сессии")
                    self.db.update_live_session(
                        session["id"], error_text=str(exc)[:300]
                    )
                    continue
                if project is None:
                    continue


def refresh_session(db: StudioDB, jobs: JobManager, session_id: str) -> dict | None:
    """Ручная проверка: обновить статус эфира и, если VOD уже есть, запустить нарезку."""
    session = db.get_live_session(session_id)
    if not session:
        return None
    status = str(session.get("status") or "")
    if status == "live":
        meta = resolve_live(session["url"])
        if not meta.get("is_live"):
            session = db.update_live_session(
                session_id, status="ending", ended_at=_iso(_now())
            )
        elif _is_new_stream(session, meta):
            _retire_old_session(db, jobs, session, meta)
            created = _ensure_new_session(db, session, meta)
            fresh = db.get_live_session(created["id"]) if created else None
            return fresh or db.get_live_session(session_id)
        else:
            updates: dict[str, Any] = {}
            if meta.get("title") and meta["title"] != session.get("title"):
                updates["title"] = meta["title"]
            if meta.get("stream_started_at") and not session.get("stream_started_at"):
                updates["stream_started_at"] = meta["stream_started_at"]
            if updates:
                session = db.update_live_session(session_id, **updates)
    elif status == "waiting":
        try:
            meta = resolve_live(session["url"])
        except Exception as exc:
            log.warning("Проверка эфира %s: %s", session.get("channel"), exc)
            meta = None
        if meta and meta.get("is_live"):
            session = db.update_live_session(
                session_id,
                status="live",
                url=meta.get("channel_url") or session.get("url") or "",
                title=meta.get("title") or session.get("title") or "",
                stream_started_at=meta.get("stream_started_at") or _iso(_now()),
                error_text="",
            )
    elif status == "ending":
        try:
            meta = resolve_live(session["url"])
        except Exception as exc:
            log.warning("Проверка эфира %s: %s", session.get("channel"), exc)
            meta = None
        if meta and meta.get("is_live"):
            if _is_new_stream(session, meta):
                _retire_old_session(db, jobs, session, meta)
                created = _ensure_new_session(db, session, meta)
                fresh = db.get_live_session(created["id"]) if created else None
                return fresh or db.get_live_session(session_id)
            session = db.update_live_session(session_id, status="live", ended_at="")
    if session and session.get("status") == "ending":
        finalize_session(db, jobs, session)
    return db.get_live_session(session_id)


def _beep(ok: bool) -> None:
    """Короткий звук подтверждения, чтобы слышать метку при свёрнутом окне."""
    if (os.environ.get("BOCUT_LIVE_BEEP") or "1").strip().lower() in ("0", "false", "off", "no"):
        return
    if not sys.platform.startswith("win"):
        return
    try:
        import winsound

        if ok:
            winsound.Beep(1000, 70)
        else:
            winsound.Beep(320, 180)
    except Exception:
        pass


def make_mark_callback(db: StudioDB):
    def _callback() -> None:
        try:
            add_mark(db)
        except Exception as exc:
            log.warning("Live-метка не поставлена: %s", exc)
            _beep(False)
            return
        _beep(True)

    return _callback


def create_hotkey(db: StudioDB) -> GlobalHotkey:
    return GlobalHotkey(hotkey_spec(), make_mark_callback(db))
