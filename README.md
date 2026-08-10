# Slack Image Spooler

A Python Slack bot that watches `reaction_added` events in public channels it has joined. When a configured reaction is added to a message containing supported attachments, it:

1. Applies ignored-user, privileged-user, negative-reaction, per-file, and per-message size policies before upload.
2. Downloads supported JPEG, PNG, AVI, MP4, and MPEG files and calculates an XXH3-64 digest from the original Slack bytes.
3. Creates a spool subdirectory named for the human-readable channel, such as `spool/showoff/` for `#showoff`.
4. Skips duplicate or malformed media with a warning.
5. Burns the posting user's Slack handle/ID and channel into JPEG/PNG images; video bytes remain unchanged.
6. Embeds a JPEG COM marker containing the message timestamp, channel, and posting handle.
7. Writes `slack-<message>-<hash>.<ext>` and Immich-compatible `.<ext>.xmp` sidecars in the channel directory.
8. Optionally uploads each asset and sidecar together to Immich.
9. Creates or reuses two Immich albums: one named for the channel and one named for the posting user's Slack handle.
10. Once an uploaded asset has been added to at least one album, prefixes its local files with the Immich asset ID.
11. Adds the configured Slack success reaction when at least one uploaded asset was added to an album.
12. If the author or a privileged user later adds a negative reaction, finds the message's assets through Immich metadata search, archives them, and swaps the bot's success reaction for the configured retracted reaction.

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

See `config.example.yaml`. Emoji may be specified as `camera_with_flash` or `:camera_with_flash:`. Skin-tone suffixes are ignored when matching reactions, so `:thumbsup::skin-tone-2:` matches `:thumbsup:`.

- `watch_reactions` defaults to `camera_with_flash`.
- `negative_reactions` defaults to `thumbsdown`, `x`, and `no_entry_sign`.
- `success_reaction` defaults to `white_check_mark`; `retracted_reaction` defaults to `ballot_box_with_check`.
- `file_max` limits each supported attachment and defaults to `25MB`.
- `attachments_max` limits the cumulative supported attachments processed from one message and defaults to `25MB`. Processing stops before the next file would exceed it.
- Size values may be byte integers or strings with `B`, `KB`, `MB`, `GB`, `KiB`, `MiB`, or `GiB` suffixes. Unit suffixes use powers of 1024.
- `privileged_users` accepts Slack IDs or names. Workspace admins, owners, and primary owners are always privileged.
- `ignored_users` accepts Slack IDs or names. Reactions from them and all reactions on their posts are ignored; their posts are never uploaded.

`immich_url` should be the server root, such as `https://photos.example.com`, not a URL already ending in `/api`.

The Immich API key needs permissions to upload/read/update assets, search asset metadata, list/create albums, and add assets to albums.

## Behavior notes

- The hash is calculated before annotation, so duplicate detection remains stable for the original Slack file.
- Supported media are JPEG, PNG, AVI, MP4, and MPEG (`.mpeg`, `.mpg`, or `.mpe`).
- Channel directory names are sanitized to prevent path traversal. Normal Slack channel names remain unchanged.
- Duplicate detection also recognizes files already renamed with the Immich asset ID prefix.
- Album creation is idempotent: the bot lists existing albums first and retries the lookup if a concurrent create produces a conflict.
- An album failure does not prevent attempts to use the other album or process later media.
- Local files remain under the channel subdirectory after upload.
- Sidecars are XML content stored as `<asset filename>.xmp`.
- A positive reaction from the message author is ignored unless that author is privileged. Negative reactions from the author are always honored.
- A qualifying negative reaction vetoes uploads while it remains on the message, including after later positive reactions.
- Messages already carrying this bot's success or retracted reaction are not re-uploaded. The negative-reaction archival path is the exception for messages carrying the success reaction.

## Test

```bash
pip install pytest
PYTHONPATH=src pytest -q
```
