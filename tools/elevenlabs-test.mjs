// Streams a 16 kHz mono WAV to ElevenLabs Scribe realtime at real-time pace
// (100 ms chunks), commits on "release", and prints partial and committed
// transcripts with timing, like tools/live-transcribe-test.mjs does for Gemini.
// Every server message is saved next to the WAV as <name>.<model>.jsonl.
//   node tools/elevenlabs-test.mjs <model_id> <file.wav> [more.wav ...]
// Key: ELEVENLABS_API_KEY from ~/.config/lgtv-voice/elevenlabs.env (never in the repo).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const KEY = (fs.readFileSync(path.join(os.homedir(), '.config/lgtv-voice/elevenlabs.env'), 'utf8').match(/^ELEVENLABS_API_KEY=(.+)$/m) || [])[1]?.trim();
const [model, ...files] = process.argv.slice(2);
const CHUNK_MS = 100;

function pcmFromWav(file) {
  const b = fs.readFileSync(file);
  let i = 12;
  while (i < b.length) {
    const id = b.toString('ascii', i, i + 4), size = b.readUInt32LE(i + 4);
    if (id === 'data') return b.subarray(i + 8, i + 8 + size);
    i += 8 + size;
  }
  throw new Error('no data chunk');
}

function run(file) {
  return new Promise((resolve) => {
    const pcm = pcmFromWav(file);
    const out = fs.createWriteStream(file.replace(/\.wav$/, '') + '.' + model + '.jsonl');
    const url = `wss://api.elevenlabs.io/v1/speech-to-text/realtime?model_id=${model}&audio_format=pcm_16000&commit_strategy=manual&language_code=en`;
    const ws = new WebSocket(url, { headers: { 'xi-api-key': KEY } });
    const t0 = Date.now();
    const ms = () => String(Date.now() - t0).padStart(5);
    let endAt = 0, finalText = '', started = false;
    const chunk = (data, commit) => JSON.stringify({ message_type: 'input_audio_chunk', audio_base_64: data.toString('base64'), commit, sample_rate: 16000 });
    ws.onmessage = (ev) => {
      const text = typeof ev.data === 'string' ? ev.data : Buffer.from(ev.data).toString('utf8');
      out.write(text.trim() + '\n');
      const m = JSON.parse(text);
      if (m.message_type === 'session_started' && !started) {
        started = true;
        console.log(`${ms()} ms  session started; streaming ${(pcm.length / 32000).toFixed(1)} s`);
        const step = 16000 * 2 * CHUNK_MS / 1000;
        let off = 0;
        const timer = setInterval(() => {
          if (off >= pcm.length) {
            clearInterval(timer);
            endAt = Date.now();
            ws.send(chunk(Buffer.alloc(0), true));
            console.log(`${ms()} ms  audio done, commit sent (button released)`);
            return;
          }
          ws.send(chunk(pcm.subarray(off, off + step), false));
          off += step;
        }, CHUNK_MS);
      } else if (m.message_type === 'partial_transcript') {
        if (m.text) console.log(`${ms()} ms  partial: ${m.text}`);
      } else if (m.message_type === 'committed_transcript') {
        finalText += (finalText ? ' ' : '') + (m.text || '');
        console.log(`${ms()} ms  COMMITTED: ${m.text}${endAt ? ` (+${Date.now() - endAt} ms after release)` : ''}`);
        if (endAt) ws.close();
      } else if (m.error || /error|exceeded|throttled|limited|terms/.test(m.message_type || '')) {
        console.log(`${ms()} ms  ${m.message_type}: ${m.error || ''}`);
      }
    };
    ws.onerror = (e) => console.log('ws error', e.message || e);
    ws.onclose = (e) => {
      out.end();
      console.log(`${ms()} ms  closed (${e.code}${e.reason ? ' ' + e.reason : ''}) -> "${finalText.trim()}"\n`);
      resolve();
    };
    setTimeout(() => { try { ws.close(); } catch (e) {} }, 20000);
  });
}

for (const f of files) {
  console.log(`== ${model}  ${path.basename(f)}`);
  await run(f);
}
