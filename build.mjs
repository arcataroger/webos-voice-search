// Builds dist/<id>_<version>_all.ipk from app/ and service/ with no SDK needed.
// An IPK is an ar archive: debian-binary, control.tar.gz, data.tar.gz.
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';

const root = path.dirname(new URL(import.meta.url).pathname).replace(/^\/([A-Za-z]:)/, '$1');
const APP_DIR = 'app';
const appinfo = JSON.parse(fs.readFileSync(path.join(root, APP_DIR, 'appinfo.json'), 'utf8'));
const svcinfo = JSON.parse(fs.readFileSync(path.join(root, 'service/services.json'), 'utf8'));
const APP = appinfo.id;
const SVC = svcinfo && svcinfo.id;
const VERSION = appinfo.version;
const EXCLUDE = new Set(['dev-mock.js', 'tv']); // tv/: desktop-preview copies of TV files
const mtime = Math.floor(Date.now() / 1000);

// ---------- tar (ustar) ----------

function octal(n, len) {
  return n.toString(8).padStart(len - 1, '0') + '\0';
}

function tarHeader(name, size, mode, type) {
  const h = Buffer.alloc(512, 0);
  if (Buffer.byteLength(name) > 100) throw new Error('path too long for tar: ' + name);
  h.write(name, 0, 100);
  h.write(octal(mode, 8), 100);
  h.write(octal(0, 8), 108); // uid
  h.write(octal(0, 8), 116); // gid
  h.write(octal(size, 12), 124);
  h.write(octal(mtime, 12), 136);
  h.fill(' ', 148, 156); // checksum placeholder
  h.write(type, 156);
  h.write('ustar\0', 257);
  h.write('00', 263);
  h.write('root', 265);
  h.write('root', 297);
  let sum = 0;
  for (const b of h) sum += b;
  h.write(sum.toString(8).padStart(6, '0') + '\0 ', 148);
  return h;
}

function tar(entries) {
  const parts = [];
  for (const e of entries) {
    if (e.dir) {
      parts.push(tarHeader(e.name.endsWith('/') ? e.name : e.name + '/', 0, 0o755, '5'));
    } else {
      parts.push(tarHeader(e.name, e.data.length, e.mode, '0'));
      parts.push(e.data);
      const pad = (512 - (e.data.length % 512)) % 512;
      if (pad) parts.push(Buffer.alloc(pad, 0));
    }
  }
  parts.push(Buffer.alloc(1024, 0));
  return zlib.gzipSync(Buffer.concat(parts), { level: 9 });
}

// ---------- ar ----------

function ar(files) {
  const parts = [Buffer.from('!<arch>\n')];
  for (const [name, data] of files) {
    const h = Buffer.alloc(60, ' ');
    h.write(name + '/', 0);
    h.write(String(mtime), 16);
    h.write('0', 28);
    h.write('0', 34);
    h.write('100644', 40);
    h.write(String(data.length), 48);
    h.write('`\n', 58);
    parts.push(h, data);
    if (data.length % 2) parts.push(Buffer.from('\n'));
  }
  return Buffer.concat(parts);
}

// ---------- collect files ----------

const dataEntries = [];
const dirsAdded = new Set();
let installedSize = 0;

function addDir(name) {
  const segs = name.split('/').filter(Boolean);
  for (let i = 1; i <= segs.length; i++) {
    const d = './' + segs.slice(0, i).join('/');
    if (!dirsAdded.has(d)) {
      dirsAdded.add(d);
      dataEntries.push({ name: d, dir: true });
    }
  }
}

function addTree(srcDir, destDir) {
  addDir(destDir);
  for (const name of fs.readdirSync(srcDir).sort()) {
    if (EXCLUDE.has(name) || name === '__pycache__' || name.endsWith('.pyc')) continue;
    const src = path.join(srcDir, name);
    const dest = destDir + '/' + name;
    if (fs.statSync(src).isDirectory()) {
      addTree(src, dest);
    } else {
      const data = fs.readFileSync(src);
      installedSize += data.length;
      const mode = name.endsWith('.sh') ? 0o755 : 0o644;
      dataEntries.push({ name: './' + dest, data, mode });
    }
  }
}

addTree(path.join(root, APP_DIR), 'usr/palm/applications/' + APP);

// App icons: made from the TV's own picture of the remote by deploy.sh
// (build/icons/, git-ignored), else the neutral ones in assets/.
for (const name of [appinfo.icon, appinfo.largeIcon]) {
  const made = path.join(root, 'build/icons', name);
  const src = fs.existsSync(made) ? made : path.join(root, 'assets', name);
  const data = fs.readFileSync(src);
  installedSize += data.length;
  dataEntries.push({ name: './usr/palm/applications/' + APP + '/' + name, data, mode: 0o644 });
  console.log('icon ' + name + ': ' + path.relative(root, src));
}
if (SVC) addTree(path.join(root, 'service'), 'usr/palm/services/' + SVC);
addDir('usr/palm/packages/' + APP);
const pkg = { id: APP, version: VERSION, app: APP };
if (SVC) pkg.services = [SVC];
const packageinfo = Buffer.from(JSON.stringify(pkg, null, 2) + '\n');
dataEntries.push({ name: './usr/palm/packages/' + APP + '/packageinfo.json', data: packageinfo, mode: 0o644 });

const control = Buffer.from(
  [
    'Package: ' + APP,
    'Version: ' + VERSION,
    'Section: misc',
    'Priority: optional',
    'Architecture: all',
    'Installed-Size: ' + Math.ceil(installedSize / 1024),
    'Maintainer: local',
    'Description: ' + appinfo.title,
    'webOS-Package-Format-Version: 2',
    'webOS-Packager-Version: 1.0.0',
    '',
  ].join('\n'),
);

const ipk = ar([
  ['debian-binary', Buffer.from('2.0\n')],
  ['control.tar.gz', tar([{ name: './control', data: control, mode: 0o644 }])],
  ['data.tar.gz', tar(dataEntries)],
]);

fs.mkdirSync(path.join(root, 'dist'), { recursive: true });
const out = path.join(root, 'dist', `${APP}_${VERSION}_all.ipk`);
fs.writeFileSync(out, ipk);
console.log(out + '  (' + ipk.length + ' bytes, ' + dataEntries.filter((e) => !e.dir).length + ' files)');
