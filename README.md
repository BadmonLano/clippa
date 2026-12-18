# CLIPPA

Back up your PS5 clips and screenshots to your Windows PC automatically, before
Sony deletes them from the cloud after 14 days. Then turn any clip into a
full-screen 9:16 Short (1080x1920, no black bars) in one step.

> Unofficial and independent. Not affiliated with, endorsed or sponsored by Sony
> Interactive Entertainment. It uses the same undocumented endpoints the official
> phone app uses, so Sony could change or block them at any time. Use at your own risk.

Everything stays on your PC. Your sign-in is stored encrypted with Windows (DPAPI)
in `data\tokens.dat` and only works for your Windows user on this PC. Nothing is
uploaded anywhere.

## Before you start: turn on Auto-Upload on the PS5

CLIPPA can only see what your PS5 has uploaded to the cloud.

1. On the PS5: **Settings > Captures and Broadcasts > Captures > Auto-Upload**, turn it **on**
   (your console must be linked to the phone app; for uploads in rest mode also turn on
   Settings > System > Power Saving > Features Available in Rest Mode > Stay Connected to the Internet).
2. Only clips of **3 minutes or less** and **not 4K** (1080p or lower) get uploaded.
   Screenshots upload too. Trophy auto-captures don't.
3. Only captures made **after** Auto-Upload was switched on get uploaded. To upload an
   older clip by hand: Media Gallery > select it > Options (...) > Upload to the app.
4. The cloud keeps each capture for **14 days**, then deletes it. CLIPPA shows the
   days left on each one and warns at 3 days or less.

Cloud copies are 1080p H.264 MP4. For 4K/HDR originals or long clips, copy them from
the PS5 to a USB drive instead (Media Gallery > select > Copy to USB drive).

## Quick start (the app)

1. Double-click **`START CLIPPA.bat`**. The CLIPPA app window opens
   (the first time, it installs what it needs). The old text menu is still there as
   **`START PSN Clip Puller (Terminal).bat`**.
2. In the app, open **Account & Settings** and follow the 3 sign-in steps:
   1. In your web browser, sign in at <https://www.playstation.com>.
   2. In the **same browser**, open <https://ca.account.sony.com/api/v1/ssocookie>.
   3. You'll see `{"npsso":"...64 letters and numbers..."}`. Copy the value (copying
      the whole line is fine too).
   4. Paste it into the box in step 3 (it stays hidden) and click **Connect Account**.
   5. It says "Signed in" and how many clips and screenshots it can see.
3. Open **Pull & Watch** and click **Pull Now**. New captures download to
   `downloads\<Game>_<date>_<time>_<id>.mp4` (or `.jpg`), all in one flat folder.

**Your NPSSO code is like a password.** Never share it, post it or screenshot it.
After setup the tool doesn't keep it; it keeps only the encrypted sign-in.

## The app window

The app has five pages in the sidebar, plus a status bar at the top (Signed in or
Not signed in, how many downloads you have, and whether ffmpeg is ready).
Closing the app window (or clicking **Quit App** at the bottom of the sidebar)
cleanly stops the local server and any running Pull, Watch, Shorts render, or
Pull All Clips job. Launching CLIPPA a second time while it is already running
reopens the existing window instead of starting a second copy. Use **Ctrl+1**
through **Ctrl+5** to switch tabs quickly.

| Page | What you can do |
|---|---|
| **Pull & Watch** | See your account, download count and last pull. **Pull Now** downloads everything new; **Pull + Debug Log** does the same and writes a safe log to `logs\`. The Live Activity panel shows what the pull is doing. **Watch Mode** keeps pulling every N minutes (default 15) in the background, with an option to auto-make a 9:16 Short of each new clip. |
| **Library** | A grid of everything in `downloads\`: game, upload date, size, and days left before Sony deletes the cloud copy (when known). Search, or filter All / Videos / Screenshots. Click a clip to play it, click **Make 9:16 Short** to open it in Shorts Studio, or **Open Downloads Folder**. |
| **Messages** | Your group chats and DMs. Pick a conversation on the left to read its messages and see the clips and screenshots friends shared. **Preview** plays a shared clip (or **View** opens an image), **Save to Library** saves it into `downloads\`, **Pull All Clips** saves every shared clip and image in that conversation, and **Clips Only** hides everything except shared media. Saved items show a **Saved** badge and, for videos, **Open in Shorts Studio**. Type in **Write a reply...** and press **Send** to reply. **Auto: On** next to **Refresh** refreshes every 15 seconds; click it to pause. |
| **Shorts Studio** | Pick a video, play it, set Start and Length (or click **Use Current Time** to use the spot you're paused at), then **Render 9:16 Short**. Finished Shorts show below, click one to play it. |
| **Account & Settings** | The 3-step sign-in, **Sign Out**, ffmpeg status, and buttons to open the downloads, Shorts, logs and app folders. |

The app runs only on this PC: it listens on `127.0.0.1` and uses a fresh secret
token each time it starts, so other programs and websites can't drive it. The
app window uses Microsoft Edge (or Google Chrome) in app mode; if neither is
installed it opens in your default browser. Your NPSSO code is never shown or
logged.

## Messages (group chats and DMs)

Open **Messages** in the sidebar. The left list shows your conversations, newest
first, with search and All / Group Chats / DMs filters. Click one to load its
messages; **Load older messages** goes further back.

- Shared video clips and screenshots show as cards with a preview picture.
  **Preview** plays the clip inside the app, **View** opens an image full size.
- **Save to Library** saves that clip or image into `downloads\`, named like cloud
  downloads (`<Game>_<date>_<time>_<id>.mp4` or `.jpg`), so it shows up in
  **Library** and **Shorts Studio**. Already saved items show **Saved** instead.
- **Pull All Clips** walks back through the conversation (up to about 2,000
  messages) and saves every shared clip and image that isn't saved yet.
- Sony doesn't offer a direct MP4 download for clips shared in messages, so Clip
  Puller downloads the clip's video stream pieces and joins them into an MP4 with
  ffmpeg (no quality loss). Saving video clips from messages therefore needs
  ffmpeg, the same as Shorts. Images don't need ffmpeg.
- **Reply:** type in the **Write a reply...** box at the bottom of a conversation
  and press **Send** (or Enter). Shift+Enter adds a new line. The box and button
  are disabled while the message is sending. When it goes through, the box clears
  and your message appears at the bottom of the chat, labelled **You**. If it
  fails, a red message above the box says why and your text stays so you can try
  again. If **Clips Only** is on, the reply still sends and a note says
  "Sent. Switch to All to see it in the chat." Each conversation keeps its own
  unsent draft while you switch between chats.
- If the connection drops while sending, CLIPPA does not send again by
  itself, so your reply can't be posted twice. Check the chat before you resend.
- Replies are text only, up to 1,024 characters. CLIPPA never edits or
  deletes messages.
- **Auto-refresh:** while Messages is open and the window is visible, the chat
  list and the open conversation refresh every 15 seconds. The **Auto: On** pill
  next to **Refresh** shows this; click it to pause (**Auto: Off**) or turn it
  back on. Background refreshes never overlap, back off automatically (15s to 30s to 60s
  to 120s) with a small status note if Sony rate-limits or a network hiccup
  happens, never clear what you're typing, never interrupt a clip or image
  preview, and keep your scroll position. The
  chat only jumps to the newest message if you were already at the bottom.
- Previewed videos are cached in `data\msg_cache\` (capped at 250 MB; oldest
  previews are cleaned up automatically). You can delete that folder any time;
  it is rebuilt when you preview again.

## Terminal menu options

Use **`START PSN Clip Puller (Terminal).bat`** for the old text menu.

| Option | What it does |
|---|---|
| 1. Set up / Sign in | Installs requirements, asks for your NPSSO, signs in, checks it can see your captures. Use it again any time the tool says "sign-in needed". |
| 2. Pull now | Downloads every capture that isn't saved yet, once. Already-saved items are skipped (tracked in `data\state.json`). Prints days left before deletion. |
| 3. Watch | Keeps the window open and pulls every N minutes (default 15). Optionally makes a Short of each new clip. Ctrl+C stops it. |
| 4. Make a 9:16 Short | Drag a clip in (or press Enter for the newest one), optionally pick a start second and length. Writes `shorts\<name>_9x16.mp4`, full-frame 1080x1920 (scaled to fill, centre-cropped). Needs ffmpeg. |
| 5. Status | Shows whether you're signed in, how long until you need to sign in again, download counts, last pull time, and where ffmpeg is. |
| 6. Pull now with debug log | Same as Pull, plus writes `logs\debug_<date>_<time>.log`. Tokens, codes and cookies are stripped out, so it's safe to send for troubleshooting. |
| 7. Quit | Closes the menu. |

### Command line

```
python clip_puller.py setup
python clip_puller.py pull [--short] [--debug]
python clip_puller.py watch [--every 15] [--short]
python clip_puller.py pull --watch --every 30        (same as watch)
python clip_puller.py short [FILE] [--start 12] [--length 30]
python clip_puller.py status
python clip_puller.py signout
python clip_puller.py --help
```

YouTube Shorts can be up to 3 minutes. PS5 cloud clips are already 3 minutes or less.

## ffmpeg (only needed for Shorts)

Pulling works without ffmpeg. For Shorts, CLIPPA looks for ffmpeg in this order:
`--ffmpeg <path>`, the `FFMPEG` environment variable, your PATH, an `ffmpeg\` folder
inside this tool, a `software\ffmpeg\bin\` folder in any parent folder, then the
`imageio-ffmpeg` Python package. To install it: `winget install Gyan.FFmpeg`.

## Troubleshooting

| Message | Fix |
|---|---|
| **SIGN-IN NEEDED: Sony rejected that NPSSO code (Sony code 4165)** | The code expired or you copied the wrong thing. Sign in at playstation.com again, reopen the ssocookie page, copy the fresh 64-character value. Make sure you're signed in to the right account in that same browser. |
| **SIGN-IN NEEDED: Your saved sign-in expired or was revoked** | Normal every so often (about 2 months, sooner if you sign out of playstation.com or change your password). Run Set up / Sign in again. |
| **SIGN-IN PROBLEM: Sony refused the app's login client (4102)** | Sony's side, not your account. Turn off any VPN and retry later. If it keeps happening, send a debug log. |
| **Sony refused the access token (403 Invalid PSN scope) even right after a fresh sign-in token** | Sign in once more. If it repeats, Sony changed what the token is allowed to do; send a debug log. |
| **SLOW DOWN: Sony is rate-limiting requests (429)** | Wait about 15 minutes. In watch mode use a longer interval (`--every 30`). |
| **SONY CHANGED SOMETHING: ...** | Sony changed an endpoint or its answer. Run option 6 and send the newest file from `logs\`. |
| Cloud has 0 videos | Auto-Upload is off, the clip is over 3 minutes or 4K, or it was made before Auto-Upload was on. Make a new short clip and wait a minute. |
| "not downloadable: Sony is still processing it" | Just uploaded. It'll download on the next pull. |
| "CDN refused the download" | The download cookies expired. The tool refreshes them once automatically; if it still fails, pull again. |
| "Couldn't decrypt the saved sign-in" | The sign-in was made by another Windows user or PC. Run Set up / Sign in again. |
| Shorts: "ffmpeg wasn't found" | See the ffmpeg section above. |

To remove your sign-in from this PC: `python clip_puller.py signout`, then also sign out of
playstation.com in your browser to fully revoke it.

## Files and folders

```
START CLIPPA.bat   opens the CLIPPA app window
START PSN Clip Puller (Terminal).bat   the old text menu (options 1-7)
app_ui.py                   the app (local server on 127.0.0.1)
ui\index.html               the app's screens
clip_puller.py              main program (commands, pulling, state)
psn_api.py                  sign-in, gallery listing, downloads, error handling
token_store.py              encrypted sign-in storage (Windows DPAPI)
shorts.py                   9:16 Short maker (ffmpeg)
messages.py                 group chats and DMs: list, read, save shared clips, send replies
debuglog.py                 sanitized debug logging
tests\                      offline unit tests, including the app (python -m unittest discover -s tests)
data\                       your sign-in (tokens.dat), state.json, message preview cache   [gitignored]
downloads\                  your clips and screenshots, all in one folder   [gitignored]
shorts\                     9:16 Shorts   [gitignored]
logs\                       rotating app log (app.log) and debug logs   [gitignored]
```

## License

MIT. See `LICENSE`. Not affiliated with Sony.
