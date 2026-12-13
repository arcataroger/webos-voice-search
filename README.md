# Voice Search

A voice remote and assistant for rooted LG webOS TVs, using the Magic Remote's own
microphone. Hold a button and talk. A small overlay floats over whatever is on
screen, with live bars from your voice and the words as they're recognised.
Then the TV does what you asked:

- **Commands** ("make it louder", "pause", "switch to HDMI 2", "open YouTube")
  are carried out on the TV.
- **Things to watch** ("Stranger Things", "Ryan Gosling movies", "the show
  about the chef in Chicago") appear as a row of posters with the apps that
  have them. OK opens the title in that app. A name like "Godzilla" shows
  every title by that name, closest match first; one that's unambiguous and on
  a subscription you have just plays.
- **Videos** ("play cat videos", "cat videos on YouTube") show YouTube
  results, most watched first. A frame fills in around the first one and it
  plays after 5 seconds unless you pick another. For those few seconds you can
  also just say "play it", "the second one", "next" or "left" (the TV's
  microphone listens briefly), or hold the button and say it. Every list ends
  with a card that opens the app's own search (YouTube, Netflix) for more.
- **Inside YouTube, Netflix or Apple TV**, "search for Godzilla" or "find
  cooking videos" runs that app's own search, as LG's assistant would. "Play"
  works as everywhere else; a Netflix title, asked for while Netflix is open,
  starts playing right away.
- **Questions** get a short spoken answer.

![A spoken answer](docs/images/answer.jpg)

> **Tested only on** an LG OLED65G5 (webOS 11.2) with the Magic Remote MR25GA, using Gemini Live
> (`gemini-3.8-live`). Other webOS versions and remotes may work but haven't been tried.

> **Made with AI.** This project was written largely by an AI coding agent (Claude) and tested
> on the author's own TV. Review it before trusting it with yours.

> **You need your own Gemini API key, and you pay for what you use.** Get one from
> [Google AI Studio](https://aistudio.google.com/apikey) and enter it in the app's settings. It's
> stored only on your TV (readable by root only) and sent only to Google.

| Results | Settings |
|---|---|
| ![Results across your apps](docs/images/results.jpg) | ![Settings](docs/images/settings.jpg) |

## Install

You need a **rooted** LG webOS TV with the [Homebrew Channel](https://github.com/webosbrew/webos-homebrew-channel),
plus:

- **[LG Input Hook](https://github.com/Simon34545/lginputhook)** (`org.webosbrew.inputhook`), from
  the Homebrew Channel's own list;
- **[Remote Remapper](https://github.com/arcataroger/webos-remote-remapper)**, which gives Voice
  Search its button;
- a **Gemini API key** (above).

**From this project's own Homebrew repository** (recommended, so you get updates):

1. In the Homebrew Channel: **Settings → Repositories → Add repository**, and enter
   `https://arcataroger.github.io/webos-voice-search/apps.json`
2. Install **Voice Search** from the app list.
3. Open it from the TV's app list. It asks the Homebrew Channel for root access for its service,
   then shows its settings: choose **Gemini API key** and type or paste your key. Open it again
   after each update, so the service gets root back.
4. In **Remote Remapper**, pick a button (the AI button works well), **Give to an app → Voice
   Search**. Hold that button and speak.

**Or by hand:** download the `.ipk` from [Releases](https://github.com/arcataroger/webos-voice-search/releases)
and install it with [webOS Dev Manager](https://github.com/webosbrew/dev-manager-desktop),
`ares-install`, or over SSH, then continue at step 3.

**Before changing anything, read [docs/FINDINGS.md](docs/FINDINGS.md)**: it explains what was
learned about the TV, the remote's mic, Gemini Live and the catalog, and why things are built
this way.

## How it works

- **Button:** Voice Search is a plugin for [Remote Remapper](https://github.com/arcataroger/webos-remote-remapper).
  Give it a button there ("Give to an app" → "Voice Search: Push to talk"). LG
  Input Hook then ignores that button (so LG's own voice UI stays away), and
  it's listed in Remote Remapper's `claims.json`, which the daemon follows.
- **Microphone:** the daemon (`service/scripts/voiced.py`, root) turns the
  remote's mic on with the Bluetooth HID feature report LG's own voice input
  uses. It reads the mSBC audio from `/dev/hidraw0` and decodes it with
  BlueZ's `libsbc`. LG's voice agreement and front end aren't involved.
- **Assistant:** each press opens one Gemini Live session (`gemini-3.8-live`).
  It gets the audio as it arrives and returns the live transcript, then
  either a function call (`tv_command`, `open_app`, `search_titles`,
  `search_videos`, `search_in_app`, `pick_result`, `play_music`, `home_control`)
  or a spoken answer.
- **Actions:** `voiced.py` carries out the command: keys through Remote
  Remapper's `keyd.py`, volume and mute through `com.webos.audio`, apps
  through `applicationManager/launch`. Music and home control are recognised
  but not connected yet.
- **Catalog:** `service/scripts/catalog.py` looks the named titles up on
  JustWatch in parallel. It keeps the apps installed on the TV, best offer
  first, with webOS launch commands. `service/scripts/youtube.py` searches
  YouTube (keyless) and knows the apps' search launch commands.
- **Overlay:** `app/` is a transparent web app with `"defaultWindowType":
  "overlay"`, shown above the running app. It reads the daemon's local event
  stream (Server-Sent Events on `127.0.0.1:47900`, token-protected).
  - It draws the bars and shows the words.
  - It plays spoken answers.
  - It shows results: ← → choose, ↑ ↓ app, OK watch, Back close. OK opens the
    title through the daemon's `POST /launch`.

## Settings and development

```sh
./deploy.sh [ssh-host]   # build, install over SSH (default host alias: lgtv), elevate and start the service
```

**Keys:** the settings screen writes `GEMINI_API_KEY=...` to
`/home/root/.config/voicesearch/gemini.env` (mode 600). An optional ElevenLabs key
(`ELEVENLABS_API_KEY`, for the `elevenlabs` live-words option) goes in `elevenlabs.env` there,
or through the service's `setKey` method with `"provider": "elevenlabs"`. Never put a key in the
repo.

Releases: push a tag `vX.Y.Z` matching `app/appinfo.json`'s version; the GitHub workflow builds
the IPK, attaches it and its manifest to a release, and publishes the Homebrew repository to
GitHub Pages.

**Settings screen:** open Voice Search from the TV's app list for your API key, debug mode,
clearing debug data, "Hi LG" and muting while listening.

**All settings** (`luna://io.github.arcataroger.voicesearch.service/setConfig`; when using
`luna-send` over ssh, add `</dev/null`):

| Setting | Default | What it does |
|---|---|---|
| `engine` | `live` | `transcribe` is the older words-only mode, with `stt`: `elevenlabs` or `gemini`. |
| `live_model` | `models/gemini-3.8-live` | The Live model the assistant uses. |
| `googleSearch` | false | Lets the assistant use Google Search (slower). |
| `country` | `US` | Country for the JustWatch catalog. |
| `muteWhileListening` | false | Mutes the TV while the button is held. |
| `liveWords` | `gemini` | Shows your words while you speak, from a streaming transcriber that runs alongside the assistant, for display only (Gemini Live still hears and decides). `gemini` (`gemini-3.5-transcribe-live`, same key), `elevenlabs` (needs `elevenlabs.env`), or false: words appear on release. |
| `debug` | false | Keeps the newest 20 presses in `/home/root/.config/voicesearch/debug/`: the audio (Ogg Opus, about 2 KB a second) and a JSON record of what was heard, decided, done and said, plus the overlay's playback report. Transcripts appear in the daemon log only in debug mode. `clearDebug` (or the settings screen) deletes it all and empties the log. |
| `remote` | | The remote's Bluetooth address. |

## Tools (development)

The tools read keys from `~/.config/lgtv-voice/*.env` on the development PC, never from the repo.


- `tools/live-intent-test.mjs <model> <wav...>`: run recordings through a Live
  model in parallel. Prints the transcript, the decision, its timing and token
  use; every response is saved under `tools/results/` (git-ignored).
- `tools/elevenlabs-test.mjs`, `tools/live-transcribe-test.mjs`,
  `tools/oneshot-audio-test.mjs`: speech-to-text timing comparisons.
- `tools/justwatch-search.mjs`: try JustWatch queries.
- `tools/interpret-test.mjs`: the earlier text-interpretation test (Gemini).
- `tools/ptt-prototype.py`: the first push-to-talk prototype.

## Related projects

- [Remote Remapper](https://github.com/arcataroger/webos-remote-remapper): choose what each remote
  button does; gives Voice Search its button.
- [LG Input Hook](https://github.com/Simon34545/lginputhook): the input hook both build on.
- [Wheel Forwarder](https://github.com/arcataroger/webos-usb-forwarder): use a racing wheel plugged
  into the TV on your PC, for game streaming with Moonlight.
- [webOS Homebrew Channel](https://github.com/webosbrew/webos-homebrew-channel).

## License

MIT (see [LICENSE](LICENSE)). LG, Magic Remote, Gemini and the streaming services named here are
trademarks of their owners; this project is not affiliated with them. Title data comes from
JustWatch and YouTube at run time; nothing of theirs is stored in the repo.

