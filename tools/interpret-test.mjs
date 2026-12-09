// Times a Gemini text model turning a spoken TV request into candidate titles.
//   node tools/interpret-test.mjs <model> "<request>" [more requests...]
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
const KEY = (fs.readFileSync(path.join(os.homedir(), '.config/lgtv-voice/gemini.env'), 'utf8').match(/^GEMINI_API_KEY=(.+)$/m) || [])[1]?.trim();
const [model, ...reqs] = process.argv.slice(2);
const SYSTEM = 'You turn a spoken TV voice request into what to search for in a streaming catalog. ' +
  'Reply with JSON only: {"kind": "title" | "person" | "description" | "app", "titles": [up to 8 exact movie or TV show titles, most likely first], "app": app name if they asked to open an app}. ' +
  'For a title request, return that title (corrected spelling). For a person, their best-known and most recent titles. For a description, the titles that match it.';
for (const r of reqs) {
  const t0 = Date.now();
  const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-goog-api-key': KEY },
    body: JSON.stringify({ systemInstruction: { parts: [{ text: SYSTEM }] }, contents: [{ role: 'user', parts: [{ text: r }] }],
      generationConfig: Object.assign({ responseMimeType: 'application/json', temperature: 0 }, process.env.NO_THINKING ? {} : { thinkingConfig: { thinkingBudget: 0 } }) }),
  });
  const j = await res.json();
  const text = j.candidates?.[0]?.content?.parts?.map((p) => p.text).join('') || JSON.stringify(j.error || j).slice(0, 160);
  console.log(`${model.padEnd(30)} ${String(Date.now() - t0).padStart(5)} ms  ${r.padEnd(42)} ${text.replace(/\s+/g, ' ').slice(0, 170)}`);
}
