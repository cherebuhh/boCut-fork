"""Регрессии выбора раскладки «Вебка + экран» (crop_mode=split).

Баг: при перерендере из мастера выбранная компоновка сбрасывалась из-за
пересоздания ``initialConfig`` на каждом polling-ре-рендере App. В результате
в overrides уходил старый ``blur``, а у клипа оставался старый override.

Здесь проверяем серверную часть: перерендер с явными overrides обязан
использовать split даже если в проекте и в overrides клипа записан blur.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studio.server import config_bridge
from studio.server.db import StudioDB
from studio.server.jobs import JobManager
from core import paths


SPLIT_ALIASES = ("split", "split_cam", "webcam", "webcam_split", "Вебка + экран")


class TestCropModeNormalization(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.sysinfo = SimpleNamespace(
            ffmpeg="ffmpeg", ffprobe="ffprobe", encoder="libx264", hardware=None
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_split_aliases_survive_build_job_config(self) -> None:
        for alias in SPLIT_ALIASES:
            cfg = config_bridge.default_studio_config()
            cfg["crop_mode"] = alias
            cfg["webcam_locked"] = True
            job_cfg = config_bridge.build_job_config(
                "video.mp4", cfg, self.sysinfo, self.tmp
            )
            self.assertEqual(job_cfg.crop_mode, "split", f"alias={alias!r}")
            self.assertIsNotNone(job_cfg.split, f"alias={alias!r}")

    def test_unknown_crop_mode_falls_back_to_blur(self) -> None:
        cfg = config_bridge.default_studio_config()
        cfg["crop_mode"] = "что-то неизвестное"
        job_cfg = config_bridge.build_job_config(
            "video.mp4", cfg, self.sysinfo, self.tmp
        )
        self.assertEqual(job_cfg.crop_mode, "blur")
        self.assertIsNone(job_cfg.split)


class TestRerenderOverridesSplit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.orig_storage = os.environ.get("STORAGE_ROOT")
        os.environ["STORAGE_ROOT"] = str(self.tmp / "storage")
        paths.configure()
        self.db = StudioDB(self.tmp / "studio.db")
        self.mgr = JobManager(self.db)
        self.sysinfo = SimpleNamespace(
            ffmpeg="ffmpeg", ffprobe="ffprobe", encoder="libx264", hardware=None
        )

    def tearDown(self) -> None:
        if self.orig_storage is None:
            os.environ.pop("STORAGE_ROOT", None)
        else:
            os.environ["STORAGE_ROOT"] = self.orig_storage
        paths.configure()
        self._tmp.cleanup()

    def test_rerender_override_split_wins_over_stale_blur(self) -> None:
        proj_dir = paths.allocate_project_dir("SplitRerender")
        clips_dir = proj_dir / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        mp4 = clips_dir / "clip_001.mp4"
        mp4.write_bytes(b"OLD")
        src = self.tmp / "src.mp4"
        src.write_bytes(b"SRC" * 2000)

        # Проект и клип оба «застряли» на blur — как после бага.
        proj = self.db.create_project(
            "SplitRerender",
            str(src),
            "video",
            {"crop_mode": "blur", "webcam_locked": True},
            output_dir=str(proj_dir),
        )
        clips = self.db.replace_project_clips(
            proj["id"],
            [
                {
                    "index_num": 0,
                    "title": "C1",
                    "start_sec": 0.0,
                    "end_sec": 5.0,
                    "mp4_path": str(mp4),
                    "status": "ready",
                    "overrides": {"crop_mode": "blur"},
                }
            ],
        )
        clip = clips[0]

        captured: dict[str, object] = {}

        def fake_render_clips(ffmpeg, src_media, segments, work_dir, crop_mode, encoder, **kwargs):
            captured["crop_mode"] = crop_mode
            captured["split"] = kwargs.get("split")
            out = Path(work_dir) / "out.mp4"
            out.write_bytes(b"NEW" * 100)
            return [out]

        with mock.patch("studio.server.jobs.render_clips", side_effect=fake_render_clips), \
                mock.patch("studio.server.jobs._source_has_video", return_value=True), \
                mock.patch("studio.server.jobs._make_thumb", return_value=""):
            self.mgr._rerender_single_clip_atomic(
                proj,
                clip,
                src,
                self.sysinfo,
                config_overrides={"crop_mode": "split", "webcam_locked": True},
            )

        self.assertEqual(captured["crop_mode"], "split")
        self.assertIsNotNone(captured["split"])
        self.assertEqual(mp4.read_bytes(), b"NEW" * 100)
        # Старый клиповый override blur больше не должен перебивать проект.
        cur = self.db.get_clip(clip["id"])
        self.assertNotIn("crop_mode", (cur.get("overrides") or {}))

    def test_rerender_all_persists_style_to_project_config(self) -> None:
        from fastapi.testclient import TestClient

        from studio.server import app as studio_app

        proj_dir = paths.allocate_project_dir("SplitPersist")
        proj = self.db.create_project(
            "SplitPersist",
            "https://www.twitch.tv/videos/123",
            "stream_vod",
            {"crop_mode": "blur", "webcam_locked": True},
            output_dir=str(proj_dir),
        )
        app = studio_app.create_app(db=self.db, job_manager=self.mgr, api_token="tok")
        client = TestClient(app)
        with mock.patch.object(self.mgr, "start_batch_rerender", return_value={"status": "queued"}):
            resp = client.post(
                f"/api/projects/{proj['id']}/rerender-all",
                headers={"X-API-Token": "tok"},
                json={
                    "overrides": {
                        "crop_mode": "split",
                        "webcam_locked": True,
                        "webcam_region": [0.7, 0.0, 0.25, 0.3],
                    }
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        cur = self.db.get_project(proj["id"])
        self.assertEqual(cur["config"]["crop_mode"], "split")
        self.assertTrue(cur["config"]["webcam_locked"])
        self.assertEqual(cur["config"]["webcam_region"], [0.7, 0.0, 0.25, 0.3])


if __name__ == "__main__":
    unittest.main()
