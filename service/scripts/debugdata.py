"""Voice Search debug data: with "debug" on, each press is kept for testing.

    save(dir, pcm, record)   -> keeps <time>.opus (the audio) and <time>.json (what was heard, said and done)

* Audio is 16 kHz mono speech, encoded as Ogg Opus at 16 kbit/s (about 2 KB a second, a sixteenth
  of the WAV) with the TV's own libopus through ctypes: the TV has no Opus encoder program and
  GStreamer has no opusenc (FINDINGS F11). If libopus fails, a WAV is kept instead.
* Only the newest KEEP presses are kept. To clear it all, delete the folder's files (the
  service's clearDebug, and the Voice Search settings screen, do that).

Standard library only.
"""
import ctypes, json, os, struct, time

KEEP = 20
RATE = 16000
FRAME = 320                      # 20 ms at 16 kHz
BITRATE = 16000

_opus = []                       # [lib] once loaded, [None] if it can't be


def _lib():
    if not _opus:
        try:
            lib = ctypes.CDLL('libopus.so.0')
            lib.opus_encoder_create.restype = ctypes.c_void_p
            lib.opus_encoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_encode.restype = ctypes.c_int
            lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
            lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
            _opus.append(lib)
        except OSError:
            _opus.append(None)
    return _opus[0]


# ---------- Ogg pages (RFC 3533) ----------

_CRC = []
for _i in range(256):
    _r = _i << 24
    for _ in range(8):
        _r = ((_r << 1) ^ 0x04C11DB7) if _r & 0x80000000 else (_r << 1)
    _CRC.append(_r & 0xFFFFFFFF)


def _crc(data):
    c = 0
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) ^ b) & 0xFF]
    return c


def _page(packets, granule, serial, seq, flags):
    lacing = b''
    for p in packets:
        lacing += b'\xff' * (len(p) // 255) + bytes([len(p) % 255])
    head = struct.pack('<4sBBqIIIB', b'OggS', 0, flags, granule, serial, seq, 0, len(lacing)) + lacing
    page = head + b''.join(packets)
    return page[:22] + struct.pack('<I', _crc(page)) + page[26:]


def opus_ogg(pcm):
    """16 kHz mono s16le PCM -> Ogg Opus bytes, or None if libopus isn't usable."""
    lib = _lib()
    if not lib:
        return None
    err = ctypes.c_int(0)
    enc = lib.opus_encoder_create(RATE, 1, 2048, ctypes.byref(err))      # 2048: OPUS_APPLICATION_VOIP
    if not enc or err.value:
        return None
    try:
        lib.opus_encoder_ctl(ctypes.c_void_p(enc), 4002, ctypes.c_int(BITRATE))   # OPUS_SET_BITRATE
        look = ctypes.c_int(0)
        if lib.opus_encoder_ctl(ctypes.c_void_p(enc), 4027, ctypes.byref(look)) != 0:  # OPUS_GET_LOOKAHEAD
            look.value = 104
        pre_skip = look.value * 3                                         # in 48 kHz samples
        samples = len(pcm) // 2
        pcm = pcm[:samples * 2] + b'\0' * ((-samples) % FRAME * 2)        # whole frames
        out = ctypes.create_string_buffer(1500)
        packets = []
        for off in range(0, len(pcm), FRAME * 2):
            n = lib.opus_encode(enc, pcm[off:off + FRAME * 2], FRAME, out, len(out))
            if n < 0:
                return None
            packets.append(out.raw[:n])
    finally:
        lib.opus_encoder_destroy(enc)
    serial = int(time.time()) & 0xFFFFFFFF
    vendor = b'voicesearch libopus'
    pages = [_page([b'OpusHead' + struct.pack('<BBHIhB', 1, 1, pre_skip, RATE, 0, 0)], 0, serial, 0, 0x02),
             _page([b'OpusTags' + struct.pack('<I', len(vendor)) + vendor + struct.pack('<I', 0)], 0, serial, 1, 0)]
    if not packets:
        return None
    for seq, start in enumerate(range(0, len(packets), 50), 2):          # one page a second
        last = start + 50 >= len(packets)
        granule = pre_skip + (samples * 3 if last else (start + 50) * FRAME * 3)  # the last page trims the padding
        pages.append(_page(packets[start:start + 50], granule, serial, seq, 0x04 if last else 0))
    return b''.join(pages)


def wav(pcm):
    return (b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVEfmt ' +
            struct.pack('<IHHIIHH', 16, 1, 1, RATE, RATE * 2, 2, 16) + b'data' + struct.pack('<I', len(pcm)) + pcm)


def save(folder, pcm, record):
    """Keep one press: its audio and its record. Returns the audio file's path."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    name = os.path.join(folder, time.strftime('%Y%m%d-%H%M%S'))
    audio = opus_ogg(pcm) if pcm else None
    path = name + ('.opus' if audio else '.wav')
    if pcm:
        with open(path, 'wb') as f:
            f.write(audio or wav(pcm))
    with open(name + '.json', 'w') as f:
        json.dump(record, f, ensure_ascii=False, indent=1)
    prune(folder)
    return path


def prune(folder, keep=KEEP):
    """Delete all but the newest `keep` presses (any of their files)."""
    stems = sorted({n.rsplit('.', 1)[0] for n in os.listdir(folder) if '.' in n})
    for stem in stems[:-keep] if keep else stems:
        for ext in ('.opus', '.wav', '.json', '.txt'):
            try:
                os.remove(os.path.join(folder, stem + ext))
            except OSError:
                pass
