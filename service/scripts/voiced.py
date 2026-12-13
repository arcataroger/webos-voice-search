#!/usr/bin/env python3
"""Voice Search daemon: push-to-talk with the Magic Remote's own mic.

Hold a button that Remote Remapper has given to Voice Search (its claims.json;
the button is "ignore" in LG Input Hook, so LG's own voice UI stays away) and talk:

  * the voice overlay app (io.github.arcataroger.voicesearch) opens over whatever is on
    screen and connects to this daemon's local event stream;
  * the remote's mic is turned on with the Bluetooth HID feature report LG uses
    (F9 03) and its mSBC audio is read from /dev/hidraw0 and decoded (libsbc);
  * the audio goes, as it arrives, to the overlay (it draws the bars) and to
    one Gemini Live session (the assistant): it hears the request, shows the
    words live, and answers with a function call (a TV command, an app to
    open, titles to find...) or, for a question, a short spoken answer;
  * on release: mic off (F9 04), end of speech; then the daemon does what was
    asked: presses a key, changes the volume, opens an app, or looks the titles
    up (catalog.py, JustWatch) and shows them in the overlay, which opens the
    one picked through POST /launch. A press shorter than a quarter second is
    cancelled.
  * "engine": "transcribe" in the config keeps the older words-only mode
    (ElevenLabs or Gemini transcription, "stt").

Config: /home/root/.config/voicesearch/config.json   {"remote": "<bt address>", "stt": "elevenlabs", ...}
Keys:   /home/root/.config/voicesearch/elevenlabs.env, gemini.env
Buttons: /home/root/.config/remapper/claims.json   {"<code>": {"plugin": "io.github.arcataroger.voicesearch"}}
Events: http://127.0.0.1:47900/events?token=...  (Server-Sent Events, for the overlay)
Launch: POST http://127.0.0.1:47900/launch?token=...  {"appId": ..., "params": {...}}
"""
import array, base64, ctypes, http.server, json, os, queue, re, secrets, select, socket, ssl, struct, subprocess, sys, threading, time

import apps, catalog, debugdata, youtube

PLUGIN_ID = 'io.github.arcataroger.voicesearch'
DIR = '/home/root/.config/voicesearch'
CONFIG = DIR + '/config.json'
KEYFILE = DIR + '/gemini.env'
REMAPPER = '/home/root/.config/remapper'
CLAIMS = REMAPPER + '/claims.json'   # the buttons Remote Remapper has given us
FLAG = REMAPPER + '/capturing'       # Remote Remapper is open: it owns the keys
TOKEN_FILE = DIR + '/token'
LOCK = '/tmp/voicesearch-voiced.lock'
OVERLAY_APP = 'io.github.arcataroger.voicesearch'
PORT = 47900
MIN_PRESS_MS = 250                 # shorter presses are cancelled, not transcribed
# Speech or silence, judged on the TV (FINDINGS F14): 20 ms frames louder than LOUD_RMS. Every
# recorded request had 18 or more; silent holds had 0-1 (the button's click). With fewer than
# SPEECH_FRAMES nothing is sent: a silent hold closes quietly, a little sound asks to say it again.
LOUD_RMS = 400
SPEECH_FRAMES = 5
MAX_S = 15.0
LOG_DIR = '/tmp'

DEFAULTS = {
    'remote': '',
    'engine': 'live',                    # 'live': the Gemini Live assistant; 'transcribe': words only
    'live_model': 'models/gemini-3.8-live',
    'googleSearch': False,               # let the assistant use Google Search (slower: +1-4 s; off by default)
    'country': 'US',
    'stt': 'elevenlabs',                 # or 'gemini'
    'elevenlabs_model': 'scribe_v3_live',
    'muteWhileListening': False,         # mute the TV while the button is held (off by default)
    'handsFree': False,                  # also listen after "Hi LG" with the TV's own mic (FINDINGS F15)
    'liveWords': 'gemini',               # words while speaking, display only: 'gemini', 'elevenlabs' (needs elevenlabs.env) or False
    'debug': False,                     # keep each press (Opus audio + what was heard, said and done), newest 20
    'model': 'models/gemini-3.5-transcribe-live',
    'languages': ['en-US'],
    'vocabulary': [],
}


def log(*a):
    sys.stderr.write('voiced: ' + ' '.join(str(x) for x in a) + '\n')
    sys.stderr.flush()


def luna(uri, payload, wait=3000):
    r = subprocess.run(['luna-send', '-n', '1', '-w', str(wait), uri, json.dumps(payload)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return r.stdout.strip()


MUTE_FLAG = DIR + '/muted'          # we muted the TV: unmute it, even after a crash


def mute_on():
    """Mute the TV for listening, unless it's muted already (then it's the user's, and left alone)."""
    try:
        if json.loads(luna('luna://com.webos.audio/getVolume', {})).get('muteStatus'):
            return
    except ValueError:
        pass
    open(MUTE_FLAG, 'w').close()
    luna('luna://com.webos.audio/setMuted', {'muted': True})
    log('muted for listening')


def mute_restore():
    """Unmute the TV if (and only if) this daemon muted it."""
    if os.path.exists(MUTE_FLAG):
        luna('luna://com.webos.audio/setMuted', {'muted': False})
        try:
            os.unlink(MUTE_FLAG)
        except OSError:
            pass
        log('unmuted')


def luna_async(uri, payload):
    subprocess.Popen(['luna-send', '-n', '1', uri, json.dumps(payload)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    if not cfg.get('remote'):
        cfg['remote'] = find_remote()
    return cfg


class Claims:
    """The buttons Remote Remapper has given to Voice Search, re-read when the file changes."""

    def __init__(self):
        self.mtime, self.codes = None, set()

    def get(self):
        try:
            m = os.path.getmtime(CLAIMS)
        except OSError:
            self.mtime, self.codes = None, set()
            return self.codes
        if m != self.mtime:
            self.mtime = m
            try:
                with open(CLAIMS) as f:
                    data = json.load(f)
                self.codes = {int(k) for k, v in data.items() if isinstance(v, dict) and v.get('plugin') == PLUGIN_ID}
            except (OSError, ValueError):
                self.codes = set()
            log('buttons: %s' % (sorted(self.codes) or 'none (give one to Voice Search in Remote Remapper)'))
        return self.codes


def find_remote():
    """The paired Magic Remote's Bluetooth address, from the remote-control service."""
    out = luna('luna://com.webos.service.bluetooth2/hid/internal/getStatus', {})
    try:
        for d in json.loads(out).get('devices', []):
            if d.get('address'):
                return d['address']
    except ValueError:
        pass
    return ''


def api_key(name='GEMINI_API_KEY', path=None):
    try:
        with open(path or KEYFILE) as f:
            for line in f:
                if line.startswith(name + '='):
                    return line.split('=', 1)[1].strip()
    except OSError:
        pass
    return ''


active = {'tr': None}             # the request in progress (Back cancels it)
listen_stop = {'t': 0.0}          # a pick or Back at this time ends any listening that started before it


def cancel_active():
    tr = active['tr']
    if tr and not tr.done.is_set():
        tr.cancelled = True
        tr.cancel()


def make_transcriber(cfg, events):
    """The configured engine: the Gemini Live assistant ("engine": "live", the default), or a
    words-only transcriber ("stt": "elevenlabs" or "gemini"); or None and a reason."""
    cancel_active()
    tr, why = _make_transcriber(cfg, events.bound())
    active['tr'] = tr
    return tr, why


def _make_transcriber(cfg, events):
    if cfg.get('engine', 'live') == 'live':
        key = api_key()
        return (Assistant(cfg, key, events), '') if key else (None, 'No Gemini API key on the TV (' + KEYFILE + ')')
    if cfg.get('stt') == 'gemini':
        key = api_key()
        return (Transcriber(cfg, key, events), '') if key else (None, 'No Gemini API key on the TV (' + KEYFILE + ')')
    key = api_key('ELEVENLABS_API_KEY', DIR + '/elevenlabs.env')
    return (ElevenLabsTranscriber(cfg, key, events), '') if key else (None, 'No ElevenLabs API key on the TV')


# ---------- the remote's mic ----------

class Mic:
    def __init__(self, address):
        self.address = address

    def report(self, code):
        return luna('luna://com.webos.service.bluetooth2/hid/internal/setReport',
                    {'reportType': 'feature', 'reportData': [249, code], 'address': self.address})

    def on(self):
        return '"returnValue":true' in self.report(3)

    def off(self):
        self.report(4)


class Loudness:
    """Counts 20 ms frames louder than LOUD_RMS in the mic audio (16-bit mono, 16 kHz)."""

    def __init__(self):
        self.buf = b''
        self.loud = 0

    def add(self, pcm):
        self.buf += pcm
        while len(self.buf) >= 640:
            a = array.array('h', self.buf[:640])
            self.buf = self.buf[640:]
            if sum(x * x for x in a) > LOUD_RMS * LOUD_RMS * 320:
                self.loud += 1


class Decoder:
    """mSBC (16 kHz, 120 samples per 57-byte frame) with BlueZ's libsbc."""

    def __init__(self):
        self.lib = ctypes.CDLL('libsbc.so.1')
        self.lib.sbc_decode.restype = ctypes.c_ssize_t
        self.lib.sbc_decode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                        ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        self.state = ctypes.create_string_buffer(128)
        self.out = ctypes.create_string_buffer(480)
        self.written = ctypes.c_size_t(0)

    def start(self):
        if self.lib.sbc_init_msbc(self.state, 0) != 0:
            raise RuntimeError('sbc_init_msbc failed')

    def frame(self, f):
        n = self.lib.sbc_decode(self.state, f, len(f), self.out, len(self.out), ctypes.byref(self.written))
        return self.out.raw[:self.written.value] if n > 0 else b''

    def finish(self):
        self.lib.sbc_finish(self.state)


# ---------- events for the overlay (Server-Sent Events) ----------

class Events:
    def __init__(self, token):
        self.token = token
        self.clients = []
        self.lock = threading.Lock()
        self.session = []           # this session's events (not mic audio), replayed to a late overlay

    def new_session(self):
        with self.lock:
            self.gen = getattr(self, 'gen', 0) + 1
            self.session = []
            self.t0 = time.time()
            self.connected = False

    def send(self, name, data, keep=True):
        # Never drop a client or an event: a spoken answer arrives much faster than it plays, as
        # hundreds of small chunks, and a bounded queue that dropped a slow overlay cut answers off
        # halfway (FINDINGS F12). A closed overlay is removed when its write fails.
        msg = ('event: %s\ndata: %s\n\n' % (name, json.dumps(data))).encode()
        with self.lock:
            if keep:
                self.session.append(msg)
            for q in self.clients:
                q.put_nowait(msg)

    def bound(self):
        """This session's events: anything a finished or cancelled request sends later is dropped,
        so a late answer can't land in the next request's overlay."""
        return SessionEvents(self)

    def handler(events):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Methods', 'POST')
                self.send_header('Access-Control-Allow-Headers', 'content-type')
                self.end_headers()

            def do_POST(self):
                ok = False
                if self.path.startswith('/report') and ('token=' + events.token) in self.path:
                    try:                          # debug: the overlay's playback report, added to the press's record
                        body = json.loads(self.rfile.read(min(int(self.headers.get('content-length') or 0), 8192)) or b'{}')
                        ok = add_overlay_report(body)
                    except (ValueError, OSError):
                        pass
                    self.send_response(200)
                elif self.path.startswith('/forget') and ('token=' + events.token) in self.path:
                    forget()                      # the overlay was closed with Back
                    ok = True
                    self.send_response(200)
                elif (self.path.startswith('/debug/play') and ('token=' + events.token) in self.path
                      and debug_on(load_config())):
                    # Debug mode only: play a saved answer (24 kHz mono WAV on the TV) through the overlay
                    # exactly as a real one plays (the echo test, FINDINGS F16).
                    try:
                        body = json.loads(self.rfile.read(int(self.headers.get('content-length') or 0)) or b'{}')
                        if isinstance(body.get('path'), str) and os.path.isfile(body['path']):
                            threading.Thread(target=play_test_answer, args=(events, body['path'], str(body.get('text') or '')),
                                             daemon=True).start()
                            ok = True
                    except (ValueError, OSError):
                        pass
                    self.send_response(200 if ok else 400)
                elif self.path.startswith('/launch') and ('token=' + events.token) in self.path:
                    try:
                        body = json.loads(self.rfile.read(int(self.headers.get('content-length') or 0)) or b'{}')
                        if isinstance(body.get('appId'), str) and isinstance(body.get('params') or {}, dict):
                            screen['results_at'] = 0.0
                            listen_stop['t'] = time.time()        # something was picked: stop listening for a pick
                            ok = launch(body['appId'], body.get('params') or {})
                            if ok and isinstance(body.get('what'), str):
                                remember('', 'The user picked from the results: ' + body['what'][:200])
                    except (ValueError, OSError):
                        pass
                    self.send_response(200 if ok else 500)
                else:
                    self.send_response(403)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'ok': ok}).encode())

            def do_GET(self):
                if self.path.startswith('/icon?') and ('token=' + events.token) in self.path:
                    # An installed app's icon for the overlay (it can't read other apps' folders).
                    m = re.search(r'[?&]id=([\w.\-]+)', self.path)
                    installed_apps()
                    path = installed_cache['icons'].get(m.group(1), ('',))[0] if m else ''
                    try:
                        with open(path, 'rb') as f:
                            data = f.read()
                    except OSError:
                        self.send_response(404); self.end_headers(); return
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.send_header('Cache-Control', 'max-age=3600')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if not self.path.startswith('/events') or ('token=' + events.token) not in self.path:
                    self.send_response(403); self.end_headers(); return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                q = queue.Queue()
                with events.lock:
                    if not getattr(events, 'connected', True):
                        events.connected = True
                        log('overlay connected %d ms after the press' % ((time.time() - events.t0) * 1000))
                    for m in events.session:
                        q.put_nowait(m)
                    events.clients.append(q)
                try:
                    self.wfile.write(b': hello\n\n'); self.wfile.flush()
                    while True:
                        try:
                            m = q.get(timeout=15)
                        except queue.Empty:
                            m = b': ping\n\n'
                        self.wfile.write(m); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with events.lock:
                        if q in events.clients:
                            events.clients.remove(q)
        return H


# ---------- a small WebSocket client (for Gemini Live) ----------

class SessionEvents:
    def __init__(self, events):
        self.events, self.gen = events, getattr(events, 'gen', 0)

    def __getattr__(self, name):
        return getattr(self.events, name)

    def send(self, name, data, keep=True):
        if getattr(self.events, 'gen', 0) == self.gen:
            self.events.send(name, data, keep)


class WS:
    def __init__(self, host, path, headers=None):
        raw = socket.create_connection((host, 443), timeout=10)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        extra = ''.join('%s: %s\r\n' % kv for kv in (headers or {}).items())
        self.sock.sendall(('GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                           'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n%s\r\n' % (path, host, key, extra)).encode())
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError('closed during handshake')
            head += chunk
        status = head.split(b'\r\n', 1)[0]
        if b' 101 ' not in status:
            raise ConnectionError('handshake failed: ' + status.decode(errors='replace'))
        self.buf = head.split(b'\r\n\r\n', 1)[1]
        self.sock.settimeout(None)
        self.wlock = threading.Lock()

    def send(self, text):
        data = text.encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack('>H', n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack('>Q', n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        with self.wlock:
            self.sock.sendall(bytes(hdr) + mask + masked)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError('closed')
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """The next text or binary message, as str; None when the server closes."""
        message = b''
        while True:
            b0, b1 = self._read(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack('>H', self._read(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if op == 0x8:
                return None
            if op == 0x9:          # ping
                with self.wlock:
                    self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + b'\0\0\0\0' + payload)
                continue
            if op == 0xA:
                continue
            message += payload
            if b0 & 0x80:
                return message.decode(errors='replace')

    def close(self):
        try:
            with self.wlock:
                self.sock.sendall(bytes([0x88, 0x80]) + b'\0\0\0\0')
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class ElevenLabsTranscriber:
    """One ElevenLabs Scribe realtime session (scribe_v3_live), push-to-talk style:
    audio as input_audio_chunk messages, and an empty chunk with commit=true on release."""

    def __init__(self, cfg, key, events):
        self.cfg, self.key, self.events = cfg, key, events
        self.ready = threading.Event()
        self.done = threading.Event()
        self.pending = []
        self.lock = threading.Lock()
        self.final = ''
        self.error = ''
        self.ws = None
        self.ended = False
        threading.Thread(target=self.run, daemon=True).start()

    def _chunk(self, pcm, commit=False):
        return json.dumps({'message_type': 'input_audio_chunk', 'audio_base_64': base64.b64encode(pcm).decode(),
                           'commit': commit, 'sample_rate': 16000})

    def run(self):
        try:
            lang = (self.cfg.get('languages') or ['en'])[0].split('-')[0]
            self.ws = WS('api.elevenlabs.io',
                         '/v1/speech-to-text/realtime?model_id=%s&audio_format=pcm_16000&commit_strategy=manual&language_code=%s'
                         % (self.cfg.get('elevenlabs_model', 'scribe_v3_live'), lang),
                         {'xi-api-key': self.key})
            while True:
                text = self.ws.recv()
                if text is None:
                    break
                m = json.loads(text)
                t = m.get('message_type')
                if t == 'session_started':
                    with self.lock:
                        for chunk in self.pending:
                            self.ws.send(self._chunk(chunk))
                        self.pending = []
                        self.ready.set()
                        if self.ended:
                            self.ws.send(self._chunk(b'', True))
                elif t == 'partial_transcript':
                    if m.get('text'):
                        self.events.send('interim', {'text': (self.final + ' ' + m['text']).strip()})
                elif t == 'committed_transcript':
                    self.final = (self.final + ' ' + (m.get('text') or '')).strip()
                    if self.ended:
                        break
                elif m.get('error') or t in ('auth_error', 'quota_exceeded', 'rate_limited', 'invalid_request', 'input_error'):
                    self.error = '%s: %s' % (t, m.get('error', ''))
                    break
        except Exception as e:
            self.error = str(e)
            log('transcriber:', e)
        finally:
            self.done.set()
            if self.ws:
                self.ws.close()

    def audio(self, pcm):
        with self.lock:
            if self.ready.is_set():
                try:
                    self.ws.send(self._chunk(pcm))
                except OSError as e:
                    self.error = str(e)
            else:
                self.pending.append(pcm)

    def end(self):
        with self.lock:
            self.ended = True
            if self.ready.is_set():
                try:
                    self.ws.send(self._chunk(b'', True))
                except OSError as e:
                    self.error = str(e)

    def cancel(self):
        self.ended = True
        if self.ws:
            self.ws.close()


class Transcriber:
    """One Gemini Live transcription session, push-to-talk style."""

    def cancel(self):
        self.ended = True
        if self.ws:
            self.ws.close()

    def __init__(self, cfg, key, events):
        self.cfg, self.key, self.events = cfg, key, events
        self.ready = threading.Event()
        self.done = threading.Event()
        self.pending = []           # PCM sent before the session was ready
        self.lock = threading.Lock()
        self.final = ''
        self.error = ''
        self.ws = None
        self.ended = False
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            self.ws = WS('generativelanguage.googleapis.com',
                         '/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + self.key)
            setup = {'model': self.cfg['model'], 'generationConfig': {'responseModalities': ['TEXT']},
                     'inputAudioTranscription': {'languageCodes': self.cfg.get('languages') or []},
                     'realtimeInputConfig': {'automaticActivityDetection': {'disabled': True}}}
            if self.cfg.get('vocabulary'):
                setup['inputAudioTranscription']['customVocabulary'] = self.cfg['vocabulary']
            self.ws.send(json.dumps({'setup': setup}))
            while True:
                text = self.ws.recv()
                if text is None:
                    break
                m = json.loads(text)
                if 'setupComplete' in m:
                    self.ws.send(json.dumps({'realtimeInput': {'activityStart': {}}}))
                    with self.lock:
                        for chunk in self.pending:
                            self._send_audio(chunk)
                        self.pending = []
                        self.ready.set()
                        if self.ended:
                            self.ws.send(json.dumps({'realtimeInput': {'activityEnd': {}}}))
                sc = m.get('serverContent') or {}
                interim = (sc.get('interimInputTranscription') or {}).get('text')
                if interim:
                    self.events.send('interim', {'text': (self.final + ' ' + interim).strip()})
                if 'inputTranscription' in sc:
                    self.final = (self.final + ' ' + ((sc['inputTranscription'] or {}).get('text') or '')).strip()
                    self.events.send('partial-final', {'text': self.final})
                if sc.get('turnComplete') or sc.get('generationComplete'):
                    break
                if m.get('error'):
                    self.error = json.dumps(m['error'])
                    break
        except Exception as e:  # network, handshake, bad key
            self.error = str(e)
            log('transcriber:', e)
        finally:
            self.done.set()
            if self.ws:
                self.ws.close()

    def _send_audio(self, pcm):
        self.ws.send(json.dumps({'realtimeInput': {'audio': {'data': base64.b64encode(pcm).decode(),
                                                             'mimeType': 'audio/pcm;rate=16000'}}}))

    def audio(self, pcm):
        with self.lock:
            if self.ready.is_set():
                try:
                    self._send_audio(pcm)
                except OSError as e:
                    self.error = str(e)
            else:
                self.pending.append(pcm)

    def end(self):
        with self.lock:
            self.ended = True
            if self.ready.is_set():
                try:
                    self.ws.send(json.dumps({'realtimeInput': {'activityEnd': {}}}))
                except OSError as e:
                    self.error = str(e)


# ---------- the assistant (one Gemini Live session per press) ----------

ASSISTANT_PROMPT = """You are the voice assistant of a TV: you control it and find things to watch, and you're also good company: happy to chat, tell stories and explain things. The user speaks to you through the remote or the TV's microphone. It is now %(now)s, the TV's local time; use it for questions about the time or date (convert for other places). %(volume)s
A question gets a spoken answer, even when it's about movies, shows, videos, YouTube or other apps ("what's the history of the Godzilla movies?", "what's the best show on YouTube?", "is The Bear any good?", "which Mission: Impossible is the best?"): answer from what you know. Show titles or videos only when they want to watch, play, find or see something ("play...", "find...", "show me...", "I want to watch...", "Godzilla movies", "cat videos").
When a function fits, call it at once and say nothing:
- tv_command: playback, volume, mute, power, inputs, navigation, subtitles, picture or sound settings ("make it louder", "turn it down a little", "pause", "keep playing", "set the volume to 20", "skip ahead 30 seconds", "go back", "switch to HDMI 2"). Use power_off only when the user clearly asks to turn the TV off ("turn off the TV", "TV off", "shut it off"); a lone word such as "TV" is not a request: ask what they'd like. "What's the volume?" is a question: answer it.
  Playback: "pause", "hold on" -> pause; "play", "resume", "keep going" -> play. "stop", "stop the video", "I'm done" -> stop (stops and leaves the video). "go back 30 seconds", "skip ahead a minute" -> seek; "rewind" -> rewind; "what did he say?" -> seek -10; "go back" alone while a video plays -> seek -10, otherwise back. "start over" -> restart; "go to 5 minutes" -> seek_to 300. "skip", "skip this part" -> skip. "next chapter", "next part" -> next_chapter. "next video" -> next. "speed up", "1.5 speed", "normal speed" -> speed. "subtitles in Spanish" -> subtitles_language.
- open_app: open an app by name ("open YouTube", "go to Netflix").
- search_titles: finding a movie or show to watch. Questions about a movie, show or franchise (its history, plot, cast, "tell me about", "explain", "who directed") are not searches: answer them. Always fill "titles" with exact official titles, never leave it empty. If they name an app ("Severance on Apple TV", "Godzilla on Netflix"), put it in "app". Fill "search" with the words to type into an app's search box (the subject only: "godzilla", "ryan gosling", "christmas comedy").
  - kind "title": one named title, spelling corrected ("the bear" -> ["The Bear"]).
  - kind "series": a franchise or film series, or a plural ("Godzilla movies", "the Marvel movies", "Mission: Impossible", "all the Toy Story films") -> up to 8 of its films or shows by exact official title, most recent first.
  - kind "person": an actor, director or creator ("Ryan Gosling movies", "something with Zendaya") -> up to 8 of their best-known titles from your own knowledge, most recent first, plus any from the recent-titles list below that they're in. Never put the person's name in "titles". Speech recognition often mishears names: "Indaya" or "Endaya" is Zendaya; correct names to the real person.
  - kind "description": a description or genre ("that new space movie where the guy wakes up alone on a ship", "an action movie", "a funny Christmas movie for kids") -> Return a single title only when the user describes the plot of one particular film or show ("that movie where...", "the show about..."). Otherwise (a genre, mood or kind of movie: "a ...", "an ...", "some ...") always return 8: at most 3 recent ones from the list below that truly fit, then well-known favourites you know.
  - kind "recommendation": they want a suggestion ("recommend something") -> 8 titles: about half recent ones from the list below, half acclaimed favourites from recent years.
- search_videos: videos that are not movies or shows: clips, compilations, music videos, trailers, tutorials, live streams, "Cat TV" ("play cat videos", "cat videos on YouTube", "how to fold a fitted sheet", "the new Dune trailer"). Whenever the user names YouTube, use this, even for a movie's name. "query" is what to search YouTube for.
- play_music: music, playlists, artists, songs, radio ("play some Christmas music").
- home_control: lights, thermostat, speakers such as Sonos, and other smart-home devices ("turn off the lights", "pause Sonos", "pause the music").
- get_playback_info: questions about what's on screen or playing ("what's this video about?", "who is this?", "what channel is this?", "how much is left?", "what chapter is this?", "when was this posted?", "what song is this?"). It returns the details; answer from them in one to three sentences, and say so when they don't tell you (never guess, e.g. a song or a person not named in them).
- unclear: the audio holds no clear request (silence, noise, a cough, mumbling, a word or two that make no sense on their own). Call it instead of guessing or asking a question back. A greeting or a mic test ("hello?", "testing") is not unclear: reply in a few words.
Speak English, unless the user clearly spoke another language: then answer in theirs.
Only when no function fits (a general question such as "how old is Ryan Gosling" or "what's the weather tomorrow"), answer in one or two short sentences suitable for reading aloud. When they ask you to tell them about something or explain it ("tell me the history of...", "explain how..."), use up to five sentences. When they ask for a story or for more detail ("tell me a story", "in detail", "tell me more", "keep going"), take the time it needs, up to about two minutes; they can interrupt you whenever they like."""

INFO_TOOLS = ('get_playback_info',)     # answered during the session (Assistant.answer_info), not acted on

ASSISTANT_TOOLS = [{'functionDeclarations': [
    {'name': 'tv_command', 'description': 'Control the TV.', 'parameters': {
        'type': 'OBJECT', 'properties': {
            'action': {'type': 'STRING', 'enum': ['volume_up', 'volume_down', 'set_volume', 'mute', 'unmute', 'play', 'pause',
                                                  'stop', 'rewind', 'fast_forward', 'seek', 'seek_to', 'restart', 'skip',
                                                  'next_chapter', 'previous_chapter', 'speed', 'next', 'previous', 'back',
                                                  'home', 'power_off', 'input', 'subtitles_on', 'subtitles_off',
                                                  'subtitles_language', 'settings']},
            'amount': {'type': 'NUMBER', 'description': 'set_volume: the level. volume_up/down: steps, only when the user says a number. rewind/fast_forward: seconds. seek: seconds to move, negative to go back. seek_to: the time to jump to, in seconds. speed: the playback rate (1.5); leave out for "faster"/"slower"/"normal". Otherwise leave it out.'},
            'target': {'type': 'STRING', 'description': 'input: its name ("HDMI 2"). speed: "faster", "slower" or "normal" when no number was said. subtitles_language: the language ("Spanish"). settings: the page.'}},
        'required': ['action']}},
    {'name': 'open_app', 'description': 'Open an app on the TV.',
     'parameters': {'type': 'OBJECT', 'properties': {'name': {'type': 'STRING'}}, 'required': ['name']}},
    {'name': 'search_titles', 'description': 'Find movies or shows to watch.', 'parameters': {
        'type': 'OBJECT', 'properties': {
            'kind': {'type': 'STRING', 'enum': ['title', 'series', 'person', 'description', 'recommendation']},
            'titles': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
            'app': {'type': 'STRING', 'description': 'App the user named, if any.'},
            'search': {'type': 'STRING', 'description': "Words to type into an app's search box for this request."},
            'query': {'type': 'STRING', 'description': 'The request in a few words, for display.'}},
        'required': ['kind', 'titles', 'query']}},
    {'name': 'search_videos', 'description': 'Find videos on YouTube.', 'parameters': {
        'type': 'OBJECT', 'properties': {'query': {'type': 'STRING', 'description': 'What to search YouTube for.'}},
        'required': ['query']}},
    {'name': 'pick_result', 'description': 'Act on the results on screen: play one, or move the selection.', 'parameters': {
        'type': 'OBJECT', 'properties': {
            'action': {'type': 'STRING', 'enum': ['play', 'next', 'previous']},
            'position': {'type': 'INTEGER', 'description': 'play: which result, 1 = the leftmost; leave out for the selected one.'}},
        'required': ['action']}},
    {'name': 'search_in_app', 'description': "Search inside the app on screen, with the app's own search page. "
     'Only when these instructions say the app on screen has its own search.',
     'parameters': {'type': 'OBJECT', 'properties': {'query': {'type': 'STRING', 'description': 'The words to search for.'}},
                    'required': ['query']}},
    {'name': 'unclear', 'description': 'No clear request was heard.'},
    {'name': 'get_playback_info', 'description': 'Details of what is playing on the TV now: the app, and for '
     "YouTube the video's title, channel,"
     ' upload date, views, likes, description, chapters, position and time left. '
     'The answer comes back to you; then answer the user in speech.'},
    {'name': 'play_music', 'description': 'Play music.',
     'parameters': {'type': 'OBJECT', 'properties': {'query': {'type': 'STRING'}}, 'required': ['query']}},
    {'name': 'home_control', 'description': 'Control smart-home devices and speakers.', 'parameters': {
        'type': 'OBJECT', 'properties': {
            'device': {'type': 'STRING', 'description': 'e.g. lights, thermostat, Sonos'},
            'action': {'type': 'STRING', 'description': 'e.g. on, off, up, down, pause, play, set'},
            'value': {'type': 'NUMBER'}},
        'required': ['device', 'action']}},
]}]

search_tool_ok = [True]

# ---------- what's new (titles newer than the model's training) ----------

NEW_FILE = DIR + '/new-titles.json'
NEW_EVERY_S = 6 * 3600               # releases land weekly; a refresh is one free JustWatch request
new_cache = {'t': 0, 'text': ''}


def new_titles_text():
    """The saved what's-new list as prompt lines ('' if none yet)."""
    try:
        m = os.path.getmtime(NEW_FILE)
        if m != new_cache['t']:
            with open(NEW_FILE) as f:
                new_cache.update(t=m, text=catalog.new_titles_text(json.load(f).get('titles') or []))
    except (OSError, ValueError):
        pass
    return new_cache['text']


def refresh_new_titles(country):
    """Keep NEW_FILE fresh: fetch when it's older than NEW_EVERY_S; on failure keep the old one."""
    while True:
        try:
            age = time.time() - os.path.getmtime(NEW_FILE)
        except OSError:
            age = 1e9
        if age >= NEW_EVERY_S:
            try:
                items = catalog.new_titles(country)
                if items:
                    tmp = NEW_FILE + '.tmp'
                    with open(tmp, 'w') as f:
                        json.dump({'fetched': int(time.time()), 'country': country, 'titles': items}, f)
                    os.rename(tmp, NEW_FILE)
                    log("what's new: %d titles saved" % len(items))
                    age = 0
            except Exception as e:
                log("what's new: refresh failed (%s); keeping the saved list" % e)
                time.sleep(600)               # try again in 10 minutes
                continue
        time.sleep(max(60, NEW_EVERY_S - age))          # Google Search alongside functions; dropped if the model refuses it


class Assistant:
    """One Gemini Live session, push-to-talk style: audio in; out come the live
    transcript (sent to the overlay), then function calls (self.calls) or a spoken
    answer (its audio streamed to the overlay, its words in self.answer)."""

    def __init__(self, cfg, key, events):
        self.cfg, self.key, self.events = cfg, key, events
        self.ready = threading.Event()
        self.done = threading.Event()
        self.pending = []
        self.lock = threading.Lock()
        self.final = ''              # what was heard
        self.answer = ''             # what it said, when no function fit
        self.calls = []              # [{"name", "args"}]
        self.spoke = False
        self.speech_n = 0
        self.retried = False         # one chance to fix a bad function call
        self.nudge = ''
        self.error = ''
        self.ws = None
        self.ended = False
        self.t_end = 0
        # Live sends no words until release (FINDINGS F5), so for words while speaking a
        # streaming transcriber runs alongside, for display only: the assistant still decides.
        self.words = None
        lw = cfg.get('liveWords', DEFAULTS['liveWords'])
        if lw == 'gemini':
            self.words = Transcriber(dict(cfg, model=cfg.get('model') or DEFAULTS['model']), key, LiveWords(self))
        elif lw in ('elevenlabs', True):
            el_key = api_key('ELEVENLABS_API_KEY', DIR + '/elevenlabs.env')
            if el_key:
                self.words = ElevenLabsTranscriber(cfg, el_key, LiveWords(self))
        threading.Thread(target=self.run, daemon=True).start()

    def setup(self, with_search):
        tools = list(ASSISTANT_TOOLS) + ([{'googleSearch': {}}] if with_search else [])
        return {'setup': {
            'model': self.cfg.get('live_model') or DEFAULTS['live_model'],
            'generationConfig': {'responseModalities': ['AUDIO']},
            'systemInstruction': {'parts': [{'text': self.prompt()}]},
            'tools': tools,
            'inputAudioTranscription': {},
            'outputAudioTranscription': {},
            'realtimeInputConfig': {'automaticActivityDetection': {'disabled': True}},
        }}

    def answer_info(self, fcs):
        """A question about what's playing: look it up, give it back, and let the model answer in speech."""
        app = current_app.get('id') or ''
        self.events.send('status', {'text': apps.status_text(app)})
        t0 = time.time()
        out = []
        for fc in fcs:
            try:
                info = apps.info(app, (installed_cache['apps'] or {}).get(app, ''))
            except Exception as e:
                info = {'error': str(e)[:200]}
            out.append({'id': fc.get('id'), 'name': fc.get('name'), 'response': info})
        log('assistant: %s -> %d fields in %d ms' % (fcs[0].get('name'), len(out[0]['response']), (time.time() - t0) * 1000))
        self.ws.send(json.dumps({'toolResponse': {'functionResponses': out}}))
        self.awaiting_info = True             # the call's own turn ends next; the answer comes in a new one

    @staticmethod
    def check(fcs):
        """Why a function call can't be used as is ('' if it can)."""
        for fc in fcs:
            a = fc.get('args') or {}
            if fc.get('name') == 'search_titles':
                titles = [t for t in a.get('titles') or [] if t and t.strip()]
                query = (a.get('query') or '').strip().lower()
                if not titles:
                    return ('"titles" was empty. Call search_titles again with up to 8 exact official titles '
                            '(for a person: their best-known movies and shows, most recent first).')
                if a.get('kind') == 'person' and len(titles) == 1 and titles[0].strip().lower() in query:
                    return ('"titles" held the person’s name, not titles. Call search_titles again with up to 8 of '
                            'their best-known movies and shows, most recent first.')
        return ''

    def prompt(self):
        now = time.strftime('%A, %B %d, %Y, %I:%M %p %Z (UTC%z)').replace(' 0', ' ')
        try:
            v = json.loads(luna('luna://com.webos.audio/getVolume', {}, 1500))
            volume = 'The TV volume is %s%s.' % (v['volume'], ', muted' if v.get('muteStatus') else '')
        except (ValueError, KeyError, TypeError):
            volume = ''
        text = ASSISTANT_PROMPT % {'now': now, 'volume': volume}
        text += apps_text(streaming_apps())
        app = current_app.get('id') or ''
        if app:
            name = (installed_cache['apps'] or {}).get(app) or app
            text += '\nOn screen now: %s. %s' % (name, apps.describe(app))
            if app in youtube.IN_APP:
                text += (' %s has its own search: when the user asks to search, find or look something up '
                         '("search for Godzilla", "find cooking videos", "look up Taylor Swift") and names no other '
                         'app, call search_in_app. Requests to play or watch something still use search_titles or '
                         'search_videos as usual.' % name)
        new = new_titles_text()
        if new:
            text += ('\n\nPopular recent titles, many newer than your training. When a description, person or '
                     '"new"/"recent" request matches one of these, prefer it; for recommendations, mix these with lasting favourites:\n' + new)
        if results_on_screen():
            text += ('\n\nResults are on screen now (see the last entry below); the first is selected and plays by itself '
                     'in a few seconds. Requests about them call pick_result: "okay", "yes", "play it", "play that", '
                     '"that one" -> play; "the second one", "play number three", "the last one" -> play with position; '
                     '"next", "right", "the next one" -> next; "left", "go back one", "previous" -> previous. A new '
                     'request ("play cat videos instead", "never mind, open Netflix") is handled as usual.')
        recent = memory_text()
        if recent:
            text += ('\n\nThe last minute of this conversation, oldest first. Use it for follow-ups ("the second one", '
                     '"no, make it 30", "play it on Netflix instead", "say that again", "what about in Paris?"), and to '
                     'answer a question you asked; if the new request is unrelated, ignore it:\n' + recent)
        return text

    def connect(self):
        for attempt in (0, 1):
            with_search = bool(self.cfg.get('googleSearch')) and search_tool_ok[0]
            ws = WS('generativelanguage.googleapis.com',
                    '/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + self.key)
            ws.send(json.dumps(self.setup(with_search)))
            first = ws.recv()
            if first is not None and 'setupComplete' in first:
                return ws
            ws.close()
            if with_search:                       # refused: try once more without Google Search
                search_tool_ok[0] = False
                log('assistant: setup refused with Google Search, retrying without it')
                continue
            raise ConnectionError('setup refused: %s' % (first or 'closed'))
        raise ConnectionError('setup refused')

    def run(self):
        try:
            self.ws = self.connect()
            if getattr(self, 'cancelled', False):
                return                        # cancelled while connecting: never ask about nothing
            self.ws.send(json.dumps({'realtimeInput': {'activityStart': {}}}))
            with self.lock:
                for chunk in self.pending:
                    self._send_audio(chunk)
                self.pending = []
                self.ready.set()
                if self.ended:
                    self.ws.send(json.dumps({'realtimeInput': {'activityEnd': {}}}))
            while True:
                text = self.ws.recv()
                if text is None or getattr(self, 'cancelled', False):
                    break
                m = json.loads(text)
                if m.get('error'):
                    self.error = json.dumps(m['error'])[:200]
                    break
                tc = m.get('toolCall')
                if tc and all(fc.get('name') in INFO_TOOLS for fc in tc.get('functionCalls') or []):
                    self.answer_info(tc.get('functionCalls') or [])
                    continue
                if tc:
                    fcs = tc.get('functionCalls') or []
                    bad = self.check(fcs)
                    if bad and not self.retried:      # e.g. a person search with no titles: ask once more
                        self.retried = True
                        log('assistant: sending back %s (%s)' % (fcs[0].get('name'), bad))
                        self.ws.send(json.dumps({'toolResponse': {'functionResponses': [
                            {'id': fc.get('id'), 'name': fc.get('name'), 'response': {'status': 'error', 'message': bad}}
                            for fc in fcs]}}))
                        self.nudge = bad              # if it ends its turn without a new call, ask in words
                        continue
                    for fc in fcs:
                        self.calls.append({'name': fc.get('name'), 'args': fc.get('args') or {}})
                    log('assistant: %s (%d ms after release)' % (
                        '; '.join('%s %s' % (c['name'], json.dumps(c['args'])) for c in self.calls),
                        (time.time() - self.t_end) * 1000 if self.t_end else -1))
                    self.done.set()               # act now; the rest of the session doesn't matter
                    try:
                        self.ws.send(json.dumps({'toolResponse': {'functionResponses': [
                            {'id': fc.get('id'), 'name': fc.get('name'), 'response': {'status': 'ok'}} for fc in fcs]}}))
                    except OSError:
                        pass
                    break
                sc = m.get('serverContent') or {}
                heard = (sc.get('inputTranscription') or {}).get('text')
                if heard:
                    self.final += heard
                    self.events.send('interim', {'text': self.final.strip()})
                said = (sc.get('outputTranscription') or {}).get('text')
                if self.retried:                      # fixing a call: whatever it says isn't the answer
                    said = None
                    sc.pop('modelTurn', None)
                if said:
                    self.answer += said
                    self.events.send('answer', {'text': self.answer.strip()})
                for part in (sc.get('modelTurn') or {}).get('parts') or []:
                    data = (part.get('inlineData') or {})
                    if data.get('data') and 'audio' in (data.get('mimeType') or ''):
                        if not self.spoke:
                            self.spoke = True
                            self.t_spoke = time.time()
                            log('assistant: speaking (%d ms after release)' % ((time.time() - self.t_end) * 1000 if self.t_end else -1))
                        rate = re.search(r'rate=(\d+)', data.get('mimeType') or '')
                        self.speech_n += 1            # kept for a late overlay; n lets it skip chunks it already played
                        self.speech_bytes = getattr(self, 'speech_bytes', 0) + len(data['data']) * 3 // 4
                        self.events.send('speech', {'n': self.speech_n, 'pcm': data['data'],
                                                    'rate': int(rate.group(1)) if rate else 24000})
                if sc.get('modelTurn') or said:
                    self.awaiting_info = False
                if sc.get('turnComplete'):
                    if getattr(self, 'awaiting_info', False):
                        continue                      # that was the info call's turn: wait for the answer
                    if self.nudge and not self.calls:
                        log('assistant: asking again in words')
                        self.ws.send(json.dumps({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': self.nudge}]}],
                                                                   'turnComplete': True}}))
                        self.nudge = ''
                        continue
                    break
        except Exception as e:
            self.error = str(e)
            log('assistant:', e)
        finally:
            self.final = self.final.strip()
            self.answer = self.answer.strip()
            self.done.set()
            if self.ws:
                self.ws.close()

    def _send_audio(self, pcm):
        self.ws.send(json.dumps({'realtimeInput': {'audio': {'data': base64.b64encode(pcm).decode(),
                                                             'mimeType': 'audio/pcm;rate=16000'}}}))

    def audio(self, pcm):
        if self.words:
            self.words.audio(pcm)
        with self.lock:
            if self.ready.is_set():
                try:
                    self._send_audio(pcm)
                except OSError as e:
                    self.error = str(e)
            else:
                self.pending.append(pcm)

    def end(self):
        self.t_end = time.time()
        if self.words:
            self.words.end()
        with self.lock:
            self.ended = True
            if self.ready.is_set():
                try:
                    self.ws.send(json.dumps({'realtimeInput': {'activityEnd': {}}}))
                except OSError as e:
                    self.error = str(e)

    def cancel(self):
        self.cancelled = True
        self.ended = True
        if self.words:
            self.words.cancel()
        if self.ws:
            self.ws.close()


class LiveWords:
    """Events for the display-only transcriber: its words go to the overlay until the
    assistant's own transcript (what it actually heard) arrives."""

    def __init__(self, assistant):
        self.assistant = assistant

    def send(self, name, data, keep=True):
        if name in ('interim', 'partial-final') and not self.assistant.final:
            self.assistant.events.send('interim', data, keep)


# ---------- doing what was asked ----------

KEYD = REMAPPER + '/keyd.py'          # Remote Remapper's key presser (writes to the remote's input device)
# The remote's buttons: the default for every app (apps.py overrides some per app; YouTube ignores stop, 128).
KEYS = {'play': 207, 'pause': 119, 'stop': 128, 'rewind': 168, 'fast_forward': 208, 'next': 814, 'previous': 813,
        'back': 412, 'home': 773, 'power_off': 116, 'subtitles_on': 799, 'subtitles_off': 799}
NAMES = {'play': 'Play', 'pause': 'Pause', 'stop': 'Stop', 'rewind': 'Rewind', 'fast_forward': 'Fast-forward',
         'next': 'Next', 'previous': 'Previous', 'back': 'Back', 'home': 'Home', 'power_off': 'Turning off',
         'subtitles_on': 'Subtitles', 'subtitles_off': 'Subtitles'}


def press_behind_overlay(events, codes):
    """Close the overlay, then press: while it's open it has the focus and gets the keys itself
    (FINDINGS F9), so "pause" never reached YouTube."""
    events.send('state', {'state': 'cancel'})
    t0 = time.time()
    time.sleep(0.4)                           # it hides at once and closes its window 220 ms later
    while time.time() - t0 < 1.5:
        try:
            fg = json.loads(luna('luna://com.webos.applicationManager/getForegroundAppInfo', {}, 1000)).get('appId')
        except ValueError:
            fg = None
        if fg != OVERLAY_APP:
            break
        time.sleep(0.1)
    time.sleep(0.1)
    for code in codes:
        press(code)
        time.sleep(0.15)
    log('pressed %s after closing the overlay (%d ms)' % (codes, (time.time() - t0) * 1000))


def press(code):
    if not os.path.exists(KEYD):
        return False
    subprocess.Popen(['python3', KEYD, 'press', str(code)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


installed_cache = {'t': 0, 'apps': {}, 'icons': {}}
current_app = {'id': '', 'behind': ''}      # the foreground app when the request started (not the overlay)


def apps_text(apps):
    return ('\nThe streaming apps installed on this TV: %s. When asked which service has something or is best '
            'for something, answer for these.' % ', '.join(apps)) if apps else ''


def streaming_apps():
    """Names of the installed streaming apps, for the prompt (from the cache; refreshed in the background)."""
    if time.time() - installed_cache['t'] >= 60:
        threading.Thread(target=installed_apps, daemon=True).start()
    known = set(catalog.PACKAGE_APPS.values())
    return sorted(set(t for i, t in (installed_cache['apps'] or {}).items() if i in known))


def installed_apps():
    """{appId: title} of launchable apps, cached for a minute."""
    if time.time() - installed_cache['t'] < 60 and installed_cache['apps']:
        return installed_cache['apps']
    apps, icons = {}, {}
    try:
        for a in json.loads(luna('luna://com.webos.applicationManager/listApps', {}, 5000)).get('apps', []):
            if a.get('id') and a.get('title') and a.get('visible', True) is not False:
                apps[a['id']] = a['title']
                icon = a.get('largeIcon') or a.get('icon')
                if icon and a.get('folderPath'):
                    icons[a['id']] = (icon if icon.startswith('/') else os.path.join(a['folderPath'], icon),
                                      a.get('iconColor') or '')
    except ValueError:
        pass
    installed_cache.update(t=time.time(), apps=apps, icons=icons)
    return apps


def launch(app_id, params=None, follow=True):
    out = luna('luna://com.webos.applicationManager/launch', {'id': app_id, 'params': params or {}}, 8000)
    log('launch %s %s -> %s' % (app_id, json.dumps(params or {}), out[:120]))
    ok = '"returnValue":true' in out
    if ok and follow and params:
        apps.after_launch(app_id, params, lambda: launch(app_id, params, follow=False), log)
    return ok


def volume_steps(n, up):
    for _ in range(max(1, min(int(n), 30))):
        luna('luna://com.webos.audio/' + ('volumeUp' if up else 'volumeDown'), {})


def do_tv_command(a):
    action, amount, target = a.get('action'), a.get('amount'), a.get('target') or ''
    try:
        out = apps.handle(current_app.get('id') or '', action, a)
    except Exception as e:
        log('app adapter failed:', e)
        out = None
    if out is not None:
        if out.get('press') and not os.path.exists(KEYD):
            out.pop('press')
        return out
    if action in ('volume_up', 'volume_down'):
        steps = int(amount) if amount else 3
        volume_steps(steps, action == 'volume_up')
        return {'text': 'Volume %s' % ('up' if action == 'volume_up' else 'down')}
    if action == 'set_volume' and amount is not None:
        try:
            cur = json.loads(luna('luna://com.webos.audio/getVolume', {})).get('volume')
        except ValueError:
            cur = None
        if cur is None:
            return {'text': 'This speaker can’t be set to an exact volume', 'error': True}
        diff = int(amount) - int(cur)
        if diff:
            volume_steps(abs(diff), diff > 0)
        return {'text': 'Volume %d' % int(amount)}
    if action in ('mute', 'unmute'):
        luna('luna://com.webos.audio/setMuted', {'muted': action == 'mute'})
        return {'text': 'Muted' if action == 'mute' else 'Unmuted'}
    if action == 'input':
        m = re.search(r'(\d)', target)
        if m and launch('com.webos.app.hdmi' + m.group(1)):
            return {'text': 'HDMI ' + m.group(1)}
        return {'text': 'Couldn’t find that input', 'error': True}
    if action == 'settings':
        launch('com.palm.app.settings')
        return {'text': 'Settings'}
    if action in KEYS:
        if os.path.exists(KEYD):              # pressed once the overlay is out of the way (see finish)
            return {'text': NAMES[action], 'press': [KEYS[action]]}
        return {'text': 'Remote Remapper is needed to press keys', 'error': True}
    return {'text': 'I can’t do that yet', 'error': True}


screen = {'results_at': 0.0}           # when results were last shown (cleared by a launch or Back)
RESULTS_SHOWN_S = 90                    # the overlay closes untouched results after this long


def results_on_screen():
    return time.time() - screen['results_at'] < RESULTS_SHOWN_S


def results_event(query, results, searches, scope=None):
    """What the overlay shows: the query, where it was searched (an app's name, or None for all your
    apps), the results, and buttons that open apps' own search for the query."""
    return 'results', {'query': query, 'scope': scope, 'results': results,
                       'searches': [o for o in searches if o]}


def search_videos(q):
    apps = installed_apps()
    if youtube.APP not in apps:
        return 'did', {'text': 'YouTube isn’t installed', 'error': True}
    q = (q or '').strip()
    t = time.time()
    try:
        results = youtube.search(q, apps[youtube.APP])
    except Exception as e:                      # unofficial API: still offer YouTube's own search
        log('youtube search failed: %s' % e)
        results = []
    log('youtube: %d results in %d ms' % (len(results), (time.time() - t) * 1000))
    return results_event(q, results, [youtube.search_offer(youtube.APP, apps[youtube.APP], q)], apps[youtube.APP])


def lang_code(cfg):
    return (cfg.get('languages') or ['en-US'])[0]


def search_in_app(q, cfg):
    """The app on screen searches for q itself, on its own search page (FINDINGS F21)."""
    app, q = current_app.get('id') or '', (q or '').strip()
    f = youtube.IN_APP.get(app)
    if not f:
        return 'did', {'text': 'This app can’t be searched by voice', 'error': True}
    if not q:
        return 'did', {'text': 'Please say that again'}
    name = installed_apps().get(app) or app
    if launch(app, f(q, lang_code(cfg)), follow=False):
        return 'did', {'text': 'Searching %s for %s' % (name, q)}
    return 'did', {'text': 'Couldn’t search %s' % name, 'error': True}


def search_titles(a, cfg):
    apps = installed_apps()
    t = time.time()
    results = catalog.lookup(a.get('titles') or [], apps, a.get('app'), cfg.get('country', 'US'),
                             also=a.get('search') if a.get('kind') in ('title', 'series') else None)
    log('catalog: %d results in %d ms' % (len(results), (time.time() - t) * 1000))
    query = a.get('query') or ''
    prefer = catalog.best_app(a.get('app'), apps) if a.get('app') else None
    # "More results": the app they named, else the apps these titles are on, that we can search in.
    words = (a.get('search') or query).strip()
    cands = [prefer] if prefer else [o['appId'] for r in results for o in r['offers'] if o['rank'] <= 1]
    search_apps = sorted({x for x in cands if x in youtube.SEARCH_LINKS and x != youtube.APP}, key=cands.index)
    searches = [youtube.search_offer(x, apps[x], words) for x in search_apps[:3]] if words else []
    scope = apps.get(prefer) if prefer else None
    if not results:
        if searches:
            return results_event(query, [], searches, scope)
        return 'did', {'text': 'Nothing found for ' + (query or 'that'), 'error': True}
    # One named title, the only one by that name, free or on a subscription app you have (the app
    # they named, if any): just play it. Otherwise show them all to choose from.
    titles = [x for x in a.get('titles') or [] if x]
    best = results[0]['offers'][0] if results[0]['offers'] else None
    same_name = [r for r in results if catalog.norm(r['title']) == catalog.norm(results[0]['title'])]
    if (a.get('kind') == 'title' and len(titles) == 1 and best and best['rank'] <= 1 and len(same_name) == 1
            and catalog.similarity(titles[0], results[0]['title']) >= 0.9 and (not prefer or best['appId'] == prefer)):
        params = best['params']
        if best['appId'] == 'netflix' and current_app.get('id') == 'netflix':
            # Netflix's own play intent starts the title; its link only opens the title page (F21).
            # Tested with Netflix already open; a title it lacks falls back to its search page.
            params = youtube.IN_APP['netflix'](results[0]['title'], lang_code(cfg), 'PlayContent')
        if launch(best['appId'], params, follow=params is best['params']):
            return 'did', {'text': 'Playing %s on %s' % (results[0]['title'], best['appName'])}
    return results_event(query, results, searches, scope)


def act(call, cfg):
    """Do one function call. Returns the event to show: ('did', {...}) or ('results', {...})."""
    name, a = call['name'], call['args']
    if name == 'tv_command':
        return 'did', do_tv_command(a)
    if name == 'open_app':
        app = catalog.best_app(a.get('name'), installed_apps())
        if app and launch(app):
            return 'did', {'text': 'Opening ' + installed_apps()[app]}
        return 'did', {'text': 'Couldn’t find %s' % (a.get('name') or 'that app'), 'error': True}
    if name == 'search_videos' or (name == 'search_titles' and a.get('app')
                                   and catalog.best_app(a['app'], installed_apps()) == youtube.APP):
        return search_videos(a.get('query') if name == 'search_videos' else (a.get('search') or a.get('query')))
    if name == 'search_titles':
        return search_titles(a, cfg)
    if name == 'search_in_app':
        return search_in_app(a.get('query'), cfg)
    if name == 'pick_result':
        if not results_on_screen():
            return 'did', {'text': 'There are no results on screen', 'error': True}
        pick = {'action': a.get('action') or 'play'}
        if a.get('position'):
            pick['position'] = int(a['position'])
        return 'pick', pick
    if name == 'unclear':
        return 'did', {'text': 'Please say that again'}
    if name == 'play_music':
        return 'did', {'text': 'Music isn’t set up yet', 'error': True}
    if name == 'home_control':
        return 'did', {'text': 'Home control isn’t set up yet', 'error': True}
    return 'did', {'text': 'I can’t do that yet', 'error': True}


# ---------- the key log ----------

class KeyLog:
    """Key presses, read from the end of Input Hook's logs. At boot the daemon can start before
    Input Hook has created them (F20), so look for new ones every second."""
    RESCAN_S = 1.0

    def __init__(self):
        self.files = {}
        self.scanned = 0.0
        self.scan(at_end=True)

    def scan(self, at_end=False):
        self.scanned = time.time()
        try:
            names = os.listdir(LOG_DIR)
        except OSError:
            return
        for n in names:
            p = os.path.join(LOG_DIR, n)
            if n.startswith('lginput-hook-') and n.endswith('.log') and p not in self.files:
                try:
                    self.files[p] = os.path.getsize(p) if at_end else 0   # a new log: all of it is new
                except OSError:
                    continue
                if not at_end:
                    log('key log: now reading ' + n)

    def events(self):
        if time.time() - self.scanned >= self.RESCAN_S:
            self.scan()
        out = []
        for p, off in list(self.files.items()):
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if size < off:
                off = 0
            if size > off:
                with open(p, 'rb') as f:
                    f.seek(off)
                    data = f.read(size - off)
                self.files[p] = size
                for line in data.split(b'\n'):
                    i, j = line.find(b'state='), line.find(b'uinput_code=')
                    if i >= 0 and j >= 0:
                        try:
                            out.append((int(line[i + 6:i + 7]), int(line[j + 12:].split()[0]), time.time()))
                        except ValueError:
                            pass
        return out


# ---------- one push-to-talk session ----------

TAP_HINT_WINDOW_S = 4.0            # two quick taps this close together show the hold hint
recent_taps = []


DEBUG_DIR = os.path.join(DIR, 'debug')       # debug mode only; the settings screen clears it


def debug_on(cfg):
    return bool(cfg.get('debug', cfg.get('saveRecordings')))    # saveRecordings: the old name


last_record = [None]                          # the newest press's record file (debug mode)


def save_debug(pcm, record):
    try:
        path = debugdata.save(DEBUG_DIR, pcm, record)
        last_record[0] = path.rsplit('.', 1)[0] + '.json'
        log('debug: saved ' + path)
    except Exception as e:
        log('debug: could not save: %s' % e)


def add_overlay_report(report):
    """The overlay's playback report (chunks played, why it closed) -> the newest press's record."""
    path = last_record[0]
    if not path or not debug_on(load_config()) or not isinstance(report, dict):
        return False
    try:
        with open(path) as f:
            record = json.load(f)
        record.setdefault('overlay', []).append(report)
        with open(path + '.tmp', 'w') as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
        os.rename(path + '.tmp', path)
        log('overlay: %s' % json.dumps(report))
        return True
    except (OSError, ValueError):
        return False


def private(cfg, text):
    """What was heard or said, for the log: only in debug mode (it's what was said in the room)."""
    return repr(text) if debug_on(cfg) else '(%d chars)' % len(text or '')


# ---------- short-term memory (FINDINGS D13) ----------
# The last few exchanges -- what was said and what the TV did or said -- go into the next
# press's prompt, so follow-ups work ("the second one", "no, 30", "say that again"). Kept in
# memory only (never saved), forgotten 60 s after the last exchange or when the overlay is
# closed with Back.
MEMORY_S = 60
MEMORY_TURNS = 3
memory = {'t': 0.0, 'turns': []}
memory_lock = threading.Lock()


def remember(said, outcome):
    if not outcome:
        return
    with memory_lock:
        if time.time() - memory['t'] > MEMORY_S:
            memory['turns'] = []
        memory['turns'] = (memory['turns'] + [(said.strip(), outcome)])[-MEMORY_TURNS:]
        memory['t'] = time.time()


def forget():
    cancel_active()                           # Back: stop whatever is still being answered
    screen['results_at'] = 0.0
    listen_stop['t'] = time.time()
    with memory_lock:
        memory['turns'], memory['t'] = [], 0.0
    followup['at'] = 0.0                      # closed with Back: don't listen for a reply


def memory_text():
    with memory_lock:
        if time.time() - memory['t'] > MEMORY_S:
            memory['turns'] = []
        turns = list(memory['turns'])
    lines = []
    for said, outcome in turns:
        lines.append(('- The user said: "%s"\n  ' % said if said else '- ') + outcome)
    return '\n'.join(lines)


def results_outcome(data):
    rs = data.get('results') or []
    where = (' on ' + data['scope']) if data.get('scope') else ''
    items = []
    for i, r in enumerate(rs[:8], 1):
        o = (r.get('offers') or [None])[0]
        how = ((o['label'] + ' on ' if o.get('label') else 'on ') + o['appName']) if o else 'not on their apps'
        items.append('%d. %s%s (%s)' % (i, r['title'], ' (%s)' % r['year'] if r.get('year') else '', how))
    return 'The TV showed %d results for "%s"%s, left to right: %s' % (len(rs), data.get('query') or '', where,
                                                                       '; '.join(items) or 'none')


# ---------- waking the sound output from a launcher (FINDINGS F12) ----------
# On a launcher nothing has opened the TV's main audio path, and the overlay's sound (Web
# Audio) doesn't reach a soundbar on eARC until a media app has played. Playing silence
# through LG's media pipeline (as YouTube plays) opens it. Only on a launcher: in an app the
# path is open already, and a second media pipeline could disturb what's playing.
SILENCE = '/tmp/voicesearch-silence-200.wav'   # long enough for a long story
LAUNCHERS = ('com.github.pbalazaar.homeplus', 'com.webos.app.home', 'com.webos.app.homeconnect', '')


class MediaWake:
    def __init__(self):
        self.media_id = None
        self.lock = threading.Lock()
        threading.Thread(target=self.start, daemon=True).start()

    def start(self):
        try:
            fg = json.loads(luna('luna://com.webos.applicationManager/getForegroundAppInfo', {}, 2000))
        except ValueError:
            return
        if fg.get('appId', '') not in LAUNCHERS and 'home' not in (fg.get('appCategory') or []):
            return
        if not os.path.exists(SILENCE):
            with open(SILENCE + '.tmp', 'wb') as f:
                f.write(debugdata.wav(b'\0' * (16000 * 2 * 200)))     # 200 s, 16 kHz mono
            os.rename(SILENCE + '.tmp', SILENCE)
        try:
            r = json.loads(luna('luna://com.webos.media/load', {'uri': 'file://' + SILENCE, 'type': 'media',
                                                               'payload': {'option': {'appId': OVERLAY_APP}}}, 4000))
        except ValueError:
            return
        mid = r.get('mediaId')
        if not mid:
            return
        luna('luna://com.webos.media/play', {'mediaId': mid}, 3000)
        with self.lock:
            if self.media_id == 'stopped':          # stopped while we were starting
                luna_async('luna://com.webos.media/unload', {'mediaId': mid})
                return
            self.media_id = mid
        log('woke the sound output (on a launcher)')

    def stop(self, after=0.0):
        def go():
            with self.lock:
                mid, self.media_id = self.media_id, 'stopped'
            if mid and mid != 'stopped':
                luna_async('luna://com.webos.media/unload', {'mediaId': mid})
        threading.Timer(max(0.0, after), go).start() if after else go()


def play_test_answer(events, path, text):
    with open(path, 'rb') as f:
        pcm = f.read()[44:]
    t = time.time()
    events.new_session()
    events.send('state', {'state': 'thinking', 't': t, 'src': 'remote'})
    luna_async('luna://com.webos.applicationManager/launch',
               {'id': OVERLAY_APP, 'params': {'port': PORT, 'token': events.token, 'session': int(t * 1000), 'src': 'remote'}})
    wake = MediaWake()
    time.sleep(1.0)
    events.send('answer', {'text': text})
    n, step = 0, 9600                                  # 0.2 s chunks, sent faster than they play (as Gemini does)
    for i in range(0, len(pcm), step):
        n += 1
        events.send('speech', {'n': n, 'pcm': base64.b64encode(pcm[i:i + step]).decode(), 'rate': 24000})
        time.sleep(0.05)
    events.send('answer', {'text': text, 'final': True})
    events.send('state', {'state': 'done'})
    log('debug: played a test answer (%.1f s)' % (len(pcm) / 48000.0))
    wake.stop(after=len(pcm) / 48000.0 + 4.0)


def session(cfg, keys, events, mic, t_down, code, src='remote', prefill=None):
    """One request. src 'remote': push-to-talk on the remote (code is the button). 'tv' or
    'tv-followup': the TV's own mic after "Hi LG", or listening on for a reply."""
    try:                                  # the app behind the overlay: commands go to it (apps.py)
        current_app['id'] = json.loads(luna('luna://com.webos.applicationManager/getForegroundAppInfo', {}, 1000)).get('appId', '')
    except ValueError:
        current_app['id'] = ''
    if current_app['id'] == OVERLAY_APP:
        current_app['id'] = current_app.get('behind', '')
    else:
        current_app['behind'] = current_app['id']
    events.new_session()
    events.send('state', {'state': 'listening', 't': t_down, 'src': src})
    luna_async('luna://com.webos.applicationManager/launch',
               {'id': OVERLAY_APP, 'params': {'port': PORT, 'token': events.token, 'session': int(t_down * 1000),
                                              'src': src}})
    wake = MediaWake()
    try:
        if src == 'remote':
            return _session(cfg, keys, events, mic, t_down, code, wake)
        return tv_session(cfg, keys, events, t_down, wake, src, prefill)
    finally:
        # Keep it open while the spoken answer plays (it arrives at about real-time speed).
        wake.stop(after=4.0 + getattr(wake, 'speech_s', 0.0))


def _session(cfg, keys, events, mic, t_down, code, wake):
    tr, why = make_transcriber(cfg, events)
    if not tr:
        events.send('error', {'message': why})

    st = {'released': None}

    # Push-to-talk only: recording runs from press to release (MAX_S at most).
    def stop_now(elapsed):
        for s, c, t in keys.events():
            if c == code and s == 0 and st['released'] is None:
                st['released'] = t
        return elapsed >= MAX_S or st['released'] is not None

    dec = Decoder()
    dec.start()
    fd = None
    t0 = time.time()
    while fd is None and time.time() - t0 < 2.0:
        try:
            fd = os.open('/dev/hidraw0', os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            time.sleep(0.02)
    if fd is None:
        events.send('error', {'message': 'The remote is asleep or not connected'})
        dec.finish()
        return
    if not mic.on():
        events.send('error', {'message': 'Could not turn the remote’s mic on'})
    pcm_batch = b''
    last_flush = time.time()
    total = 0
    loudness = Loudness()
    recording = bytearray() if debug_on(cfg) else None
    try:
        while not stop_now(time.time() - t_down):
            try:
                b = os.read(fd, 1024)
            except BlockingIOError:
                time.sleep(0.003)
                continue
            except OSError:
                break
            if (cfg.get('muteWhileListening') and not st.get('muting') and st['released'] is None
                    and time.time() - t_down >= MIN_PRESS_MS / 1000.0):
                st['muting'] = True                      # held long enough to be speech: mute now
                threading.Thread(target=mute_on, daemon=True).start()
            if len(b) != 124 or b[0] != 0xFE:
                continue
            for off in (6, 66):
                if b[off] == 0xAD:
                    pcm = dec.frame(b[off:off + 57])
                    if pcm:
                        loudness.add(pcm)
                        pcm_batch += pcm
                        total += len(pcm)
                        if recording is not None:
                            recording += pcm
            now = time.time()
            if pcm_batch and (now - last_flush >= 0.04 or len(pcm_batch) >= 3200):
                events.send('audio', {'pcm': base64.b64encode(pcm_batch).decode()}, keep=False)
                if tr:
                    tr.audio(pcm_batch)
                pcm_batch, last_flush = b'', now
    finally:
        mic.off()
        os.close(fd)
        dec.finish()
    if pcm_batch and tr:
        tr.audio(pcm_batch)
    secs = total / 32000.0
    held_ms = ((st['released'] or time.time()) - t_down) * 1000
    if held_ms < MIN_PRESS_MS:                      # a quick press, not speech
        if tr:
            tr.cancel()
        now = time.time()
        recent_taps[:] = [t for t in recent_taps if now - t < TAP_HINT_WINDOW_S] + [now]
        if len(recent_taps) >= 2:                   # tapping again and again: show how it works
            log('tap %d in a row: showing the hint' % len(recent_taps))
            events.send('state', {'state': 'hint', 'message': 'Hold the button down while speaking toward the remote'})
        else:
            log('cancelled (held %d ms)' % held_ms)
            events.send('state', {'state': 'cancel'})
        return
    recent_taps[:] = []
    return conclude(cfg, tr, events, wake, loudness, secs, recording, t_down,
                    {'held_ms': int(held_ms)}, 'held %d ms' % held_ms)


# ---------- the TV's own mic after "Hi LG" (FINDINGS F15) ----------
# LG's wake-word engine (trigger_thinq) runs when LG's hands-free voice is on. With LG's voice
# terms off it does nothing after "Hi LG" but log NL_FARVOICE_TRIGGER (and wake the screen), so we
# take it from there: open the TV mic (LG's voice input service streams its cleaned-up audio on a
# local socket, ~25 ms after asking) and listen until the speaker stops. We never hold the mic
# open without a wake word, except to listen for a reply right after a spoken answer.
SYSLOG = '/var/log/messages'
TV_SOCKET = '/var/voiceinput/voiceinput_internal1.soc'
TV_CHANNELS = 5                     # interleaved 16-bit, 16 kHz; channel 0 is the processed voice
TV_WAIT_S = 6.0                     # this long for speech to start (after "Hi LG", or for a reply)
TV_QUIET_S = 1.0                    # this much quiet after speech ends the request
TV_MAX_S = 12.0


class FarVoice:
    """New "Hi LG" detections, from the system log."""

    def __init__(self):
        self.ino, self.off = self._stat()

    def _stat(self):
        try:
            st = os.stat(SYSLOG)
            return st.st_ino, st.st_size
        except OSError:
            return None, 0

    def triggers(self):
        ino, size = self._stat()
        if ino != self.ino or size < self.off:          # rotated
            self.ino, self.off = ino, 0
        if size <= self.off:
            return 0
        with open(SYSLOG, 'rb') as f:
            f.seek(self.off)
            data = f.read(size - self.off)
        self.off = size
        n = data.count(b'NL_FARVOICE_TRIGGER')
        if n:                                           # how long LG took to log it (FINDINGS F15)
            m = re.findall(rb'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z[^\n]*NL_FARVOICE_TRIGGER', data, re.M)
            if m:
                try:
                    import calendar
                    ts, frac = (m[-1].decode().split('.') + ['0'])[:2]
                    t = calendar.timegm(time.strptime(ts, '%Y-%m-%dT%H:%M:%S')) + float('0.' + frac)
                    self.lag_ms = int((time.time() - t) * 1000)
                except ValueError:
                    self.lag_ms = None
        return n


def set_hands_free(on):
    """Turn LG's wake-word engine on or off (it has to be on for its mic to carry sound)."""
    luna_async('luna://com.webos.service.voiceinput/setting/setActivation', {'settingStatus': bool(on)})
    log('hands-free %s' % ('on' if on else 'off'))


class TvMic:
    def __init__(self):
        self.sub = subprocess.Popen(['luna-send', '-i', 'luna://com.webos.service.voiceinput/startStreaming',
                                     json.dumps({'id': 'internal1', 'subscribe': True})],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.sock = None
        self.rest = b''
        # Connect only once LG has answered the subscription. The socket file always exists, so a
        # connection made earlier is accepted and then dropped within ~20 ms as an unknown client
        # ("no reserved client"); when luna-send starts slowly (the TV short of memory) that
        # happened before startStreaming was even sent, and every "Hi LG" died at once.
        t0, out = time.time(), b''
        fd = self.sub.stdout.fileno()
        while time.time() - t0 < 4.0 and b'socketPath' not in out:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                d = os.read(fd, 4096)
                if not d:
                    break
                out += d
        if b'socketPath' not in out:
            log(f'TV mic: no answer to startStreaming after {int((time.time() - t0) * 1000)} ms: {out[:200]!r}')
            return
        threading.Thread(target=self._drain, daemon=True).start()
        while time.time() - t0 < 6.0:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(TV_SOCKET)
                self.sock = s
                break
            except OSError:
                time.sleep(0.01)
        if self.sock:
            self.sock.settimeout(0.1)

    def _drain(self):
        """Keep reading the subscription's later updates so luna-send never blocks on a full pipe."""
        try:
            while self.sub.stdout.read(4096):
                pass
        except (OSError, ValueError):
            pass

    def read(self):
        """Channel 0 as 16 kHz mono PCM ('' when nothing arrived in 0.1 s), or None if the stream ended."""
        if not self.sock:
            return None
        try:
            d = self.sock.recv(16000)
        except socket.timeout:
            return b''
        except OSError:
            return None
        if not d:
            return None
        d = self.rest + d
        frame = 2 * TV_CHANNELS
        n = len(d) // frame * frame
        self.rest = d[n:]
        a = array.array('h')
        a.frombytes(d[:n])
        return a[0::TV_CHANNELS].tobytes()

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        finally:
            self.sub.kill()
            try:
                self.sub.wait(1)                      # reap it (no zombie luna-send)
            except subprocess.TimeoutExpired:
                pass
            luna_async('luna://com.webos.service.voiceinput/stopStreaming', {'id': 'internal1'})


pending_downs = []                  # remote presses seen while the TV mic was listening
followup = {'at': 0.0}              # when to listen for a reply to a spoken answer (TV mic only)


class BargeIn(threading.Thread):
    """While the assistant thinks and speaks (a conversation started on the TV mic), listen for the
    user talking over it. LG's echo cancelling leaves only a faint trace of the TV's own voice
    (FINDINGS F16), but Gemini can still make out words in it, so the decision is ours, by level:
    over half of 0.3 s well above both the room and the leftover echo."""

    def __init__(self, mic, floor, tr):
        super().__init__(daemon=True)
        self.mic, self.floor, self.tr = mic, floor, tr
        self.stop_at = None                           # set once the answer's end is known
        self.hit = None                               # the interrupting speech so far (PCM)
        self.done = threading.Event()

    def run(self):
        echo, recent, ring, buf = 0.0, [], b'', b''
        st = {'frames': 0, 'max': 0, 'over': 0, 'best': 0, 't0': time.time()}
        try:
            while self.stop_at is None or time.time() < self.stop_at:
                pcm = self.mic.read()
                if pcm is None:
                    break
                if not pcm:
                    continue
                ring = (ring + pcm)[-16000:]          # the last 0.5 s: the start of an interruption
                buf += pcm
                while len(buf) >= 640:
                    a = array.array('h', buf[:640])
                    buf = buf[640:]
                    rms = (sum(x * x for x in a) / 320.0) ** 0.5
                    thr = max(700.0, self.floor * 5, echo * 4)
                    loud = rms > thr
                    if not loud:
                        echo += (rms - echo) * 0.05   # what's left of the TV's own voice
                    recent = (recent + [loud])[-15:]
                    st['frames'] += 1
                    st['max'] = max(st['max'], int(rms))
                    st['over'] += loud
                    st['best'] = max(st['best'], sum(recent))
                    if sum(recent) >= 8:
                        self.hit = ring
                        self.tr.barged = True
                        self.tr.cancel()
                        self.tr.done.set()
                        log('TV mic: interrupted (level %d, threshold %d)' % (rms, thr))
                        return
        finally:
            log('TV mic during the answer: %.1f s, %d frames, loudest %d, %d over the threshold (last %d; '
                'room %d, echo %d), most in 0.3 s: %d of 15' % (time.time() - st['t0'], st['frames'], st['max'],
                                                               st['over'], max(700.0, self.floor * 5, echo * 4),
                                                               self.floor, echo, st['best']))
            self.done.set()


def tv_session(cfg, keys, events, t_start, wake, src, prefill=None):
    """prefill: (speech so far, the open TvMic) when the user interrupted the last answer."""
    tr, why = make_transcriber(cfg, events)
    if not tr:
        if prefill:
            prefill[1].close()
        events.send('error', {'message': why})
        return None
    mic = prefill[1] if prefill else TvMic()
    if not mic.sock:
        tr.cancel()
        events.send('error', {'message': 'Could not open the TV’s microphone'})
        return None
    loudness = Loudness()
    recording = bytearray() if debug_on(cfg) else None
    total, batch, last_flush = 0, b'', time.time()
    floor, run, started, quiet_since, voiced = 200.0, 0, None, None, 0
    frame_buf = b''
    muting = False
    keep_mic = False
    reopened = ended = False
    if prefill:                                       # an interruption: the user is already talking
        started = time.time()
        voiced = 15
        loudness.add(prefill[0])
        total += len(prefill[0])
        tr.audio(prefill[0])
        if recording is not None:
            recording += prefill[0]
    try:
        while True:
            now = time.time()
            for s_, c, t in keys.events():           # the remote takes over
                if s_ == 1:
                    pending_downs.append((t, c))
            if pending_downs:
                tr.cancel()
                log('TV mic: the remote was pressed; stopping')
                return None
            if listen_stop['t'] > t_start and started is None:
                tr.cancel()
                log('TV mic: a result was picked or the overlay closed; stopping')
                return None
            if started is None and now - t_start > TV_WAIT_S:
                break
            if started is not None and quiet_since and now - quiet_since > TV_QUIET_S and voiced < 5:
                started = quiet_since = None              # a click or tap (under 0.1 s): keep waiting
                voiced = 0
            if started is not None and (now - started > TV_MAX_S or (quiet_since and now - quiet_since > TV_QUIET_S)):
                break
            pcm = mic.read()
            if pcm is None and total == 0 and not reopened:
                # After the TV wakes from standby, LG's voice service still hears "Hi LG" but ends our
                # stream at once, until hands-free is turned on again (FINDINGS F15). Do that, retry once.
                reopened = True
                log('TV mic: the stream ended before any sound; turning hands-free on again and retrying')
                mic.close()
                luna('luna://com.webos.service.voiceinput/setting/setActivation', {'settingStatus': True}, 3000)
                time.sleep(0.5)
                mic = TvMic()
                if mic.sock:
                    continue
                pcm = None
            if pcm is None:
                log('TV mic: stream ended after %.1f s of sound' % (total / 32000.0))
                ended = True
                break
            if not pcm:
                continue
            if cfg.get('muteWhileListening') and not muting:
                muting = True
                threading.Thread(target=mute_on, daemon=True).start()
            loudness.add(pcm)
            total += len(pcm)
            batch += pcm
            if recording is not None:
                recording += pcm
            frame_buf += pcm
            while len(frame_buf) >= 640:              # 20 ms frames: when does speech start and stop?
                a = array.array('h', frame_buf[:640])
                frame_buf = frame_buf[640:]
                rms = (sum(x * x for x in a) / 320.0) ** 0.5
                thr = max(LOUD_RMS * 1.5, floor * 3)
                if rms > thr:
                    run += 1
                    voiced += started is not None
                    quiet_since = None
                    if run >= 3 and started is None:
                        started = time.time()
                        events.send('state', {'state': 'speaking'})
                else:
                    run = 0
                    floor += (rms - floor) * 0.05      # the room's background level
                    if started is not None and quiet_since is None:
                        quiet_since = time.time()
            if batch and (now - last_flush >= 0.04 or len(batch) >= 3200):
                events.send('audio', {'pcm': base64.b64encode(batch).decode()}, keep=False)
                tr.audio(batch)
                batch, last_flush = b'', now
        keep_mic = started is not None
    finally:
        if not keep_mic:
            mic.close()
    if batch:
        tr.audio(batch)
    secs = total / 32000.0
    if started is None:
        tr.cancel()
        log('TV mic: %s (%s)' % ('no sound from the mic' if ended and total == 0 else 'no speech in %.0f s' % TV_WAIT_S, src))
        events.send('state', {'state': 'cancel'})
        return None
    barge = BargeIn(mic, floor, tr)
    barge.start()
    try:
        rec = conclude(cfg, tr, events, wake, loudness, secs, recording, t_start,
                       {'mic': 'tv', 'src': src}, 'TV mic, %s' % src)
        if not barge.hit:                             # keep listening until the answer has played
            barge.stop_at = max(time.time(), (rec or {}).get('_speech_end') or 0) + 0.3
            barge.done.wait(300)
    finally:
        barge.stop_at = 0
        barge.done.wait(2)
        if not barge.hit:
            mic.close()
    if barge.hit:                                     # the next turn keeps the mic open
        rec = dict(rec or {}, _barge=(barge.hit, mic))
    return rec


def conclude(cfg, tr, events, wake, loudness, secs, recording, t_start, extra, how):
    """After listening (either mic): drop silence, else let the assistant act. Returns the record."""
    record = dict({'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t_start))}, **extra)
    if loudness.loud < SPEECH_FRAMES and secs > 0:
        # No speech: don't ask the assistant (on silence it makes things up, often in Spanish).
        if tr:
            tr.cancel()
        log('no speech (%.1f s, %d loud frames, %s)' % (secs, loudness.loud, how))
        if loudness.loud <= 1:
            events.send('state', {'state': 'cancel'})                       # an accidental hold
        else:
            events.send('did', {'text': 'Please say that again'})
            events.send('state', {'state': 'done'})
        record.update(loud_frames=loudness.loud, result='no speech')
        if recording is not None:
            save_debug(bytes(recording), record)
        return record
    log('heard %.1f s (%s, %d loud frames)' % (secs, how, loudness.loud))
    events.send('state', {'state': 'thinking', 'seconds': round(secs, 1)})
    record['engine'] = 'assistant' if isinstance(tr, Assistant) else 'transcribe'
    try:
        finish(cfg, tr, events, record)
        wake.speech_s = getattr(tr, 'speech_bytes', 0) / 48000.0       # 24 kHz 16-bit
        record['_speech_end'] = getattr(tr, 't_spoke', 0) + wake.speech_s if getattr(tr, 'spoke', False) else 0
    finally:
        if recording is not None:
            save_debug(bytes(recording), {k: v for k, v in record.items() if not k.startswith('_')})
    return record


def finish(cfg, tr, events, record):
    """After release: wait for the assistant, then do or show what it decided. Fills record (debug)."""
    if isinstance(tr, Assistant):
        t_end = time.time()
        tr.end()
        tr.done.wait(10)
        if getattr(tr, 'barged', False):
            record['interrupted'] = 'while deciding'
            return
        record['decided_ms'] = int((time.time() - t_end) * 1000)
        log('heard %s; decided after %d ms' % (private(cfg, tr.final), record['decided_ms']))
        record['heard'] = tr.final.strip()
        if tr.final:
            events.send('final', {'text': tr.final.strip()})
        if tr.calls:
            record['calls'] = tr.calls
            for call in tr.calls[:1]:
                try:
                    if (call['name'] == 'tv_command' and call['args'].get('action') == 'power_off'
                            and not re.search(r'\b(off|shut|power|sleep|standby)\b', tr.final, re.I)):
                        kind, data = 'did', {'text': 'Say “turn off the TV” to turn it off', 'error': True}
                    else:
                        kind, data = act(call, cfg)
                except Exception as e:
                    log('action failed:', e)
                    kind, data = 'did', {'text': 'That didn’t work', 'error': True}
                record['result'] = {'kind': kind, 'text': data.get('text'), 'error': data.get('error', False)} if kind == 'did' \
                    else {'kind': kind, 'titles': [r['title'] for r in data.get('results') or []]}
                log('did: %s' % json.dumps(record['result'], ensure_ascii=False))
                if call['name'] not in ('unclear', 'pick_result'):
                    remember(tr.final, results_outcome(data) if kind == 'results'
                             else 'The TV did: %s%s' % (data.get('text') or '', ' (failed)' if data.get('error') else ''))
                if data.get('press'):
                    press_behind_overlay(events, data.pop('press'))
                    return
                if kind == 'pick':
                    events.send('pick', data)
                    return
                events.send(kind, data)
                if kind == 'results':
                    events.send('state', {'state': 'choose'})
                    if any(r.get('offers') for r in data.get('results') or []):
                        screen['results_at'] = time.time()
                        record['_listen'] = True      # listen a few seconds for "play it", "the second one"
                    return
        elif tr.answer or tr.spoke:
            tr.done.wait(180)                 # let the whole spoken answer arrive (a story can be long)
            if getattr(tr, 'cancelled', False):
                record['interrupted'] = 'closed with Back'
                log('answer stopped (closed with Back)')
                return
            if getattr(tr, 'barged', False):
                record['interrupted'] = 'while answering'
                remember(tr.final, 'You started answering: "%s" (the user interrupted you)' % tr.answer.strip())
                return
            answer = tr.answer.strip()
            record.update(answer=answer, answer_ms=int((time.time() - t_end) * 1000), speech_chunks=tr.speech_n)
            log('answered (%d audio chunks): %s' % (tr.speech_n, private(cfg, answer)))
            remember(tr.final, 'You answered: "%s"' % answer)
            events.send('answer', {'text': answer, 'final': True})
        elif tr.error:
            record['error'] = tr.error
            events.send('error', {'message': 'The assistant failed: ' + tr.error[:160]})
        else:
            record['result'] = {'kind': 'did', 'text': 'Didn’t catch that', 'error': True}
            events.send('did', {'text': 'Didn’t catch that', 'error': True})
    elif tr:
        t_end = time.time()
        tr.end()
        tr.done.wait(5)
        log('final after %d ms: %s' % ((time.time() - t_end) * 1000, private(cfg, tr.final)))
        record['heard'] = tr.final
        if tr.error and not tr.final:
            record['error'] = tr.error
            events.send('error', {'message': 'Speech recognition failed: ' + tr.error[:160]})
        events.send('final', {'text': tr.final})
    events.send('state', {'state': 'done'})


# Right after a full restart the AI button reaches LG for the ~50 s before Homebrew's startup
# hooks run, and with LG's voice terms off LG offers its terms screen (FINDINGS). Close it.
LG_VOICE_SCREENS = ('com.webos.app.firstuse-overlay',)


BOOTS = DIR + '/boots.log'


def note_boot():
    """Keep a short history of when the daemon starts and how long the TV had been up: a start at an
    uptime under a few minutes was a full restart, not a wake from standby."""
    try:
        up = float(open('/proc/uptime').read().split()[0])
        old = open(BOOTS).read().splitlines()[-49:] if os.path.exists(BOOTS) else []
        with open(BOOTS, 'w') as f:
            f.write('\n'.join(old + ['%s up %d s' % (time.strftime('%Y-%m-%d %H:%M:%S'), up)]) + '\n')
    except (OSError, ValueError, IndexError):
        pass


def close_lg_voice_screens():
    for app in LG_VOICE_SCREENS:
        r = luna('luna://com.webos.applicationManager/closeByAppId', {'id': app}, 1500)
        if '"returnValue":true' in r.replace(' ', ''):
            log('closed LG\'s %s (the AI button reached LG before this started)' % app)


def main():
    lock = open(LOCK, 'w')
    try:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log('already running')
        return
    token = secrets.token_hex(16)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, token.encode())
    os.close(fd)
    mute_restore()                        # a crash left the TV muted: undo it
    events = Events(token)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), events.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = load_config()
    if cfg.get('engine', 'live') == 'live':
        engine = 'assistant ' + cfg.get('live_model', DEFAULTS['live_model'])
    else:
        engine = cfg['model'] if cfg.get('stt') == 'gemini' else 'ElevenLabs ' + cfg.get('elevenlabs_model', 'scribe_v3_live')
    log('ready: remote %s, engine: %s' % (cfg['remote'] or '(not found)', engine))
    close_lg_voice_screens()
    note_boot()
    threading.Thread(target=installed_apps, daemon=True).start()
    threading.Thread(target=refresh_new_titles, args=(cfg.get('country', 'US'),), daemon=True).start()
    claims = Claims()
    mic = Mic(cfg['remote'])
    keys = KeyLog()
    far = FarVoice()
    hands_free = cfg.get('handsFree')
    if hands_free:
        set_hands_free(True)
    cfg_mtime = 0.0

    def run(src, t, code=None, prefill=None):
        nonlocal cfg, mic
        followup['at'] = 0.0
        try:
            cfg = load_config()               # settings changes apply at the next press
            if src == 'remote':
                mic = Mic(cfg['remote'])
            rec = session(cfg, keys, events, mic, t, code, src, prefill)
            mute_restore()
            while rec and rec.get('_barge'):  # talked over the answer: that's the next turn
                rec = session(cfg, keys, events, mic, time.time(), None, 'tv-barge', rec['_barge'])
                mute_restore()
            if src != 'remote' and rec and rec.get('answer') and rec.get('_speech_end'):
                followup['at'] = rec['_speech_end'] + 0.7   # once the answer has finished playing
            elif rec and rec.get('_listen') and cfg.get('resultsByVoice', True):
                followup['at'] = time.time() + 0.2          # results on screen: listen for a pick
        except Exception as e:
            log('session failed:', e)
            mute_restore()
            events.send('error', {'message': str(e)[:160]})
            events.send('state', {'state': 'done'})
        finally:
            far.triggers()                    # a "Hi LG" heard meanwhile was the TV hearing itself, or stale

    while True:
        evs = keys.events()
        if os.path.exists(FLAG):          # Remote Remapper is open: leave the keys to it
            time.sleep(0.05)
            continue
        try:
            m = os.path.getmtime(CONFIG)
        except OSError:
            m = 0.0
        if m != cfg_mtime:                    # the hands-free setting changed: tell LG's engine
            cfg_mtime = m
            hf = bool(load_config().get('handsFree'))
            if hf != bool(hands_free):
                hands_free = hf
                set_hands_free(hf)
        mine = claims.get()
        downs = pending_downs[:] + [(t, c) for s, c, t in evs if c in mine and s == 1]
        pending_downs[:] = []
        downs = [(t, c) for t, c in downs if c in mine]
        heard = far.triggers()
        if downs:
            run('remote', downs[0][0], downs[0][1])
        elif heard and hands_free:
            log('heard "Hi LG" (seen %s ms after LG logged it)' % getattr(far, 'lag_ms', '?'))
            run('tv', time.time())
        elif followup['at'] and time.time() >= followup['at']:
            run('tv-followup', time.time())
        time.sleep(0.02)

if __name__ == '__main__':
    main()
