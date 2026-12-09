# Notes for agents

- Read `docs/FINDINGS.md` first. It records the hard-won facts about this LG
  webOS TV and the decisions behind the code; most "why doesn't this work"
  questions are already answered there.
- When you learn something non-obvious that cost real time (a webOS quirk, an
  API that doesn't behave as documented, a measured result that drove a
  decision), add it to `docs/FINDINGS.md` with the date. Skip small details
  that are quick to rediscover.
- The TV is reached with `ssh lgtv` (root). In scripts, give every `luna-send`
  `</dev/null`, and anchor `pkill -f` patterns (see FINDINGS F4 in Remote Remapper).
- API keys live on the TV and in `~/.config/lgtv-voice/` on the PC, never in
  the repo.
