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
| `MUSIC_DIR`    | `/music` if mounted, else `/data/music` | Where downloaded albums are saved. Mount the NAS's `music` shared folder (e.g. its `YT Snatcher` subfolder) at `/music` |
| `PARALLEL_DOWNLOADS` | `1` | How many videos download at the same time |
| `HTTPS_ONLY`   | `false` | Set to `true` when the app is served only over HTTPS |

Everything the app stores (channel list, download list, session key, and by default the videos) lives in the `/data` volume. Videos are saved as `downloads/<channel>/<title> [<id>].mp4`.

## Favourite channels

Tap the ♥ on a channel's page, or next to it on the Channels page, to make it a favourite. Favourites are listed first on the Channels page and get a small ♥ on their feed cards. The feed's **♥ Favourites** button shows only favourite channels, Shorts included, with a count of videos that arrived since you last opened it. The feed remembers which view you used last. Saved in `/data/favourites.json`, so every device sees the same favourites.

## Your time

The **⏱** counter in the top bar shows how long you've used the app today, on all devices together. Tap it for the **Your time** page: today or a week, split by video type, watching vs. scrolling the feed, when in the day you use it (bedtime hours marked), top channels and kept categories.

- Scrolling counts while the Feed or a channel page is on screen and you're scrolling or tapping (it stops after 60 seconds idle or when the tab is hidden). Watching counts while a downloaded video plays.
- Feed videos open on youtube.com, so only the visit is counted there, not the time.
- Give a channel a **video type** (Learn, Hobby, Fun, Music, Unproductive) on its page. Add, rename or remove types in Settings.
- A kept category can have a type too (on its page; sub-categories inherit it), and so can a single video (in the player).
- Anything without a type is **guessed** from the category label YouTube puts on every video ("Education", "Music", ...). Change that table in Settings. Older downloads get their label fetched slowly in the background.
- Which type wins: the video's own > its kept category > its channel > the guess > Unsorted.
- Saved in `/data/usage.json` and `/data/video_types.json`. Nothing leaves the NAS.


## Break and bedtime reminders

Shown inside the app only (no emails or notifications), on the PC and the iPhone alike. Set them up in **Settings → Break and bedtime reminders**; the **Try them out** buttons there show each one.

- **Break:** after 45 minutes of watching and feed scrolling without a 10-minute pause (all devices together), the video pauses and a card offers *Take a break*, *Finish this video first* or *Snooze 15 min*.
- **Bedtime** (21:00–06:00 by default): a wind-down banner 15 minutes before, then a calm full-screen card that pauses the video and keeps your place for tomorrow. It shows again whenever the app is opened before morning. *10 more minutes* and *Let me finish this video* give extra time.
- **Gentle or Firm**, separately for day and bedtime: Gentle cards are dismissed with a tap; Firm is a full-screen pause where more time needs a 3-second hold and is counted.
- **Strict** (a third level): like Firm, but with no "more time". At bedtime only the types ticked under *Strict still plays* (Learn and Hobby to start with) play; past a budget those videos won't play until tomorrow (or next week).
- The Settings page never shows the cards, so you can always change or switch them off there. State is kept in `/data/reminders.json`.

## Budgets, goals and two small questions

Set up in **Settings → Budgets and goals** and **Settings → Worth it and intentions**.

- **Budgets** are limits per day or week: for a video type, for scrolling the feed, or for all time in the app (Fun under 45 min a day to start with). The ⏱ counter turns amber at 80% and red past a budget. Past it, a card appears on the player (or the feed, for a scrolling budget) as strict as the time of day: Gentle can be dismissed, Firm needs a 3-second hold for 15 more minutes, Strict won't play those videos.
- **Goals** are targets per day or week, for a video type or a kept category (with its sub-categories), e.g. 3 h a week of Guitar. They only show as progress on Your time and in the weekly review.
- **Was it worth it?** When a downloaded video ends, one tap: 👍 Worth it / 👎 Meh / Skip. Your time and the weekly review show which channels you often call Meh. On by default.
- **What are you here for?** When the app is opened after half an hour away: work on a goal, continue watching, learn something (the feed shows only Learn channels), relax for a bit (a 30-minute timer) or just check what's new (the feed nudge comes after 10 minutes). Off by default; can be on in the evening only.

## Search

- **Search tab** (left of Feed): searches all of YouTube through yt-dlp. Nothing shows until you search (no trending or suggestions). 20 results, one "Show 20 more", 40 at most. Shorts follow the Shorts setting. Results from channels you follow get a ✓ Subscribed mark. Your last 10 searches are kept on the NAS (`data/searches.json`) as chips you can tap, remove one by one, or clear. Time on the Search page counts as browsing, like scrolling the feed, so Your time, breaks, the feed nudge, budgets and bedtime all apply.
- **Feed**: the search box filters the videos the app already has (about the newest 15 per channel) by title, channel name and description, as you type. Older videos aren't there; search the channel instead.
- **Channel page**: "Search this channel" uses YouTube's own channel search, so it covers all of the channel's videos.
- **Downloads**: "Search all my downloads" finds downloaded videos (Keep and Watch once) by title, channel and Keep category, as you type.

## Music

- **Search tab › Music**: finds albums on YouTube Music (band name, album name, or both). Covers, artist, year, and an "In your music" mark on albums you already have. If YouTube Music search fails, ordinary YouTube search for album playlists (`OLAK5uy_…`) is used instead.
- **Album page**: cover, songs in order with lengths, songs YouTube doesn't have, and **Download album** with the expected size. Progress ("Song 4 of 11") shows on the page.
- **Files**: M4A (AAC, as YouTube sends it, no converting), tagged with title, artist, album, album artist, track n/total and year, with the square cover embedded and saved as `cover.jpg`. Layout: `<music>/Artist/Album (Year)/01 Title.m4a`. Downloading an album again only fetches missing songs.
- **Downloading page**: an album is one row ("Song 4 of 11 · Tags and cover"), with cancel (stops after the current song; songs already saved stay), and retry or remove for failed albums.
- **My videos › Music**: a third half next to Watch once and Library. Albums grouped by artist, a search box (band, album or song title), and a purple Music part in the storage bar. Covers come from each album's `cover.jpg`, so they show without YouTube; album pages of albums you have also open from what's saved when YouTube doesn't answer.
- **Settings › Music**: where the music folder is and whether the app can write to it, the format, the folder naming, and the one-time guide to put music in the NAS's `music` shared folder.
- **Artist pages**: tap a band under Search › Music, or the band's name on an album page, for all its releases on YouTube (albums, EPs and singles, newest first), with "In your music" marks.
- **Album player**: an album you have plays right on its album page, from the music folder (no YouTube needed): Play, or tap a song. It plays the album in order and stops at the end, keeps going with the iPhone locked, and shows the song on the lock screen.
- **Paste a link**: a `music.youtube.com` album link (or any `OLAK5uy_…` album playlist link) pasted on the Downloading page opens the album page.
- **Follow a band**: Follow new releases on an artist page. Twice a day the app looks at the bands you follow; a new album or single downloads by itself, inside the Automation night window (and never while Automatic downloads are off). What was already out when you followed isn't downloaded. The list is in Settings › Music.
- **Single songs**: Search › Music also lists songs; the download button saves one song as `<music>/Artist/Singles/Title.m4a`. A pasted `music.youtube.com/watch?v=…` link does the same. Single songs play right in My videos › Music.
- **MP3**: Settings › Music › Sound format. M4A (as YouTube sends it) stays the default; MP3 is converted (VBR about 190 kbit/s) with ID3 tags and the cover. Applies to new downloads.
- **Your own playlists**: + next to a song on an album page (or Add to playlist for the whole album). Playlists show in My videos › Music, play in the app, can be reordered and renamed, and are saved as `.m3u8` files in `<music>/Playlists` with relative paths, so Audio Station can read them.
- Music is separate from videos and is never deleted automatically (not by Watch once tidy-up, nor by the storage limit). The app keeps its list in `data/music.json`.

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
