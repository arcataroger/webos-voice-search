// Echo test, step 1: long spoken answers in the assistant's own voice (the Live model the
// daemon uses), to play through the TV while its mic records (FINDINGS F16).
// Saves answerN.wav (24 kHz mono) and every server message under tools/results/echo-<time>/
// (paid API: keep results).
//   node tools/echo-test-voices.mjs [model]        (ECHO_SCRIPT="text" to read a given text)
// Key: GEMINI_API_KEY from ~/.config/lgtv-voice/gemini.env (never stored in the repo).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const envFile = path.join(os.homedir(), '.config/lgtv-voice/gemini.env');
const KEY = (fs.readFileSync(envFile, 'utf8').match(/^GEMINI_API_KEY=(.+)$/m) || [])[1]?.trim();
if (!KEY) throw new Error('no GEMINI_API_KEY in ' + envFile);
const MODEL = 'models/' + (process.argv[2] || 'gemini-3.8-live').replace(/^models\//, '');
const WS_URL = 'wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + KEY;
const OUT = path.join(path.dirname(new URL(import.meta.url).pathname).replace(/^\/([A-Za-z]:)/, '$1'),
  'results', 'echo-' + new Date().toISOString().replace(/[:.]/g, '-'));
fs.mkdirSync(OUT, { recursive: true });

// ECHO_SCRIPT: read this text out instead (verbatim), e.g. with a cue for the person to talk over it.
const PROMPTS = process.env.ECHO_SCRIPT ? ['Read the following text aloud exactly as written, in a natural, friendly voice, ' +
  'without adding anything:\n\n' + process.env.ECHO_SCRIPT] : [
  'Tell me the story of the Godzilla movies, from the 1954 original to today, in about 40 seconds.',
  'Explain how a TV turns a streaming signal into a picture, in about 40 seconds, in a friendly way.',
];

function wav(pcm, rate) {
  const h = Buffer.alloc(44);
  h.write('RIFF', 0); h.writeUInt32LE(36 + pcm.length, 4); h.write('WAVE', 8); h.write('fmt ', 12);
  h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22); h.writeUInt32LE(rate, 24);
  h.writeUInt32LE(rate * 2, 28); h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34); h.write('data', 36);
  h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}

function one(prompt, n) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(WS_URL);
    const msgs = [], audio = [];
    let text = '';
    ws.onopen = () => ws.send(JSON.stringify({ setup: { model: MODEL, generationConfig: { responseModalities: ['AUDIO'] },
      outputAudioTranscription: {} } }));
    ws.onmessage = async (ev) => {
      const raw = typeof ev.data === 'string' ? ev.data : Buffer.from(await ev.data.arrayBuffer()).toString();
      const m = JSON.parse(raw);
      msgs.push(m);
      if (m.setupComplete) {
        ws.send(JSON.stringify({ clientContent: { turns: [{ role: 'user', parts: [{ text: prompt }] }], turnComplete: true } }));
      }
      const sc = m.serverContent || {};
      for (const p of (sc.modelTurn || {}).parts || []) if (p.inlineData) audio.push(Buffer.from(p.inlineData.data, 'base64'));
      if (sc.outputTranscription) text += sc.outputTranscription.text || '';
      if (sc.turnComplete) {
        const pcm = Buffer.concat(audio);
        fs.writeFileSync(path.join(OUT, `answer${n}.wav`), wav(pcm, 24000));
        fs.writeFileSync(path.join(OUT, `answer${n}.json`), JSON.stringify({ prompt, text, messages: msgs.map((x) => {
          const c = JSON.parse(JSON.stringify(x));
          for (const p of c.serverContent?.modelTurn?.parts || []) if (p.inlineData) p.inlineData.data = `(${p.inlineData.data.length} b64 chars)`;
          return c;
        }) }, null, 1));
        console.log(`answer${n}: ${(pcm.length / 48000).toFixed(1)} s — ${text.trim().slice(0, 100)}…`);
        if (m.usageMetadata) console.log('  usage', JSON.stringify(m.usageMetadata));
        ws.close();
        resolve();
      }
    };
    ws.onerror = (e) => reject(new Error(String(e.message || e)));
  });
}

for (let i = 0; i < PROMPTS.length; i++) await one(PROMPTS[i], i + 1);
console.log('saved in', OUT);
