## Disclaimer

This project is for educational and research purposes only: it explores how MPRIS,
D-Bus and PipeWire work on Linux. It is not affiliated with, endorsed by, or connected
to Spotify.

Recording streamed music may violate Spotify's Terms of Use and copyright law where
you live. You are solely responsible for how you use this software. Do not use it to
share recordings or to avoid paying for music. The software is provided "as is",
without warranty of any kind.

# spotify-capture

Records every song from the **Spotify desktop app** on Linux as an individual file,
automatically — no manual clicking. It watches Spotify's MPRIS metadata over D-Bus and
taps the PipeWire stream node directly while a track plays, saving one FLAC per song
(tagged with title, artists, album, track number and the album cover) into the folder set in
`config.toml`. With a Spotify Web API app it also gets *all* artists of a song (see below).

```
[23:15:14] Watching Spotify. Recording target='spotify'. Ctrl+C to stop.
[23:15:14] Now playing: Stito - SPECTRE
[23:15:14] Routed Spotify -> CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX)): Digital Output (S/PDIF). ...
[23:15:34] Saved: captures/Stito - SPECTRE.flac
[23:15:35] Now playing: LENNSKO - zenzakan.wav
[23:18:14] Saved: captures/LENNSKO - zenzakan.wav.flac
```

## Requirements

- Linux with **PipeWire + WirePlumber** (uses `pw-record`, `pw-dump`, `pw-metadata`, `pw-cli`, `wpctl`)
- **Spotify desktop app** running (the snap version works; MPRIS is enabled by default)
- **[uv](https://docs.astral.sh/uv/)** for the Python environment (Python 3.12, only dep: `dbus-next`)
- A static `ffmpeg` in `bin/` (already vendored — makes the FLAC files; without it songs stay WAV)

## Setup

```bash
cd spotify-capture
uv sync          # creates .venv with Python 3.12 + dbus-next
```

## Recording

```bash
uv run spotify-capture            # or: ./capture.py

# recommended: full-quality captures, and Spotify plays through an output you pick (it asks which)
uv run spotify-capture --force-volume --reroute
```

`uv run spotify-capture --help` lists the options.

Stop with **Ctrl+C**. The song playing at that moment is cut off, so its recording is deleted
(also when it is paused part way); it is kept only if it got recorded to the end. Closing the
terminal or logging out does the same.

### Flags & environment variables

| Flag / Env | What it does |
|---|---|
| `--force-volume` | Pins the Spotify stream node volume to 100% while running and restores it on exit. The GNOME per-app slider controls this node, and the recording tap is *after* it — so a low/muted slider would otherwise record silence. Use your **system/sink** volume for listening level instead. |
| `--reroute` (or `SPOTIFY_CAPTURE_REROUTE=1`) | Asks at the start which of your PC's audio outputs Spotify should play through (every output of every sound card), and moves its stream there while running; switches the sound card over if needed; restores everything on exit. See below. |
| `SPOTIFY_CAPTURE_TARGET` | Override the pw-record target name (default: `spotify`). Note: use the node *name*, not its numeric ID — `pw-record --target 77` produces empty files. |

### Where the songs go (`config.toml`)

```toml
output_dir = "~/Music/Spotify"
```

`config.toml` next to `capture.py` sets the folder for the finished FLAC files (default:
`captures/`). `~` is your home folder, a relative path is inside the project folder, and
the folder is created if needed. A mistake in the file stops the program at the start with
a message, so songs never end up somewhere unexpected.

### All artists (`credentials.toml`)

Spotify's Linux app tells other programs only the **first** artist of a song. To get all of
them, the program asks the **Spotify Web API**, which needs a free developer app:

1. Open <https://developer.spotify.com/dashboard>, log in and click **Create app**.
2. Any name and description. Redirect URI: `http://127.0.0.1:8888/callback` (the form wants
   one; it isn't used). Tick **Web API**, accept the terms, save.
3. In the app's **Settings**, copy the **Client ID** and the **Client secret**.
4. Copy `credentials.example.toml` to `credentials.toml` and put both in.
   `credentials.toml` is in `.gitignore`: keep it private. If git ever lists it as changed,
   it got committed by mistake: `git rm --cached credentials.toml` and commit (the file stays
   on your disk). The CI fails if it is ever committed.

Then every FLAC gets all artists (in its file name too), the album artists, the release date
and the ISRC. Only public song data is read, nothing about your account. If a lookup fails
(no network, wrong secret, ...), the song is saved with what the app reported, and the log
says why.

### What gets recorded

- One FLAC per track, named `Artist - Title.flac` (sanitized); duplicates get ` (2)`, ` (3)`…
  Tags: title, artist, album, album artist, track and disc number, the Spotify link, and the
  album cover (downloaded from the link Spotify gives; without it if that fails).
- The FLAC holds exactly the recorded audio (lossless) in about two thirds of the WAV's size.
- Every song is recorded from its very first moment: the recorder starts as soon as Spotify
  says a song plays, even before Spotify's audio stream is there, and is connected to the
  stream the moment it appears.
- **Native sample rate** of the stream (44.1 kHz for Spotify), 24-bit (`pw-record` would
  otherwise default to 48 kHz). See below for bit-perfect copies.
- While a song records, and while it is paused, it is a WAV in `captures/`. Once it is over,
  a helper process makes the FLAC and deletes the WAV when the FLAC is safely written; if
  the PC dies in between, the next start finishes it.
- Pauses split a track into segments that are concatenated losslessly on resume;
  pause/resume continues the same file.
- After a crash in the middle of a song, its recording is saved as
  `captures/Artist - Title (incomplete).wav` (it stays a WAV: it is no whole song).
- Tracks without a `/track/` URI (ad slots) get an `_ad_` filename prefix.
- Every saved song gets a length check: see below.

### Songs that didn't come out whole (`captures/length-check.log`)

Every saved song is compared with its length on Spotify. If its file is more than 2 seconds
shorter or longer, or if a song played without anything getting recorded, the console says so
and a line goes into `captures/length-check.log`: when, which file, what is wrong, and the
song's Spotify link (to play it again and get a whole recording).

```
2026-12-14 19:22:03  captures/Band - Skipped.flac  0:02.0 of 3:20.0, 3:18.0 short: only part of it played while recording (skipped?)  https://open.spotify.com/track/...
2026-12-14 19:22:09  captures/Band - Silent.flac  2:20.3 of 2:30.0, 0:09.7 short: about 0:09.5 of what played didn't get recorded  https://open.spotify.com/track/...
2026-12-14 19:31:40  captures/Band - Again.flac  7:30.0 of 3:45.0, 3:45.0 too long (repeated or rewound?)  https://open.spotify.com/track/...
2026-12-14 19:40:12  Band - Lost (not saved)  nothing got recorded, though it played for 3:12.0 (Spotify's audio never came?)  https://open.spotify.com/track/...
```

What the reasons mean (the recorder runs while a song plays, so how long it ran tells them apart):

- **only part of it played while recording**: the file has everything that played, but not
  the whole song: it was skipped or sought forward, it was already playing when the program
  started, or the program was stopped near its end. Not a recording problem.
- **... of what played didn't get recorded**: the song played, but audio got lost, for
  example because Spotify's stream came late (see "Spotify stream node ..." below) or the
  recorder stopped.
- **too long**: the song played twice in one go (repeat one) or was rewound.
- **nothing got recorded**: Spotify said it played, but its audio never came, for example
  because it played on another device.

Files are kept either way. Ads aren't checked.

### Bit-perfect recordings

PipeWire runs at 48 kHz by default, so Spotify's 44.1 kHz audio is converted to 48 kHz and
back on its way to the recorder: not audible, but no longer bit for bit what Spotify sent.
Allowing 44.1 kHz fixes that (restarting PipeWire stops all sound for a moment):

```bash
mkdir -p ~/.config/pipewire/pipewire.conf.d
printf 'context.properties = {\n    default.clock.allowed-rates = [ 44100 48000 ]\n}\n' > ~/.config/pipewire/pipewire.conf.d/10-rates.conf
systemctl --user restart pipewire pipewire-pulse wireplumber
```
How big the change is: Spotify's desktop app hands PipeWire 32-bit float at 44.1 kHz. In a
test with a tone, the detour through 48 kHz changed the recording by about -150 dBFS, some
144 dB below the music: far below what anyone can hear, but not bit for bit. It matters if
you want exact copies, for example of Spotify's lossless streams. (A single tone doesn't show
small level changes near the top of the range, around 20-22 kHz, where conversion filters do
the most; the setting above avoids those too.)

Each output picks its own rate when it starts playing, and keeps it while it plays. So
Spotify keeps 44.1 kHz on an output of its own, such as the Xonar's S/PDIF with `--reroute`,
even while other apps play at 48 kHz on another output. If it shares an output with
something that already plays at 48 kHz, it is converted after all. Changing an output's rate
interrupts it for a moment: a receiver on an S/PDIF output may mute briefly while it locks on.

### Spotify settings for clean recordings

- **Normalize volume** off: otherwise Spotify changes each song's loudness.
- **Crossfade** 0 s and **Automix** off: otherwise song ends land in the next song's file.
- Streaming quality as high as your account allows, and **Auto adjust quality** off.
- Spotify's own volume (in the app or its slider in GNOME's sound settings) at 100%, or
  use `--force-volume`. The system volume doesn't affect the recording.

## Playing Spotify through another output (`--reroute`)

Goal: listen to something else (e.g. VLC on your main/HDMI output) while Spotify plays
out of another output — for example the Xonar's S/PDIF, which is silent in the room if
nothing is plugged into it — *and* keep recording at full quality.

At the start, `--reroute` lists the audio outputs of your PC, as the sound settings do:
every output of every sound card (also those its current profile doesn't use), and other
outputs such as virtual ones. The default output is marked. Then it asks which one Spotify
should play through:

```
$ uv run spotify-capture --force-volume --reroute
Which output should Spotify play through while recording? (Ctrl+C quits)
  1) CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX)): Analog Output / Headphones 1  (switches the card over)
  2) CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX)): Analog Output / Headphones 2  (switches the card over)
  3) CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX)): Analog Output / Speaker  (switches the card over)
  4) CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX)): Digital Output (S/PDIF)
  5) GB202 High Definition Audio Controller: HDMI / DisplayPort (LG TV SSCR2)  (default)
Output (1-5): 1
```

The list is sorted by name, so the numbers stay the same as long as the same outputs are
there. It needs an answer, so start it in a terminal (or pipe the number in:
`echo 1 | uv run spotify-capture --reroute`).

**"switches the card over":** a sound card can only play through the outputs of its active
*profile*. The Xonar, for one, plays either through its analog outputs (speaker or
headphones) or through its S/PDIF, not both at once. Choosing such an output switches the
card to a profile that has it (keeping what else it can, like its input) while the program
runs, and back when it stops, just like choosing it in the sound settings and back again.
Meanwhile the card's other outputs can't be used. WirePlumber is told not to save the
switch, so after a restart the card starts as before; and if the program dies, its next
start switches the card back (a note in `captures/` keeps track until then).

How it works: WirePlumber's linking policy honors a `target.object` metadata entry per
stream node, which moves streams between devices live. The program sets it to the output's
node *name* (WirePlumber would remember a numeric target on disk, so after a crash Spotify
could stay on the chosen output) and removes it on exit. Switching a card over sets its
profile and port the way the sound settings do, but marked as not to be saved:

```bash
pw-cli set-param <card-id> Profile '{"index": 2, "save": false}'             # switch the card over
pw-cli set-param <card-id> Route '{"index": 5, "device": 6, "save": false}'  # ... to the chosen output
pw-metadata <spotify-node-id> target.object <sink-node-name> String         # play through it
pw-metadata -d <spotify-node-id> target.object                               # restore on exit
```

- The outputs are read with `pw-dump` at every start; Spotify's stream is moved as soon as it
  appears, before it plays (node IDs change across restarts).
- If Spotify recreates its stream node mid-capture, routing is re-applied automatically.
- The recording taps the **stream node itself** (before any sink), so where you listen has
  zero effect on capture quality or volume.

## Converting older WAVs to FLAC / OGG

New recordings are FLAC files already. `convert.sh` is for WAVs from before (they get no
album tags), or for OGG:

```bash
./convert.sh            # WAV -> FLAC (captures-flac/)
./convert.sh ogg        # WAV -> OGG Vorbis q6 (captures-ogg/)
./convert.sh flac --normalize   # peak-normalize to -1.5 dBTP first
```

`--normalize` rescues old recordings made with the Spotify slider turned down; it is not
needed when capturing with `--force-volume`.

## How it works (internals)

1. `cli` reads the settings, makes sure only one copy runs, asks which output to play
   through (`--reroute`), saves what a crash left behind, and connects to Spotify over D-Bus
   (`mpris`).
2. `session` reads Spotify's `Metadata` and `PlaybackStatus` once per second, and right away
   when Spotify signals a change.
3. When a song starts, it records it with
   `pw-record --format s24 --rate <native> --target spotify` into
   `captures/Artist - Title.wav.part1` (`recording`) right away: `pw-record` waits for
   Spotify's stream if it isn't there yet. Until the stream is there it is looked for every
   10 ms with `pw-dump` (`pipewire`); then its volume is pinned and/or it is routed.
4. On a pause the parts become `Artist - Title.wav`; when the song goes on, it goes on in
   that file.
5. When a song is over, a helper process (`python -m spotify_capture --flac-job`) makes the
   FLAC (`flac`): tags, cover, all artists from the Web API (`spotify_api`). The WAV is
   deleted once the FLAC is safely written. Then the FLAC's length (from its STREAMINFO
   block) is compared with the song's (`lengths`).
6. On exit (Ctrl+C/SIGTERM/terminal closed) the song playing is deleted unless it got
   recorded to the end; volume and routing are restored; the last FLAC files are finished.

## Project layout

```
spotify-capture/
├── .github/workflows/        # CI: unit tests and ruff on GitHub
├── capture.py                # starts the program: ./capture.py (same as uv run spotify-capture)
├── spotify_capture/          # the program
│   ├── cli.py                #   start-up: options, settings, lock, crash recovery, main loop
│   ├── session.py            #   the decisions: a song starts, pauses, ends, is cut off
│   ├── mpris.py              #   Spotify over D-Bus
│   ├── track.py              #   a song's info, and its file name
│   ├── recording.py          #   one song on the disk: WAV parts, pw-record, saving
│   ├── pipewire.py           #   PipeWire tools: Spotify's stream, volume, routing, pw-record
│   ├── outputs.py            #   --reroute: the PC's outputs, switching a sound card over and back
│   ├── wav.py                #   WAV headers: real length, repair, join
│   ├── files.py              #   safe file operations
│   ├── flac.py               #   FLAC files with tags and cover (helper process)
│   ├── lengths.py            #   the length check: songs that didn't come out whole
│   ├── spotify_api.py        #   Web API lookups (all artists)
│   └── config.py             #   config.toml and credentials.toml
├── tests/                    # unit tests
├── config.toml               # settings: output_dir, the folder for the FLAC files
├── credentials.example.toml  # template for credentials.toml (the Web API app)
├── convert.sh                # batch WAV -> FLAC/OGG converter (for older recordings)
├── pyproject.toml            # uv project metadata + console script
├── bin/ffmpeg                # static ffmpeg (vendored)
└── captures/                 # recordings in progress (and the default output_dir)
```

## Development

```bash
uv run python -m unittest       # unit tests: no Spotify or PipeWire needed (FLAC tests use bin/ffmpeg)
uvx ruff@0.17.7 check .         # lint (default rules, no config)
```

GitHub Actions runs both on every push to `master` and on pull requests
(`.github/workflows/tests.yml`).

The parts that need Spotify and PipeWire (recording, pausing, crashes, routing) were tested
in a private PipeWire + D-Bus sandbox with a fake Spotify; that harness is not part of the
project.

## Troubleshooting

- **"Spotify stream node not active yet, waiting..."** — Spotify says a song plays, but its
  audio stream isn't there yet. The recorder already runs and is connected the moment it
  appears, usually a fraction of a second later: "Spotify stream node active now (after 0.4 s)".
- **"Spotify stream node still not active after 10 s"** — Spotify plays somewhere else (another
  device picked in Spotify Connect), or its audio is stuck. Nothing gets recorded meanwhile;
  the program keeps waiting and says when the stream is there. If the song comes out short,
  the length check notes it.
- **"Length check: ..."** — a saved song is shorter or longer than on Spotify; see "Songs that
  didn't come out whole".
- **"Waiting for Spotify..."** — the Spotify app isn't running or MPRIS isn't reachable.
  With the snap version under a restrictive AppArmor profile, D-Bus introspection from
  unusual parents can be blocked; start the script from a normal terminal session.
- **Recordings are silent/quiet** — the GNOME per-app slider was low: use `--force-volume`
  (or keep it at 100% and control listening level via system volume).
- **"--reroute: no audio outputs found"** — PipeWire isn't running or has no outputs;
  `wpctl status` lists them under *Sinks*.
- **"--reroute: no answer"** — it was started without a terminal to ask in (from a launcher,
  or with `nohup`). Start it in a terminal, or pipe the number in.
- **"--reroute: ... didn't switch to ..."** — the sound card didn't take the profile or port
  in time; it was put back as it was. Try choosing that output in the sound settings once.
- **"Could not switch ... back"** — set the card's profile in the sound settings (or
  `pavucontrol`, tab *Configuration*). The next start tries again too.
- **Empty capture files** — you likely overrode `SPOTIFY_CAPTURE_TARGET` with a numeric ID;
  use the node name (`spotify`).
- **Only the first artist in the file name** — that is all the Spotify app reports; set up
  `credentials.toml` (see "All artists").
- **"artists from the Spotify app only: ..."** — the Web API lookup failed, for the reason
  given (for example a wrong client ID or secret in `credentials.toml`).
