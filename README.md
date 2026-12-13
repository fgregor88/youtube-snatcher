# YT Snatcher

A personal web app for browsing your YouTube subscriptions (and, soon, downloading videos for offline viewing). It uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) under the hood and runs as a single Docker container, for example on a Synology NAS.

## Status

- [x] Step 1: password-protected web app that shows the latest videos from your subscriptions (no YouTube sign-in: import your subscriptions from Google Takeout or add channels by link)
- [x] Step 2: download videos, download queue, play downloaded videos in the browser
- [x] Step 3a: Synology NAS setup (see below)
- [ ] Step 3b: remote access from outside the home network

## Run it

```sh
# edit APP_PASSWORD in docker-compose.yml first
docker compose up -d
```

Then open http://localhost:8080, log in with your `APP_PASSWORD`, and follow the instructions on the Channels page to import your subscriptions.

## Settings

Most behaviour is set on the app's **Settings** page (saved in `/data/settings.json`): videos shown, check interval, Shorts, download quality, parallel downloads, theme, time zone, auto-cleanup and the login password. The environment variables below are only the starting defaults.

### Environment variables

| Variable       | Default | What it does |
|----------------|---------|--------------|
| `APP_PASSWORD` | (required) | Password for logging in to the app |
| `FEED_SIZE`    | `100`   | How many recent subscription videos to show |
| `CACHE_MINUTES`| `15`    | How long the feed is cached before it reloads |
| `SECRET_KEY`   | auto    | Signs login sessions. Generated and stored in `/data` if not set |
| `MAX_HEIGHT`   | `1080`  | Highest video quality to download (720, 1080, 1440, 2160) |
| `DOWNLOAD_DIR` | `/data/downloads` | Where videos are saved. Mount a NAS shared folder here to keep them elsewhere |
| `PARALLEL_DOWNLOADS` | `1` | How many videos download at the same time |
| `HTTPS_ONLY`   | `false` | Set to `true` when the app is served only over HTTPS |

Everything the app stores (channel list, download list, session key, and by default the videos) lives in the `/data` volume. Videos are saved as `downloads/<channel>/<title> [<id>].mp4`.

## Favourite channels

Tap the ♥ on a channel's page, or next to it on the Channels page, to make it a favourite. Favourites are listed first on the Channels page and get a small ♥ on their feed cards. The feed's **♥ Favourites** button shows only favourite channels, Shorts included, with a count of videos that arrived since you last opened it. The feed remembers which view you used last. Saved in `/data/favourites.json`, so every device sees the same favourites.

## Keep vs. Watch once

Every download starts in **Watch once** and cleans itself up: by default 7 days after you finish it, 14 days after you last played it if you stopped partway, and 30 days after download if you never started it (change these under Settings → Auto-cleanup). Tap **☆ Keep** in the player or on the Downloads page and a video is never cleaned up. Anything due within 3 days shows under **Leaving soon**. Cleaned-up and deleted videos stay in **Recently deleted** for 30 days (only the YouTube link, title and description are kept, the file is gone), so you can download them again with one tap. When this feature first starts, existing downloads get a fresh clock from that moment.

The image is rebuilt every Monday with the newest yt-dlp, because YouTube changes often and older versions stop working. Update the image on the NAS if downloads start failing.

## How subscriptions work

The app doesn't sign in to YouTube. It keeps its own list of channels (imported once from Google Takeout's `subscriptions.csv`, or added by link) and reads each channel's public feed of recent videos. Nothing expires and no Google credentials are stored. When you subscribe to a new channel on YouTube, add it on the Channels page too.

When a channel posts several videos on the same day (in the time zone set in Settings), the feed shows them as one stacked card with a "N videos" badge. Tap it to unfold the videos in place; the "1 of 3" badge on any of them folds the stack again.

## Unsubscribing

Open a channel (tap its picture or name) and press **Subscribed → Unsubscribe**. The channel is removed from the app straight away, and if you have downloaded videos from it you can choose to delete them too. The app can't unsubscribe you on YouTube itself, so the channel goes on a **Still to unsubscribe on YouTube** list at the top of the Channels page, with a button that opens it on YouTube. Tap **Done** once you've unsubscribed there.

Channels you unsubscribed from are skipped when you import `subscriptions.csv` again; adding one back by link or with **Add to my feed** brings it back.

## Synology NAS

GitHub builds a ready-made image on every push to `main` and publishes it as `ghcr.io/fgregor88/youtube-snatcher:latest`.

Setup: put `docker-compose.yml` in `docker/youtube-snatcher` with File Station, create an empty `data` folder next to it, set `APP_PASSWORD`, then in Container Manager create a Project from that folder.

Updating: in Container Manager, go to **Project → youtube-snatcher → Action → Build**. `pull_policy: always` in the compose file makes the NAS fetch the newest image on every build.

To build from source instead, replace the `image:` line with `build: .`.
