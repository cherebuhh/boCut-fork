"""Смена глобального хоткея Live-режима без перезапуска приложения."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from core import runtime
from studio.server import app as studio_app
from studio.server import live
from studio.server.db import StudioDB
from studio.server.hotkeys import HotkeyError, normalize_hotkey, parse_hotkey
from studio.server.jobs import JobManager


class TestNormalizeHotkey(unittest.TestCase):
    def test_aliases_and_order(self) -> None:
        self.assertEqual(normalize_hotkey("Ctrl + Alt + B"), "ctrl+alt+b")
        self.assertEqual(normalize_hotkey("shift+control+f8"), "ctrl+shift+f8")
        self.assertEqual(normalize_hotkey("option+escape"), "alt+esc")
        self.assertEqual(normalize_hotkey("windows+space"), "win+space")
        self.assertEqual(normalize_hotkey("F8"), "f8")
        parse_hotkey("ctrl+alt+b")

    def test_rejects_bare_and_invalid_keys(self) -> None:
        for bad in ("", "b", "1", "ctrl+alt", "ctrl+alt+ф", "ctrl+alt+b+c"):
            with self.subTest(spec=bad):
                with self.assertRaises(HotkeyError):
                    normalize_hotkey(bad)

    def test_reconfigure_restores_old_spec_when_new_is_busy(self) -> None:
        from studio.server.hotkeys import GlobalHotkey

        hk = GlobalHotkey("ctrl+alt+b", lambda: None)
        attempts = iter([False, True])

        def fake_start() -> None:
            hk.registered = next(attempts)
            hk.error = "" if hk.registered else "уже занят другой программой"

        hk.start = fake_start  # type: ignore[method-assign]
        hk.stop = lambda: None  # type: ignore[method-assign]
        with self.assertRaises(HotkeyError):
            hk.reconfigure("ctrl+alt+m")
        self.assertEqual(hk.spec, "ctrl+alt+b")
        self.assertTrue(hk.registered)


class FakeHotkey:
    def __init__(self, spec: str = "ctrl+alt+b") -> None:
        self.spec = spec
        self.registered = True
        self.error = ""
        self.busy: set[str] = set()

    def start(self) -> None:
        self.registered = True

    def stop(self) -> None:
        self.registered = False

    def reconfigure(self, spec: str) -> str:
        normalized = normalize_hotkey(spec)
        if normalized in self.busy:
            raise HotkeyError(f"Не удалось назначить {normalized}: уже занят другой программой")
        self.spec = normalized
        self.registered = True
        self.error = ""
        return self.spec


class TestLiveHotkeyEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.orig = {
            key: os.environ.get(key)
            for key in ("BOCUT_DATA_DIR", "STORAGE_ROOT", "BOCUT_LIVE_HOTKEY")
        }
        os.environ["BOCUT_DATA_DIR"] = str(self.tmp / "data")
        os.environ["STORAGE_ROOT"] = str(self.tmp / "storage")
        os.environ.pop("BOCUT_LIVE_HOTKEY", None)

        self.db = StudioDB(self.tmp / "studio.db")
        self.mgr = JobManager(self.db)
        self.fake = FakeHotkey()
        patcher = mock.patch.object(live, "create_hotkey", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = studio_app.create_app(db=self.db, job_manager=self.mgr, api_token="tok")
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        for key, val in self.orig.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp.cleanup()

    def _post(self, spec: str):
        return self.client.post(
            "/api/live/hotkey",
            headers={"X-API-Token": "tok"},
            json={"spec": spec},
        )

    def test_changes_hotkey_and_persists_to_env(self) -> None:
        resp = self._post("Ctrl + Shift + F9")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["hotkey"]["spec"], "ctrl+shift+f9")
        self.assertTrue(body["hotkey"]["registered"])
        self.assertEqual(self.fake.spec, "ctrl+shift+f9")

        env_path = runtime.env_path()
        self.assertEqual(env_path, self.tmp / "data" / ".env")
        self.assertIn("BOCUT_LIVE_HOTKEY=ctrl+shift+f9", env_path.read_text(encoding="utf-8"))
        self.assertEqual(os.environ.get("BOCUT_LIVE_HOTKEY"), "ctrl+shift+f9")

    def test_rejects_bare_key_without_changing_anything(self) -> None:
        resp = self._post("b")
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self.fake.spec, "ctrl+alt+b")
        self.assertFalse(runtime.env_path().exists())

    def test_conflict_rolls_back_hotkey_and_env(self) -> None:
        self.fake.busy.add("ctrl+alt+m")
        resp = self._post("ctrl+alt+m")
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("занят", resp.json()["detail"])
        self.assertEqual(self.fake.spec, "ctrl+alt+b")
        self.assertEqual(os.environ.get("BOCUT_LIVE_HOTKEY"), "ctrl+alt+b")
        self.assertIn(
            "BOCUT_LIVE_HOTKEY=ctrl+alt+b",
            runtime.env_path().read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
