// Voice Search service (root, elevated through Homebrew Channel).
//
// On start it installs the voice daemon (scripts/voiced.py) into
// ~/.config/voicesearch/, registers Voice Search with Remote Remapper as a
// plugin (so a button can be given to it there), writes a Homebrew Channel boot
// hook that starts the daemon with the TV, and starts the daemon (restarting it
// when its code changed). Methods: status, getConfig, setConfig, debugInfo, clearDebug.

'use strict';

const Service = require('webos-service');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const childProcess = require('child_process');

const ID = 'io.github.arcataroger.voicesearch';
const SERVICE_ID = ID + '.service';
const LEGACY_ID = 'local.voicesearch';   // before 0.7.0: claims and the plugin file are moved over
const DIR = '/home/root/.config/voicesearch';
const DAEMON = DIR + '/voiced.py';
const CONFIG = DIR + '/config.json';
const LOG = '/tmp/voicesearch.log';
const REMAPPER = '/home/root/.config/remapper';
const PLUGIN = REMAPPER + '/plugins/' + ID + '.json';
const INIT_D = '/var/lib/webosbrew/init.d';
// Named to run first: Homebrew runs these in name order about 35 s after a cold boot, and until
// Input Hook is up the AI button goes to LG, which offers its voice terms (FINDINGS F19).
const BOOT_HOOK = INIT_D + '/00-voicesearch';
const OLD_BOOT_HOOK = INIT_D + '/voicesearch';
const INPUTHOOK_SERVICE = '/media/developer/apps/usr/palm/services/org.webosbrew.inputhook.service';
const SETTABLE = ['engine', 'live_model', 'googleSearch', 'country', 'muteWhileListening', 'handsFree', 'liveWords', 'debug', 'stt', 'elevenlabs_model', 'model', 'languages', 'vocabulary', 'remote'];
// Debug data: each press's audio and record (debug mode), plus the old recordings folder.
const DEBUG_DIRS = [DIR + '/debug', DIR + '/recordings'];

const service = new Service(SERVICE_ID);

function readJson(file, fallback) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (e) {
    return fallback;
  }
}

function writeAtomic(file, text, mode) {
  const tmp = file + '.tmp-' + process.pid;
  fs.writeFileSync(tmp, text, { mode: mode || 0o644 });
  fs.renameSync(tmp, file);
}

const hash = (buf) => crypto.createHash('sha1').update(buf).digest('hex');

function daemonPids() {
  try {
    return childProcess.execFileSync('pgrep', ['-f', '^python3 ' + DAEMON]).toString().trim().split(/\s+/).filter(Boolean);
  } catch (e) {
    return [];
  }
}

function startDaemon() {
  if (daemonPids().length) return;
  const out = fs.openSync(LOG, 'a');
  const p = childProcess.spawn('python3', [DAEMON], { detached: true, stdio: ['ignore', out, out] });
  p.unref();
}

function restartDaemon() {
  for (const pid of daemonPids()) {
    try {
      process.kill(parseInt(pid, 10));
    } catch (e) {}
  }
  setTimeout(startDaemon, 600);
}

// Before 0.7.0 the app was local.voicesearch: move its button claims to the new id and drop
// its old plugin manifest, so an update keeps the AI button working.
function migrateLegacy() {
  const claims = readJson(REMAPPER + '/claims.json', null);
  if (claims) {
    let moved = false;
    for (const code of Object.keys(claims)) {
      if (claims[code] && claims[code].plugin === LEGACY_ID) {
        claims[code].plugin = ID;
        moved = true;
      }
    }
    if (moved) writeAtomic(REMAPPER + '/claims.json', JSON.stringify(claims, null, 2) + '\n');
  }
  try {
    fs.unlinkSync(REMAPPER + '/plugins/' + LEGACY_ID + '.json');
  } catch (e) {}
}

// Copy the daemon (and its modules) out of the package (so it keeps running if the package is
// reinstalled), register the plugin, write the boot hook. True if the daemon changed.
function install() {
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  // voiced.py and the modules it imports (catalog.py)
  let changed = false;
  const scripts = path.join(__dirname, 'scripts');
  for (const name of fs.readdirSync(scripts).filter((n) => n.endsWith('.py'))) {
    const src = fs.readFileSync(path.join(scripts, name));
    const dest = path.join(DIR, name);
    let same = false;
    try {
      same = hash(fs.readFileSync(dest)) === hash(src);
    } catch (e) {}
    if (!same) {
      writeAtomic(dest, src, name === 'voiced.py' ? 0o755 : 0o644);
      changed = true;
    }
  }

  fs.mkdirSync(path.dirname(PLUGIN), { recursive: true });
  migrateLegacy();
  writeAtomic(PLUGIN, JSON.stringify({
    id: ID,
    name: 'Voice Search',
    action: 'Push to talk',
    description: 'Hold to talk, let go to search',
  }, null, 2) + '\n');

  if (fs.existsSync(INIT_D)) {
    writeAtomic(BOOT_HOOK,
      '#!/bin/sh\n# Voice Search: start the push-to-talk daemon with the TV.\n' +
      '# Start Input Hook first too (its own hook runs later; starting twice is harmless), so the AI\n' +
      '# button is ours as early as possible after a restart.\n' +
      '[ -d ' + INPUTHOOK_SERVICE + ' ] && (luna-send -n 1 luna://org.webosbrew.inputhook.service/start \'{}\' </dev/null >/dev/null 2>&1 &)\n' +
      '[ -f ' + DAEMON + ' ] && (python3 ' + DAEMON + ' >> ' + LOG + ' 2>&1 </dev/null &)\n', 0o755);
    try { fs.unlinkSync(OLD_BOOT_HOOK); } catch (e) {}
  }
  return changed;
}

service.register('status', (message) => {
  message.respond({
    returnValue: true,
    root: process.getuid ? process.getuid() === 0 : false,
    daemon: daemonPids().length > 0,
    plugin: fs.existsSync(PLUGIN),
    claimed: Object.values(readJson(REMAPPER + '/claims.json', {})).some((c) => c && c.plugin === ID),
    config: readJson(CONFIG, {}),
    keys: {
      elevenlabs: fs.existsSync(DIR + '/elevenlabs.env'),
      gemini: fs.existsSync(DIR + '/gemini.env'),
    },
  });
});

service.register('getConfig', (message) => {
  message.respond({ returnValue: true, config: readJson(CONFIG, {}) });
});

// payload: any of muteWhileListening, stt ("elevenlabs" | "gemini"), elevenlabs_model,
// model, languages, vocabulary, remote. The daemon reads the config at each press.
service.register('setConfig', (message) => {
  const cfg = readJson(CONFIG, {});
  for (const k of SETTABLE) if (k in message.payload) cfg[k] = message.payload[k];
  if ('debug' in message.payload) delete cfg.saveRecordings;   // its old name
  try {
    fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
    writeAtomic(CONFIG, JSON.stringify(cfg, null, 2) + '\n');
    message.respond({ returnValue: true, config: cfg });
  } catch (e) {
    message.respond({ returnValue: false, errorText: String(e.message || e) });
  }
});

function debugFiles() {
  const out = [];
  for (const dir of DEBUG_DIRS) {
    let names = [];
    try {
      names = fs.readdirSync(dir);
    } catch (e) {}
    for (const n of names) {
      try {
        const p = path.join(dir, n);
        const st = fs.statSync(p);
        if (st.isFile()) out.push({ path: p, size: st.size });
      } catch (e) {}
    }
  }
  return out;
}

function debugInfo() {
  const files = debugFiles();
  const cfg = readJson(CONFIG, {});
  return {
    returnValue: true,
    debug: !!('debug' in cfg ? cfg.debug : cfg.saveRecordings),
    presses: new Set(files.map((f) => path.basename(f.path).replace(/\.[^.]+$/, ''))).size,
    bytes: files.reduce((s, f) => s + f.size, 0),
  };
}

// How much debug data is kept, and whether debug mode is on.
service.register('debugInfo', (message) => {
  message.respond(debugInfo());
});

// Delete all debug data: the saved presses, and the daemon's log (it holds what was heard in debug mode).
service.register('clearDebug', (message) => {
  for (const f of debugFiles()) {
    try {
      fs.unlinkSync(f.path);
    } catch (e) {}
  }
  try {
    fs.rmdirSync(DIR + '/recordings');
  } catch (e) {}
  try {
    fs.truncateSync(LOG, 0);
  } catch (e) {}
  message.respond(debugInfo());
});

try {
  if (install()) restartDaemon();
  else startDaemon();
} catch (e) {
  console.error('voicesearch: install failed: ' + e.message);
}

// payload: {provider: "gemini" | "elevenlabs", key: "..."}. Writes the key file (mode 600) the
// daemon reads at each press; an empty key removes it. The key is never logged or sent back.
const KEY_FILES = { gemini: ['gemini.env', 'GEMINI_API_KEY'], elevenlabs: ['elevenlabs.env', 'ELEVENLABS_API_KEY'] };
service.register('setKey', (message) => {
  const p = message.payload;
  const kf = KEY_FILES[p.provider];
  const key = typeof p.key === 'string' ? p.key.trim() : '';
  if (!kf) {
    message.respond({ returnValue: false, errorText: 'provider must be gemini or elevenlabs' });
    return;
  }
  if (key && !/^[A-Za-z0-9_\-.]{16,256}$/.test(key)) {
    message.respond({ returnValue: false, errorText: 'That doesn’t look like an API key' });
    return;
  }
  try {
    fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
    const file = path.join(DIR, kf[0]);
    if (key) writeAtomic(file, kf[1] + '=' + key + '\n', 0o600);
    else if (fs.existsSync(file)) fs.unlinkSync(file);
    message.respond({ returnValue: true, keys: { [p.provider]: !!key } });
  } catch (e) {
    message.respond({ returnValue: false, errorText: 'Could not save the key' });
  }
});

// After the Homebrew Channel has elevated this service, the running (non-root) copy has to go;
// the next call starts it again, as root.
service.register('quit', (message) => {
  message.respond({ returnValue: true });
  setTimeout(() => process.exit(0), 200);
});

