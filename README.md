# YouTube Snatcher

A personal web app for browsing your YouTube subscriptions (and, soon, downloading videos for offline viewing). It uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) under the hood and runs as a single Docker container, for example on a Synology NAS.

## Status

- [x] Step 1: password-protected web app that shows the latest videos from your subscriptions
- [ ] Step 2: download videos, download queue, play downloaded videos in the browser
- [ ] Step 3: Synology NAS setup guide and remote access

## Run it

```sh
# edit APP_PASSWORD in docker-compose.yml first
docker compose up -d --build
```

Then open http://localhost:8080, log in with your `APP_PASSWORD`, and follow the instructions on the Settings page to paste your YouTube cookies.

## Settings (environment variables)

| Variable       | Default | What it does |
|----------------|---------|--------------|
| `APP_PASSWORD` | (required) | Password for logging in to the app |
| `FEED_SIZE`    | `60`    | How many recent subscription videos to show |
| `SECRET_KEY`   | auto    | Signs login sessions. Generated and stored in `/data` if not set |
| `HTTPS_ONLY`   | `false` | Set to `true` when the app is served only over HTTPS |

Everything the app stores (cookies, session key) lives in the `/data` volume.

## About YouTube sign-in

yt-dlp can't sign in to YouTube with a username and password, so the app uses cookies exported from your browser. When they expire, the app tells you, and you export fresh ones. The yt-dlp project notes that using an account with yt-dlp carries a small risk of YouTube flagging it; a secondary account subscribed to the same channels avoids that.
