// Builds a release: the IPK (via build.mjs), its Homebrew Channel manifest, and the site for this
// project's own Homebrew repository (site/apps.json, the format of repo.webosbrew.org/api/apps.json).
//
// Usage: node tools/release.mjs            (REPO=owner/name and TAG=vX.Y.Z from the environment;
//                                           TAG defaults to v<appinfo version>)
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFileSync } from 'node:child_process';

const root = path.resolve(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1')), '..');
const appinfo = JSON.parse(fs.readFileSync(path.join(root, 'app/appinfo.json'), 'utf8'));
const REPO = process.env.REPO || 'arcataroger/webos-voice-search';
const TAG = process.env.TAG || 'v' + appinfo.version;
if (TAG !== 'v' + appinfo.version) {
  console.error(`tag ${TAG} doesn't match app/appinfo.json version ${appinfo.version}`);
  process.exit(1);
}
const [owner, name] = REPO.split('/');
const PAGES = `https://${owner.toLowerCase()}.github.io/${name}`;
const ID = appinfo.id;

execFileSync(process.execPath, [path.join(root, 'build.mjs')], { stdio: 'inherit' });
const ipkName = `${ID}_${appinfo.version}_all.ipk`;
const ipk = fs.readFileSync(path.join(root, 'dist', ipkName));

const manifest = {
  id: ID,
  version: appinfo.version,
  type: appinfo.type,
  title: appinfo.title,
  appDescription: 'Push-to-talk voice search and assistant on the Magic Remote, with Gemini Live',
  iconUri: `${PAGES}/icon.png`,
  sourceUrl: `https://github.com/${REPO}`,
  rootRequired: true,
  ipkUrl: `https://github.com/${REPO}/releases/download/${TAG}/${ipkName}`,
  ipkHash: { sha256: crypto.createHash('sha256').update(ipk).digest('hex') },
  ipkSize: ipk.length,
};
fs.writeFileSync(path.join(root, 'dist', `${ID}.manifest.json`), JSON.stringify(manifest, null, 2) + '\n');

const description = `
<p>A voice remote and assistant for rooted LG TVs, using the Magic Remote's own microphone. Hold a
button and talk: commands are carried out on the TV, things to watch appear with the apps that
have them, videos come from YouTube, and questions get a short spoken answer.</p>
<p><b>Needs</b> LG Input Hook (from the Homebrew Channel's own repository), Remote Remapper (to give
Voice Search a button), and <b>your own Gemini API key, which you pay for</b>. The key is entered
in the app's settings and stays on your TV.</p>
<p><b>Tested only on</b> an LG OLED65G5 (webOS 11.2) with the Magic Remote MR25GA. It needs root and
asks the Homebrew Channel for it on first launch.</p>
<p><b>Made with AI:</b> written largely by an AI coding agent and tested on the author's TV.</p>
<p>Source and details: <a href="https://github.com/${REPO}">github.com/${REPO}</a></p>
`.trim();

const site = path.join(root, 'site');
fs.rmSync(site, { recursive: true, force: true });
fs.mkdirSync(path.join(site, 'apps', ID), { recursive: true });
fs.copyFileSync(path.join(root, 'assets', 'largeIcon.png'), path.join(site, 'icon.png'));
fs.writeFileSync(path.join(site, 'apps', ID, 'full_description.html'), description + '\n');
fs.writeFileSync(path.join(site, 'apps.json'), JSON.stringify({
  paging: { page: 1, count: 1, maxPage: 1, itemsTotal: 1, prevUrl: null, nextUrl: null },
  packages: [{
    id: ID,
    title: appinfo.title,
    iconUri: manifest.iconUri,
    // "latest", so the repository always offers the newest release without republishing the site
    manifestUrl: `https://github.com/${REPO}/releases/latest/download/${ID}.manifest.json`,
    manifest,
    pool: 'main',
    category: 'utility',
    shortDescription: 'Hold a remote button and talk: search, commands and answers',
    fullDescriptionUrl: `${PAGES}/apps/${ID}/full_description.html`,
  }],
}, null, 2) + '\n');
fs.writeFileSync(path.join(site, 'index.html'), `<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Voice Search: Homebrew repository</title>
<style>body{font:18px/1.5 system-ui,sans-serif;max-width:46em;margin:3em auto;padding:0 1em;color:#222}code{background:#eee;padding:.1em .3em}</style>
</head><body>
<h1>Voice Search</h1>
${description}
<h2>Install from this repository</h2>
<p>In the webOS Homebrew Channel: <b>Settings → Repositories → Add repository</b>, then enter</p>
<p><code>${PAGES}/apps.json</code></p>
</body></html>
`);
console.log(`release ${TAG}: dist/${ipkName}, dist/${ID}.manifest.json, site/ (${PAGES})`);
