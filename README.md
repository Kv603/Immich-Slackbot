# Slack Image Spooler

A Python Slack bot that watches `reaction_added` events in public channels it has joined. When a configured reaction is added to a message containing JPEG attachments, it:

1. Downloads each JPEG and calculates an XXH3-64 digest from the original Slack bytes.
2. Creates a spool subdirectory named for the human-readable channel, such as `spool/showoff/` for `#showoff`.
3. Skips duplicate or malformed JPEGs with a warning.
4. Burns the posting user's Slack handle/ID and channel into the top-left corner.
5. Embeds a JPEG COM marker containing the message timestamp, channel, and posting handle.
6. Writes `<hash>.jpg` and Immich-compatible `<hash>.jpg.xmp` files in the channel directory.
7. Optionally uploads the JPEG and XMP together to Immich.
8. After all images on the Slack message have been processed, creates or reuses two Immich albums: one named for the channel and one named for the posting user's Slack handle. Every successfully uploaded asset is added to both albums when possible.
9. Once an uploaded asset has been added to at least one album, renames its local files to `<assetid>_<hash>.jpg` and `<assetid>_<hash>.jpg.xmp`.
10. Adds the configured Slack success reaction when at least one uploaded asset was added to an album.

## Install

Requires Python 3.11+.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .
cp config.example.yaml config.yaml
# edit config.yaml
slack-image-spooler --config config.yaml
```

Or build the included Docker image and adapt `docker-compose.example.yml`.

## Create the Slack app

The complete manifest is in [`slack-app-manifest.yaml`](slack-app-manifest.yaml).

1. In Slack's app management page, choose **Create New App** and **From an app manifest**.
2. Paste or upload `slack-app-manifest.yaml`.
3. Under **Basic Information → App-Level Tokens**, create an app token with `connections:write` and place its `xapp-...` value in `slack_app_token`.
4. Install the app to the workspace and place its `xoxb-...` bot token in `slack_bot_token`.
5. Invite the bot to each public channel it should watch, for example `/invite @Slack Image Spooler`.

The manifest enables Socket Mode, subscribes to `reaction_added`, and requests these bot scopes:

- `channels:history`
- `channels:read`
- `files:read`
- `reactions:read`
- `reactions:write`
- `users:read`

## Configuration

Secrets may be placed directly in `config.yaml`, but omitted secret values fall back to a `.env` file beside the configuration file. Supported variables are `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `IMMICH_URL`, and `IMMICH_API_KEY`. Values explicitly set in YAML take precedence. Use `--env-file /path/to/.env` to select another file. Copy `.env.example` as a starting point and do not commit the resulting `.env`.

For Docker, mount the configuration at `/config/config.yaml`. The image defaults to reading `/config/.env`; alternatively, Docker Compose can inject the same variables with `env_file: .env`, as shown in `docker-compose.example.yml`.

See `config.example.yaml`. Emoji may be specified as `camera_with_flash` or `:camera_with_flash:`. When `watch_reactions` is absent or empty, it defaults to `camera_with_flash`; `success_reaction` defaults to `white_check_mark`.

`immich_url` should be the server root, such as `https://photos.example.com`, not a URL already ending in `/api`.

The Immich API key needs permissions to upload assets, list/create albums, and add assets to albums.

## Behavior notes

- The hash is calculated before annotation, so duplicate detection remains stable for the original Slack file.
- Channel directory names are sanitized to prevent path traversal. Normal Slack channel names remain unchanged.
- Duplicate detection also recognizes files already renamed with the Immich asset ID prefix.
- Album creation is idempotent: the bot lists existing albums first and retries the lookup if a concurrent create produces a conflict.
- An album failure does not prevent attempts to use the other album or process later images.
- Local files remain under the channel subdirectory after upload.
- The sidecar is XML content stored with the `.jpg.xmp` extension expected by Immich.

## Test

```bash
pip install pytest
PYTHONPATH=src pytest -q
```
