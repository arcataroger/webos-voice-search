// One request per clip: send the whole WAV to a (non-streaming) Gemini model
// and ask for the spoken title/intent as JSON. Times each call; saves each
// response next to the WAV as <name>.<model>.json.
//   node tools/oneshot-audio-test.mjs <model> <file.wav> [more.wav ...]
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const KEY = (fs.readFileSync(path.join(os.homedir(), '.config/lgtv-voice/gemini.env'), 'utf8').match(/^GEMINI_API_KEY=(.+)$/m) || [])[1]?.trim();
const [model, ...files] = process.argv.slice(2);
const PROMPT =
  'This is a voice command spoken to a TV remote, usually the name of a show, movie, actor or app. ' +
  'Return JSON only: {"transcript": exact words, "intent": "search"|"open_app"|"other", "query": the title or name to search for}.';

for (const f of files) {
  const audio = fs.readFileSync(f).toString('base64');
  const body = {
    contents: [{ role: 'user', parts: [{ text: PROMPT }, { inlineData: { mimeType: 'audio/wav', data: audio } }] }],
    generationConfig: { responseMimeType: 'application/json', temperature: 0 },
  };
  const t0 = Date.now();
  const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-goog-api-key': KEY },
    body: JSON.stringify(body),
  });
  const json = await res.json();
  const ms = Date.now() - t0;
  fs.writeFileSync(f.replace(/\.wav$/, '') + '.' + model.replace(/[^\w.-]/g, '_') + '.json', JSON.stringify(json, null, 2));
  const text = json.candidates?.[0]?.content?.parts?.map((p) => p.text).join('') || JSON.stringify(json.error || json).slice(0, 200);
  console.log(`${model.padEnd(32)} ${path.basename(f).padEnd(10)} ${String(ms).padStart(5)} ms  ${text.replace(/\s+/g, ' ').slice(0, 140)}`);
}
