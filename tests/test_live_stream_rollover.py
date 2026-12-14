from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from studio.server import live
from studio.server.db import StudioDB


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class LiveStreamRolloverTest(unittest.TestCase):
    """Новый эфир на канале не должен продолжать тайминги старого."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="bocut_live_rollover_")
        self.db = StudioDB(Path(self.tmp.name) / "studio.db")
        self.jobs = mock.Mock()
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _meta(self, start: datetime, live_: bool = True, title: str = "New stream") -> dict:
        return {
            "is_live": live_,
            "channel": "kinaroff",
            "channel_url": "https://www.twitch.tv/kinaroff",
            "title": title,
            "stream_started_at": _iso(start),
        }

    def _session(self, start: datetime, status: str = "live", ended: datetime | None = None) -> dict:
        session = self.db.create_live_session(
            url="https://www.twitch.tv/kinaroff",
            channel="kinaroff",
            title="Old stream",
            stream_started_at=_iso(start),
            status=status,
            clip_len=60,
            pre_roll=10,
        )
        if ended is not None:
            session = self.db.update_live_session(session["id"], ended_at=_iso(ended))
        return session

    def _offline_meta(self) -> dict:
        return {
            "is_live": False,
            "channel": "kinaroff",
            "channel_url": "https://www.twitch.tv/kinaroff",
            "title": "",
            "stream_started_at": "",
        }

    def test_same_stream_is_not_new(self) -> None:
        old_start = self.now - timedelta(hours=5)
        session = self._session(old_start)
        self.assertFalse(live._is_new_stream(session, self._meta(old_start)))

    def test_later_start_is_new_stream(self) -> None:
        old_start = self.now - timedelta(hours=5)
        session = self._session(old_start)
        self.assertTrue(live._is_new_stream(session, self._meta(self.now)))

    def test_short_reconnect_is_not_new_stream(self) -> None:
        old_start = self.now - timedelta(hours=2)
        session = self._session(old_start, status="ending", ended=self.now - timedelta(minutes=3))
        # Twitch отдаёт тот же timestamp начала — это тот же эфир после обрыва.
        self.assertFalse(live._is_new_stream(session, self._meta(old_start)))

    def test_stream_started_after_offline_is_new(self) -> None:
        old_start = self.now - timedelta(hours=2)
        session = self._session(old_start, status="ending", ended=self.now - timedelta(minutes=5))
        self.assertTrue(live._is_new_stream(session, self._meta(self.now)))

    def test_poller_starts_fresh_session_for_new_stream(self) -> None:
        old_start = self.now - timedelta(hours=6)
        old = self._session(old_start)
        self.db.add_live_mark(
            old["id"],
            marked_at=_iso(old_start + timedelta(hours=5)),
            offset_sec=5 * 3600,
        )
        meta = self._meta(self.now)

        poller = live.LiveSessionPoller(self.db, self.jobs)
        with mock.patch.object(live, "resolve_live", return_value=meta), \
             mock.patch.object(live, "fetch_channel_videos", side_effect=RuntimeError("no vod")):
            poller.check_once()

        old_after = self.db.get_live_session(old["id"])
        self.assertEqual(old_after["status"], "ending")
        self.assertEqual(len(self.db.list_live_marks(old["id"])), 1)

        sessions = [s for s in self.db.list_live_sessions() if s["channel"] == "kinaroff"]
        live_sessions = [s for s in sessions if s["status"] == "live"]
        self.assertEqual(len(live_sessions), 1, "должна появиться одна новая live-сессия")
        fresh = live_sessions[0]
        self.assertNotEqual(fresh["id"], old["id"])
        self.assertEqual(live._parse_iso(fresh["stream_started_at"]), self.now)

        # Хоткей должен писать метки уже в новую сессию с малым отступом.
        with mock.patch.object(live, "_now", return_value=self.now + timedelta(seconds=30)):
            mark = live.add_mark(self.db)["mark"]
        self.assertEqual(mark["session_id"], fresh["id"])
        self.assertLess(float(mark["offset_sec"]), 120.0)

    def test_create_session_replaces_stale_live_session(self) -> None:
        old_start = self.now - timedelta(hours=5)
        old = self._session(old_start)
        meta = self._meta(self.now)
        with mock.patch.object(live, "resolve_live", return_value=meta):
            created = live.create_session(self.db, "https://www.twitch.tv/kinaroff")

        self.assertNotEqual(created["id"], old["id"])
        self.assertEqual(created["status"], "live")
        self.assertEqual(self.db.get_live_session(old["id"])["status"], "ending")
        self.assertEqual(live.active_session(self.db)["id"], created["id"])

    def test_create_session_same_stream_still_blocked(self) -> None:
        old_start = self.now - timedelta(hours=1)
        self._session(old_start)
        with mock.patch.object(live, "resolve_live", return_value=self._meta(old_start)):
            with self.assertRaises(ValueError):
                live.create_session(self.db, "https://www.twitch.tv/kinaroff")

    def test_offline_channel_is_saved_and_waits_for_stream(self) -> None:
        with mock.patch.object(live, "resolve_live", return_value=self._offline_meta()):
            session = live.create_session(
                self.db, "https://www.twitch.tv/kinaroff", clip_len=45, pre_roll=5
            )

        self.assertEqual(session["status"], "waiting")
        self.assertEqual(session["stream_started_at"], "")
        self.assertEqual(session["clip_len"], 45)
        self.assertIsNone(live.active_session(self.db))
        with self.assertRaises(ValueError):
            live.add_mark(self.db)

        # Повторное добавление того же офлайн-канала не плодит дубли.
        with mock.patch.object(live, "resolve_live", return_value=self._offline_meta()):
            with self.assertRaises(ValueError):
                live.create_session(self.db, "https://www.twitch.tv/kinaroff")

    def test_poller_activates_waiting_channel_when_stream_starts(self) -> None:
        with mock.patch.object(live, "resolve_live", return_value=self._offline_meta()):
            waiting = live.create_session(self.db, "https://www.twitch.tv/kinaroff")

        poller = live.LiveSessionPoller(self.db, self.jobs)
        with mock.patch.object(live, "resolve_live", return_value=self._meta(self.now)):
            poller.check_once()

        active = self.db.get_live_session(waiting["id"])
        self.assertEqual(active["status"], "live")
        self.assertEqual(live._parse_iso(active["stream_started_at"]), self.now)
        self.assertEqual(live.active_session(self.db)["id"], waiting["id"])

        with mock.patch.object(live, "_now", return_value=self.now + timedelta(seconds=30)):
            mark = live.add_mark(self.db)["mark"]
        self.assertEqual(mark["session_id"], waiting["id"])
        self.assertLess(float(mark["offset_sec"]), 120.0)

    def test_create_session_activates_existing_waiting_entry(self) -> None:
        with mock.patch.object(live, "resolve_live", return_value=self._offline_meta()):
            waiting = live.create_session(self.db, "https://www.twitch.tv/kinaroff")
        with mock.patch.object(live, "resolve_live", return_value=self._meta(self.now)):
            created = live.create_session(self.db, "https://www.twitch.tv/kinaroff")

        self.assertEqual(created["id"], waiting["id"])
        self.assertEqual(created["status"], "live")
        self.assertEqual(self.db.get_live_session(waiting["id"])["status"], "live")


if __name__ == "__main__":
    unittest.main()
