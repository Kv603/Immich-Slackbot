from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from PIL import Image

from slack_image_spooler.main import (
    ProcessedFile,
    SlackImageSpooler,
    build_xmp,
    clean_description,
    insert_jpeg_comment,
    safe_path_component,
    validate_jpeg,
)


def make_jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (10, 10), "white").save(out, format="JPEG")
    return out.getvalue()


def test_validate_and_comment_jpeg() -> None:
    raw = make_jpeg()
    image = validate_jpeg(raw)
    assert image.size == (10, 10)
    commented = insert_jpeg_comment(raw, "hello")
    assert commented.startswith(b"\xff\xd8\xff\xfe")
    assert validate_jpeg(commented).size == (10, 10)


def test_clean_description() -> None:
    assert clean_description("<b>Hello</b> café <https://x.test|link>") == "Hello caf link"


def test_xmp_contains_metadata() -> None:
    xmp = build_xmp(
        channel="showoff",
        handle="@alice",
        posted_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        description="A photo",
    )
    assert b"#showoff" in xmp
    assert b"@alice" in xmp
    assert b"A photo" in xmp
    assert b"2026-01-02T03:04:00Z" in xmp


def test_safe_path_component() -> None:
    assert safe_path_component("#showoff") == "showoff"
    assert safe_path_component(" strange/name ") == "strange_name"


def test_rename_uploaded_file(tmp_path: Path) -> None:
    jpg = tmp_path / "abc.jpg"
    xmp = tmp_path / "abc.jpg.xmp"
    jpg.write_bytes(b"jpg")
    xmp.write_bytes(b"xmp")
    item = ProcessedFile(digest="abc", jpg_path=jpg, xmp_path=xmp, asset_id="asset-123")
    SlackImageSpooler._rename_uploaded_file(item)
    assert (tmp_path / "asset-123_abc.jpg").read_bytes() == b"jpg"
    assert (tmp_path / "asset-123_abc.jpg.xmp").read_bytes() == b"xmp"


def test_settings_loads_secrets_from_dotenv(tmp_path: Path, monkeypatch) -> None:
    from slack_image_spooler.main import Settings

    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("IMMICH_URL", raising=False)
    monkeypatch.delenv("IMMICH_API_KEY", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text("spool_folder: ./spool\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SLACK_BOT_TOKEN=xoxb-env\n"
        "SLACK_APP_TOKEN=xapp-env\n"
        "IMMICH_URL=https://immich.example/\n"
        "IMMICH_API_KEY=immich-secret\n",
        encoding="utf-8",
    )

    settings = Settings.load(config)
    assert settings.slack_bot_token == "xoxb-env"
    assert settings.slack_app_token == "xapp-env"
    assert settings.immich_url == "https://immich.example"
    assert settings.immich_api_key == "immich-secret"


def test_config_secrets_override_dotenv(tmp_path: Path, monkeypatch) -> None:
    from slack_image_spooler.main import Settings

    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        "slack_bot_token: xoxb-config\n"
        "slack_app_token: xapp-config\n"
        "spool_folder: ./spool\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "SLACK_BOT_TOKEN=xoxb-env\nSLACK_APP_TOKEN=xapp-env\n",
        encoding="utf-8",
    )

    settings = Settings.load(config)
    assert settings.slack_bot_token == "xoxb-config"
    assert settings.slack_app_token == "xapp-config"
