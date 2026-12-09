"""Run JavaScript inside a web app on this TV, over the web app manager's Chrome remote
debugging port (FINDINGS F17). Used for app adapters, such as YouTube's player.

    evaluate('youtube.leanback.v4', 'document.title') -> 'YouTube on TV'

Standard library only: the TV's Python has no package installer.
"""
import base64, json, os, socket, struct, urllib.request

PORT = 9998


class Error(Exception):
    pass


def pages():
    with urllib.request.urlopen('http://127.0.0.1:%d/json/list' % PORT, timeout=2) as r:
        return json.loads(r.read())


def page_for(app_id):
    """The debugging target of a running web app (its description is the app id), or None."""
    for p in pages():
        if p.get('type') == 'page' and p.get('description') == app_id:
            return p
    return None


class _Socket:
    def __init__(self, url, timeout=3.0):
        host, path = url.split('://', 1)[1].split('/', 1)
        h, p = host.split(':')
        self.sock = socket.create_connection((h, int(p)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(('GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                           'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n' % (path, host, key)).encode())
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise Error('closed during handshake')
            head += chunk
        if b' 101 ' not in head.split(b'\r\n', 1)[0]:
            raise Error('handshake refused')
        self.buf = head.split(b'\r\n\r\n', 1)[1]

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
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise Error('closed')
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        msg = b''
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7f
            if n == 126:
                n = struct.unpack('>H', self._read(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._read(8))[0]
            data = self._read(n)
            op = b0 & 0x0f
            if op == 8:
                raise Error('closed')
            if op in (0, 1, 2):
                msg += data
                if b0 & 0x80:
                    return msg.decode('utf-8', 'replace')

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def call(app_id, commands, timeout=3.0):
    """Send DevTools commands [(method, params), ...] to the app's page; returns their results."""
    p = page_for(app_id)
    if not p:
        raise Error('%s is not running' % app_id)
    ws = _Socket(p['webSocketDebuggerUrl'], timeout)
    out = []
    try:
        for i, (method, params) in enumerate(commands, 1):
            ws.send(json.dumps({'id': i, 'method': method, 'params': params}))
            while True:
                m = json.loads(ws.recv())
                if m.get('id') == i:
                    break
            out.append(m.get('result') or {})
    finally:
        ws.close()
    return out


def press_enter(app_id):
    """OK on the remote, delivered to the app's page as a real (trusted) key press."""
    key = {'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13}
    call(app_id, [('Input.dispatchKeyEvent', dict(key, type='keyDown')), ('Input.dispatchKeyEvent', dict(key, type='keyUp'))])


def evaluate(app_id, expression, timeout=3.0):
    """The value of a JavaScript expression in the app's page (promises are awaited).
    Raises Error if the app isn't running or the script throws."""
    p = page_for(app_id)
    if not p:
        raise Error('%s is not running' % app_id)
    ws = _Socket(p['webSocketDebuggerUrl'], timeout)
    try:
        ws.send(json.dumps({'id': 1, 'method': 'Runtime.evaluate',
                            'params': {'expression': expression, 'returnByValue': True, 'awaitPromise': True}}))
        while True:
            m = json.loads(ws.recv())
            if m.get('id') == 1:
                break
    finally:
        ws.close()
    r = m.get('result') or {}
    if 'exceptionDetails' in r:
        d = r['exceptionDetails']
        raise Error((d.get('exception') or {}).get('description') or d.get('text') or 'script error')
    return (r.get('result') or {}).get('value')
