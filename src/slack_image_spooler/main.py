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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

import requests
import xxhash
import yaml
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

LOG = logging.getLogger("slack_image_spooler")
JPEG_SOI = b"\xff\xd8"
JPEG_COM = 0xFE
SUPPORTED_MIMES = {"image/jpeg", "image/jpg", "image/pjpeg", "image/png"}
TAG_RE = re.compile(r"<[^>]+>")
SLACK_LINK_RE = re.compile(r"<([^>|]+)\|([^>]+)>")
SLACK_ENTITY_RE = re.compile(r"<([@#!])([A-Z0-9]+)>")
SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Settings:
    slack_bot_token: str
    slack_app_token: str
    spool_folder: Path
    watch_reactions: frozenset[str]
    success_reaction: str
    immich_url: str | None
    immich_api_key: str | None
    immich_timeout_seconds: float
    font_path: str | None
    font_size: int
    margin: int
    jpeg_quality: int
    log_level: str

    @classmethod
    def load(cls, path: Path) -> "Settings":
        with path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError("config.yaml must contain a mapping")

        def required(name: str) -> str:
            value = raw.get(name) or os.getenv(name.upper())
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"missing required setting: {name}")
            return value.strip()

        watch = raw.get("watch_reactions") or ["camera_with_flash"]
        if isinstance(watch, str):
            watch = [watch]
        if not isinstance(watch, list) or not all(isinstance(x, str) for x in watch):
            raise ValueError("watch_reactions must be a string or list of strings")

        immich_url = raw.get("immich_url")
        immich_key = raw.get("immich_api_key")
        if bool(immich_url) != bool(immich_key):
            raise ValueError(f"immich_url {immich_url} and immich_api_key must be supplied together")

        settings = cls(
            slack_bot_token=required("slack_bot_token"),
            slack_app_token=required("slack_app_token"),
            spool_folder=Path(str(raw.get("spool_folder", "./spool"))).expanduser(),
            watch_reactions=frozenset(normalize_emoji(x) for x in watch),
            success_reaction=normalize_emoji(str(raw.get("success_reaction", "white_check_mark"))),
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
        settings.spool_folder.mkdir(parents=True, exist_ok=True)
        return settings


@dataclass(frozen=True)
class ProcessedFile:
    digest: str
    jpg_path: Path
    xmp_path: Path
    asset_id: str | None = None


def normalize_emoji(value: str) -> str:
    return value.strip().strip(":").strip()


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
        return image.convert("RGB"), detected_format
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"malformed image: {exc}") from exc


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

    def upload(self, jpg_path: Path, xmp_path: Path, created_at: datetime) -> str | None:
        if not self.enabled:
            return None
        endpoint = f"{self.url}/api/assets"
        stamp = created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        data = {
            "deviceAssetId": jpg_path.stem,
            "deviceId": "slack-image-spooler",
            "fileCreatedAt": stamp,
            "fileModifiedAt": stamp,
            "isFavorite": "false",
        }
        try:
            with jpg_path.open("rb") as jpg, xmp_path.open("rb") as xmp:
                files = {
                    "assetData": (jpg_path.name, jpg, "image/jpeg"),
                    "sidecarData": (xmp_path.name, xmp, "application/rdf+xml"),
                }
                response = requests.post(endpoint, headers=self.headers, data=data, files=files, timeout=self.timeout)
            if response.status_code not in (200, 201):
                LOG.warning("Immich upload failed for %s: HTTP %s: %.500s", jpg_path, response.status_code, response.text)
                return None
            payload = response.json()
            asset_id = payload.get("id")
            if not isinstance(asset_id, str) or not asset_id:
                LOG.warning("Immich upload response for %s did not contain an asset id", jpg_path)
                return None
            return asset_id
        except (requests.RequestException, ValueError) as exc:
            LOG.warning("Immich upload failed for %s: %s", jpg_path, exc)
            return None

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
        # Lock for thread-safe WebClient API calls
        self._client_lock = threading.Lock()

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
            self._handle_reaction(event, client)
        except Exception:
            # Use module-level LOG which is thread-safe, not the request-scoped logger
            LOG.exception("Unhandled error while processing reaction event")

    def _handle_reaction(self, event: dict[str, Any], client: WebClient) -> None:
        reaction = normalize_emoji(str(event.get("reaction", "")))
        item = event.get("item") or {}
        if reaction not in self.settings.watch_reactions or item.get("type") != "message":
            return
        if item.get("channel_type") not in (None, "channel"):
            return

        channel_id = str(item.get("channel", ""))
        message_ts = str(item.get("ts", ""))
        if not channel_id or not message_ts:
            LOG.warning("reaction event missing channel or message timestamp")
            return

        # Use lock for WebClient API calls to ensure thread safety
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

        with self._client_lock:
            message = self._fetch_message(client, channel_id, message_ts)
        if not message:
            LOG.warning("Could not find reacted-to message %s in channel %s", message_ts, channel_id)
            return

        user_id = str(message.get("user") or event.get("item_user") or "unknown")

        with self._client_lock:
            try:
                user_info = client.users_info(user=user_id).get("user", {})
            except Exception as exc:
                LOG.warning("Could not get user info for %s: %s", user_id, exc)
                user_info = {}

        handle = str(user_info.get("name") or user_info.get("profile", {}).get("display_name") or user_id)
        text = str(message.get("text") or "")
        posted_at = datetime.fromtimestamp(float(message_ts), tz=timezone.utc)

        processed: list[ProcessedFile] = []
        for slack_file in message.get("files") or []:
            if not self._is_supported_image(slack_file):
                continue
            result = self._process_file(
                slack_file=slack_file,
                message_ts=message_ts,
                channel_name=channel_name,
                handle=handle,
                user_id=user_id,
                message_text=text,
                posted_at=posted_at,
            )
            if result is not None:
                processed.append(result)

        uploaded = [item for item in processed if item.asset_id]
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
        response = client.conversations_replies(channel=channel_id, ts=message_ts, limit=1, inclusive=True)
        for message in response.get("messages", []):
            if str(message.get("ts")) == message_ts:
                return message
        return None

    @staticmethod
    def _is_supported_image(slack_file: dict[str, Any]) -> bool:
        mimetype = str(slack_file.get("mimetype") or "").lower()
        name = str(slack_file.get("name") or "").lower()
        return mimetype in SUPPORTED_MIMES or name.endswith((".jpg", ".jpeg", ".png"))

    def _process_file(
        self,
        *,
        slack_file: dict[str, Any],
        message_ts: str,
        channel_name: str,
        handle: str,
        user_id: str,
        message_text: str,
        posted_at: datetime,
    ) -> ProcessedFile | None:
        url = slack_file.get("url_private_download") or slack_file.get("url_private")
        if not url:
            LOG.warning("Slack file %s has no downloadable URL", slack_file.get("id"))
            return None
        try:
            response = requests.get(
                str(url),
                headers={"Authorization": f"Bearer {self.settings.slack_bot_token}"},
                timeout=60,
            )
            response.raise_for_status()
            original = response.content
        except requests.RequestException as exc:
            LOG.warning("Could not download Slack file %s: %s", slack_file.get("id"), exc)
            return None

        digest = xxhash.xxh3_64_hexdigest(original)
        channel_dir = self.settings.spool_folder / safe_path_component(channel_name, channel_id_fallback(channel_name))

        try:
            image, image_format = validate_image(original)
        except ValueError as exc:
            LOG.warning("Skipping malformed image %s: %s", slack_file.get("id"), exc)
            return None

        # Determine file extension
        ext = "png" if image_format == "PNG" else "jpg"
        img_path = channel_dir / f"{digest}.{ext}"
        xmp_path = channel_dir / f"{digest}.{ext}.xmp"

        # Check for duplicates (check both jpg and png variants)
        if img_path.exists() or xmp_path.exists():
            LOG.warning("Skipping duplicate image %s; spool file already exists", digest)
            return None
        # Also check for existing renames with asset IDs
        for existing_ext in ("jpg", "png"):
            if any(channel_dir.glob(f"*_{digest}.{existing_ext}")) or any(channel_dir.glob(f"*_{digest}.{existing_ext}.xmp")):
                LOG.warning("Skipping duplicate image %s; spool file already exists", digest)
                return None

        overlay = [f"@{handle} ({user_id})", f"#{channel_name}"]
        rendered = burn_overlay(image, overlay, self.settings, image_format)

        # Only add JPEG comment to JPEG files
        if image_format == "JPEG":
            comment = f"messageID={message_ts}; channel=#{channel_name}; slack_handle=@{handle}"
            rendered = insert_jpeg_comment(rendered, comment)

        xmp = build_xmp(
            channel=channel_name,
            handle=f"@{handle}",
            posted_at=posted_at,
            description=clean_description(message_text),
        )

        try:
            atomic_write(img_path, rendered)
            atomic_write(xmp_path, xmp)
        except Exception:
            img_path.unlink(missing_ok=True)
            xmp_path.unlink(missing_ok=True)
            raise

        LOG.info("Wrote %s and %s", img_path, xmp_path)
        asset_id = None
        if self.immich.enabled:
            asset_id = self.immich.upload(img_path, xmp_path, posted_at)
        return ProcessedFile(digest=digest, jpg_path=img_path, xmp_path=xmp_path, asset_id=asset_id)

    @staticmethod
    def _rename_uploaded_file(item: ProcessedFile) -> None:
        if not item.asset_id:
            return
        safe_asset_id = safe_path_component(item.asset_id, "asset")
        # Extract extension from the original path to handle both .jpg and .png
        img_ext = item.jpg_path.suffix  # e.g., ".jpg" or ".png"
        xmp_ext = item.xmp_path.suffix  # e.g., ".xmp"
        new_jpg = item.jpg_path.with_name(f"{safe_asset_id}_{item.digest}{img_ext}")
        new_xmp = item.xmp_path.with_name(f"{safe_asset_id}_{item.digest}{img_ext}{xmp_ext}")
        try:
            if new_jpg.exists() or new_xmp.exists():
                LOG.warning("Cannot rename %s because destination already exists", item.jpg_path)
                return
            os.replace(item.jpg_path, new_jpg)
            try:
                os.replace(item.xmp_path, new_xmp)
            except Exception:
                os.replace(new_jpg, item.jpg_path)
                raise
            LOG.info("Renamed uploaded asset files to %s and %s", new_jpg, new_xmp)
        except OSError as exc:
            LOG.warning("Could not rename files for Immich asset %s: %s", item.asset_id, exc)

    def run(self) -> None:
        LOG.info("Watching reactions: %s", ", ".join(sorted(self.settings.watch_reactions)))
        SocketModeHandler(self.app, self.settings.slack_app_token,ping_interval=10).start()


def channel_id_fallback(channel_name: str) -> str:
    return channel_name or "unknown-channel"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Spool JPEGs from reacted-to Slack messages")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = Settings.load(args.config)
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    SlackImageSpooler(settings).run()


if __name__ == "__main__":
    main()
