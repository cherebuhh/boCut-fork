from __future__ import annotations

from core import updater


def test_parse_version() -> None:
    assert updater.parse_version("v1.2.3") == (1, 2, 3)
    assert updater.parse_version("1.10.0-beta") == (1, 10, 0)
    assert updater.parse_version("") == (0, 0, 0)


def test_is_newer() -> None:
    assert updater.is_newer("1.1.7", "1.1.6")
    assert updater.is_newer("1.2.0", "1.10.0") is False
    assert updater.is_newer("1.1.6", "1.1.6") is False


def test_release_info_picks_installer_and_digest() -> None:
    payload = {
        "tag_name": "v9.9.9",
        "name": "boCut Studio 9.9.9",
        "html_url": "https://github.com/cherebuhh/boCut-fork/releases/tag/v9.9.9",
        "body": "Что нового",
        "published_at": "2026-12-12T10:00:00Z",
        "assets": [
            {"name": "boCut-9.9.9-portable.zip", "size": 10},
            {
                "name": "boCut-Setup-9.9.9.exe",
                "size": 765813698,
                "browser_download_url": "https://github.com/cherebuhh/boCut-fork/releases/download/v9.9.9/boCut-Setup-9.9.9.exe",
                "url": "https://api.github.com/repos/cherebuhh/boCut-fork/releases/assets/1",
                "digest": "sha256:" + "ab" * 32,
            },
        ],
    }

    info = updater._release_info(payload)

    assert info["latest_version"] == "9.9.9"
    assert info["update_available"] is True
    assert info["release_name"] == "boCut Studio 9.9.9"
    assert info["notes"] == "Что нового"
    assert info["asset"]["name"] == "boCut-Setup-9.9.9.exe"
    assert info["asset"]["sha256"] == "ab" * 32


def test_release_info_without_installer() -> None:
    payload = {
        "tag_name": "v9.9.9",
        "assets": [{"name": "source.zip", "size": 1}],
    }

    info = updater._release_info(payload)

    assert info["asset"] is None
    assert info["update_available"] is True


def test_install_root_uses_install_marker(tmp_path, monkeypatch) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / ".bocut_install.json").write_text(
        '{"install_dir": "' + str(app_dir).replace("\\", "\\\\") + '"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(updater.runtime, "app_dir", lambda: app_dir)
    monkeypatch.setattr(updater.runtime, "is_frozen", lambda: False)

    assert updater.install_root() == tmp_path
    assert updater.install_supported() is True


def test_install_root_prefers_launcher(tmp_path, monkeypatch) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (tmp_path / "boCut.vbs").write_text("", encoding="utf-8")
    monkeypatch.setattr(updater.runtime, "app_dir", lambda: app_dir)
    monkeypatch.setattr(updater.runtime, "is_frozen", lambda: False)

    assert updater.install_root() == tmp_path


def test_update_manager_rejects_download_before_check() -> None:
    manager = updater.UpdateManager()
    try:
        manager.start_download()
    except RuntimeError as exc:
        assert "проверьте" in str(exc).lower()
    else:
        raise AssertionError("ожидалась ошибка: обновление ещё не проверено")


class _FakeTimer:
    """Не даём тесту дёрнуть os._exit из таймера установки."""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args

    def start(self) -> None:
        pass


def _ready_manager(tmp_path, monkeypatch, popen):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (tmp_path / "boCut.vbs").write_text("", encoding="utf-8")
    monkeypatch.setattr(updater.runtime, "app_dir", lambda: app_dir)
    monkeypatch.setattr(updater.runtime, "is_frozen", lambda: False)
    monkeypatch.setattr(updater.runtime, "user_data_dir", lambda: tmp_path / "data")
    setup = tmp_path / "boCut-Setup-9.9.9.exe"
    setup.write_bytes(b"setup")
    manager = updater.UpdateManager()
    manager._file = setup
    manager._state = "ready"
    monkeypatch.setattr(updater.subprocess, "Popen", popen)
    monkeypatch.setattr(updater.threading, "Timer", _FakeTimer)
    return manager, setup


def test_install_uses_no_window_flags_and_marker(tmp_path, monkeypatch) -> None:
    spawned: list[tuple[list[str], dict]] = []

    class FakeProc:
        pid = 4321

    def fake_popen(args, **kwargs):
        spawned.append((list(args), dict(kwargs)))
        return FakeProc()

    def fake_wait(path, timeout):
        path.write_text("started", encoding="utf-8")
        return True

    manager, _setup = _ready_manager(tmp_path, monkeypatch, fake_popen)
    monkeypatch.setattr(updater, "_wait_for_file", fake_wait)

    result = manager.install()

    assert result["ok"] is True
    assert manager.snapshot()["state"] == "installing"
    assert len(spawned) == 1
    args, kwargs = spawned[0]
    flags = kwargs["creationflags"]
    assert flags & 0x08000000, "нужен CREATE_NO_WINDOW"
    assert not flags & 0x00000008, "DETACHED_PROCESS убивает powershell"
    assert args[0].endswith("powershell.exe")

    helper = updater.Path(args[-1])
    text = helper.read_text(encoding="utf-8-sig")
    assert "Set-Content -LiteralPath $marker" in text
    assert '"/DIR="' in text or '/DIR="' in text
    assert "Start-Transcript" not in text
    assert "Add-Content -LiteralPath $appLog" in text


def test_install_falls_back_to_cmd_helper(tmp_path, monkeypatch) -> None:
    spawned: list[list[str]] = []

    def fake_popen(args, **kwargs):
        spawned.append(list(args))
        if str(spawned[-1][0]).endswith("powershell.exe"):
            raise OSError("powershell blocked")
        return object()

    def fake_wait(path, timeout):
        path.write_text("started", encoding="utf-8")
        return True

    manager, _setup = _ready_manager(tmp_path, monkeypatch, fake_popen)
    monkeypatch.setattr(updater, "_wait_for_file", fake_wait)

    assert manager.install()["ok"] is True
    assert len(spawned) == 2
    assert spawned[1][0] == "cmd.exe"
    cmd_helper = updater.Path(spawned[1][-1])
    assert cmd_helper.suffix == ".cmd"
    text = cmd_helper.read_text(encoding="utf-8")
    assert "/VERYSILENT" in text and "wscript.exe" in text
    cmd_helper.unlink()


def test_install_keeps_app_running_when_helpers_fail(tmp_path, monkeypatch) -> None:
    def fake_popen(args, **kwargs):
        raise OSError("blocked")

    manager, _setup = _ready_manager(tmp_path, monkeypatch, fake_popen)
    monkeypatch.setattr(updater, "_wait_for_file", lambda path, timeout: False)

    try:
        manager.install()
    except RuntimeError as exc:
        assert "вручную" in str(exc)
    else:
        raise AssertionError("ожидалась ошибка запуска автоустановки")
    assert manager.snapshot()["state"] == "ready"


def test_install_script_quotes_install_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(updater.runtime, "user_data_dir", lambda: tmp_path / "data")
    helper = updater._write_install_script(
        tmp_path / "setup.exe", tmp_path / "with space", tmp_path / "m.started"
    )
    text = helper.read_text(encoding="utf-8-sig")
    assert '/DIR="' in text
    assert "вернул код" in text
    assert "перезапуск приложения" in text


def test_cleanup_old_setups_keeps_current(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(updater.runtime, "user_data_dir", lambda: tmp_path)
    folder = tmp_path / "updates"
    folder.mkdir()
    old = folder / "boCut-Setup-1.2.0.exe"
    old.write_bytes(b"x")
    part = folder / "boCut-Setup-1.2.3.exe.part"
    part.write_bytes(b"x")
    keep = folder / "boCut-Setup-1.2.2.exe"
    keep.write_bytes(b"x")
    journal = folder / "update.log"
    journal.write_text("x", encoding="utf-8")

    updater.cleanup_old_setups(keep=keep)

    assert keep.exists()
    assert not old.exists()
    assert not part.exists()
    assert journal.exists()

