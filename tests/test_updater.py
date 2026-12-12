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
        "tag_name": "v1.1.8",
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
