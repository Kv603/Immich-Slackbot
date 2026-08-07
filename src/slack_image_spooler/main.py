from __future__ import annotations

import argparse
import html
import io
import logging
import os
import re
import struct
import tempfile
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

import requests
import xxhash
import yaml
from dotenv import dotenv_values
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

LOG = logging.getLogger("slack_image_spooler")
JPEG_SOI = b"\xff\xd8"
JPEG_COM = 0xFE
DEFAULT_MAX_BYTES = 25 * 1024 * 1024
IMAGE_MIMES = {"image/jpeg", "image/jpg", "image/pjpeg", "image/png"}
VIDEO_MIMES = {
    "video/avi": ("avi", "video/x-msvideo"),
    "video/msvideo": ("avi", "video/x-msvideo"),
    "video/x-msvideo": ("avi", "video/x-msvideo"),
    "video/mp4": ("mp4", "video/mp4"),
    "video/mpeg": ("mpeg", "video/mpeg"),
}
VIDEO_EXTENSIONS = {
    ".avi": ("avi", "video/x-msvideo"),
    ".mp4": ("mp4", "video/mp4"),
    ".mpeg": ("mpeg", "video/mpeg"),
    ".mpg": ("mpeg", "video/mpeg"),
    ".mpe": ("mpeg", "video/mpeg"),
}
SUPPORTED_EXTENSIONS = ("jpg", "jpeg", "png", "avi", "mp4", "mpeg", "mpg", "mpe")
TAG_RE = re.compile(r"<[^>]+>")
SLACK_LINK_RE = re.compile(r"<([^>|]+)\|([^>]+)>")
SLACK_ENTITY_RE = re.compile(r"<([@#!])([A-Z0-9]+)>")
SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
SKIN_TONE_RE = re.compile(r"(?:::?)skin-tone-[2-6]$", re.IGNORECASE)
SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?I?B)?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Settings:
    slack_bot_token: str
    slack_app_token: str
    spool_folder: Path
    watch_reactions: frozenset[str]
    negative_reactions: frozenset[str]
    success_reaction: str
    retracted_reaction: str
    privileged_users: frozenset[str]
    ignored_users: frozenset[str]
    file_max: int
    attachments_max: int
    immich_url: str | None
    immich_api_key: str | None
    immich_timeout_seconds: float
    font_path: str | None
    font_size: int
    margin: int
    jpeg_quality: int
    log_level: str

    @classmethod
    def load(cls, path: Path, env_path: Path | None = None) -> "Settings":
        dotenv_path = env_path if env_path is not None else path.parent / ".env"
        dotenv = dotenv_values(dotenv_path) if dotenv_path.is_file() else {}

        with path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError("config.yaml must contain a mapping")

        def secret(name: str) -> Any:
            env_name = name.upper()
            return raw.get(name) or os.getenv(env_name) or dotenv.get(env_name)

        def required(name: str) -> str:
            value = secret(name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"missing required setting: {name}")
            return value.strip()

        watch = read_string_list(raw, "watch_reactions", ["camera_with_flash"])
        negative = read_string_list(raw, "negative_reactions", ["thumbsdown", "x", "no_entry_sign"])
        privileged = read_string_list(raw, "privileged_users", [])
        ignored = read_string_list(raw, "ignored_users", [])

        immich_url = secret("immich_url")
        immich_key = secret("immich_api_key")
        if immich_url and not immich_key:
            raise ValueError("immich_api_key is required when immich_url is set")
        if immich_key and not immich_url:
            raise ValueError("immich_url is required when immich_api_key is set")

        settings = cls(
            slack_bot_token=required("slack_bot_token"),
            slack_app_token=required("slack_app_token"),
            spool_folder=Path(str(raw.get("spool_folder", "./spool"))).expanduser(),
            watch_reactions=frozenset(normalize_emoji(x) for x in watch),
            negative_reactions=frozenset(normalize_emoji(x) for x in negative),
            success_reaction=normalize_emoji(str(raw.get("success_reaction", "white_check_mark"))),
            retracted_reaction=normalize_emoji(str(raw.get("retracted_reaction", "ballot_box_with_check"))),
            privileged_users=frozenset(normalize_user_identifier(x) for x in privileged),
            ignored_users=frozenset(normalize_user_identifier(x) for x in ignored),
            file_max=parse_size(raw.get("file_max", DEFAULT_MAX_BYTES), "file_max"),
            attachments_max=parse_size(raw.get("attachments_max", DEFAULT_MAX_BYTES), "attachments_max"),
            immich_url=str(immich_url).rstrip("/") if immich_url else None,
            immich_api_key=str(immich_key) if immich_key else None,
            immich_timeout_seconds=float(raw.get("immich_timeout_seconds", 60)),
            font_path=str(raw["font_path"]) if raw.get("font_path") else None,
            font_size=int(raw.get("font_size", 28)),
            margin=int(raw.get("margin", 16)),
            jpeg_quality=int(raw.get("jpeg_quality", 95)),
            log_level=str(raw.get("log_level", "INFO")).upper(),
        )
        if not 1 <= settings.jpeg_quality <= 100:
            raise ValueError("jpeg_quality must be between 1 and 100")
        if settings.font_size < 8 or settings.margin < 0:
            raise ValueError("font_size must be >= 8 and margin must be >= 0")
        if not settings.watch_reactions:
            raise ValueError("watch_reactions must contain at least one reaction")
        if not settings.negative_reactions:
            raise ValueError("negative_reactions must contain at least one reaction")
        settings.spool_folder.mkdir(parents=True, exist_ok=True)
        return settings


@dataclass(frozen=True, init=False)
class ProcessedFile:
    digest: str
    asset_path: Path
    xmp_path: Path
    mime_type: str = "image/jpeg"
    source_size: int = 0
    asset_id: str | None = None

    def __init__(
        self,
        digest: str,
        asset_path: Path | None = None,
        xmp_path: Path | None = None,
        mime_type: str = "image/jpeg",
        source_size: int = 0,
        asset_id: str | None = None,
        *,
        jpg_path: Path | None = None,
    ) -> None:
        if asset_path is not None and jpg_path is not None and asset_path != jpg_path:
            raise ValueError("asset_path and jpg_path refer to different files")
        selected_path = asset_path if asset_path is not None else jpg_path
        if selected_path is None or xmp_path is None:
            raise TypeError("ProcessedFile requires asset_path (or legacy jpg_path) and xmp_path")
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "asset_path", Path(selected_path))
        object.__setattr__(self, "xmp_path", Path(xmp_path))
        object.__setattr__(self, "mime_type", mime_type)
        object.__setattr__(self, "source_size", source_size)
        object.__setattr__(self, "asset_id", asset_id)

    @property
    def jpg_path(self) -> Path:
        """Backward-compatible alias for callers written before video support."""
        return self.asset_path


@dataclass(frozen=True)
class MediaType:
    extension: str
    mime_type: str
    is_image: bool


class FileTooLargeError(ValueError):
    pass


def read_string_list(raw: dict[str, Any], name: str, default: list[str]) -> list[str]:
    value = raw.get(name)
    if value is None or value == []:
        value = default
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a string or list of strings")
    return value


def parse_size(value: Any, name: str = "size") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive byte count or size such as 25MB")
    if isinstance(value, int):
        size = value
    elif isinstance(value, float):
        size = int(value)
    elif isinstance(value, str):
        match = SIZE_RE.fullmatch(value)
        if not match:
            raise ValueError(f"{name} must be a positive byte count or size such as 25MB")
        number = float(match.group(1))
        unit = (match.group(2) or "B").upper()
        powers = {
            "B": 0,
            "KB": 1,
            "KIB": 1,
            "MB": 2,
            "MIB": 2,
            "GB": 3,
            "GIB": 3,
            "TB": 4,
            "TIB": 4,
        }
        size = int(number * (1024 ** powers[unit]))
    else:
        raise ValueError(f"{name} must be a positive byte count or size such as 25MB")
    if size <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return size


def normalize_emoji(value: str) -> str:
    value = value.strip().strip(":").strip()
    return SKIN_TONE_RE.sub("", value).rstrip(":")


def normalize_user_identifier(value: str) -> str:
    return value.strip().lstrip("@").casefold()


def safe_path_component(value: str, fallback: str = "unknown") -> str:
    value = value.strip().lstrip("#@")
    value = SAFE_COMPONENT_RE.sub("_", value).strip("._-")
    return value or fallback


def clean_description(text: str) -> str:
    text = html.unescape(text or "")
    text = SLACK_LINK_RE.sub(lambda m: m.group(2), text)
    text = SLACK_ENTITY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}", text)
    text = TAG_RE.sub("", text)
    text = "".join(ch for ch in text if ord(ch) < 128 and (ch.isprintable() or ch in "\n\t"))
    return " ".join(text.split())


def identify_media_type(slack_file: dict[str, Any]) -> MediaType | None:
    mimetype = str(slack_file.get("mimetype") or "").lower()
    suffix = Path(str(slack_file.get("name") or "")).suffix.lower()
    if mimetype in IMAGE_MIMES or suffix in (".jpg", ".jpeg", ".png"):
        if mimetype == "image/png" or suffix == ".png":
            return MediaType("png", "image/png", True)
        return MediaType("jpg", "image/jpeg", True)
    video = VIDEO_MIMES.get(mimetype) or VIDEO_EXTENSIONS.get(suffix)
    if video:
        return MediaType(video[0], video[1], False)
    return None


def media_type_for_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".png":
        return "image/png"
    video = VIDEO_EXTENSIONS.get(suffix)
    if video:
        return video[1]
    return "image/jpeg"


def validate_video(data: bytes, extension: str) -> None:
    if extension == "avi":
        valid = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI "
    elif extension == "mp4":
        valid = len(data) >= 12 and data[4:8] == b"ftyp"
    elif extension == "mpeg":
        valid = data.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"))
    else:
        valid = False
    if not valid:
        raise ValueError(f"malformed {extension.upper()} video")


def message_asset_prefix(message_ts: str) -> str:
    message_key = safe_path_component(message_ts.replace(".", "-"), "unknown-message")
    return f"slack-{message_key}-"


def validate_image(data: bytes) -> tuple[Image.Image, str]:
    """Validate image data and return (image, format).

    Format is 'JPEG' or 'PNG'.
    """
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.format not in ("JPEG", "PNG"):
                raise ValueError(f"expected JPEG or PNG data, got {probe.format or 'unknown'}")
            detected_format = probe.format
            probe.verify()
        image = Image.open(io.BytesIO(data))
        image.load()
        if image.format not in ("JPEG", "PNG"):
            raise ValueError("decoded image is not JPEG or PNG")
        if detected_format == "PNG" and ("A" in image.getbands() or "transparency" in image.info):
            return image.convert("RGBA"), detected_format
        return image.convert("RGB"), detected_format
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"malformed image: {exc}") from exc


def validate_jpeg(data: bytes) -> Image.Image:
    """Backward-compatible strict JPEG validator used by existing callers/tests."""
    image, detected_format = validate_image(data)
    if detected_format != "JPEG":
        raise ValueError(f"expected JPEG data, got {detected_format}")
    return image


def load_font(path: str | None, size: int) -> ImageFont.ImageFont:
    candidates = [path] if path else []
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return ImageFont.truetype(candidate, size=size)
    LOG.warning("No TrueType font found; falling back to Pillow's default font")
    return ImageFont.load_default()


def burn_overlay(image: Image.Image, lines: list[str], settings: Settings, format: str) -> bytes:
    """Render overlay text on image and save in the specified format.

    Args:
        image: PIL Image object
        lines: List of text lines to draw
        settings: Settings object with font/margin config
        format: 'JPEG' or 'PNG'
    """
    draw = ImageDraw.Draw(image, "RGBA")
    font = load_font(settings.font_path, settings.font_size)
    text = "\n".join(lines)
    bbox = draw.multiline_textbbox((0, 0), text, font=font, spacing=4, stroke_width=1)
    width = bbox[2] - bbox[0] + settings.margin * 2
    height = bbox[3] - bbox[1] + settings.margin * 2
    draw.rounded_rectangle((0, 0, width, height), radius=8, fill=(0, 0, 0, 170))
    draw.multiline_text(
        (settings.margin, settings.margin),
        text,
        font=font,
        fill=(255, 255, 255, 255),
        spacing=4,
        stroke_width=1,
        stroke_fill=(0, 0, 0, 255),
    )
    output = io.BytesIO()
    if format == "PNG":
        image.save(output, format="PNG", optimize=True)
    else:
        image.save(output, format="JPEG", quality=settings.jpeg_quality, optimize=True)
    return output.getvalue()


def insert_jpeg_comment(jpeg: bytes, comment: str) -> bytes:
    if not jpeg.startswith(JPEG_SOI):
        raise ValueError("JPEG output is missing SOI marker")
    payload = comment.encode("utf-8", errors="replace")
    if len(payload) > 65533:
        payload = payload[:65533]
    segment = b"\xff" + bytes([JPEG_COM]) + struct.pack(">H", len(payload) + 2) + payload
    return jpeg[:2] + segment + jpeg[2:]


def build_xmp(*, channel: str, handle: str, posted_at: datetime, description: str) -> bytes:
    xmpmeta = Element("{adobe:ns:meta/}xmpmeta", {"{adobe:ns:meta/}xmptk": "slack-image-spooler"})
    rdf = SubElement(xmpmeta, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF")
    desc = SubElement(rdf, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description")

    keywords = SubElement(desc, "{http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/}Keywords")
    bag = SubElement(keywords, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Bag")
    for value in (f"#{channel}", handle):
        SubElement(bag, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li").text = value

    date_value = posted_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    SubElement(desc, "{http://ns.adobe.com/xap/1.0/}CreateDate").text = date_value
    SubElement(desc, "{http://ns.adobe.com/exif/1.0/}DateTimeOriginal").text = date_value

    dc_desc = SubElement(desc, "{http://purl.org/dc/elements/1.1/}description")
    alt = SubElement(dc_desc, "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Alt")
    SubElement(
        alt,
        "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li",
        {"{http://www.w3.org/XML/1998/namespace}lang": "x-default"},
    ).text = description

    xml = tostring(xmpmeta, encoding="utf-8", xml_declaration=False)
    return b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>\n' + xml + b'\n<?xpacket end="w"?>\n'


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


class ImmichClient:
    def __init__(self, settings: Settings) -> None:
        self.url = settings.immich_url
        self.key = settings.immich_api_key
        self.timeout = settings.immich_timeout_seconds

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key)

    @property
    def headers(self) -> dict[str, str]:
        return {"x-api-key": self.key or ""}

    def upload(
        self,
        asset_path: Path,
        xmp_path: Path,
        created_at: datetime,
        mime_type: str | None = None,
    ) -> str | None:
        if not self.enabled:
            return None
        endpoint = f"{self.url}/api/assets"
        stamp = created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        data = {
            "deviceAssetId": asset_path.stem,
            "deviceId": "slack-image-spooler",
            "fileCreatedAt": stamp,
            "fileModifiedAt": stamp,
            "isFavorite": "false",
        }
        upload_mime_type = mime_type or media_type_for_path(asset_path)
        try:
            with asset_path.open("rb") as asset, xmp_path.open("rb") as xmp:
                files = {
                    "assetData": (asset_path.name, asset, upload_mime_type),
                    "sidecarData": (xmp_path.name, xmp, "application/rdf+xml"),
                }
                response = requests.post(endpoint, headers=self.headers, data=data, files=files, timeout=self.timeout)
            if response.status_code not in (200, 201):
                LOG.warning("Immich upload failed for %s: HTTP %s: %.500s", asset_path, response.status_code, response.text)
                return None
            payload = response.json()
            asset_id = payload.get("id")
            if not isinstance(asset_id, str) or not asset_id:
                LOG.warning("Immich upload response for %s did not contain an asset id", asset_path)
                return None
            return asset_id
        except (requests.RequestException, ValueError) as exc:
            LOG.warning("Immich upload failed for %s: %s", asset_path, exc)
            return None

    def search_assets_for_message(self, message_ts: str) -> list[str]:
        """Find this bot's uploads for a Slack message using Immich metadata search."""
        if not self.enabled:
            return []
        prefix = message_asset_prefix(message_ts)
        try:
            response = requests.post(
                f"{self.url}/api/search/metadata",
                headers={**self.headers, "Content-Type": "application/json"},
                json={"originalFileName": prefix, "size": 1000},
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            assets = payload.get("assets", {}) if isinstance(payload, dict) else {}
            if isinstance(assets, dict):
                items = assets.get("items", [])
            elif isinstance(assets, list):
                items = assets
            else:
                items = []
            asset_ids: list[str] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                original_name = str(item.get("originalFileName") or "")
                asset_id = item.get("id")
                if original_name.startswith(prefix) and isinstance(asset_id, str) and asset_id:
                    asset_ids.append(asset_id)
            return list(dict.fromkeys(asset_ids))
        except (requests.RequestException, ValueError, TypeError) as exc:
            LOG.warning("Could not search Immich assets for Slack message %s: %s", message_ts, exc)
            return []

    def archive_assets_for_message(self, message_ts: str) -> set[str]:
        archived: set[str] = set()
        for asset_id in self.search_assets_for_message(message_ts):
            try:
                endpoint = f"{self.url}/api/assets/{asset_id}"
                response = requests.put(
                    endpoint,
                    headers={**self.headers, "Content-Type": "application/json"},
                    json={"isArchived": True},
                    timeout=self.timeout,
                )
                # Newer Immich releases call the same state "archive" visibility.
                if response.status_code in (400, 422):
                    response = requests.put(
                        endpoint,
                        headers={**self.headers, "Content-Type": "application/json"},
                        json={"visibility": "archive"},
                        timeout=self.timeout,
                    )
                if response.status_code in (200, 204):
                    archived.add(asset_id)
                else:
                    LOG.warning(
                        "Could not archive Immich asset %s: HTTP %s: %.500s",
                        asset_id,
                        response.status_code,
                        response.text,
                    )
            except requests.RequestException as exc:
                LOG.warning("Could not archive Immich asset %s: %s", asset_id, exc)
        return archived

    def get_or_create_album(self, album_name: str) -> str | None:
        if not self.enabled:
            return None
        try:
            response = requests.get(f"{self.url}/api/albums", headers=self.headers, timeout=self.timeout)
            response.raise_for_status()
            for album in response.json():
                if album.get("albumName") == album_name and album.get("id"):
                    return str(album["id"])

            response = requests.post(
                f"{self.url}/api/albums",
                headers={**self.headers, "Content-Type": "application/json"},
                json={"albumName": album_name},
                timeout=self.timeout,
            )
            if response.status_code in (200, 201):
                album_id = response.json().get("id")
                return str(album_id) if album_id else None

            # A concurrent worker may have created it after our list request.
            if response.status_code in (400, 409):
                retry = requests.get(f"{self.url}/api/albums", headers=self.headers, timeout=self.timeout)
                retry.raise_for_status()
                for album in retry.json():
                    if album.get("albumName") == album_name and album.get("id"):
                        return str(album["id"])

            LOG.warning("Could not create Immich album %r: HTTP %s: %.500s", album_name, response.status_code, response.text)
        except (requests.RequestException, ValueError, TypeError) as exc:
            LOG.warning("Could not get or create Immich album %r: %s", album_name, exc)
        return None

    def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> bool:
        if not self.enabled or not asset_ids:
            return False
        try:
            response = requests.put(
                f"{self.url}/api/albums/{album_id}/assets",
                headers={**self.headers, "Content-Type": "application/json"},
                json={"ids": asset_ids},
                timeout=self.timeout,
            )
            if response.status_code not in (200, 201):
                LOG.warning("Could not add assets to Immich album %s: HTTP %s: %.500s", album_id, response.status_code, response.text)
                return False
            return True
        except requests.RequestException as exc:
            LOG.warning("Could not add assets to Immich album %s: %s", album_id, exc)
            return False


class SlackImageSpooler:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.immich = ImmichClient(settings)
        self.app = App(token=settings.slack_bot_token)
        self.app.event("reaction_added")(self.on_reaction_added)
        self._client_lock = threading.Lock()
        self._reaction_lock = threading.Lock()
        self._bot_user_id: str | None = None

    def on_reaction_added(self, event: dict[str, Any], client: WebClient, logger: logging.Logger) -> None:
        # Spawn background thread to avoid blocking the Socket Mode connection.
        # The event handler must return quickly to keep pings alive (default: 10s interval).
        # Note: Don't pass the request-scoped logger to the background thread;
        # use the module-level LOG instead, which is thread-safe.
        thread = threading.Thread(
            target=self._handle_reaction_async,
            args=(event, client),
            daemon=False,
        )
        thread.start()

    def _handle_reaction_async(self, event: dict[str, Any], client: WebClient) -> None:
        try:
            # Serialize reaction decisions so a negative event cannot race a
            # positive upload for the same message.
            with self._reaction_lock:
                self._handle_reaction(event, client)
        except Exception:
            # Use module-level LOG which is thread-safe, not the request-scoped logger
            LOG.exception("Unhandled error while processing reaction event")

    def _handle_reaction(self, event: dict[str, Any], client: WebClient) -> None:
        reaction = normalize_emoji(str(event.get("reaction", "")))
        item = event.get("item") or {}
        is_negative = reaction in self.settings.negative_reactions
        if (
            reaction not in self.settings.watch_reactions
            and not is_negative
        ) or item.get("type") != "message":
            return
        if item.get("channel_type") not in (None, "channel"):
            return

        channel_id = str(item.get("channel", ""))
        message_ts = str(item.get("ts", ""))
        if not channel_id or not message_ts:
            LOG.warning("reaction event missing channel or message timestamp")
            return

        with self._client_lock:
            try:
                channel_info = client.conversations_info(channel=channel_id)["channel"]
            except Exception as exc:
                LOG.warning("Could not get channel info for %s: %s", channel_id, exc)
                return

        if channel_info.get("is_private") or not channel_info.get("is_channel") or not channel_info.get("is_member"):
            LOG.warning("Skipping channel %s because it is not an invited public channel", channel_id)
            return
        channel_name = str(channel_info.get("name") or channel_id)

        message = self._fetch_message(client, channel_id, message_ts)
        if not message:
            LOG.warning("Could not find reacted-to message %s in channel %s", message_ts, channel_id)
            return

        author_id = str(message.get("user") or event.get("item_user") or "unknown")
        reactor_id = str(event.get("user") or "unknown")
        user_cache: dict[str, dict[str, Any]] = {}
        author_info = self._get_user_info(client, author_id, user_cache)
        reactor_info = self._get_user_info(client, reactor_id, user_cache)
        if self._is_ignored_user(author_id, author_info) or self._is_ignored_user(reactor_id, reactor_info):
            LOG.info("Ignoring reaction involving configured ignored Slack user")
            return

        reactor_privileged = self._is_privileged_user(reactor_id, reactor_info)
        bot_user_id = self._get_bot_user_id(client)
        has_success = self._message_has_reaction_by(message, self.settings.success_reaction, bot_user_id)
        has_retracted = self._message_has_reaction_by(message, self.settings.retracted_reaction, bot_user_id)

        if is_negative:
            if reactor_id != author_id and not reactor_privileged:
                return
            if has_success and not has_retracted:
                archived = self.immich.archive_assets_for_message(message_ts)
                if archived:
                    self._replace_success_with_retracted(client, channel_id, message_ts)
            return

        if reactor_id == author_id and not reactor_privileged:
            return
        if has_success or has_retracted:
            return
        if self._message_has_negative_veto(message, author_id, client, user_cache):
            LOG.info("Skipping message %s while a qualifying negative reaction is present", message_ts)
            return

        handle = str(author_info.get("name") or author_info.get("profile", {}).get("display_name") or author_id)
        text = str(message.get("text") or "")
        posted_at = datetime.fromtimestamp(float(message_ts), tz=timezone.utc)

        processed = self._spool_message_files(
            message=message,
            message_ts=message_ts,
            channel_name=channel_name,
            handle=handle,
            user_id=author_id,
            message_text=text,
            posted_at=posted_at,
        )
        if not processed:
            return

        # Re-read the message immediately before uploading. This catches a
        # negative reaction added while files were downloading or rendering.
        current_message = self._fetch_message(client, channel_id, message_ts)
        if not current_message:
            return
        if self._message_has_negative_veto(current_message, author_id, client, user_cache):
            return
        if self._message_has_reaction_by(current_message, self.settings.success_reaction, bot_user_id):
            return
        if self._message_has_reaction_by(current_message, self.settings.retracted_reaction, bot_user_id):
            return

        uploaded: list[ProcessedFile] = []
        if self.immich.enabled:
            for processed_file in processed:
                asset_id = self.immich.upload(
                    processed_file.asset_path,
                    processed_file.xmp_path,
                    posted_at,
                    processed_file.mime_type,
                )
                if asset_id:
                    uploaded.append(replace(processed_file, asset_id=asset_id))
        if not uploaded:
            return

        asset_ids = [item.asset_id for item in uploaded if item.asset_id]
        added_asset_ids: set[str] = set()
        for album_name in dict.fromkeys((channel_name, handle)):
            album_id = self.immich.get_or_create_album(album_name)
            if album_id and self.immich.add_assets_to_album(album_id, asset_ids):
                added_asset_ids.update(asset_ids)

        for item in uploaded:
            if item.asset_id in added_asset_ids:
                self._rename_uploaded_file(item)

        if added_asset_ids:
            with self._client_lock:
                try:
                    client.reactions_add(channel=channel_id, timestamp=message_ts, name=self.settings.success_reaction)
                except SlackApiError as exc:
                    if exc.response.get("error") != "already_reacted":
                        LOG.warning("Could not add success reaction: %s", exc)

    def _fetch_message(self, client: WebClient, channel_id: str, message_ts: str) -> dict[str, Any] | None:
        with self._client_lock:
            response = client.conversations_replies(channel=channel_id, ts=message_ts, limit=1, inclusive=True)
        for message in response.get("messages", []):
            if str(message.get("ts")) == message_ts:
                return message
        return None

    def _get_user_info(
        self,
        client: WebClient,
        user_id: str,
        cache: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        if user_id in cache:
            return cache[user_id]
        try:
            with self._client_lock:
                info = client.users_info(user=user_id).get("user", {})
        except Exception as exc:
            LOG.warning("Could not get user info for %s: %s", user_id, exc)
            info = {}
        cache[user_id] = info if isinstance(info, dict) else {}
        return cache[user_id]

    def _get_bot_user_id(self, client: WebClient) -> str:
        if self._bot_user_id:
            return self._bot_user_id
        try:
            with self._client_lock:
                response = client.auth_test()
            self._bot_user_id = str(response.get("user_id") or response.get("user") or "")
        except Exception as exc:
            LOG.warning("Could not determine bot Slack user ID: %s", exc)
            self._bot_user_id = ""
        return self._bot_user_id

    @staticmethod
    def _user_aliases(user_id: str, user_info: dict[str, Any]) -> set[str]:
        profile = user_info.get("profile", {}) if isinstance(user_info.get("profile"), dict) else {}
        values = (
            user_id,
            user_info.get("id"),
            user_info.get("name"),
            user_info.get("real_name"),
            profile.get("display_name"),
            profile.get("display_name_normalized"),
            profile.get("real_name"),
            profile.get("real_name_normalized"),
        )
        return {normalize_user_identifier(str(value)) for value in values if value}

    def _is_ignored_user(self, user_id: str, user_info: dict[str, Any]) -> bool:
        return bool(self._user_aliases(user_id, user_info) & self.settings.ignored_users)

    def _is_privileged_user(self, user_id: str, user_info: dict[str, Any]) -> bool:
        if user_info.get("is_admin") or user_info.get("is_owner") or user_info.get("is_primary_owner"):
            return True
        return bool(self._user_aliases(user_id, user_info) & self.settings.privileged_users)

    @staticmethod
    def _message_has_reaction_by(message: dict[str, Any], reaction_name: str, user_id: str) -> bool:
        if not user_id:
            return False
        for reaction in message.get("reactions") or []:
            if normalize_emoji(str(reaction.get("name") or "")) != reaction_name:
                continue
            if user_id in {str(value) for value in reaction.get("users") or []}:
                return True
        return False

    def _message_has_negative_veto(
        self,
        message: dict[str, Any],
        author_id: str,
        client: WebClient,
        cache: dict[str, dict[str, Any]],
    ) -> bool:
        for reaction in message.get("reactions") or []:
            if normalize_emoji(str(reaction.get("name") or "")) not in self.settings.negative_reactions:
                continue
            for reactor_id in {str(value) for value in reaction.get("users") or []}:
                reactor_info = self._get_user_info(client, reactor_id, cache)
                if self._is_ignored_user(reactor_id, reactor_info):
                    continue
                if reactor_id == author_id or self._is_privileged_user(reactor_id, reactor_info):
                    return True
        return False

    def _replace_success_with_retracted(self, client: WebClient, channel_id: str, message_ts: str) -> None:
        with self._client_lock:
            try:
                client.reactions_remove(
                    channel=channel_id,
                    timestamp=message_ts,
                    name=self.settings.success_reaction,
                )
            except SlackApiError as exc:
                if exc.response.get("error") != "no_reaction":
                    LOG.warning("Could not remove success reaction: %s", exc)
            try:
                client.reactions_add(
                    channel=channel_id,
                    timestamp=message_ts,
                    name=self.settings.retracted_reaction,
                )
            except SlackApiError as exc:
                if exc.response.get("error") != "already_reacted":
                    LOG.warning("Could not add retracted reaction: %s", exc)

    def _spool_message_files(
        self,
        *,
        message: dict[str, Any],
        message_ts: str,
        channel_name: str,
        handle: str,
        user_id: str,
        message_text: str,
        posted_at: datetime,
    ) -> list[ProcessedFile]:
        processed: list[ProcessedFile] = []
        accumulated_size = 0
        for slack_file in message.get("files") or []:
            media_type = identify_media_type(slack_file)
            if media_type is None:
                continue

            declared_size = self._declared_file_size(slack_file)
            if declared_size and accumulated_size + declared_size > self.settings.attachments_max:
                LOG.warning(
                    "Stopping message %s after %s bytes because the next attachment would exceed attachments_max=%s",
                    message_ts,
                    accumulated_size,
                    self.settings.attachments_max,
                )
                break
            if declared_size > self.settings.file_max:
                accumulated_size += declared_size
                LOG.warning(
                    "Skipping Slack file %s because its declared size %s exceeds file_max=%s",
                    slack_file.get("id"),
                    declared_size,
                    self.settings.file_max,
                )
                continue

            remaining_total = self.settings.attachments_max - accumulated_size
            max_download = min(self.settings.file_max, remaining_total)
            result = self._process_file(
                slack_file=slack_file,
                media_type=media_type,
                max_bytes=max_download,
                message_ts=message_ts,
                channel_name=channel_name,
                handle=handle,
                user_id=user_id,
                message_text=message_text,
                posted_at=posted_at,
            )
            actual_size = result.source_size if result is not None else declared_size
            accumulated_size += actual_size
            if result is not None:
                processed.append(result)
        return processed

    @staticmethod
    def _declared_file_size(slack_file: dict[str, Any]) -> int:
        try:
            value = int(slack_file.get("size") or 0)
        except (TypeError, ValueError):
            return 0
        return max(value, 0)

    def _download_file_limited(self, slack_file: dict[str, Any], max_bytes: int) -> bytes:
        url = slack_file.get("url_private_download") or slack_file.get("url_private")
        if not url:
            raise ValueError("file has no downloadable URL")
        response = requests.get(
            str(url),
            headers={"Authorization": f"Bearer {self.settings.slack_bot_token}"},
            timeout=60,
            stream=True,
        )
        try:
            response.raise_for_status()
            try:
                content_length = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                content_length = 0
            if content_length > max_bytes:
                raise FileTooLargeError(f"download size {content_length} exceeds limit {max_bytes}")
            chunks: list[bytes] = []
            downloaded = 0
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if downloaded > max_bytes:
                    raise FileTooLargeError(f"download size exceeds limit {max_bytes}")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            response.close()

    def _process_file(
        self,
        *,
        slack_file: dict[str, Any],
        media_type: MediaType,
        max_bytes: int,
        message_ts: str,
        channel_name: str,
        handle: str,
        user_id: str,
        message_text: str,
        posted_at: datetime,
    ) -> ProcessedFile | None:
        try:
            original = self._download_file_limited(slack_file, max_bytes)
        except (requests.RequestException, FileTooLargeError, ValueError) as exc:
            LOG.warning("Could not download Slack file %s: %s", slack_file.get("id"), exc)
            return None

        digest = xxhash.xxh3_64_hexdigest(original)
        channel_dir = self.settings.spool_folder / safe_path_component(channel_name, channel_id_fallback(channel_name))

        if media_type.is_image:
            try:
                image, image_format = validate_image(original)
            except ValueError as exc:
                LOG.warning("Skipping malformed image %s: %s", slack_file.get("id"), exc)
                return None
            extension = "png" if image_format == "PNG" else "jpg"
            mime_type = "image/png" if image_format == "PNG" else "image/jpeg"
            overlay = [f"@{handle} ({user_id})", f"#{channel_name}"]
            asset_data = burn_overlay(image, overlay, self.settings, image_format)
            if image_format == "JPEG":
                comment = f"messageID={message_ts}; channel=#{channel_name}; slack_handle=@{handle}"
                asset_data = insert_jpeg_comment(asset_data, comment)
        else:
            try:
                validate_video(original, media_type.extension)
            except ValueError as exc:
                LOG.warning("Skipping malformed video %s: %s", slack_file.get("id"), exc)
                return None
            extension = media_type.extension
            mime_type = media_type.mime_type
            asset_data = original

        prefix = message_asset_prefix(message_ts)
        asset_path = channel_dir / f"{prefix}{digest}.{extension}"
        xmp_path = channel_dir / f"{prefix}{digest}.{extension}.xmp"
        for existing_ext in SUPPORTED_EXTENSIONS:
            if any(channel_dir.glob(f"*{digest}.{existing_ext}")) or any(
                channel_dir.glob(f"*{digest}.{existing_ext}.xmp")
            ):
                LOG.warning("Skipping duplicate attachment %s; spool file already exists", digest)
                return None

        xmp = build_xmp(
            channel=channel_name,
            handle=f"@{handle}",
            posted_at=posted_at,
            description=clean_description(message_text),
        )

        try:
            atomic_write(asset_path, asset_data)
            atomic_write(xmp_path, xmp)
        except Exception:
            asset_path.unlink(missing_ok=True)
            xmp_path.unlink(missing_ok=True)
            raise

        LOG.info("Wrote %s and %s", asset_path, xmp_path)
        return ProcessedFile(
            digest=digest,
            asset_path=asset_path,
            xmp_path=xmp_path,
            mime_type=mime_type,
            source_size=len(original),
        )

    @staticmethod
    def _rename_uploaded_file(item: ProcessedFile) -> None:
        if not item.asset_id:
            return
        safe_asset_id = safe_path_component(item.asset_id, "asset")
        new_asset = item.asset_path.with_name(f"{safe_asset_id}_{item.asset_path.name}")
        new_xmp = item.xmp_path.with_name(f"{safe_asset_id}_{item.xmp_path.name}")
        try:
            if new_asset.exists() or new_xmp.exists():
                LOG.warning("Cannot rename %s because destination already exists", item.asset_path)
                return
            os.replace(item.asset_path, new_asset)
            try:
                os.replace(item.xmp_path, new_xmp)
            except Exception:
                os.replace(new_asset, item.asset_path)
                raise
            LOG.info("Renamed uploaded asset files to %s and %s", new_asset, new_xmp)
        except OSError as exc:
            LOG.warning("Could not rename files for Immich asset %s: %s", item.asset_id, exc)

    def run(self) -> None:
        LOG.info("Watching reactions: %s", ", ".join(sorted(self.settings.watch_reactions)))
        LOG.info("Negative reactions: %s", ", ".join(sorted(self.settings.negative_reactions)))
        SocketModeHandler(self.app, self.settings.slack_app_token, ping_interval=10).start()


def channel_id_fallback(channel_name: str) -> str:
    return channel_name or "unknown-channel"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Spool media from reacted-to Slack messages")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=None)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = Settings.load(args.config, args.env_file)
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    SlackImageSpooler(settings).run()


if __name__ == "__main__":
    main()
