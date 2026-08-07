from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from slack_image_spooler.main import (
    DEFAULT_MAX_BYTES,
    FileTooLargeError,
    ImmichClient,
    ProcessedFile,
    Settings,
    SlackImageSpooler,
    burn_overlay,
    build_xmp,
    clean_description,
    identify_media_type,
    insert_jpeg_comment,
    media_type_for_path,
    message_asset_prefix,
    normalize_emoji,
    parse_size,
    parse_args,
    safe_path_component,
    validate_image,
    validate_jpeg,
    validate_video,
)


def make_jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (10, 10), "white").save(out, format="JPEG")
    return out.getvalue()


def make_transparent_png() -> bytes:
    out = BytesIO()
    image = Image.new("RGBA", (64, 64), (255, 0, 255, 0))
    image.putpixel((0, 0), (0, 255, 0, 128))
    image.save(out, format="PNG")
    return out.getvalue()


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "slack_bot_token": "xoxb-test",
        "slack_app_token": "xapp-test",
        "spool_folder": tmp_path / "spool",
        "watch_reactions": frozenset({"camera_with_flash"}),
        "negative_reactions": frozenset({"thumbsdown", "x", "no_entry_sign"}),
        "success_reaction": "white_check_mark",
        "retracted_reaction": "ballot_box_with_check",
        "privileged_users": frozenset(),
        "ignored_users": frozenset(),
        "file_max": DEFAULT_MAX_BYTES,
        "attachments_max": DEFAULT_MAX_BYTES,
        "immich_url": None,
        "immich_api_key": None,
        "immich_timeout_seconds": 60.0,
        "font_path": None,
        "font_size": 28,
        "margin": 16,
        "jpeg_quality": 95,
        "log_level": "INFO",
    }
    values.update(overrides)
    values["spool_folder"].mkdir(parents=True, exist_ok=True)
    return Settings(**values)


def make_spooler(settings: Settings, immich: Any | None = None) -> SlackImageSpooler:
    spooler = SlackImageSpooler.__new__(SlackImageSpooler)
    spooler.settings = settings
    spooler.immich = immich or FakeImmich()
    spooler._client_lock = threading.Lock()
    spooler._reaction_lock = threading.Lock()
    spooler._bot_user_id = "UBOT"
    return spooler


class FakeImmich:
    enabled = True

    def __init__(self, archived: set[str] | None = None) -> None:
        self.archived = archived or set()
        self.archive_calls: list[str] = []

    def archive_assets_for_message(self, message_ts: str) -> set[str]:
        self.archive_calls.append(message_ts)
        return self.archived


class FakeClient:
    def __init__(self, message: dict[str, Any], users: dict[str, dict[str, Any]]) -> None:
        self.message = message
        self.users = users
        self.added: list[str] = []
        self.removed: list[str] = []

    def conversations_info(self, **_: Any) -> dict[str, Any]:
        return {"channel": {"is_private": False, "is_channel": True, "is_member": True, "name": "showoff"}}

    def conversations_replies(self, **_: Any) -> dict[str, Any]:
        return {"messages": [self.message]}

    def users_info(self, *, user: str) -> dict[str, Any]:
        return {"user": self.users.get(user, {"id": user, "name": user})}

    def auth_test(self) -> dict[str, Any]:
        return {"user_id": "UBOT"}

    def reactions_add(self, *, name: str, **_: Any) -> None:
        self.added.append(name)

    def reactions_remove(self, *, name: str, **_: Any) -> None:
        self.removed.append(name)


def reaction_event(reaction: str, reactor: str = "UREACTOR") -> dict[str, Any]:
    return {
        "reaction": reaction,
        "user": reactor,
        "item": {"type": "message", "channel": "C1", "ts": "1700000000.000001", "channel_type": "channel"},
    }


def base_message(**updates: Any) -> dict[str, Any]:
    message = {"ts": "1700000000.000001", "user": "UAUTHOR", "text": "hello", "files": [], "reactions": []}
    message.update(updates)
    return message


def test_validate_and_comment_jpeg() -> None:
    raw = make_jpeg()
    image, image_format = validate_image(raw)
    assert image.size == (10, 10)
    assert image_format == "JPEG"
    commented = insert_jpeg_comment(raw, "hello")
    assert commented.startswith(b"\xff\xd8\xff\xfe")
    assert validate_image(commented)[0].size == (10, 10)
    assert validate_jpeg(commented).size == (10, 10)


def test_png_transparency_survives_validation_and_overlay(tmp_path: Path) -> None:
    image, image_format = validate_image(make_transparent_png())
    assert image_format == "PNG"
    assert image.mode == "RGBA"
    assert image.getpixel((63, 63))[3] == 0
    rendered = burn_overlay(image, ["@alice", "#showoff"], make_settings(tmp_path), image_format)
    with Image.open(BytesIO(rendered)) as output:
        assert output.mode == "RGBA"
        assert output.getpixel((63, 63))[3] == 0


@pytest.mark.parametrize(
    ("extension", "data"),
    [
        ("avi", b"RIFF\x04\x00\x00\x00AVI "),
        ("mp4", b"\x00\x00\x00\x18ftypisom"),
        ("mpeg", b"\x00\x00\x01\xba\x00\x00"),
    ],
)
def test_validate_supported_video_headers(extension: str, data: bytes) -> None:
    validate_video(data, extension)


def test_identify_supported_media_types() -> None:
    assert identify_media_type({"name": "clip.avi", "mimetype": "video/x-msvideo"}).extension == "avi"
    assert identify_media_type({"name": "clip.mp4", "mimetype": "video/mp4"}).mime_type == "video/mp4"
    assert identify_media_type({"name": "clip.mpg", "mimetype": "video/mpeg"}).extension == "mpeg"
    assert identify_media_type({"name": "notes.txt", "mimetype": "text/plain"}) is None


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


def test_parse_size_and_default_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_size("25MB") == DEFAULT_MAX_BYTES
    assert parse_size("1.5 MiB") == int(1.5 * 1024 * 1024)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-env")
    config = tmp_path / "config.yaml"
    config.write_text(f"spool_folder: {tmp_path / 'spool'}\n", encoding="utf-8")
    settings = Settings.load(config)
    assert settings.file_max == DEFAULT_MAX_BYTES
    assert settings.attachments_max == DEFAULT_MAX_BYTES
    assert settings.negative_reactions == frozenset({"thumbsdown", "x", "no_entry_sign"})
    assert settings.retracted_reaction == "ballot_box_with_check"


def test_settings_loads_lists_sizes_and_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "IMMICH_URL", "IMMICH_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"spool_folder: {tmp_path / 'spool'}\n"
        "file_max: 10MB\n"
        "attachments_max: 40MB\n"
        "privileged_users: [U123, '@Alice']\n"
        "ignored_users: [bot-name]\n"
        "watch_reactions: [':thumbsup::skin-tone-2:']\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "SLACK_BOT_TOKEN=xoxb-env\nSLACK_APP_TOKEN=xapp-env\n",
        encoding="utf-8",
    )
    settings = Settings.load(config)
    assert settings.file_max == 10 * 1024 * 1024
    assert settings.attachments_max == 40 * 1024 * 1024
    assert settings.privileged_users == frozenset({"u123", "alice"})
    assert settings.ignored_users == frozenset({"bot-name"})
    assert settings.watch_reactions == frozenset({"thumbsup"})


def test_explicit_env_file_and_cli_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "IMMICH_URL", "IMMICH_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(f"spool_folder: {tmp_path / 'spool'}\n", encoding="utf-8")
    explicit_env = tmp_path / "deployment.env"
    explicit_env.write_text(
        "SLACK_BOT_TOKEN=xoxb-explicit\n"
        "SLACK_APP_TOKEN=xapp-explicit\n"
        "IMMICH_URL=https://immich.example/\n"
        "IMMICH_API_KEY=immich-explicit\n",
        encoding="utf-8",
    )
    settings = Settings.load(config, explicit_env)
    assert settings.slack_bot_token == "xoxb-explicit"
    assert settings.immich_url == "https://immich.example"
    assert settings.immich_api_key == "immich-explicit"

    monkeypatch.setattr("sys.argv", ["slack-image-spooler", "--config", str(config), "--env-file", str(explicit_env)])
    args = parse_args()
    assert args.config == config
    assert args.env_file == explicit_env


def test_immich_credentials_fall_back_to_process_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-env")
    monkeypatch.setenv("IMMICH_URL", "https://immich.environment/")
    monkeypatch.setenv("IMMICH_API_KEY", "environment-secret")
    config = tmp_path / "config.yaml"
    config.write_text(f"spool_folder: {tmp_path / 'spool'}\n", encoding="utf-8")
    settings = Settings.load(config)
    assert settings.immich_url == "https://immich.environment"
    assert settings.immich_api_key == "environment-secret"
    assert ImmichClient(settings).enabled


def test_missing_immich_pair_error_does_not_expose_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "do-not-log-this-api-key"
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-env")
    monkeypatch.delenv("IMMICH_URL", raising=False)
    monkeypatch.setenv("IMMICH_API_KEY", secret)
    config = tmp_path / "config.yaml"
    config.write_text(f"spool_folder: {tmp_path / 'spool'}\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        Settings.load(config)
    message = str(exc_info.value)
    assert "immich_url" in message
    assert secret not in message


def test_config_secrets_override_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        "slack_bot_token: xoxb-config\n"
        "slack_app_token: xapp-config\n"
        f"spool_folder: {tmp_path / 'spool'}\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("SLACK_BOT_TOKEN=xoxb-env\nSLACK_APP_TOKEN=xapp-env\n", encoding="utf-8")
    settings = Settings.load(config)
    assert settings.slack_bot_token == "xoxb-config"
    assert settings.slack_app_token == "xapp-config"


def test_skin_tone_modifier_is_removed() -> None:
    assert normalize_emoji(":thumbsup::skin-tone-2:") == "thumbsup"
    assert normalize_emoji("thumbsup:skin-tone-6") == "thumbsup"


def test_rename_uploaded_file_preserves_message_prefix(tmp_path: Path) -> None:
    asset = tmp_path / "slack-123-abc.mp4"
    xmp = tmp_path / "slack-123-abc.mp4.xmp"
    asset.write_bytes(b"video")
    xmp.write_bytes(b"xmp")
    item = ProcessedFile(digest="abc", asset_path=asset, xmp_path=xmp, mime_type="video/mp4", asset_id="asset-123")
    SlackImageSpooler._rename_uploaded_file(item)
    assert (tmp_path / "asset-123_slack-123-abc.mp4").read_bytes() == b"video"
    assert (tmp_path / "asset-123_slack-123-abc.mp4.xmp").read_bytes() == b"xmp"


def test_processed_file_accepts_legacy_jpg_path_keyword(tmp_path: Path) -> None:
    jpg = tmp_path / "abc.jpg"
    xmp = tmp_path / "abc.jpg.xmp"
    item = ProcessedFile(digest="abc", jpg_path=jpg, xmp_path=xmp, asset_id="asset-123")
    assert item.asset_path == jpg
    assert item.jpg_path == jpg
    assert replace(item, asset_id="asset-456").asset_id == "asset-456"


def test_attachment_total_stops_before_exceeding_limit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, file_max=25, attachments_max=25)
    spooler = make_spooler(settings)
    calls: list[str] = []

    def fake_process(**kwargs: Any) -> ProcessedFile:
        slack_file = kwargs["slack_file"]
        calls.append(slack_file["id"])
        size = int(slack_file["size"])
        return ProcessedFile("abc", tmp_path / f"{slack_file['id']}.jpg", tmp_path / "x.xmp", source_size=size)

    spooler._process_file = fake_process
    message = base_message(files=[
        {"id": "F1", "name": "one.jpg", "mimetype": "image/jpeg", "size": 15},
        {"id": "F2", "name": "two.jpg", "mimetype": "image/jpeg", "size": 15},
    ])
    processed = spooler._spool_message_files(
        message=message,
        message_ts=message["ts"],
        channel_name="showoff",
        handle="alice",
        user_id="UAUTHOR",
        message_text="",
        posted_at=datetime.now(timezone.utc),
    )
    assert calls == ["F1"]
    assert len(processed) == 1


def test_per_file_limit_skips_large_file_but_continues(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, file_max=20, attachments_max=100)
    spooler = make_spooler(settings)
    calls: list[str] = []

    def fake_process(**kwargs: Any) -> ProcessedFile:
        slack_file = kwargs["slack_file"]
        calls.append(slack_file["id"])
        return ProcessedFile("abc", tmp_path / "asset.jpg", tmp_path / "asset.jpg.xmp", source_size=10)

    spooler._process_file = fake_process
    message = base_message(files=[
        {"id": "F1", "name": "large.mp4", "mimetype": "video/mp4", "size": 30},
        {"id": "F2", "name": "small.jpg", "mimetype": "image/jpeg", "size": 10},
    ])
    spooler._spool_message_files(
        message=message,
        message_ts=message["ts"],
        channel_name="showoff",
        handle="alice",
        user_id="UAUTHOR",
        message_text="",
        posted_at=datetime.now(timezone.utc),
    )
    assert calls == ["F2"]


def test_streamed_download_enforces_actual_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            pass

        def iter_content(self, **_: Any):
            yield b"1234"
            yield b"5678"

        def close(self) -> None:
            pass

    monkeypatch.setattr("slack_image_spooler.main.requests.get", lambda *args, **kwargs: Response())
    spooler = make_spooler(make_settings(tmp_path))
    with pytest.raises(FileTooLargeError):
        spooler._download_file_limited({"url_private": "https://slack.test/file"}, 7)


def test_mp4_is_spooled_unchanged_with_xmp_sidecar(tmp_path: Path) -> None:
    data = b"\x00\x00\x00\x18ftypisom-video-data"
    spooler = make_spooler(make_settings(tmp_path))
    spooler._download_file_limited = lambda slack_file, max_bytes: data
    result = spooler._process_file(
        slack_file={"id": "F1", "name": "clip.mp4", "mimetype": "video/mp4", "url_private": "unused"},
        media_type=identify_media_type({"name": "clip.mp4", "mimetype": "video/mp4"}),
        max_bytes=DEFAULT_MAX_BYTES,
        message_ts="1700000000.000001",
        channel_name="showoff",
        handle="alice",
        user_id="UAUTHOR",
        message_text="A clip",
        posted_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    assert result is not None
    assert result.asset_path.read_bytes() == data
    assert result.asset_path.name.startswith(message_asset_prefix("1700000000.000001"))
    assert result.asset_path.suffix == ".mp4"
    assert result.xmp_path.read_bytes().startswith(b"<?xpacket")
    assert result.mime_type == "video/mp4"


def test_ignored_author_is_never_processed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, ignored_users=frozenset({"uauthor"}))
    spooler = make_spooler(settings)
    client = FakeClient(base_message(), {"UAUTHOR": {"id": "UAUTHOR", "name": "alice"}})
    spooler._spool_message_files = lambda **kwargs: pytest.fail("ignored author must not be processed")
    spooler._handle_reaction(reaction_event("camera_with_flash"), client)


def test_ignored_reactor_is_never_processed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, ignored_users=frozenset({"bad-bot"}))
    spooler = make_spooler(settings)
    users = {
        "UAUTHOR": {"id": "UAUTHOR", "name": "alice"},
        "UREACTOR": {"id": "UREACTOR", "name": "bad-bot"},
    }
    spooler._spool_message_files = lambda **kwargs: pytest.fail("ignored reactor must not be processed")
    spooler._handle_reaction(reaction_event("camera_with_flash"), FakeClient(base_message(), users))


def test_unprivileged_author_positive_reaction_is_ignored(tmp_path: Path) -> None:
    spooler = make_spooler(make_settings(tmp_path))
    client = FakeClient(base_message(), {"UAUTHOR": {"id": "UAUTHOR", "name": "alice"}})
    spooler._spool_message_files = lambda **kwargs: pytest.fail("unprivileged self-reaction must not be processed")
    spooler._handle_reaction(reaction_event("camera_with_flash", "UAUTHOR"), client)


def test_admin_author_positive_reaction_is_allowed(tmp_path: Path) -> None:
    spooler = make_spooler(make_settings(tmp_path))
    client = FakeClient(base_message(), {"UAUTHOR": {"id": "UAUTHOR", "name": "alice", "is_admin": True}})
    called = False

    def spool(**_: Any) -> list[ProcessedFile]:
        nonlocal called
        called = True
        return []

    spooler._spool_message_files = spool
    spooler._handle_reaction(reaction_event("camera_with_flash", "UAUTHOR"), client)
    assert called


def test_configured_name_and_workspace_owner_are_privileged(tmp_path: Path) -> None:
    spooler = make_spooler(make_settings(tmp_path, privileged_users=frozenset({"alice"})))
    assert spooler._is_privileged_user("U1", {"id": "U1", "profile": {"display_name": "Alice"}})
    assert spooler._is_privileged_user("U2", {"id": "U2", "name": "owner", "is_owner": True})


def test_privileged_negative_reaction_vetoes_future_positive(tmp_path: Path) -> None:
    message = base_message(reactions=[{"name": "x", "users": ["UADMIN"]}])
    users = {
        "UAUTHOR": {"id": "UAUTHOR", "name": "alice"},
        "UREACTOR": {"id": "UREACTOR", "name": "bob"},
        "UADMIN": {"id": "UADMIN", "name": "admin", "is_admin": True},
    }
    spooler = make_spooler(make_settings(tmp_path))
    spooler._spool_message_files = lambda **kwargs: pytest.fail("negative veto must block processing")
    spooler._handle_reaction(reaction_event("camera_with_flash"), FakeClient(message, users))


def test_unprivileged_negative_reaction_does_not_archive(tmp_path: Path) -> None:
    message = base_message(reactions=[{"name": "white_check_mark", "users": ["UBOT"]}])
    immich = FakeImmich({"asset-1"})
    spooler = make_spooler(make_settings(tmp_path), immich)
    client = FakeClient(message, {})
    spooler._handle_reaction(reaction_event("x", "UOTHER"), client)
    assert immich.archive_calls == []
    assert client.added == []


def test_author_negative_archives_and_swaps_bot_reaction(tmp_path: Path) -> None:
    message = base_message(reactions=[
        {"name": "white_check_mark", "users": ["UBOT"]},
        {"name": "thumbsdown", "users": ["UAUTHOR"]},
    ])
    immich = FakeImmich({"asset-1"})
    spooler = make_spooler(make_settings(tmp_path), immich)
    client = FakeClient(message, {"UAUTHOR": {"id": "UAUTHOR", "name": "alice"}})
    spooler._handle_reaction(reaction_event("thumbsdown", "UAUTHOR"), client)
    assert immich.archive_calls == [message["ts"]]
    assert client.removed == ["white_check_mark"]
    assert client.added == ["ballot_box_with_check"]


def test_existing_retracted_reaction_prevents_reupload(tmp_path: Path) -> None:
    message = base_message(reactions=[{"name": "ballot_box_with_check", "users": ["UBOT"]}])
    spooler = make_spooler(make_settings(tmp_path))
    spooler._spool_message_files = lambda **kwargs: pytest.fail("retracted message must not be processed again")
    spooler._handle_reaction(reaction_event("camera_with_flash"), FakeClient(message, {}))


def test_png_upload_uses_png_media_type_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(tmp_path, immich_url="https://immich.test", immich_api_key="secret")
    asset = tmp_path / "asset.png"
    sidecar = tmp_path / "asset.png.xmp"
    asset.write_bytes(make_transparent_png())
    sidecar.write_bytes(b"xmp")
    captured_mime_types: list[str] = []

    class Response:
        status_code = 201
        text = ""

        @staticmethod
        def json() -> dict[str, str]:
            return {"id": "asset-1"}

    def post(*args: Any, **kwargs: Any) -> Response:
        captured_mime_types.append(kwargs["files"]["assetData"][2])
        return Response()

    monkeypatch.setattr("slack_image_spooler.main.requests.post", post)
    assert media_type_for_path(asset) == "image/png"
    assert ImmichClient(settings).upload(asset, sidecar, datetime.now(timezone.utc)) == "asset-1"
    assert captured_mime_types == ["image/png"]


def test_immich_metadata_search_and_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(tmp_path, immich_url="https://immich.test", immich_api_key="secret")
    client = ImmichClient(settings)
    posted_payloads: list[dict[str, Any]] = []
    put_payloads: list[dict[str, Any]] = []
    message_ts = "1700000000.000001"
    prefix = message_asset_prefix(message_ts)

    class Response:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = ""

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError("HTTP error")

        def json(self) -> dict[str, Any]:
            return self._payload

    def post(*args: Any, **kwargs: Any) -> Response:
        posted_payloads.append(kwargs["json"])
        return Response(200, {"assets": {"items": [
            {"id": "asset-1", "originalFileName": f"{prefix}abc.mp4"},
            {"id": "other", "originalFileName": "unrelated.jpg"},
        ]}})

    def put(*args: Any, **kwargs: Any) -> Response:
        put_payloads.append(kwargs["json"])
        return Response(200, {})

    monkeypatch.setattr("slack_image_spooler.main.requests.post", post)
    monkeypatch.setattr("slack_image_spooler.main.requests.put", put)
    assert client.archive_assets_for_message(message_ts) == {"asset-1"}
    assert posted_payloads == [{"originalFileName": prefix, "size": 1000}]
    assert put_payloads == [{"isArchived": True}]
