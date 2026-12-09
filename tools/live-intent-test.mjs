// One Gemini Live session per request: the audio goes in push-to-talk style
// (activityStart ... audio ... activityEnd); out come the live transcript and
// either a function call (TV command, app, title search) or a plain answer.
// Prints how long after "release" the decision arrived, and the token usage.
// Every server message is saved under tools/results/live-intent-<time>/ (paid API: keep results).
//   node tools/live-intent-test.mjs <model> <file.wav> [more.wav ...]
// Key: GEMINI_API_KEY from ~/.config/lgtv-voice/gemini.env (never stored in the repo).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const envFile = path.join(os.homedir(), '.config/lgtv-voice/gemini.env');
const KEY = (fs.readFileSync(envFile, 'utf8').match(/^GEMINI_API_KEY=(.+)$/m) || [])[1]?.trim();
if (!KEY) throw new Error('no GEMINI_API_KEY in ' + envFile);
const [MODEL_ARG, ...FILES] = process.argv.slice(2);
const MODEL = MODEL_ARG.startsWith('models/') ? MODEL_ARG : 'models/' + MODEL_ARG;
const WS_URL = 'wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + KEY;
const CHUNK_MS = 100;
const OUT_DIR = path.join(path.dirname(new URL(import.meta.url).pathname).replace(/^\/([A-Za-z]:)/, '$1'),
  'results', 'live-intent-' + new Date().toISOString().replace(/[:.]/g, '-'));
fs.mkdirSync(OUT_DIR, { recursive: true });

const SYSTEM = `You are the voice control of a TV. The user holds a button on the remote and speaks; you hear the audio once they let go.
When a function fits, call it at once and say nothing:
- tv_command: playback, volume, mute, power, inputs, navigation, subtitles, picture or sound settings ("make it louder", "turn it down a little", "pause", "keep playing", "set the volume to 20", "skip ahead 30 seconds", "go back", "switch to HDMI 2").
- open_app: open an app by name ("open YouTube", "go to Netflix").
- search_titles: finding a movie or show to watch. Always fill "titles" with exact official titles, never leave it empty:
  - kind "title": a named title, spelling corrected ("the bear" -> ["The Bear"]). If they name an app ("Severance on Apple TV"), put it in "app".
  - kind "person": an actor, director or creator ("Ryan Gosling movies") -> up to 8 of their best-known titles, most recent first.
  - kind "description": a description or genre ("that new space movie where the guy wakes up alone on a ship", "an action movie") -> up to 8 likely matches, recent and popular first.
  - kind "recommendation": they want a suggestion ("recommend something") -> 8 broadly popular recent titles.
  - Something to play inside an app that is not a movie or show ("Cat TV from YouTube"): kind "title", the words as the title, and the app in "app".
- play_music: music, playlists, artists, songs, radio ("play some Christmas music").
- home_control: lights, thermostat, speakers such as Sonos, and other smart-home devices ("turn off the lights", "pause Sonos", "pause the music").
Only when no function fits (a general question such as "how old is Ryan Gosling" or "what's the weather tomorrow"), answer in one or two short sentences suitable for reading aloud.`;

const TOOLS = [{
  functionDeclarations: [
    {
      name: 'tv_command',
      description: 'Control the TV.',
      parameters: {
        type: 'OBJECT',
        properties: {
          action: { type: 'STRING', enum: ['volume_up', 'volume_down', 'set_volume', 'mute', 'unmute', 'play', 'pause',
            'stop', 'rewind', 'fast_forward', 'next', 'previous', 'back', 'home', 'power_off', 'input', 'subtitles_on',
            'subtitles_off', 'settings'] },
          amount: { type: 'NUMBER', description: 'Volume level for set_volume, steps for volume_up/down, or seconds for rewind/fast_forward.' },
          target: { type: 'STRING', description: 'Input name (e.g. "HDMI 2") or settings page, when relevant.' },
        },
        required: ['action'],
      },
    },
    {
      name: 'open_app',
      description: 'Open an app on the TV.',
      parameters: { type: 'OBJECT', properties: { name: { type: 'STRING' } }, required: ['name'] },
    },
    {
      name: 'search_titles',
      description: 'Find movies, shows or videos to watch.',
      parameters: {
        type: 'OBJECT',
        properties: {
          kind: { type: 'STRING', enum: ['title', 'person', 'description', 'recommendation'] },
          titles: { type: 'ARRAY', items: { type: 'STRING' } },
          app: { type: 'STRING', description: 'App the user named, if any.' },
          query: { type: 'STRING', description: 'The request in a few words, for display.' },
        },
        required: ['kind', 'titles', 'query'],
      },
    },
    {
      name: 'play_music',
      description: 'Play music.',
      parameters: { type: 'OBJECT', properties: { query: { type: 'STRING' } }, required: ['query'] },
    },
    {
      name: 'home_control',
      description: 'Control smart-home devices and speakers.',
      parameters: {
        type: 'OBJECT',
        properties: {
          device: { type: 'STRING', description: 'e.g. lights, thermostat, Sonos' },
          action: { type: 'STRING', description: 'e.g. on, off, up, down, pause, play, set' },
          value: { type: 'NUMBER' },
        },
        required: ['device', 'action'],
      },
    },
  ],
}];

function pcmFromWav(file) {
  const b = fs.readFileSync(file);
  let i = 12;
  while (i < b.length) {
    const id = b.toString('ascii', i, i + 4), size = b.readUInt32LE(i + 4);
    if (id === 'data') return b.subarray(i + 8, i + 8 + size);
    i += 8 + size;
  }
  throw new Error('no data chunk in ' + file);
}

function run(file, modality) {
  return new Promise((resolve) => {
    const pcm = pcmFromWav(file);
    const out = fs.createWriteStream(path.join(OUT_DIR, path.basename(file, '.wav') + '.' + path.basename(MODEL) + '.jsonl'));
    const ws = new WebSocket(WS_URL);
    const t0 = Date.now();
    let releasedAt = 0, decidedAt = 0, heard = '', said = '', decision = null, usage = null, setupError = null;
    const sinceRelease = () => (releasedAt ? Date.now() - releasedAt : -1);
    ws.onopen = () => {
      const setup = {
        model: MODEL,
        generationConfig: { responseModalities: [modality] },
        systemInstruction: { parts: [{ text: SYSTEM }] },
        tools: TOOLS,
        inputAudioTranscription: {},
        realtimeInputConfig: { automaticActivityDetection: { disabled: true } },
      };
      if (modality === 'AUDIO') setup.outputAudioTranscription = {};
      ws.send(JSON.stringify({ setup }));
    };
    ws.onmessage = async (ev) => {
      const text = typeof ev.data === 'string' ? ev.data : Buffer.from(await ev.data.arrayBuffer()).toString('utf8');
      out.write(text.trim() + '\n');
      const m = JSON.parse(text);
      if (m.setupComplete) {
        ws.send(JSON.stringify({ realtimeInput: { activityStart: {} } }));
        const step = 16000 * 2 * CHUNK_MS / 1000;
        let off = 0;
        const timer = setInterval(() => {
          if (off >= pcm.length) {
            clearInterval(timer);
            releasedAt = Date.now();
            ws.send(JSON.stringify({ realtimeInput: { activityEnd: {} } }));
            return;
          }
          ws.send(JSON.stringify({ realtimeInput: { audio: { data: pcm.subarray(off, off + step).toString('base64'), mimeType: 'audio/pcm;rate=16000' } } }));
          off += step;
        }, CHUNK_MS);
      }
      if (m.toolCall) {
        const fc = m.toolCall.functionCalls || [];
        if (!decidedAt) decidedAt = sinceRelease();
        decision = decision || fc.map((f) => f.name + ' ' + JSON.stringify(f.args)).join('; ');
        ws.send(JSON.stringify({ toolResponse: { functionResponses: fc.map((f) => ({ id: f.id, name: f.name, response: { status: 'ok' } })) } }));
      }
      const sc = m.serverContent || {};
      if (sc.inputTranscription?.text) heard += sc.inputTranscription.text;
      for (const p of sc.modelTurn?.parts || []) {
        if (p.text && !p.thought) { said += p.text; if (!decidedAt) decidedAt = sinceRelease(); }
        if (p.inlineData && !decidedAt) decidedAt = sinceRelease();
      }
      if (sc.outputTranscription?.text) said += sc.outputTranscription.text;
      if (m.usageMetadata) usage = m.usageMetadata;
      if (sc.turnComplete && (decision || said)) setTimeout(() => ws.close(), 300);
    };
    ws.onerror = (e) => console.log('   ws error', e.message || e);
    ws.onclose = (e) => {
      out.end();
      if (!releasedAt) setupError = `${e.code} ${e.reason || ''}`.trim();
      resolve({ heard: heard.trim(), decision, said: said.trim(), decidedAt, usage, setupError, total: Date.now() - t0 });
    };
    setTimeout(() => { try { ws.close(); } catch (e) {} }, 25000);
  });
}

const CONCURRENCY = 12;
const results = new Array(FILES.length);
let modality = MODEL.includes('native-audio') || MODEL.includes('gemini-4-live') || MODEL.includes('3.8-live') ? 'AUDIO' : 'TEXT';
async function one(i) {
  let r = await run(FILES[i], modality);
  if (r.setupError && /modalit/i.test(r.setupError) && modality === 'TEXT') { modality = 'AUDIO'; r = await run(FILES[i], modality); }
  results[i] = r;
}
const t0 = Date.now();
let next = 0;
await Promise.all(Array.from({ length: Math.min(CONCURRENCY, FILES.length) }, async () => {
  while (next < FILES.length) await one(next++);
}));
const lines = [`== ${path.basename(MODEL)} (${modality} replies)  ${FILES.length} clips in ${((Date.now() - t0) / 1000).toFixed(1)} s   results: ${OUT_DIR}`];
let tin = 0, tout = 0;
const times = [];
FILES.forEach((f, i) => {
  const r = results[i];
  const u = r.usage || {};
  tin += u.promptTokenCount || 0; tout += u.responseTokenCount || u.candidatesTokenCount || 0;
  if (r.decidedAt >= 0) times.push(r.decidedAt);
  const name = path.basename(f, '.wav').slice(-6);
  const heard = r.heard || (fs.existsSync(f.replace(/\.wav$/, '.txt')) ? '(el) ' + fs.readFileSync(f.replace(/\.wav$/, '.txt'), 'utf8').trim() : '');
  lines.push(`${String(r.decidedAt).padStart(5)} ms ${name} "${heard}" -> ${r.setupError ? 'FAILED ' + r.setupError : r.decision || 'SAYS: ' + r.said.slice(0, 110)}`);
});
times.sort((a, b) => a - b);
lines.push(`median ${times[Math.floor(times.length / 2)]} ms, worst ${times[times.length - 1]} ms after release; tokens in ${tin} out ${tout}`);
console.log(lines.join('\n'));
