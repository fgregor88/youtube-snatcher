# YouTube Snatcher

A personal web app for browsing your YouTube subscriptions (and, soon, downloading videos for offline viewing). It uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) under the hood and runs as a single Docker container, for example on a Synology NAS.

## Status

- [x] Step 1: password-protected web app that shows the latest videos from your subscriptions (no YouTube sign-in: import your subscriptions from Google Takeout or add channels by link)
- [ ] Step 2: download videos, download queue, play downloaded videos in the browser
- [ ] Step 3: Synology NAS setup guide and remote access

## Run it

```sh
# edit APP_PASSWORD in docker-compose.yml first
docker compose up -d
```

Then open http://localhost:8080, log in with your `APP_PASSWORD`, and follow the instructions on the Channels page to import your subscriptions.

## Settings (environment variables)

| Variable       | Default | What it does |
|----------------|---------|--------------|
| `APP_PASSWORD` | (required) | Password for logging in to the app |
| `FEED_SIZE`    | `100`   | How many recent subscription videos to show |
| `CACHE_MINUTES`| `15`    | How long the feed is cached before it reloads |
| `SECRET_KEY`   | auto    | Signs login sessions. Generated and stored in `/data` if not set |
| `HTTPS_ONLY`   | `false` | Set to `true` when the app is served only over HTTPS |

Everything the app stores (channel list, session key) lives in the `/data` volume.

## How subscriptions work

The app doesn't sign in to YouTube. It keeps its own list of channels (imported once from Google Takeout's `subscriptions.csv`, or added by link) and reads each channel's public feed of recent videos. Nothing expires and no Google credentials are stored. When you subscribe to a new channel on YouTube, add it on the Channels page too.

## Synology NAS

GitHub builds a ready-made image on every push to `main` and publishes it as `ghcr.io/fgregor88/youtube-snatcher:latest`.

Setup: put `docker-compose.yml` in `docker/youtube-snatcher` with File Station, create an empty `data` folder next to it, set `APP_PASSWORD`, then in Container Manager create a Project from that folder.

Updating: in Container Manager, open **Image**, select `ghcr.io/fgregor88/youtube-snatcher`, and click **Update** (or stop the project and use **Action → Build**, which pulls the newest image).

To build from source instead, replace the `image:` line with `build: .`.
