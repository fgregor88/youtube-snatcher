# YT Snatcher

A personal web app for browsing your YouTube subscriptions, downloading videos and music for offline use, and keeping an eye on how much time you spend. It uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) under the hood and runs as a single Docker container, for example on a Synology NAS. It works in a phone or desktop browser.

The app talks only to YouTube. There is no YouTube sign-in, no email or notifications, no analytics and no outside services: everything it stores stays in its own `/data` folder (and the music folder, if you mount one).

## What it does

- **Feed** of the newest videos from your channels, without signing in to YouTube (channels come from a Google Takeout import or links), with Favourites, Shorts on/off and stacked same-day uploads.
- **Search** all of YouTube (videos, playlists and music) inside the app.
- **Channel pages** with the channel's videos and playlists, channel search, favourite ♥, video type and Unsubscribe.
- **Downloads** that play in the browser and pick up where you left off on any device. Paste a link to download anything.
- **Snatched**: ⏳ *Temps* downloads tidy themselves up; ⭐ *Keepers* keeps videos for good in nested categories; 🎵 *Music* holds your albums.
- **Playlists**: download a whole playlist in order, follow it for new parts, "Next in playlist" in the player.
- **Automation**: auto-download new videos from channels you pick, at night, with daily limits and a storage limit.
- **Music**: album and song search, tagged M4A or MP3 downloads to a separate music folder, artist pages, your own playlists, and a music bar that keeps playing while you move around the app.
- **History**: 🎬 videos you watched and 🎵 songs you played, kept apart, with search, Resume / Download again / play again, and Settings › History to pause, choose how long to keep it, or clear it.
- **Practice tools** on the player: exact speed and Start–Stop loops.
- **Mindful use**: Your time page, break and bedtime reminders, budgets and goals, a feed nudge and a weekly review.

## Run it

```sh
# edit APP_PASSWORD in docker-compose.yml first
docker compose up -d
```

Then open http://localhost:8080, log in with your `APP_PASSWORD`, and follow the instructions on the Channels page to import your subscriptions.

## Settings

Most behaviour is set on the app's **Settings** page (saved in `/data/settings.json`): feed, download quality and parallel downloads, storage limit, auto-cleanup, break and bedtime reminders, feed nudge and weekly review, worth it and intentions, appearance (theme, time zone), music, automation, budgets and goals, video types and the login password. The environment variables below are only the starting defaults.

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

The **⏱** counter in the top bar shows how long you've used the app today, on all devices together. Tap it for the **Your time** page: today or a week, split by video type, watching vs. scrolling the feed, when in the day you use it (bedtime hours marked), top channels and Keepers categories.

- Scrolling counts while the Feed or a channel page is on screen and you're scrolling or tapping (it stops after 60 seconds idle or when the tab is hidden). Watching counts while a downloaded video plays.
- Feed videos open on youtube.com, so only the visit is counted there, not the time.
- Give a channel a **video type** (Learn, Hobby, Fun, Music, Unproductive) on its page. Add, rename or remove types in Settings.
- A Keepers category can have a type too (on its page; sub-categories inherit it), and so can a single video (in the player).
- Anything without a type is **guessed** from the category label YouTube puts on every video ("Education", "Music", ...). Change that table in Settings. Older downloads get their label fetched slowly in the background.
- Which type wins: the video's own > its Keepers category > its channel > the guess > Unsorted.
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
- **Goals** are targets per day or week, for a video type or a Keepers category (with its sub-categories), e.g. 3 h a week of Guitar. They only show as progress on Your time and in the weekly review.
- **Was it worth it?** When a downloaded video ends, one tap: 👍 Worth it / 👎 Meh / Skip. Your time and the weekly review show which channels you often call Meh. On by default.
- **What are you here for?** When the app is opened after half an hour away: work on a goal, continue watching, learn something (the feed shows only Learn channels), relax for a bit (a 30-minute timer) or just check what's new (the feed nudge comes after 10 minutes). Off by default; can be on in the evening only.

## Search

- **Search tab** (left of Feed): searches all of YouTube through yt-dlp. Nothing shows until you search (no trending or suggestions). 20 results, one "Show 20 more", 40 at most. Shorts follow the Shorts setting. Results from channels you follow get a ✓ Subscribed mark. Your last 10 searches are kept on the NAS (`data/searches.json`) as chips you can tap, remove one by one, or clear. Time on the Search page counts as browsing, like scrolling the feed, so Your time, breaks, the feed nudge, budgets and bedtime all apply.
- **Feed**: the search box filters the videos the app already has (about the newest 15 per channel) by title, channel name and description, as you type. Older videos aren't there; search the channel instead.
- **Channel page**: "Search this channel" uses YouTube's own channel search, so it covers all of the channel's videos.
- **Search tab › Playlists**: a Videos | Playlists switch finds playlists, which open in the app's playlist page.
- **Snatched**: one search box under the page title finds downloaded videos (Temps and Keepers) by title, channel and category, as you type.

## Music

- **Search tab › Music**: finds albums on YouTube Music (band name, album name, or both). Covers, artist, year, and an "In your music" mark on albums you already have. If YouTube Music search fails, ordinary YouTube search for album playlists (`OLAK5uy_…`) is used instead.
- **Album page**: cover, songs in order with lengths, songs YouTube doesn't have, and **Download album** with the expected size. Progress ("Song 4 of 11") shows on the page.
- **Files**: M4A (AAC, as YouTube sends it, no converting), tagged with title, artist, album, album artist, track n/total and year, with the square cover embedded and saved as `cover.jpg`. Layout: `<music>/Artist/Album (Year)/01 Title.m4a`. Downloading an album again only fetches missing songs.
- **Downloading page**: an album is one row ("Song 4 of 11 · Tags and cover"), with cancel (stops after the current song; songs already saved stay), and retry or remove for failed albums.
- **Snatched › Music**: a third half next to Temps and Keepers. Albums grouped by artist, a search box (band, album or song title), and a purple Music part in the storage bar. Covers come from each album's `cover.jpg`, so they show without YouTube; album pages of albums you have also open from what's saved when YouTube doesn't answer.
- **Settings › Music**: where the music folder is and whether the app can write to it, the format, the folder naming, and the one-time guide to put music in the NAS's `music` shared folder.
- **Artist pages**: tap a band under Search › Music, or the band's name on an album page, for all its releases on YouTube (albums, EPs and singles, newest first), with "In your music" marks.
- **Album player**: an album you have plays right on its album page, from the music folder (no YouTube needed): Play, or tap a song. It plays the album in order and stops at the end, keeps going with the iPhone locked, and shows the song on the lock screen.
- **Radio after the album**: a switch on the album page (on by default, one setting for all albums). When the album's last song ends, about 20 similar songs keep playing: YouTube Music's own radio for that last song (or, if that can't be read, the song's related videos), without the album's own songs, long mixes, or anything political. "Up next on Radio" under the songs shows them; tap one to play it now. The NAS fetches each radio song from YouTube just before it plays into `data/radio-cache` (the newest 40, none older than a day); they aren't kept unless you tap + (on the list or on the music bar), which saves the song as a single. Works across tab switches like the rest of the music bar. Radio songs don't go into History.
- **Paste a link**: a `music.youtube.com` album link (or any `OLAK5uy_…` album playlist link) pasted on the Downloading page opens the album page.
- **Follow a band**: Follow new releases on an artist page. Twice a day the app looks at the bands you follow; a new album or single downloads by itself, inside the Automation night window (and never while Automatic downloads are off). What was already out when you followed isn't downloaded. The list is in Settings › Music.
- **Single songs**: Search › Music also lists songs; the download button saves one song as `<music>/Artist/Singles/Title.m4a`. A pasted `music.youtube.com/watch?v=…` link does the same. Single songs play right in Snatched › Music.
- **MP3**: Settings › Music › Sound format. M4A (as YouTube sends it) stays the default; MP3 is converted (VBR about 190 kbit/s) with ID3 tags and the cover. Applies to new downloads.
- **Your own playlists**: + next to a song on an album page (or Add to playlist for the whole album). Playlists show in Snatched › Music, play in the app, can be reordered and renamed, and are saved as `.m3u8` files in `<music>/Playlists` with relative paths, so Audio Station can read them.
- **Keeps playing**: while music plays, moving between tabs doesn't stop it; the music bar stays at the bottom. Tap the cover to go back to the album or playlist; hold ⏮/⏭ to rewind or fast-forward. Opening a video pauses the song. When paused, a small ✕ on the bar closes it.
- **Popped-out videos keep playing too**: pop a video out (⧉ under the video, or the browser's own picture-in-picture) and you can move between tabs while its little window keeps playing. Closing the little window stops it; "back to tab" opens the video's page again where it is. Opening another video closes it.
- Music is separate from videos and is never deleted automatically (not by the Temps tidy-up, nor by the storage limit). The app keeps its list in `data/music.json`.

## Backup and restore

Settings › Backup keeps your Keepers and Music safe from a disaster (NAS broken, data folder lost):

- **Restore file**: one small JSON file with everything the app knows (kept videos, the category tree and filing, music albums, songs, music playlists, followed bands and playlists, channels, settings, history). Never the password. Saved every night to `data/backups` (and `<music>/_Restore files` when the music share is mounted), last 14 kept. **Save restore file** downloads one to your PC or phone; Settings shows an orange `!` when that hasn't happened for a month.
- **Restore**: on a fresh install, open the file in Settings › Backup, pick the parts (Keepers, optionally one category; Music; everything else; Watch once), press Restore. The app restarts once, rebuilds categories and playlists straight away, and downloads missing videos and albums again from YouTube. Files still in the folders (or copied back) are reused. A copy from just before the restore is saved, so it can be undone.
- **Only on your NAS**: once a week at night every kept video and downloaded song is looked up on YouTube. Ones that are gone (deleted, private) are listed, with an orange `!` on Settings, because a restore can't download them again: keep a copy of those files elsewhere.

## Downloads: Snatched and Downloading

- **Download** from a feed card, a channel page, a search result or a playlist, or paste a YouTube link on the **Downloading** page (the ⬇ button in the top bar, with a count of what's running or waiting). A pasted playlist link opens its playlist page; a pasted album link opens its album page.
- The **Downloading** page shows progress, the queue, and failed downloads with Try again.
- **Snatched** has three halves: **⏳ Temps**, **⭐ Keepers** and **🎵 Music**. The tab shows a count of new downloads you haven't seen yet.
- Downloaded videos play in the browser. Where you stopped is saved on the NAS, so a video resumes at the same spot on the iPhone and the PC. The player also shows the YouTube description and links to the channel.

## Very long videos on iPhone

An MP4 starts with a table of every picture in it, about 65 MB for a 10-hour video, which the player has to load before it can start. For downloaded videos of 2 hours or more the app therefore gives the iPhone and iPad short pieces of about 6 seconds instead (HLS, made on the fly from the same file, no conversion). It prepares a small side file for each one in `data/pieces` (usually under 1% of the video's size, removed with the video), by itself after the download and for videos you already have. Until that is ready, and on the PC, in ⌛ Practice, for videos that aren't H.264, and when Boost is on, the whole file plays as before.

## Links that open videos

Another tool (or an AI that recommends videos) can write links that open straight in the app. Replace `APP` with the address you use, for example `http://192.168.0.53:8080`.

**One video**: `APP/open?url=https://www.youtube.com/watch?v=VIDEO_ID&t=2:05`

- Downloads the video into Temps and plays it when it's ready. One you already have plays right away.
- `t` (optional) is the start time: `125`, `2:05` or `2m5s`.

**A list**: `APP/open-list?name=Ledge%20training&v=VIDEO_ID1,VIDEO_ID2@2:05,VIDEO_ID3`

- Shows the videos with ticks. **Download** saves the ticked ones to Keepers, in a category named after the list, in the list's order.
- `name` is the list's title. A later link with the same title adds to the same category.
- `v` is up to 50 video IDs separated by commas; `@2:05` after an ID sets where that video starts.

Links only work for someone logged in to the app; after logging in you land on the video. Nothing starts from a link preview.

## Temps vs. Keepers

Every download starts in **Temps** and cleans itself up: by default 7 days after you finish it, 14 days after you last played it if you stopped partway, and 30 days after download if you never started it (change these under Settings → Auto-cleanup). Tap **☆ Keepers** in the player or in Snatched and a video is kept for good. Anything due within 3 days shows under **Leaving soon**. Cleaned-up and deleted videos stay in **Recently deleted** for 30 days (only the YouTube link, title and description are kept, the file is gone), so you can download them again with one tap.

**Keepers** holds only kept videos, sorted into **categories** that can have sub-categories (for example Guitar › Scales). Add a video with **Add to Keepers…** and pick or create a category.

## Storage limit

Off by default; switch it on in **Settings → Storage limit**. Set either the most space the app may use or the least free space to leave on the NAS. When space gets close, automatic downloads wait first. If space runs out, Temps videos are deleted in this order: watched, then never started (oldest first), then started partway. Keepers and music are never touched. Leaving soon shows what would go first.

On a Synology with Snapshot Replication on the docker share, deleted videos keep using space until the snapshots expire.

## Playlists

- A channel page has a **Videos | Playlists** switch. A playlist opens in the app with its videos in order.
- **Download playlist** saves the whole playlist in order, either into its own Keepers category (named after the playlist) or into Temps. Videos you already have are skipped. Keepers shows them in playlist order with "Part N".
- **Follow** (a tick box in the same panel): every 6 hours the app looks for new parts and downloads them to the same place. The playlist tile shows "Following · N new"; **Stop following** is on the playlist page.
- **Next in playlist**: when a video from a downloaded playlist ends, the player offers the next part (Play, or Done for today). Nothing plays by itself.

## Automatic downloads

- Tap **⚡** on a channel page to download that channel's new videos by themselves. **Settings → Automation** lists those channels and followed playlists, can turn it on for all favourites, and has a master switch.
- Per channel: video length range, how many per day, Temps or a Keepers category, and an optional 720p limit. Shorts and live streams are skipped, and older videos are not fetched.
- Downloads happen inside a night window (01:00–06:00 by default), with a total per day. A forecast shows roughly how much space it uses each week.
- Mindful brakes: new auto-downloads appear in a short **Arrived for you** shelf in Temps; a channel pauses when 5 of its auto-downloads are still unwatched; Fun and Unproductive channels need an extra tick; the shelf hides at bedtime. Unopened auto-downloads are tidied up after 7 days.

## Practice tools

Under the player, the **🎸 Practice** panel sets an exact speed (25–200%, pitch kept) and **Start–Stop loops**: add as many as you like for different parts of a video and switch between them; one plays at a time. Each loop has a 🟢 start and a 🔴 end; tap one that's already set to fine-tune it in steps from 1 s down to 0.02 s. A hidden second copy of the video covers the jump back to the start, so the loop repeats without a gap (except in full screen and for loops under a second). Settings are saved per video in that browser. On the iPhone in full screen, Apple's own player is used, so the panel isn't there.

## Feed nudge and weekly review

After a while of scrolling, the feed shows a gentle nudge, and an "all caught up" line once you've seen everything new. A **weekly review** sums up the week: time per type, goals, Meh channels and automatic downloads. Set up in **Settings → Feed nudge and weekly review**.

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

Music: to put albums in the NAS's `music` shared folder (so Audio Station and Plex see them), create a `YT Snatcher` folder inside it and uncomment the `/music` line in `docker-compose.yml`.

Updating: in Container Manager, go to **Project → youtube-snatcher → Action → Build**. `pull_policy: always` in the compose file makes the NAS fetch the newest image on every build.

To build from source instead, replace the `image:` line with `build: .`.

## Remote access

The app is meant for the home network. To use it away from home, a private VPN such as [Tailscale](https://tailscale.com) on the NAS and your devices works without opening any ports. If you ever serve it over HTTPS, set `HTTPS_ONLY=true`.
