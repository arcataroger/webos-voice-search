# Findings and decisions

A running log of what we learned building Voice Search on a rooted LG webOS TV
(LG OLED65G5, webOS 11.2 / "webOS 25", Homebrew Channel, Magic Remote MR25GA).
It records the non-obvious things, so the next person (or agent) doesn't have to
dig through the webOS stack again. Small details you can rediscover quickly are
left out. **Add to it** when you learn something that cost real time, and give
it a date.

Findings about the TV in general (key injection, LG Input Hook, overlays,
Homebrew services, luna-send pitfalls) are in Remote Remapper's
[docs/FINDINGS.md](https://github.com/arcataroger/webos-remote-remapper/blob/main/docs/FINDINGS.md).

## Decisions

| # | Date | Decision | Why |
|---|---|---|---|
| D1 | 2026-12-07 | Voice Search is its own app; Remote Remapper hands it a button through a plugin hook (`claims.json`). | Keeps the remapper simple; other apps can claim buttons too. |
| D2 | 2026-12-07 | Push-to-talk only (hold to talk, a press under 250 ms cancels). No tap-to-talk, no wake word. | The user's choice; no endpointing needed, so the request ends exactly at release. Two quick taps show a "hold the button" hint. |
| D3 | 2026-12-07 | Our own capture straight from the remote's mic, not LG's voice pipeline. | LG's pipeline needs its voice EULA and LG's servers, and gives us no audio. Ours needs neither (F1). |
| D4 | 2026-12-07 | **One Gemini Live session per press does everything** (`gemini-3.8-live`): live transcript, then a function call or a spoken answer. | The user wants a simple remote with as much as possible offloaded to one provider, not an LLM stack built from parts (separate STT, classifier, interpreter). It was also the most accurate option tested (F6). |
| D5 | 2026-12-07 | Titles are looked up on JustWatch, not by the model. | The model names titles; JustWatch says where they stream and gives webOS launch commands (F8). |
| D6 | 2026-12-07 | Google Search tool off by default (`googleSearch` setting). | It added 1–4 s per request and still missed this year's releases (F7). |
| D8 | 2026-12-07 | New releases come from a JustWatch "what's new" list in the prompt, refreshed every 6 hours. | The model can't know this year's titles; the list is free, fast, and doesn't slow requests (F7). |
| D7 | 2026-12-07 | Mute while listening: available, off by default. | The remote's mic is close to the mouth; rarely needed. |
| D10 | 2026-12-07 | Words while speaking come from Gemini's streaming transcriber (`gemini-3.5-transcribe-live`) running alongside the Live session, for display only (`liveWords`; `elevenlabs` also works). | Live transcribes only after release (F5). Re-measured, Gemini's transcriber now shows first words as fast as ElevenLabs (F4), so one provider is enough. |
| D11 | 2026-12-08 | Videos (not movies or shows) come from YouTube's own web search API, keyless; every result screen ends with a card that opens an app's own search when we know how (YouTube, Netflix). A single name shows every title JustWatch finds for it, closest match first (F13), and plays at once only when it's the only title by that name. | "Play cat videos" should list several, not one; the user wants more than the top result, and a way into the app's full results (F13). |
| D12 | 2026-12-08 | Results screen: each card carries the app it plays on (the app's real icon as a badge, from the daemon's `/icon`); only other ways to watch are listed below ("Also on"), and only when there are some; app search is a button at the top right (Up); the header says what was searched and where ("Christmas music on YouTube", "Godzilla across your apps"); no key hints. | The user found the search card at the end of the row too hard to reach and the lone provider chip looked like a button that couldn't be focused. Reviewed with a second model (Fable), which agreed and added the visible search button and icon-only badges. |
| D13 | 2026-12-08 | Short-term memory: the last 3 exchanges (what was said, and what the TV did, showed or said) go into the next press's prompt as text, forgotten 60 s after the last exchange or when the overlay is closed with Back. In memory only, never saved. Still push-to-talk: no open mic after an answer; a question back stays on screen about 12 s so the user can hold the button to reply. | Follow-ups ("what about in Japan?", "the second one", "say that again") need context, and research and shipping assistants show follow-ups come within seconds. Text, not Live session resumption: it's cheaper than carrying the audio, and it tells the model what the TV actually did. The user chose 60 s. |
| D9 | 2026-12-07 | Saving presses is a `debug` mode, off by default: Opus audio plus a JSON record, newest 20, cleared from a settings screen (Voice Search in the app list). Transcripts reach the log only in debug mode. | It's what was said in the room; keep it only while testing, small, and easy to wipe. |
| D18 | 2026-12-09 | Public (MIT), app id `io.github.arcataroger.voicesearch` (was `local.voicesearch`), published through this project's own Homebrew Channel repository on GitHub Pages, like Wheel Forwarder and Remote Remapper. The service moves Remote Remapper claims from the old id to the new one and deletes the old plugin manifest at start. | webosbrew's central repository rejects apps made primarily by AI. The migration keeps an existing AI-button claim working through the rename. |
| D19 | 2026-12-09 | Other users enter their own Gemini API key in the settings screen (`setKey` writes `gemini.env`, mode 600; `status` only says whether one is set; never logged or sent back). Self-elevation through the Homebrew Channel's `elevateService` and the service's `quit`, on opening the settings screen. | So the app works from a Homebrew install with no SSH; each user pays for their own key. |

## Findings

### F1. The Magic Remote's mic can be used directly (2026-12-07)
- **Mic on:** `luna://com.webos.service.bluetooth2/hid/internal/setReport`
  `{"reportType":"feature","reportData":[249,3],"address":"<remote BT address>"}`.
  **Mic off:** `[249,4]`.
- **Audio:** arrives on `/dev/hidraw0` as 124-byte reports: `fe <seq> 00 00 ..`,
  then two mSBC frames (sync byte `0xAD` at offsets 6 and 66, 57 bytes each).
  Decode them with the TV's own BlueZ `libsbc.so.1` (`sbc_init_msbc`,
  `sbc_decode`) via ctypes, which gives 16 kHz mono 16-bit PCM.
- **Latency:** first audio arrives about 0.25 s after the press; everything stops within about 20 ms of release.
- **No EULA or LG involvement:** this works without LG's voice agreement (`voice2Allowed`), and LG's voice UI never appears.
- **LG's own flow, for reference:** keyfilters → voiceconductor `setInputEvent` →
  voiceinput `startStreaming {"deviceType":"remote","keyType":"thinQtv"}` →
  voiceinput_hidraw `setReport`. LG's voice UI gives up within 30–90 ms when it
  can't reach LG's servers, which is why it never ducks the audio.
- **EULA flag:** we flipped `voice2Allowed` once for testing. The original
  state is backed up in `/home/root/.config/remapper/eulaStatus.before.json`.
  Ask the user before flipping it again.

### F2. Overlays over any app: web app, not QML (2026-12-07)
- **What works:** a web app with `"transparent": true`,
  `"defaultWindowType": "overlay"` and `"noSplashOnLaunch": true` floats above
  whatever is running (`_WEBOS_WINDOW_TYPE_OVERLAY`), like LG's Quick Settings.
  Relaunching it delivers `webOSRelaunch` with the new launch parameters.
- **Don't use** QML through `systemUIManager/launch` (Home+'s method). On webOS
  25 it showed nothing, and the TV then crashed (`cpuAbnormal`) about 40 s later.
- **Screenshots** of `DISPLAY` don't include overlays. Ask the user to look, or
  test the page in Playwright at 1920×1080 (`window.__voice` hooks in
  `app/voice.js`).
- **Overlay to daemon:** the overlay talks to the daemon over Server-Sent
  Events on `127.0.0.1:47900` (token in `/home/root/.config/voicesearch/token`,
  passed as a launch parameter). Opening a title is `POST /launch`.
- **Open question:** whether the overlay gets arrow, OK and Back keys reliably
  while another app runs. The results panel needs them; check this first if
  the panel doesn't respond.

### F3. Python on the TV: standard library only (2026-12-07)
There's no pip and no compiled packages, so the vendor SDKs (Anthropic,
google-genai, websockets) won't install. `voiced.py` has a minimal TLS
WebSocket client (`class WS`), and makes plain HTTPS calls with `urllib`.

### F4. Speech-to-text options measured (2026-12-07)
Measured with recordings from the real remote:

| Engine | First words | Final text after release | Notes |
|---|---|---|---|
| ElevenLabs `scribe_v3_live` | ~1.5 s | ~100–150 ms | Most accurate; $0.22/h; manual commit. |
| Gemini `gemini-3.5-transcribe-live` | ~2.5 s | ~450 ms | One provider; ~$0.009/min. |

Re-measured 2026-12-07 as live words beside the Live assistant, on the TV, with the
clip fed in real time: Gemini's first words at 0.8–1.1 s (an update every ~0.5 s),
ElevenLabs at 0.4–1.1 s (every ~0.33 s); same accuracy on our clips, though
Gemini held back mid-sentence Spanish until the end.

Both are still available as `engine: "transcribe"`, with `stt` set to
`elevenlabs` or `gemini`. Since D4, the Live assistant does the transcription
itself.

### F5. Gemini Live specifics (2026-12-07)
- **Replies are audio only:** `gemini-4-live`, `gemini-3.8-live` and
  `gemini-3.1-flash-live-preview` refuse text replies (close code 1007, "response
  modalities (TEXT) not supported"). Use `responseModalities: ["AUDIO"]` plus
  `outputAudioTranscription` to also get the words.
- **No JSON-schema output,** but function calling works in Live sessions and
  serves the same purpose. Answer each `toolCall` with a `toolResponse` that has a
  status field, or the model may call the function again.
- **Push-to-talk:** set `realtimeInputConfig.automaticActivityDetection.disabled:
  true`, then send `activityStart` … audio … `activityEnd`.
  `inputAudioTranscription: {}` gives the transcript of the user, but **only
  after `activityEnd`**: the whole sentence arrives about 0.2 s after release,
  with nothing while speaking (measured 2026-12-07). Turning Live's own speech
  detection back on (long silence allowance, `audioStreamEnd` on release)
  didn't stream words either, and it misheard a clip badly. Words while
  speaking need a separate streaming speech-to-text (F4).
- **Spoken answers:** arrive as `inlineData` `audio/pcm;rate=24000`. The
  overlay plays them with Web Audio.
- **Listing Live models:** list models with `bidiGenerateContent` in
  `supportedGenerationMethods` to see what's available to the key.

### F6. Which Live model (2026-12-07)
35 real recordings (commands, apps, titles, people, descriptions, questions,
plus music and smart-home requests), all models fed in parallel
(`tools/live-intent-test.mjs`):

| Model | Correct | Median after release | Slow ones (over 3 s) |
|---|---|---|---|
| **`gemini-3.8-live`** | 35/35 | 0.59 s | 1 |
| `gemini-4-live` | ~30/35 | 0.62 s | 7 |
| `gemini-3.1-flash-live-preview` | 25/25 that ran | 0.61 s | 1 |

- **`gemini-4-live` is lazy with title lists.** For "Ryan Gosling movies" it
  returned the title "Ryan Gosling" instead of his films.
- **Spoken answers are slower:** they start 1.4–6.5 s after release, while
  function calls arrive in about 0.6–1 s.
- **Sessions:** a session is opened at the press, so setup time is hidden.
  Occasional requests take 4–6 s; a retry after about 1.5 s would help (not
  built yet).
- **Cost:** about 1,500 input tokens per request on 3.8 Live, a fraction of a cent.

### F7. New releases: give the model a "what's new" list (2026-12-07)
- **The problem:** the model names the titles, and its knowledge stops before
  this year's releases. Every model answered *Passengers* for "that new space
  movie where the guy wakes up alone on a ship" (the answer is *Project Hail
  Mary*, 2026, which JustWatch lists). The `googleSearch` tool didn't fix it
  and made searches about 4 s slower.
- **The fix:** every 6 hours the daemon fetches JustWatch's 100 most popular
  and trending titles of the last year (`catalog.new_titles`: title, year, two
  actors, an 80-character summary). It saves them to
  `/home/root/.config/voicesearch/new-titles.json` and keeps the old list if a
  refresh fails. Each session's instructions include the list. That's about
  3,400 tokens; decision time didn't change (median about 0.55 s on the 35
  recordings).
- **Side effects, and the prompt rules that fixed them:**
  - *Over-preferring the list:* "a funny Christmas movie for kids" returned
    one new release. Fixed by a concrete rule: a single title only for a
    specific plot ("that movie where…"); for a genre or mood, 8 titles with at
    most 3 from the list. Recommendations are half new, half favourites.
  - *Misheard names:* "something with Indaya" became the title "Indaya", then
    an empty list. Fixed by telling it names are often misheard (Indaya →
    Zendaya), and by a guard in the daemon (`Assistant.check`). An empty or
    name-only title list is sent back with an error. If the model then ends
    its turn without a new call (it usually does), one follow-up text message
    in the same session gets the call (about +0.6 s, only when it happens).
- **Testing tip:** `/tmp/tvtest.py` on the TV (not in the repo; easy to
  recreate) runs saved recordings through `voiced.Assistant`. Carry out only
  `search_titles` in such tests; other calls really change the TV (volume,
  power, apps).

### F8. JustWatch as the catalog (2026-12-07)
- **API:** `https://apis.justwatch.com/graphql`, unofficial and keyless, about 0.3–0.4 s per query. `popularTitles(filter: {searchQuery})`.
- **Launch commands:** `offers { deeplinkURL(platform: WEBOS) }` returns ready
  webOS launch JSON such as `{"id":"netflix","params":{"contentTarget":"..."}}`.
- **Posters:** `content.posterUrl` is a template like
  `/poster/<id>/{profile}/<slug>.{format}`. Prefix it with
  `https://images.justwatch.com` and fill in, for example, `s332` and `jpg`.
- **Plain search is bad at non-titles:** "Ryan Gosling movies" matches
  *Saving Private Ryan*. That's why the model names the titles (D5).
- **Deep links:**

  | App | Format | Status |
  |---|---|---|
  | Netflix | `{"contentTarget":"m=<id>&source_type=4"}` | Verified: opens the title page. JustWatch's own `-Q m=...` form stops at the profile picker; `catalog.py` converts it. |
  | Apple TV | `tv.apple.com` URL | Unverified: stopped at the profile picker. |
  | HBO Max | | Unverified: stopped at the profile picker. |

  Injecting OK after launch might get past profile pickers.

### F9. Controlling playback and volume (2026-12-07)
- **Volume through the Sonos Arc (HDMI ARC):**
  - Work: `com.webos.audio/volumeUp`, `volumeDown` (one step per call) and `setMuted`.
  - Doesn't reach the Sonos: `setVolume`.
  - `getVolume` reports `volume` (0–100, matching the Sonos) and `muteStatus`.
  - "Set volume to N" is therefore done in steps from the current level.
- **Keys** (play, pause, back, home, subtitles, power…) are pressed by injecting
  into the remote's input device, using Remote Remapper's `keyd.py press CODE`.
  The codes are in `KEYS` in `voiced.py`; see the remapper's findings for why
  this method.
  - While our overlay is open it has the focus and gets injected keys itself: "pause" by voice
    did nothing to YouTube (2026-12-08). So the daemon closes the overlay, waits until it's no
    longer the foreground app (~0.5 s), then presses. Pressed with no overlay, play (207) and
    pause (119) work in YouTube (checked with screenshots).
  - YouTube ignores the stop key (128); "stop" presses pause (119) instead.
  - The subtitle key (799) showed no change in YouTube on a music video (it may have no captions).
    It's a toggle, so "on" and "off" can't be told apart; changing the subtitle language has no key.
- **Inputs:** launch `com.webos.app.hdmiN`. **Settings:** `com.palm.app.settings`.

### F10. Google Cloud setup (2026-12-07)
- **Project:** `lgtv-voice-search`, billed to the "Gemini AI Billing" account.
- **Budget:** $10/month with alerts at 50%, 90% and 100%. Budgets only alert;
  they don't stop spending.
- **Hard cap:** Google enforces 1,000 requests per day per model
  (`GenerateRequestsPerDayPerProjectPerModel`). Setting it needed
  `--allow-quota-decrease-below-usage --allow-high-percentage-quota-decrease`,
  run in the project itself (`--billing-project`). Check whether Live sessions
  count against it before relying on it.
- **Key:** an API key restricted to `generativelanguage.googleapis.com`, stored
  on the TV in `/home/root/.config/voicesearch/gemini.env`. It's never in the repo.
- **Free tier vs paid:** the free tier of Gemini's text API was erratic
  (0.6–29 s, 503 errors); paid is steady at 0.5–0.9 s.

### F11. Audio codecs on the TV (2026-12-07)
- **Available:** libopus, libvorbis(enc), FLAC (`/usr/bin/flac`, about 1000× real
  time), speex, libavcodec, and GStreamer `vorbisenc` and `flacenc`.
- **Missing:** MP3 and AAC encoders.
- **Not needed for streaming:** 16 kHz PCM is 32 KB/s, and both speech APIs
  want raw PCM.
- **Opus for saved audio (2026-12-07):** there's no Opus encoder program, and
  GStreamer has only an Opus *decoder* (`opus_audiodec`) and no `opusenc`. But
  `libopus.so.0` is there, so `debugdata.py` encodes through ctypes and writes
  the Ogg pages itself: 16 kbit/s VOIP mode, about 15× smaller than WAV
  (a 1.65 s clip: 52.8 KB → 3.4 KB, 81 ms to encode), and ffmpeg decodes it cleanly.

### F12. Spoken answers in the overlay (2026-12-07)
- **Audio arrives at about real-time speed, not all at once.** A 2.5 s answer
  came as 9 chunks spread over about 3 s, between "speaking" (1.1 s after
  release) and `turnComplete` (4.2 s). The overlay plays each chunk as it
  arrives (Web Audio, scheduled back to back), so it has to stay open until
  the last scheduled chunk has played, not until a fixed delay.
- **Things that cut answers short, all fixed:**
  - The heard text (`final` event) came after the answer and replaced it on screen.
  - Speech chunks weren't kept for an overlay that connected late, so it missed
    the start.
  - The event queue dropped a client that fell 400 events behind, which loses
    everything after that.
  - The daemon gave up waiting for the end of the answer after 10–25 s.
- **Short answers not heard at all (2026-12-08):** "It's 8:29 AM" (1.7 s) and
  "It's 5:29 PM in Italy" (3.1 s) were fully played by the overlay (its report:
  all chunks, no gaps, AudioContext running), yet nothing came out of the Sonos.
  The TV's PulseAudio output (`pcm_output`, ALSA hw:0,6, feeding HDMI ARC) is
  `SUSPENDED` whenever nothing plays. Waking it and the soundbar takes long
  enough to swallow a short answer. Fix: from the press until the overlay
  closes, the overlay plays an inaudible hiss (about -80 dBFS). `pcm_output`
  then reads `RUNNING` from about 0.7 s after the press, well before any answer
  (at least 0.8 s after release), and returns to `SUSPENDED` after closing. The
  overlay's stream shows in `pactl list sink-inputs` as "ALSA plug-in [WebAppMgr]".
- **On a launcher the soundbar stays silent anyway (2026-12-08):** on Home+,
  answers were never heard, even with `pcm_output` awake. Once a media app had
  played something (a YouTube clip), answers were heard in full and at once. The
  Sonos API reported the soundbar "playing" in both cases, so it isn't asleep.
  The TV only routes app sound to eARC after LG's media pipeline has opened the
  main audio path. Media apps play through `com.webos.media` (uMediaServer,
  hardware decoder ADEC1 to MAIN), not PulseAudio. Fix being tested: on a
  launcher only, the daemon plays a silent WAV through `com.webos.media`
  (`load`, `play`, then `unload` a few seconds after the answer). It doesn't do
  this inside apps, to leave their playback alone.
- **Not confirmed yet:** the exact cause of the cut-offs seen on the TV. In
  debug mode the overlay now reports what it received and played, and why it
  closed (`overlay` in the press's JSON record). Check that first if it happens
  again.

### F13. Videos and app search (2026-12-08)
- **YouTube search without a key:** `POST https://www.youtube.com/youtubei/v1/search`
  with a WEB client context and `params: "EgIQAQ%3D%3D"` (videos only) returns
  `videoRenderer` items (id, title, channel, length, views). About 0.7–2 s from
  the TV. It's unofficial; if it breaks, the overlay still shows "Search
  YouTube". The YouTube Data API would need a Google Cloud key and asking the
  user first (F10).
- **Launch commands that work** (`applicationManager/launch` params, tested on
  the TV):
  - YouTube video: `{"contentTarget": "v=<id>"}`.
  - YouTube search: `{"contentTarget": "https://www.youtube.com/tv#/search?q=cat%20videos"}`
    opens the search results.
  - Netflix search: `{"contentTarget": "search=godzilla%20minus%20one&source_type=4"}`
    opens the search results. `https://www.netflix.com/search?q=…` and
    `q=…&source_type=4` only open the home screen.
  - Apple TV, HBO Max, Peacock: untested. Each stopped at its "Who's watching?"
    profile picker, and we don't pick profiles for the household.
- **Screenshots** (`com.webos.service.capture/executeOneShot`, method
  `DISPLAY`) show apps' own screens but are black while a protected video
  plays, and never include our overlay.
- **Ranking a name's results:** JustWatch search (popularity order) for the
  name brings the rest of a franchise and its namesakes ("Godzilla" → Minus One,
  Shin Godzilla; "The Bear" → Cocaine Bear, Bear Grylls shows). Popularity
  alone buries direct hits, and dropping loose matches loses useful ones, so
  `catalog.relevance` sorts into tiers: same title, starts with the name, has
  it as whole words, merely similar. Popularity order applies within a tier.

### F14. Silence, language, and why a cold hold is slow (2026-12-08)
- **On silence, Live makes things up.** Holds with nothing said were
  transcribed as "¿Qué?" and answered in Spanish ("¿En qué le puedo ayudar?").
  There are two fixes:
  - The daemon judges speech itself: it counts 20 ms frames with RMS above
    400. In the recordings, every request had 18 or more such frames, and
    silent holds had 0–1 (the button's click). With fewer than 5 nothing is
    sent: 0–1 frames closes quietly; 2–4 shows "Please say that again".
  - An `unclear` function gives the model something to do instead of guessing.
    Silent clips forced through to the model now get "Please say that again".
  The prompt asks for English unless the user spoke another language. A
  greeting or mic test still gets a short reply.
- **Overlay delay on a cold hold:** measured from the moment the TV logs the
  press, the overlay is visible after about 0.25 s (remote awake) to 0.55 s
  (remote just woken), and mic audio starts at about 0.2 s. The rest of the
  wait the user sees is the remote waking and reconnecting over Bluetooth
  before the TV gets the key, which is out of our hands. Keeping the overlay
  loaded doesn't help: `PalmSystem.deactivate()` and `"keepAlive": true` both
  still end the app, so every press is a cold launch (about 0.2–0.4 s).


### F15. The TV's own microphone and wake words (2026-12-08)

- The G5 (OLED65G5WUA) has a built-in far-field mic: ALSA card 1 device 0, "WoV PDM Mic"
  (wake on voice), stereo, opens only at 48 kHz (16 kHz fails to set params).
  `com.webos.service.microphone/getMicrophones` lists it as "preprocessed (LG;type=INTERNAL)".
- Config `tv.hw.supportVoiceLongDistance` is true and `voiceinput/setting/supportFarFieldVoice`
  says supported. Two wake-word engines ship: `trigger.thinq` ("Hi LG", /usr/sbin/trigger_thinq,
  started on demand) and `trigger.alexa`. Both report `settingStatus: false`,
  `activationState: false` (`voiceinput/setting/getActivation`). `micSwitchStatus` is "high".
- With hands-free off, capturing from hw:1,0 works but returns digital zeros (RMS 0, peak 1):
  the mic is gated, not just unused. Untested: whether turning on LG's hands-free voice ungates it
  for other readers, and what event the trigger engine raises (`voiceinput.preprocessor/setTriggerPoint`).
- Turning hands-free on (`voiceinput/setting/setActivation {"settingStatus":true}`) works with
  LG's voice terms off (`eulaStatus.voiceAllowed` false). "Hi LG" is then detected
  (`NL_FARVOICE_TRIGGER` in /var/log/messages, `"pass":"true"`, `"score":"-1"`), the screen
  wakes from the screensaver, and LG does nothing else: no voice UI, no terms prompt. Tested
  2026-12-08, five detections out of five tries.
- The mic: `voiceinput/startStreaming {"id":"internal1","subscribe":true}` returns
  `socketPath` /var/voiceinput/voiceinput_internal1.soc. A SOCK_STREAM client gets 16 kHz,
  16-bit, 5 interleaved channels: 0, 1, 3, 4 identical (processed), 2 different and noisier (raw?).
  First audio about 25 ms after the call. `stopStreaming {"id":"internal1"}` ends it.
  `startStreamingWithTrigger` behaves the same: no audio from before the call.
- Timing: the trigger is logged about 1 s after "Hi LG" ends, and there is no pre-roll, so
  a request said in one breath ("Hi LG, what time is it") loses its start. The user waits for
  the chime. We decided not to keep a rolling buffer to recover it: that would mean listening
  all the time ourselves, less private than LG's own design (D14).
- **Connect only after the `startStreaming` reply** (found 2026-12-08). The socket file is
  permanent, so a client that connects first is accepted, logged as "no reserved client" in
  /var/log/dbg-log, and dropped within ~20 ms. The daemon used to start luna-send and connect at
  once; that worked while luna-send started fast, but with the TV out of swap luna-send took
  longer, the connection was dropped before the call was sent, and the daemon then killed
  luna-send, so `startStreaming` never reached voiceinput. Every "Hi LG" flashed the overlay and
  closed. TvMic now waits for the `socketPath` reply (about 20 ms) before connecting.
  An earlier "after standby" failure was most likely this same race, not standby; the
  re-activate-and-retry step it led to is harmless and stays.
- /var/log/dbg-log has the voice services' detailed log (trigger, preprocessor, our luna
  calls by `com.webos.lunasend-<pid>`); it is the place to look when the mic misbehaves.
- From an ssh shell, `luna-send` without `</dev/null` can exit at once with no output and rc 0
  (it sends the call, then quits before the reply). Not a bus failure: redirect stdin.
- `ls-monitor` can't run (the hub refuses its service name). `logger` and `PmLogCtl log` lines
  didn't reach /var/log/messages; for tests, append a line with NL_FARVOICE_TRIGGER to the file.

### D14. "Hi LG" on the TV's own mic (2026-12-08)

- Opt-in (settings: "Listen for “Hi LG”"). The daemon turns LG's wake-word engine on or off to
  match, watches the log for detections, and only then opens the mic.
- No listening of our own without the wake word, not even a rolling buffer (user's decision).
  The one exception: after a spoken answer to a request made on the TV mic, the mic reopens for
  up to 6 s for a reply (a quieter chime). Back cancels that.
- A conversation stays on the mic it started on. "Hold to reply" shows only for the remote; a
  press on the remote during TV listening hands over to the remote.
- The request ends after 1 s of quiet following speech (12 s at most). Sounds under 0.1 s (a
  click) don't count as the start. It was 0.3 s at first, which threw away one-word commands
  ("pause"); the chime turned out not to need it, since LG's echo cancelling removes it (F16).

### F16. Echo test: LG's echo cancelling and the TV's own answers (2026-12-08)

- Setup: long answers in the assistant's voice (tools/echo-test-voices.mjs) played through the
  overlay exactly as real answers (debug-only daemon hook POST /debug/play), Sonos on eARC, Home+
  launcher, TV volume 83, while recording all 5 mic channels. Gemini 3.8 Flash transcribed
  channels 0 and 2 (transcripts kept locally in tools/results/echo-analysis-*, not committed; the
  audio was deleted).
- Run 1 (first answer after a long quiet spell): the answer was transcribed nearly verbatim on
  both channels for all 28 s: LG's echo cancelling did not remove it.
- Run 2, 4 s later (mic closed and reopened in between): the answer was essentially gone from
  channel 0 (only two hallucinated words; levels below the room's background), while the person
  talking over it was transcribed clearly. Likely LG's echo canceller learning the echo path
  (Sonos delay, room) during run 1 and keeping it.
- Four more runs of the same answer, after gaps of ~1 min, 5 s, 1 min and 5 min: every time
  channel 0 was quieter during the answer than the room before it (median ~80 vs room 124-176,
  max ~200; a person talking measures 1300-4000). So once learned, the cancelling held for at
  least 5 minutes. What made run 1 leak (echo up to 1400) is unknown: ~10 min since the last
  answer, or something else that resets it.
- But Gemini still transcribed the faint leftover of this answer, close to (not exactly) the real
  words: partly hearing, partly guessing a predictable story (an unpredictable text in run 2 came
  out as two invented words). So Gemini's own voice detection must not decide interruptions; a
  level check on the TV can (a person is 6-20x louder than the leftover).
- A person talking over the answer comes through clearly in both runs.
- Playing a WAV through LG's media pipeline (com.webos.media load/play) from the launcher was
  silent in the room.
- Fallback if LG's canceller forgets quickly: our own. The TV has libspeexdsp.so.1 (Speex echo
  canceller) and libaec-fe.so.1 (LG's) in /usr/lib, and we have the exact reference signal (the
  answer PCM we play); the unknown is its delay through the overlay, eARC and the Sonos.

### D15. Interrupting an answer by talking (2026-12-08)

- Conversations started with "Hi LG" only (a remote conversation never opens the TV mic). The
  TV mic stays open from the end of the user's turn until the answer has played.
- We decide, not Gemini (F16): "interrupted" is most of 0.3 s of 20 ms frames above
  max(1000, 6x the room, 4x the leftover echo). Then the answer stops (Gemini session closed,
  overlay relaunched, which drops queued speech), and the same open mic carries on as the next
  turn, starting with the last 0.5 s so the first words aren't lost. No chime: they're talking.
- If the echo canceller hasn't learned the room yet (F16 run 1, echo up to 1400), the threshold
  rises with the echo, so talking over that answer may not interrupt; the remote still does.

### F17. Controlling YouTube from inside the app (2026-12-08)

- The web app manager runs with `--remote-debugging-port=9998` (/etc/systemd/system/scripts/
  webapp-mgr.sh), listening on all interfaces (0.0.0.0, so the whole home network can reach it;
  LG's setting, not ours). `GET /json/list` lists running web apps (description = app id); a
  websocket to a page's `webSocketDebuggerUrl` takes Chrome DevTools Protocol commands, e.g.
  `Runtime.evaluate`. service/scripts/devtools.py does this with the standard library.
- YouTube (youtube.leanback.v4) exposes its player as `document.querySelector('.html5-video-player')`
  with the usual player API: playVideo, pauseVideo, seekTo, getCurrentTime, getDuration,
  setPlaybackRate, getAvailablePlaybackRates, nextVideo, previousVideo, getVideoId,
  getPlayerState (1 playing, 2 paused, 3 buffering, 5 nothing loaded), loadModule('captions'),
  getOption/setOption('captions', 'tracklist' | 'track' | 'translationLanguages'),
  isSubtitlesOn, toggleSubtitlesOn. These work with our overlay open (no focus needed).
- Quirks: opened with contentTarget "v=…", YouTube waits (state 5) until playVideo().
  getVideoData() and getPlayerResponse().videoDetails carry no title here (the TV app strips
  them). toggleSubtitlesOn turns captions on but not off; `setOption('captions','track',{})`
  turns them off. The tracklist can be empty while English auto-captions play; translation =
  setOption track with `translationLanguage` from translationLanguages (Spanish worked).
- "Who's watching?": after a fresh start (seen after standby; closing and reopening the app
  didn't bring it back) YouTube shows its account picker (`ytlr-account-selector`, accounts are
  `ytlr-carousel-account`) and the video asked for waits behind it, cued (state 5); after a
  choice YouTube went to its home screen. apps.YouTube.after_launch watches each video we open
  for 2 minutes: on the picker it presses OK (devtools.press_enter: a trusted key via
  `Input.dispatchKeyEvent`) on the focused account, which is the last-used one, then starts the
  video. The user asked for the auto-pick (2026-12-08), replacing "never pick a profile" for
  YouTube. Tested: OK on the focused account dismissed the picker in 0.5 s and the video
  started. The first version failed silently: its script had a real newline inside a JS string
  (a Python "
" that needed "\n"), so every check raised and the loop just continued. The
  watcher now logs each step and any error.
- Chapters aren't in the TV player's data; youtube.chapters(id) gets them from the web client's
  `youtubei/v1/next` (chapterRenderer, timeRangeStartMillis), keyless, cached per video.
- Tested 2026-12-08 on a chaptered video: pause, play, seek ±, rewind, next/previous chapter,
  speed (faster, 1.5, normal), subtitles on/off, Spanish (translated) and back to English,
  seek to 5:00, start over, skip (next chapter).

### D16. Per-app command adapters; "stop" is not "pause" (2026-12-08)

- service/scripts/apps.py: every app gets the remote's buttons by default; an app can override
  any command. YouTube's adapter drives its player (F17), so it confirms what it did ("1.5×
  speed", "Gojira Origins · 0:52") and works with the overlay open. Commands only an adapter can
  do (seek to a time, speed, subtitle language, chapters) say "I can't do that in this app yet"
  elsewhere.
- The assistant's prompt says what's on screen ("On screen now: YouTube. YouTube is playing a
  video, at 3:12 of 54:11."), so "go back" can mean 10 s in a video and the previous screen
  otherwise.
- "Pause" keeps the place; "stop" ends watching: YouTube pauses, then Back to where the user came
  from (never exits the app; the app remembers the position). Fable suggested a bare "stop"
  should only pause, since people say both; the user preferred them distinct. Revisit if bare
  "stop" mishears.

### D17. Questions about what's playing: a function Gemini calls mid-turn (2026-12-08)

- `get_playback_info` (no arguments) returns the app and, for YouTube, the player state
  (position, length, time left, speed, subtitles) plus the watch page's title, channel,
  subscribers, upload date, views, likes, description (2,000 chars) and chapters with the current
  one (youtube.video_info / chapters, one cached `next` request; ~0.9 s on the TV, the first time
  per video). Other apps: only the app's name.
- Unlike the other functions, it's answered inside the session: the overlay shows "Describing
  the current video…", the daemon sends the toolResponse, and the model answers in speech.
- Gotcha: after a function call the model ends that turn (generationComplete, turnComplete) and
  answers in a new turn once it has the response. Stopping at the first turnComplete lost the
  answer; the session now waits for the answer's turn.
- Checked with tools/prompt-check.py (it answers the call with a real video's details): topic,
  channel, time left, current chapter, upload date and likes were right; "what song is this?"
  got "I don't have information about the song" instead of a guess.

### F18. Stray answers (often Spanish) after a quick press or Back (2026-12-09)
- Symptom: after closing an answer with Back, or a press too short or quiet to count, the next
  request sometimes got an unrelated spoken answer, usually in Spanish.
- Cause: the no-speech and quick-press paths cancel the assistant, but a cancel that came before
  its Gemini Live connection was up did nothing (no socket to close yet). The connection then
  opened, saw `ended`, sent activityEnd, and Gemini answered near-silence: it makes something up,
  often in Spanish (F14). That answer streamed into the shared event stream and played in the
  next request's overlay (log: `assistant: speaking (-1 ms after release)`, -1 = no release).
  Back also only cleared memory, so an answer still arriving kept streaming.
- Fix: a cancel before connecting aborts the session without sending anything; each request's
  transcriber sends through a view of the events bound to its own session (later sends dropped);
  a new request or Back cancels any request still running.

### F19. LG's voice terms screen right after a full restart (2026-12-09)
- Homebrew's startup hooks (Input Hook, this daemon) run about 50 s after a cold boot
  (`run-parts /var/lib/webosbrew/init.d` near the end of startup.sh). Until then the AI button
  goes to LG, which, with its voice terms off, shows an alert and then
  `com.webos.app.firstuse-overlay` (launched by voiceconductor). Standby/wake isn't affected.
- Starting earlier would mean touching the RootMyTV chain (don't). Accepting LG's terms would
  also make LG answer "Hi LG" itself, clashing with D14. So: the daemon closes
  firstuse-overlay when it starts, and the window is documented.

### D18. Picking results by voice, and auto-play (2026-12-09)
- Video results auto-play the selected card after 5 s (a frame fills in around it). Any key, a
  press of the mic button, or speech heard by the TV mic stops the countdown.
- After results appear, the TV mic listens for a reply the same way it does after a spoken
  answer (`tv-followup`, up to 6 s for speech to start). A pick or Back ends that listening.
  Turn it off with `"resultsByVoice": false` in config.json.
- The overlay keeps the results on screen during that next request. Gemini gets a
  `pick_result` function (play / next / previous, with an optional position); the daemon only
  relays it, because the overlay owns the selection.
- YouTube's top 12 for a query are reordered by view count (`youtube.view_count` reads
  "1,234,567 views" and "1.2M views").
- F19 follow-up: the boot hook is now `00-voicesearch`, run first, and it also starts Input Hook
  (a second `start` just answers "Started."), so the AI button is ours ~13 s sooner after a
  restart. `boots.log` records each daemon start with the TV's uptime.

### F20. The AI button did nothing after a restart: key logs that didn't exist yet (2026-12-12)
- The daemon finds presses by reading the end of Input Hook's `/tmp/lginput-hook-*.log`. It
  used to list those files once, at start. With the D18 boot order the daemon starts *before*
  Input Hook (measured: 39.12 s vs 39.23 s after boot), so on a full restart it found no logs
  and ignored every press until it was restarted. Standby/wake didn't show it.
- Fix (0.8.1): `KeyLog` looks for new hook logs every second and reads a new one from its start.

### F21. Apps' own voice search: `inAppVoiceIntent` launch templates (2026-12-12)
- Apps declare how LG's assistant hands them a request (`getAppInfo` → `inAppVoiceIntent`).
  LG fills in `$INTENT`, `$INTENT_PARAM`, `$LANG_CODE` and relaunches the app with it.
  On this TV:
  - YouTube (`youtube.leanback.v4`): `{"target":{"intent":…,"intentParam":…,"languageCode":…}}`
  - Netflix: `{"intent":…,"intentParam":…,"languageCode":…}`
  - Apple TV: `{"contentTarget":{"intent":…,…},"voiceConfig":{"supportedIntent":["SearchContent","PlayContent"]}}`
  - Peacock, HBO Max, Spotify: only `deeplinkingParams`, no voice template.
- Tested with `applicationManager/launch`, no LG cloud or voice terms needed:
  - YouTube + `SearchContent` "cat videos" → its own "Search results for cat videos" page.
  - Netflix + `SearchContent` "godzilla" → its search page with the query typed in (Netflix
    was already open; the same as the `search=…&source_type=4` link above).
  - YouTube + `PlayContent` "lofi hip hop radio" → the same search results; nothing plays.
  - Netflix + `PlayContent` "godzilla minus one" → opens the title and starts playing it at
    once (resumes where the profile left off).
  - Netflix + `PlayContent` "Stranger Things" (a series, not in progress) → its title page,
    then it starts the next episode by itself within ~15 s.
  - Netflix + `PlayContent` "severance" (not on Netflix) → its search page for it; nothing plays.
  - Apple TV ignores its own template, cold or warm, and a `voiceCommand` param too (its
    binary turns `voiceCommand` into `search_content`, but nothing showed). Its deep link
    works: `{"contentTarget":"https://tv.apple.com/search?searchParam=<query>"}` → its search
    page with the query typed in.
- Screenshots of this: protected video is black, so "playing" shows as Netflix's rating card.

### D19. Searching inside YouTube, Netflix and Apple TV (2026-12-12)
- When one of them is on screen, the prompt says it has its own search, and "search for / find /
  look up X" calls `search_in_app`: the app gets its own request (`youtube.IN_APP`, F21) and
  shows its own results. The overlay just says "Searching <app> for X".
- "Play / watch X" is unchanged (our catalog and overlay, with views sort, countdown and voice
  picks), with one exception: a single exact match on Netflix, while Netflix is open, is sent as
  Netflix's `PlayContent`, which starts it (the `m=<id>` link only opens its page).
- The "Search <app>" cards keep the old links: those launch an app cold, and the intents were
  only tested with the app already open.

### F22. Results vanished as soon as the TV mic listened for a pick (2026-12-12)
- Seen on the TV: results flashed up, went away, and the overlay sat on "Listening…"; saying the
  request again repeated it. 0.8.0's voice picks had only been tried in a desktop browser.
- Cause: a new request's first event (`state: listening`) goes to every open connection, so the
  overlay still showing the results got it *before* the daemon relaunched it for the new request.
  That moved `state` off 'choose', and `start()` only kept results when state was 'choose', so it
  hid them. A remote press over results did the same.
- Fix (0.9.0): `start()` keeps results whenever they are on screen (ones that should go, after an
  action or an answer, are already hidden). Checked by replaying the real event order to the
  overlay in Playwright: follow-up, nothing heard, and remote press + "the second one".
