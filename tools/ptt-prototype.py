#!/usr/bin/env python3
"""Push-to-talk with the Magic Remote's own mic (prototype).

Watches LG Input Hook's key log for a button (default: AI, 428). On press it
turns the remote's mic on (the Bluetooth HID feature report F9 03 that LG's
voiceinput_hidraw sends), records the mSBC audio the remote streams to
/dev/hidraw0, and on release (or, if the remote reports the release at once,
at the next press or after MAX_S) turns the mic off (F9 04), decodes the audio
with BlueZ's libsbc and writes a 16 kHz WAV.

Usage: ptt.py <remote bt address> [code] [outdir]
"""
import binascii, ctypes, json, os, struct, subprocess, sys, time, wave

ADDR = sys.argv[1]
CODE = int(sys.argv[2]) if len(sys.argv) > 2 else 428
OUTDIR = sys.argv[3] if len(sys.argv) > 3 else '/tmp/ptt'
MAX_S = 8.0          # longest recording
TAP_MS = 300         # a release this soon after the press = the remote doesn't report holds
LOG_DIR = '/tmp'


def log(*a):
    sys.stderr.write('ptt: ' + ' '.join(str(x) for x in a) + '\n'); sys.stderr.flush()


def luna(uri, payload, wait=3000):
    r = subprocess.run(['luna-send', '-n', '1', '-w', str(wait), uri, json.dumps(payload)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return r.stdout.strip()


def mic(on):
    return luna('luna://com.webos.service.bluetooth2/hid/internal/setReport',
                {'reportType': 'feature', 'reportData': [249, 3 if on else 4], 'address': ADDR})


def toast(msg):
    # fire and forget: the notification service is slow to answer
    subprocess.Popen(['luna-send', '-n', '1', 'luna://com.webos.notification/createToast',
                      json.dumps({'sourceId': 'io.github.arcataroger.remoteremapper', 'message': msg, 'noaction': True})],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


T0 = [0.0]
def mark(what):
    log('+%4d ms  %s' % ((time.time() - T0[0]) * 1000, what))


# ---------- mSBC decoding with BlueZ's libsbc ----------

_sbc = ctypes.CDLL('libsbc.so.1')
_sbc.sbc_decode.restype = ctypes.c_ssize_t
_sbc.sbc_decode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                            ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]


def decode_msbc(frames):
    state = ctypes.create_string_buffer(128)          # sbc_t (larger than needed)
    if _sbc.sbc_init_msbc(state, 0) != 0:
        raise RuntimeError('sbc_init_msbc failed')
    pcm = bytearray()
    out = ctypes.create_string_buffer(240 * 2)
    written = ctypes.c_size_t(0)
    for f in frames:
        n = _sbc.sbc_decode(state, f, len(f), out, len(out), ctypes.byref(written))
        if n > 0:
            pcm += out.raw[:written.value]
    _sbc.sbc_finish(state)
    return bytes(pcm)


def write_wav(path, pcm):
    with wave.open(path, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm)


# ---------- recording ----------

def record(stop_check):
    """Mic on, read hidraw0 until stop_check() says stop. Returns mSBC frames."""
    t0 = time.time(); fd = None; frames = []
    while fd is None and time.time() - t0 < 2.0:    # the node appears once the remote is awake
        try:
            fd = os.open('/dev/hidraw0', os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            time.sleep(0.02)
    if fd is None:
        log('no /dev/hidraw0 (remote asleep?)'); return frames
    mark('hidraw0 open')
    r = mic(True)
    mark('mic on answered %s' % ('ok' if '"returnValue":true' in r else r))
    toast('Listening…')
    first = True
    try:
        while not stop_check(time.time() - t0):
            try:
                b = os.read(fd, 1024)
            except BlockingIOError:
                time.sleep(0.003); continue
            except OSError as e:
                log('hidraw closed', e); break
            if len(b) == 124 and b[0] == 0xfe:
                if first:
                    mark('first audio packet'); first = False
                for off in (6, 66):
                    if b[off] == 0xad:
                        frames.append(b[off:off + 57])
    finally:
        mark('stop')
        mic(False)
        mark('mic off answered')
        os.close(fd)
    return frames


class KeyLog:
    def __init__(self):
        self.files = {}
        for n in os.listdir(LOG_DIR):
            if n.startswith('lginput-hook-') and n.endswith('.log'):
                p = os.path.join(LOG_DIR, n); self.files[p] = os.path.getsize(p)

    def events(self):
        out = []
        for p, off in self.files.items():
            size = os.path.getsize(p)
            if size < off: off = 0
            if size > off:
                with open(p, 'rb') as f:
                    f.seek(off); data = f.read(size - off)
                self.files[p] = size
                for line in data.split(b'\n'):
                    i, j = line.find(b'state='), line.find(b'uinput_code=')
                    if i >= 0 and j >= 0:
                        try:
                            out.append((int(line[i + 6:i + 7]), int(line[j + 12:].split()[0]), time.time()))
                        except ValueError:
                            pass
        return out


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    keys = KeyLog()
    log('waiting for key', CODE)
    n = 0
    while True:
        evs = [e for e in keys.events() if e[1] == CODE]
        downs = [e for e in evs if e[0] == 1]
        if not downs:
            time.sleep(0.02); continue
        t_down = downs[0][2]
        T0[0] = t_down
        mark('key down seen in the log')
        n += 1
        state = {'released_at': None, 'tap': None, 'pressed_again': False}
        # a release already in the same batch?
        for e in evs:
            if e[0] == 0 and e[2] >= t_down:
                state['released_at'] = e[2]

        def stop(elapsed):
            for e in keys.events():
                if e[1] != CODE: continue
                if e[0] == 0 and state['released_at'] is None:
                    state['released_at'] = e[2]
                    mark('key up seen in the log')
                elif e[0] == 1 and state['released_at'] is not None:
                    state['pressed_again'] = True
            if state['released_at'] is not None and state['tap'] is None:
                state['tap'] = (state['released_at'] - t_down) * 1000 < TAP_MS
            if elapsed >= MAX_S: return True
            if state['tap'] is False: return True                 # a real hold, now released
            if state['tap'] is True and state['pressed_again']: return True
            return False

        frames = record(stop)
        held = None if state['released_at'] is None else round((state['released_at'] - t_down) * 1000)
        if not frames:
            toast('No audio from the remote'); log('no audio'); continue
        pcm = decode_msbc(frames)
        path = os.path.join(OUTDIR, 'utterance-%d.wav' % n)
        write_wav(path, pcm)
        mark('decoded + saved')
        secs = len(pcm) / 32000.0
        mode = 'held (release reported on let-go)' if state['tap'] is False else ('tap (release reported at once)' if state['tap'] else 'no release seen')
        log('saved', path, '%.1f s' % secs, '| key held %s ms' % held, '|', mode)
        toast('Heard %.1f s (%s)' % (secs, 'push-to-talk' if state['tap'] is False else 'tap'))


if __name__ == '__main__':
    main()
