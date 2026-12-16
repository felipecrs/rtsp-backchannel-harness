"""Test harness for a doorbell's ONVIF backchannel (two-way audio) over RTSP.

Settings, all environment variables:
- VTO_HOST: the doorbell's address (required);
- VTO_USER (default admin) and VTO_PASSWORD: its RTSP login;
- VTO_LOCK: the lock file, default `vto-<host>.lock` in the system temp directory.

Without VTO_PASSWORD, the password is read from Frigate's config through the `hab` CLI (Home Assistant).
It is never stored or printed.

Everything here talks to the real doorbell, which other things may also use, so:
- one run at a time: take `device_lock()` first;
- check `backchannel_free()` before holding the speaker, and hold it for seconds, not minutes;
- when `hab` and a Frigate app are there, compare `frigate_snapshot()` before and after a run to
  check that Frigate kept streaming. Without them those checks are skipped.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
RUNS = HERE / 'runs'
HOST = os.environ.get('VTO_HOST', '')
MAIN = f'rtsp://{HOST}/cam/realmonitor?channel=1&subtype=0'
ONVIF = MAIN + '&unicast=true&proto=Onvif'
REQUIRE = 'www.onvif.org/ver20/backchannel'
now = time.perf_counter


def require_config():
    """Exit with a one-line message when VTO_HOST or the password is missing. Call before any scenario."""
    if not HOST:
        sys.exit('set VTO_HOST to the doorbell address (see README.md)')
    try:
        credentials()
    except HabError as e:
        sys.exit(str(e))


# ---------------------------------------------------------------- hab, credentials, Frigate

class HabError(RuntimeError):
    pass


def hab(*args: str) -> dict:
    exe = shutil.which('hab') or shutil.which('hab.exe')
    if not exe:
        raise HabError('hab not found in PATH')
    out = subprocess.run([exe, *args, '--json'], capture_output=True, text=True, encoding='utf-8')
    try:
        d = json.loads(out.stdout or out.stderr)
    except json.JSONDecodeError:
        raise HabError((out.stdout + out.stderr).strip()[:500])
    if not d.get('success'):
        err = d.get('error') or {}
        if err.get('code') == 'AUTH_REQUIRED' or 'status_code' in err and err['status_code'] == 401:
            raise HabError('hab is not logged in: ' + json.dumps(err)[:500])
        raise HabError(json.dumps(err)[:500])
    return d['data']


def frigate_app() -> str:
    apps = hab('app', 'list')
    found = [a['slug'] for a in apps if 'frigate' in a['slug'] and a.get('state') == 'started']
    if len(found) != 1:
        raise HabError(f'expected one started Frigate app, found {found}')
    return found[0]


def frigate_api(path: str):
    return hab('app', 'request', frigate_app(), path)['body']


_creds: tuple[str, str] | None = None


def credentials() -> tuple[str, str]:
    """(user, password) for the doorbell: VTO_USER/VTO_PASSWORD, else from Frigate's config."""
    global _creds
    if _creds:
        return _creds
    if os.environ.get('VTO_PASSWORD'):
        _creds = os.environ.get('VTO_USER', 'admin'), os.environ['VTO_PASSWORD']
        return _creds
    try:
        raw = frigate_api('/api/config/raw')
    except HabError as e:
        raise HabError(f'set VTO_PASSWORD (and VTO_USER if it is not admin). Reading it from Frigate through hab failed: {e}') from None
    m = re.search(r'rtsp://([^:@/\s]+):([^@\s]+)@' + re.escape(HOST) + r'[:/]', raw)
    if not m:
        raise HabError(f'set VTO_PASSWORD (and VTO_USER if it is not admin). Frigate\'s config has no rtsp://user:password@{HOST} URL')
    _creds = m.group(1), m.group(2)
    return _creds


def redact(text: str) -> str:
    text = re.sub(r'(rtsp://[^:@/\s]+:)[^@\s]+@', r'\1***@', text)
    text = re.sub(r'((?:Authorization|WWW-Authenticate): Digest ).*', r'\1<redacted>', text, flags=re.I)
    return text


_frigate_off = False


def frigate_snapshot() -> dict | None:
    """go2rtc producers in Frigate that read from the doorbell: bytes so far and whether the speaker is in use.

    None, with a one-line note the first time, when hab or the Frigate app isn't there."""
    global _frigate_off
    if _frigate_off:
        return None
    try:
        streams = frigate_api('/api/go2rtc/streams')
    except HabError as e:
        _frigate_off = True
        print(f'note: Frigate checks skipped ({e})'.replace('\n', ' ')[:300])
        return None
    snap = {'t': time.time(), 'producers': {}}
    for name, s in streams.items():
        for p in s.get('producers') or []:
            url = p.get('url') or ''
            if HOST not in url:
                continue
            medias = p.get('medias') or []
            key = f'{name} {redact(url)[:160]}'
            snap['producers'][key] = {
                'recv': p.get('bytes_recv', 0), 'send': p.get('bytes_send', 0),
                'playing': bool(medias),
                'speaker': any('sendonly' in m for m in medias),
            }
    return snap


def frigate_problems(before: dict | None, after: dict | None) -> list[str]:
    problems = []
    if not before or not after:
        return problems
    for key, b in before['producers'].items():
        a = after['producers'].get(key)
        if b['playing'] and b['recv'] and (not a or a['recv'] <= b['recv']):
            problems.append(f'stopped receiving: {key}')
    return problems


def frigate_verdict(before: dict | None, after: dict | None) -> str:
    if not before or not after:
        return 'not checked'
    return '; '.join(frigate_problems(before, after)) or 'kept streaming'


def speaker_in_use_by_frigate(snap: dict | None) -> bool:
    return bool(snap) and any(p['speaker'] and p['send'] for p in snap['producers'].values())


# ---------------------------------------------------------------- lock

# One lock per doorbell, shared by every checkout on this machine (WSL has its own temp directory: set VTO_LOCK to share).
LOCK = Path(os.environ.get('VTO_LOCK') or Path(tempfile.gettempdir()) / f"vto-{re.sub(r'[^A-Za-z0-9._-]', '_', HOST)}.lock")
LOCK_STALE_S = 20 * 60
LOCK_UNWRITTEN_S = 5  # a run creates the file just before it writes its JSON, so an unreadable one is held until it is this old


@contextlib.contextmanager
def device_lock(owner: str, wait_s: float = 0):
    """One harness run at a time against the doorbell, across sessions and processes."""
    require_config()
    deadline = now() + wait_s
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({'owner': owner, 'pid': os.getpid(), 'since': time.time()}).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                held = json.loads(LOCK.read_text())
                since, limit = held['since'], LOCK_STALE_S
            except (OSError, ValueError, KeyError, TypeError):
                held = {}
                try:
                    since, limit = LOCK.stat().st_mtime, LOCK_UNWRITTEN_S
                except OSError:
                    continue  # released meanwhile
            if time.time() - since > limit:
                LOCK.unlink(missing_ok=True)
                continue
            if now() >= deadline:
                raise RuntimeError(f'doorbell lock held by {held} ({LOCK})')
            time.sleep(2)
    try:
        yield
    finally:
        LOCK.unlink(missing_ok=True)


# ---------------------------------------------------------------- codecs and test signal

def alaw2lin(a: int) -> int:
    a ^= 0x55
    t = (a & 0x0F) << 4
    seg = (a & 0x70) >> 4
    t += 8 if seg == 0 else 0x108
    if seg > 1:
        t <<= seg - 1
    return t if a & 0x80 else -t


def lin2alaw(s: int) -> int:
    s = max(-32768, min(32767, s)) >> 3
    if s >= 0:
        mask = 0xD5
    else:
        mask, s = 0x55, -s - 1
    for seg, end in enumerate((0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)):
        if s <= end:
            return ((seg << 4) | ((s >> (1 if seg < 2 else seg)) & 0x0F)) ^ mask
    return 0x7F ^ mask


def ulaw2lin(u: int) -> int:
    u = ~u & 0xFF
    t = (((u & 0x0F) << 3) + 0x84) << ((u & 0x70) >> 4)
    return 0x84 - t if u & 0x80 else t - 0x84


def lin2ulaw(s: int) -> int:
    sign = 0
    if s < 0:
        s, sign = -s, 0x80
    s = min(s, 32635) + 0x84
    exp = 7
    while exp > 0 and not s & (0x4000 >> (7 - exp)):
        exp -= 1
    return ~(sign | exp << 4 | (s >> (exp + 3)) & 0x0F) & 0xFF


for _x in (0, 100, -100, 1000, -5000, 12000, -32000):
    assert abs(ulaw2lin(lin2ulaw(_x)) - _x) <= max(16, abs(_x) // 16), _x
    assert abs(alaw2lin(lin2alaw(_x)) - _x) <= max(16, abs(_x) // 16), _x

ENCODERS = {
    'PCMU': lambda xs: bytes(lin2ulaw(x) for x in xs),
    'PCMA': lambda xs: bytes(lin2alaw(x) for x in xs),
    'L16': lambda xs: b''.join(max(-32768, min(32767, x)).to_bytes(2, 'big', signed=True) for x in xs),
}
DECODERS = {
    'PCMU': lambda b: [ulaw2lin(x) for x in b],
    'PCMA': lambda b: [alaw2lin(x) for x in b],
    'L16': lambda b: [int.from_bytes(b[i:i + 2], 'big', signed=True) for i in range(0, len(b) - 1, 2)],
}


def test_signal(rate: int, seconds: float = 1.5, amp: int = 32000) -> list[int]:
    """Full-scale square-wave sweeps up and down between 200 Hz and 3.5 kHz.

    The doorbell's microphone filters a steady tone or noise from its own speaker,
    but picks up these sweeps (checked 2026-12-12: mic level 8 at rest, 300 to 600 while playing).
    """
    out, ph, seg = [], 0.0, int(rate * 0.5)
    for j in range(int(rate * seconds)):
        k = j % seg
        up = (j // seg) % 2 == 0
        f = 200 + 3300 * (k / seg if up else 1 - k / seg)
        ph += f / rate
        out.append(amp if ph % 1 < 0.5 else -amp)
    return out


# ---------------------------------------------------------------- RTSP

# New connections faster than about one every 250 to 500 ms make the doorbell answer 503 and drop
# connections for seconds (checked 2026-12-12 with connect-rate). Space them out unless a
# scenario measures exactly that (paced=False).
MIN_CONNECT_INTERVAL_S = float(os.environ.get('VTO_MIN_CONNECT_INTERVAL', '0.6'))
_last_connect = 0.0
_connect_lock = threading.Lock()


def pace_connect():
    global _last_connect
    with _connect_lock:
        time.sleep(max(0.0, _last_connect + MIN_CONNECT_INTERVAL_S - now()))
        _last_connect = now()


@dataclass
class Media:
    kind: str
    control: str
    direction: str
    codecs: dict[int, tuple[str, int]]  # payload type -> (name, clock rate)

    def codec(self, name: str | None = None, rate: int | None = None) -> tuple[int, str, int]:
        for pt, (n, r) in self.codecs.items():
            if (name is None or n.upper() == name.upper()) and (rate is None or r == rate):
                return pt, n.upper(), r
        raise KeyError(f'{name}/{rate} not in {self.codecs}')


def parse_sdp(sdp: str) -> list[Media]:
    medias = []
    for block in re.split(r'\r?\nm=', '\n' + sdp)[1:]:
        lines = block.splitlines()
        kind = lines[0].split()[0]
        control = next((l[10:] for l in lines if l.startswith('a=control:')), '')
        direction = next((l[2:] for l in lines if l in ('a=sendonly', 'a=recvonly', 'a=sendrecv', 'a=inactive')), 'sendrecv')
        codecs = {}
        for l in lines:
            if l.startswith('a=rtpmap:'):
                pt, enc = l[9:].split(' ', 1)
                name, rate = enc.split('/')[:2]
                codecs[int(pt)] = (name, int(rate))
        medias.append(Media(kind, control, direction, codecs))
    return medias


@dataclass
class Response:
    code: int
    headers: dict
    body: str
    ms: float


class Session:
    """A minimal RTSP-over-TCP client: digest auth, interleaved RTP, a reader thread."""

    def __init__(self, url: str = ONVIF, require: bool = False, user_agent: str = 'vto-harness',
                 auth: bool = True, timeout: float = 5, paced: bool = True):
        self.url = url
        u = urlsplit(url)
        if paced and u.hostname == HOST:
            pace_connect()
        self.sock = socket.create_connection((u.hostname, u.port or 554), timeout=timeout)
        self.require = require
        self.user_agent = user_agent
        self.user, self.password = credentials() if auth else (None, None)
        self.cseq = 0
        self.digest: tuple[str, str] | None = None
        self.session: str | None = None
        self.timeout = timeout
        self.responses: queue.Queue = queue.Queue()
        self.capture: dict[int, list] = {}  # channel -> [(arrival, payload)]
        self.packets: dict[int, int] = {}  # channel -> count
        self.closed_at: float | None = None
        self.medias: list[Media] = []
        self.sdp = ''
        self._ssrc = os.urandom(4)
        self._seq: dict[int, int] = {}
        self._ts: dict[int, int] = {}
        self._wlock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    # -- wire

    def _reader(self):
        buf = b''

        def need(n):
            nonlocal buf
            while len(buf) < n:
                d = self.sock.recv(65536)
                if not d:
                    raise ConnectionError
                buf += d
        try:
            self.sock.settimeout(None)
            while True:
                need(4)
                if buf[:1] == b'$':
                    ch, n = buf[1], int.from_bytes(buf[2:4], 'big')
                    need(4 + n)
                    self.packets[ch] = self.packets.get(ch, 0) + 1
                    if ch in self.capture and n > 12:
                        cc = buf[4] & 0x0F
                        self.capture[ch].append((now(), buf[4 + 12 + 4 * cc:4 + n]))
                    buf = buf[4 + n:]
                    continue
                while b'\r\n\r\n' not in buf:
                    need(len(buf) + 1)
                head, buf = buf.split(b'\r\n\r\n', 1)
                lines = head.decode(errors='replace').split('\r\n')
                hdr = {k.strip().lower(): v.strip() for k, _, v in (l.partition(':') for l in lines[1:])}
                n = int(hdr.get('content-length', 0))
                need(n)
                body, buf = buf[:n].decode(errors='replace'), buf[n:]
                if lines[0].startswith('RTSP/'):
                    self.responses.put((now(), int(lines[0].split()[1]), hdr, body))
        except (OSError, ConnectionError, ValueError):
            self.closed_at = now()
            self.responses.put(None)

    def _send(self, method: str, url: str, headers: list[str]):
        self.cseq += 1
        h = [f'{method} {url} RTSP/1.0', f'CSeq: {self.cseq}', f'User-Agent: {self.user_agent}']
        if self.require:
            h.append(f'Require: {REQUIRE}')
        if self.digest:
            realm, nonce = self.digest
            ha1 = hashlib.md5(f'{self.user}:{realm}:{self.password}'.encode()).hexdigest()
            ha2 = hashlib.md5(f'{method}:{url}'.encode()).hexdigest()
            r = hashlib.md5(f'{ha1}:{nonce}:{ha2}'.encode()).hexdigest()
            h.append(f'Authorization: Digest username="{self.user}", realm="{realm}", nonce="{nonce}", uri="{url}", response="{r}"')
        if self.session:
            h.append(f'Session: {self.session}')
        with self._wlock:
            self.sock.sendall(('\r\n'.join(h + headers) + '\r\n\r\n').encode())

    def request(self, method: str, url: str | None = None, headers: list[str] | None = None,
                wait: bool = True) -> Response | None:
        url = url or self.url
        t = now()
        self._send(method, url, headers or [])
        if not wait:
            return None
        r = self._get()
        if r.code == 401 and self.user:
            m = re.search(r'realm="([^"]+)".*nonce="([^"]+)"', r.headers.get('www-authenticate', ''))
            self.digest = m.groups()
            self._send(method, url, headers or [])
            r = self._get()
        r.ms = (now() - t) * 1000
        if 'session' in r.headers and not self.session:
            self.session = r.headers['session'].split(';')[0]
        return r

    def _get(self) -> Response:
        try:
            item = self.responses.get(timeout=self.timeout)
        except queue.Empty:
            return Response(0, {}, 'timeout', 0)
        if item is None:
            self.responses.put(None)
            return Response(-1, {}, 'connection closed', 0)
        _, code, hdr, body = item
        return Response(code, hdr, body, 0)

    # -- RTSP steps

    def describe(self) -> Response:
        r = self.request('DESCRIBE', headers=['Accept: application/sdp'])
        if r.code == 200:
            self.sdp = r.body
            self.medias = parse_sdp(r.body)
        return r

    def media(self, kind='audio', direction='recvonly') -> Media:
        return next(m for m in self.medias if m.kind == kind and m.direction == direction)

    def track_url(self, media: Media) -> str:
        return media.control if '://' in media.control else f'{self.url}/{media.control}'

    def setup(self, media: Media, interleaved: int = 0) -> tuple[Response, int | None]:
        """Returns the channel the doorbell assigns: it picks its own, whatever we ask for."""
        r = self.request('SETUP', self.track_url(media),
                         [f'Transport: RTP/AVP/TCP;unicast;interleaved={interleaved}-{interleaved + 1}'])
        m = re.search(r'interleaved=(\d+)', r.headers.get('transport', ''))
        ch = int(m.group(1)) if m else None
        return r, ch

    def play(self) -> Response:
        return self.request('PLAY', self.url + '/')

    def teardown(self, wait: bool = True, url: str | None = None) -> Response | None:
        return self.request('TEARDOWN', url or self.url + '/', wait=wait)

    def close(self, teardown: bool = True, wait: bool = False):
        if teardown and self.closed_at is None:
            with contextlib.suppress(OSError):
                self.teardown(wait=wait)
        with contextlib.suppress(OSError):
            self.sock.close()

    # -- media

    def listen(self, channel: int):
        self.capture.setdefault(channel, [])

    def send_audio(self, channel: int, codec: tuple[int, str, int], samples: list[int], frame_ms: int = 20) -> float:
        """Paced RTP to the doorbell. Returns when the first packet was sent."""
        pt, name, rate = codec
        enc = ENCODERS[name]
        per = rate * frame_ms // 1000
        seq, ts = self._seq.get(channel, 0), self._ts.get(channel, 0)
        t0 = now()
        for i in range(0, len(samples) - per + 1, per):
            rtp = bytes([0x80, (0x80 if i == 0 else 0) | pt]) + (seq & 0xFFFF).to_bytes(2, 'big') + \
                (ts & 0xFFFFFFFF).to_bytes(4, 'big') + self._ssrc + enc(samples[i:i + per])
            with self._wlock:
                self.sock.sendall(b'$' + bytes([channel]) + len(rtp).to_bytes(2, 'big') + rtp)
            seq, ts = seq + 1, ts + per
            time.sleep(max(0.0, t0 + (i // per + 1) * frame_ms / 1000 - now()))
        self._seq[channel], self._ts[channel] = seq, ts
        return t0


# ---------------------------------------------------------------- probes used by scenarios

def describe_status(require: bool = True, url: str = ONVIF, paced: bool = True) -> tuple[int, float]:
    """A DESCRIBE on a fresh connection: (status, ms); -1 when the doorbell closes the connection."""
    s = Session(url, require=require, paced=paced)
    try:
        r = s.describe()
        return r.code, r.ms
    finally:
        s.close(teardown=False)


def backchannel_free() -> bool:
    return describe_status(True)[0] == 200


def wait_backchannel_free(max_s: float = 60) -> float:
    """Seconds waited until a session asking for the speaker would be accepted."""
    t = now()
    while not backchannel_free():
        if now() - t > max_s:
            raise RuntimeError(f'the doorbell speaker stayed busy for {max_s:.0f} s (someone talking?)')
        time.sleep(1)
    return now() - t


NOISY_REST = 50  # a doorbell microphone at rest reads about 8; above this it hears the room and the sweep can't stand out
MUTED_MAX = 30  # while the doorbell's own speaker plays, its microphone reads about 8 (13 to 25 at the edges), in a quiet room and a loud one
MUTED_S = 1.0  # so long at that level, in all, counts as the microphone muting; the sweep's turnaround blips don't break it
MUTED_SPAN_S = 2.0  # counted from the first low level: it lasts about as long as the 1.5 s sound, and a longer span only collects dips


def judge(lv: list[int], duration: float = 1.5, before: float = 1.0, max_onset: float = 1.5, muting: bool = False) -> dict:
    """Did the test sound come out, from the microphone levels (every 100 ms, `before` s before the talk onwards)?

    'sweep': the level rises to 8 times the resting level (at least 60) within max_onset s of the talk and holds
    0.2 s, so a car or a voice outside doesn't count (both happened on 2026-12-12).
    'muted' (only with muting=True, and only in a noisy room, where the sweep is lost in the noise): the doorbell
    mutes its microphone while its own speaker plays (9 of 9 talks on 2026-12-16), so the level drops to the floor
    within max_onset s and stays there MUTED_S in all. A quiet room is already at the floor, so it proves nothing there,
    and another camera's speaker doesn't mute the doorbell's microphone: leave muting off for those.
    """
    n0 = round(before / 0.1)
    base = sorted(x for x in lv[:n0] if x >= 0) or [0]
    baseline = base[len(base) // 2]
    win = lv[n0:n0 + round((duration + 0.8) / 0.1)]
    threshold = max(8 * baseline, 60)
    onset = next((i for i in range(min(len(win) - 1, round(max_onset / 0.1) + 1))
                  if win[i] >= threshold and win[i + 1] >= threshold), None)
    how = None if onset is None else 'sweep'
    # shortcut: a noisy room that goes quiet on its own looks the same (3 of 27 saved talks played by another camera, which doesn't
    # mute the doorbell: rest 59 to 536), so 'muted' is weaker evidence than 'sweep'. Asking for a loud level just before the drop
    # removes all 3 but also 25 of the 93 saved doorbell talks it counts; upgrade if a false 'heard' shows up.
    if how is None and muting and baseline > NOISY_REST:
        low = [i for i, x in enumerate(win) if 0 <= x <= MUTED_MAX]  # -1 is a gap in the stream, not silence
        if low and low[0] <= round(max_onset / 0.1) and sum(i < low[0] + round(MUTED_SPAN_S / 0.1) for i in low) >= round(MUTED_S / 0.1):
            how, onset = 'muted', low[0]
    return {'heard': how is not None, 'how': how, 'baseline': baseline, 'peak': max(win, default=-1),
            'onset_ms': None if onset is None else onset * 100, 'levels': lv, 'mic_gap': -1 in lv[n0:]}


class Listener:
    """The doorbell's own microphone, through a plain session (no backchannel header), so it never takes the speaker."""

    def __init__(self):
        self.s = Session(MAIN, require=False)
        r = self.s.describe()
        assert r.code == 200, f'listener DESCRIBE {r.code}'
        self.media = self.s.media('audio', 'recvonly')
        pt, name, self.rate = next(iter([(p, n.upper(), r) for p, (n, r) in self.media.codecs.items()]))
        if name not in DECODERS:
            raise RuntimeError(f'doorbell mic codec {name} not supported (set its audio encoding to G.711 PCMA or PCMU)')
        self.decode = DECODERS[name]
        r, self.ch = self.s.setup(self.media, 0)
        assert r.code == 200, f'listener SETUP {r.code}'
        self.s.listen(self.ch)
        r = self.s.play()
        assert r.code == 200, f'listener PLAY {r.code}'
        self._stop = threading.Event()
        threading.Thread(target=self._keepalive, daemon=True).start()
        time.sleep(1.2)

    def _keepalive(self):
        # the doorbell stops a playing session after about 80 s without requests (probe.py idle, 2026-12-12)
        while not self._stop.wait(30):
            with contextlib.suppress(OSError):
                self.s.request('GET_PARAMETER')

    def levels(self, t0: float, before: float = 1.0, after: float = 3.0, step: float = 0.1) -> list[int]:
        pkts = self.s.capture[self.ch]
        out = []
        k = -before
        while k < after - 1e-9:
            pcm = [x for t, p in pkts if t0 + k <= t < t0 + k + step for x in self.decode(p)]
            out.append(round(math.sqrt(sum(x * x for x in pcm) / len(pcm))) if pcm else -1)
            k += step
        return out

    def heard(self, t0: float, duration: float = 1.5, before: float = 1.0, after: float = 3.0,
              max_onset: float = 1.5, muting: bool = False) -> dict:
        """Did the test sound come out? See judge(). Pass muting=True when the doorbell itself is the speaker."""
        return judge(self.levels(t0, before, after), duration, before, max_onset, muting)

    def close(self):
        self._stop.set()
        self.s.close()


def save_run(kind: str, data: dict) -> Path:
    RUNS.mkdir(exist_ok=True)
    p = RUNS / f'{time.strftime("%Y%m%d-%H%M%S")}-{kind}.json'
    p.write_text(redact(json.dumps(data, indent=2, default=str)))
    return p
