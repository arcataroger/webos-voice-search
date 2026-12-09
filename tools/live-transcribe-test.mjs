// Streams a 16 kHz mono WAV to Gemini Live transcription at real-time pace,
// push-to-talk style (activityStart ... audio ... activityEnd), and prints
// interim and final transcripts with their timing. Every server message is
// saved next to the WAV as <name>.gemini.jsonl.
//   node tools/live-transcribe-test.mjs <file.wav> [more.wav ...]
// Key: GEMINI_API_KEY from ~/.config/lgtv-voice/gemini.env (never stored in the repo).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const envFile = path.join(os.homedir(), '.config/lgtv-voice/gemini.env');
const KEY = (fs.readFileSync(envFile, 'utf8').match(/^GEMINI_API_KEY=(.+)$/m) || [])[1]?.trim();
if (!KEY) throw new Error('no GEMINI_API_KEY in ' + envFile);
const MODEL = 'models/gemini-3.5-transcribe-live';
const URL = 'wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + KEY;
const CHUNK_MS = 100;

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

function run(file) {
  return new Promise((resolve) => {
    const pcm = pcmFromWav(file);
    const out = fs.createWriteStream(file.replace(/\.wav$/, '') + '.gemini.jsonl');
    const ws = new WebSocket(URL);
    const t0 = Date.now();
    const ms = () => String(Date.now() - t0).padStart(5);
    let finalText = '', audioEndAt = 0, firstInterim = 0;
    ws.onopen = () => {
      ws.send(JSON.stringify({
        setup: {
          model: MODEL,
          generationConfig: { responseModalities: ['TEXT'] },
          inputAudioTranscription: { languageCodes: ['en-US'] },
          realtimeInputConfig: { automaticActivityDetection: { disabled: true } },
        },
      }));
    };
    ws.onmessage = async (ev) => {
      const text = typeof ev.data === 'string' ? ev.data : Buffer.from(await ev.data.arrayBuffer()).toString('utf8');
      out.write(text.trim() + '\n');
      const m = JSON.parse(text);
      if (m.setupComplete) {
        console.log(`${ms()} ms  setup complete; streaming ${(pcm.length / 32000).toFixed(1)} s of audio`);
        ws.send(JSON.stringify({ realtimeInput: { activityStart: {} } }));
        const step = 16000 * 2 * CHUNK_MS / 1000;
        let off = 0;
        const timer = setInterval(() => {
          if (off >= pcm.length) {
            clearInterval(timer);
            audioEndAt = Date.now();
            ws.send(JSON.stringify({ realtimeInput: { activityEnd: {} } }));
            console.log(`${ms()} ms  audio done (button released)`);
            return;
          }
          const chunk = pcm.subarray(off, off + step);
          off += step;
          ws.send(JSON.stringify({ realtimeInput: { audio: { data: chunk.toString('base64'), mimeType: 'audio/pcm;rate=16000' } } }));
        }, CHUNK_MS);
      }
      const sc = m.serverContent || {};
      if (sc.interimInputTranscription?.text) {
        if (!firstInterim) firstInterim = Date.now();
        console.log(`${ms()} ms  interim: ${sc.interimInputTranscription.text}`);
      }
      if (sc.inputTranscription?.text !== undefined) {
        finalText += sc.inputTranscription.text || '';
        const lag = audioEndAt ? ` (+${Date.now() - audioEndAt} ms after release)` : '';
        console.log(`${ms()} ms  FINAL: ${sc.inputTranscription.text}${lag}`);
      }
      if (sc.turnComplete || sc.generationComplete) {
        console.log(`${ms()} ms  turn complete`);
        ws.close();
      }
      if (m.error) console.log('error', JSON.stringify(m.error));
    };
    ws.onerror = (e) => console.log('ws error', e.message || e);
    ws.onclose = (e) => {
      out.end();
      console.log(`${ms()} ms  closed (${e.code}${e.reason ? ' ' + e.reason : ''}) -> "${finalText.trim()}"\n`);
      resolve(finalText);
    };
    setTimeout(() => { try { ws.close(); } catch (e) {} }, 30000);
  });
}

for (const f of process.argv.slice(2)) {
  console.log('== ' + path.basename(f));
  await run(f);
}
