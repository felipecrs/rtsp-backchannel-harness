"""Talk-flow tests on any ONVIF camera with a speaker, judged by the doorbell's microphone.

The camera plays a loud sweep through its speaker and `vto.Listener()` (the doorbell, VTO_HOST) says whether
it heard it, so the doorbell must be able to hear the camera. The camera is set by CAM_URL
(for example rtsp://camera/ch0) with CAM_USER and CAM_PASSWORD.

  python camera.py                       # every test, 3 tries each
  python camera.py late-none late-track --repeat 5
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from urllib.parse import urlsplit

import vto
from probe import max_gap_ms
from vto import Media, Session, now

TESTS = {
    'standard': 'SETUP the speaker, PLAY, talk',
    'exclusive': 'a second talk session while one plays',
    'late-none': 'SETUP the speaker in a playing session, then no PLAY',
    'late-session': 'SETUP the speaker in a playing session, then PLAY the session',
    'late-track': 'SETUP the speaker in a playing session, then PLAY the speaker track',
}
LOCK_WAIT_S = 30 * 60
NOISY_REST = 50  # a doorbell microphone at rest reads about 8; above this it hears the room and 'heard' means little


def find_speaker(medias: list[Media]) -> tuple[Media, tuple[int, str, int]]:
    """The first sendonly audio track with a codec we can encode. A camera offers several speaker codecs
    (a Thingino: AAC, PCMU, PCMA) and we encode only PCMU, PCMA and L16.
    shortcut: needs a=rtpmap lines; static payload types without one are skipped."""
    for m in medias:
        if m.kind == 'audio' and m.direction == 'sendonly':
            for pt, (name, rate) in m.codecs.items():
                if name.upper() in vto.ENCODERS:
                    return m, (pt, name.upper(), rate)
    raise RuntimeError('no sendonly audio track with PCMU, PCMA or L16 in the camera SDP:\n' + '\n'.join(
        f'  {m.kind} {m.control} {m.direction} {list(m.codecs.values())}' for m in medias))


def find_stream(medias: list[Media]) -> Media:
    """The first track the camera sends (its video or audio): not sendonly, since those are its speakers."""
    for m in medias:
        if m.direction != 'sendonly':
            return m
    raise RuntimeError('the camera offers no track to play besides its speakers')


# a Thingino's SDP: video, then three speaker tracks (AAC, PCMU, PCMA) that are all sendonly
_SDP = ('v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=sendrecv\r\na=control:track1\r\n'
        'm=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000/1\r\na=sendonly\r\na=control:track2\r\n'
        'm=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendonly\r\na=control:track3\r\n'
        'm=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=sendonly\r\na=control:track4\r\n')
assert find_speaker(vto.parse_sdp(_SDP))[0].control == 'track3'
assert find_stream(vto.parse_sdp(_SDP)).control == 'track1'


def camera_config() -> tuple[str, str | None, str | None]:
    url = os.environ.get('CAM_URL', '')
    user, password = os.environ.get('CAM_USER'), os.environ.get('CAM_PASSWORD')
    if not url:
        sys.exit('set CAM_URL to the camera RTSP URL, e.g. rtsp://camera/ch0, and CAM_USER and CAM_PASSWORD')
    if urlsplit(url).username:
        sys.exit('put the camera login in CAM_USER and CAM_PASSWORD, not in CAM_URL')
    if user and password is None:
        sys.exit('set CAM_PASSWORD too')
    return url, user, password


class Camera:
    def __init__(self):
        self.url, self.user, self.password = camera_config()

    def session(self) -> Session:
        s = Session(self.url, require=True, auth=False)  # the header is what makes the camera offer its speaker
        s.user, s.password = self.user, self.password
        return s

    def describe(self, s: Session):
        r = s.describe()
        if r.code != 200:
            raise RuntimeError(f'camera DESCRIBE {r.code}' + (' (set CAM_USER and CAM_PASSWORD)' if r.code == 401 else ''))
        return find_speaker(s.medias)

    def playing(self, s: Session) -> int:
        """DESCRIBE done; SETUP and PLAY the camera's own stream, and check that it really sends. Returns its channel."""
        r, ch = s.setup(find_stream(s.medias), 0)
        if r.code != 200 or ch is None:
            raise RuntimeError(f'SETUP of the camera stream {r.code}, channel {ch}')
        s.listen(ch)
        r = s.play()
        if r.code != 200:
            raise RuntimeError(f'PLAY of the camera stream {r.code}')
        time.sleep(1.0)
        if not s.packets.get(ch):
            raise RuntimeError('the camera stream sent no packets after PLAY')
        return ch


def talk(s: Session, ch: int | None, codec: tuple[int, str, int], listener: vto.Listener) -> dict | None:
    if ch is None:
        return None
    try:
        t0 = s.send_audio(ch, codec, vto.test_signal(codec[2]))
    except OSError as e:
        return {'heard': False, 'error': repr(e)}
    time.sleep(2.4)
    h = listener.heard(t0)
    return {k: h[k] for k in ('heard', 'baseline', 'peak', 'onset_ms')}


def stream_stats(s: Session, ch: int, packets_before: int, t_from: float) -> dict:
    """The camera stream's packets before and after, and its longest gap since t_from: a stall shows here."""
    return {'packets_before': packets_before, 'packets_after': s.packets.get(ch, 0), 'max_gap_ms': max_gap_ms(s, ch, t_from, now())}


def heard_str(h: dict | None) -> str:
    if h is None:
        return 'no talk'
    if 'error' in h:
        return f"NOT heard (error: {h['error']})"
    return (f"{'heard' if h['heard'] else 'NOT heard'} (peak {h['peak']}, rest {h['baseline']})"
            + (' [noisy room, unreliable]' if h['baseline'] > NOISY_REST else ''))


def run_standard(cam: Camera, listener) -> dict:
    s = cam.session()
    try:
        speaker, codec = cam.describe(s)
        r, ch = s.setup(speaker, 2)
        p = s.play()
        return {'setup': r.code, 'play': p.code, 'talk': talk(s, ch if r.code == 200 else None, codec, listener)}
    finally:
        s.close(wait=True)


def run_exclusive(cam: Camera, listener) -> dict:
    s, s2 = cam.session(), None
    try:
        speaker, codec = cam.describe(s)
        stream = cam.playing(s)
        n0, t0 = s.packets[stream], now()
        s2 = cam.session()
        out = {'second_describe': s2.describe().code, 'setup': None, 'play': None, 'talk': None}
        if out['second_describe'] == 200:
            r, ch = s2.setup(speaker, 2)
            out.update(setup=r.code, play=s2.play().code, talk=talk(s2, ch if r.code == 200 else None, codec, listener))
        out['stream'] = stream_stats(s, stream, n0, t0)
        return out
    finally:
        for x in (s2, s):
            if x:
                x.close(wait=True)


def run_late(cam: Camera, listener, play: str) -> dict:
    s = cam.session()
    try:
        speaker, codec = cam.describe(s)
        stream = cam.playing(s)
        n0, t0 = s.packets[stream], now()
        r, ch = s.setup(speaker, 2)
        p = None
        if play == 'session':
            p = s.play().code
        elif play == 'track':
            p = s.request('PLAY', s.track_url(speaker)).code
        time.sleep(0.5)
        t = talk(s, ch if r.code == 200 else None, codec, listener)
        return {'setup': r.code, 'play': p, 'alive': s.closed_at is None, 'talk': t,
                'stream': stream_stats(s, stream, n0, t0)}
    finally:
        s.close(wait=True)


def run(name: str, cam: Camera, listener: vto.Listener) -> dict:
    if name == 'standard':
        return run_standard(cam, listener)
    if name == 'exclusive':
        return run_exclusive(cam, listener)
    return run_late(cam, listener, name.split('-', 1)[1])


def line(name: str, i: int, x: dict) -> str:
    parts = []
    if 'second_describe' in x:
        parts.append(f"second DESCRIBE {x['second_describe']}")
    for k, label in (('setup', 'SETUP'), ('play', 'PLAY')):
        if x.get(k) is not None:
            parts.append(f'{label} {x[k]}')
    if 'alive' in x:
        parts.append('connection ' + ('alive' if x['alive'] else 'DROPPED'))
    parts.append(heard_str(x['talk']))
    if 'stream' in x:
        st = x['stream']
        parts.append(f"camera stream {st['packets_before']} -> {st['packets_after']} packets, max gap {st['max_gap_ms']:.0f} ms")
    return f'{name} #{i}: ' + ', '.join(parts)


def summary(name: str, tries: list[dict]) -> str:
    n = len(tries)
    heard = sum(bool(x.get('talk') and x['talk']['heard']) for x in tries)
    codes = '; '.join(f"{label} {sorted({x[k] for x in tries if x.get(k) is not None})}"
                      for k, label in (('second_describe', 'second DESCRIBE'), ('setup', 'SETUP'), ('play', 'PLAY'))
                      if any(x.get(k) is not None for x in tries))
    dropped = sum(x.get('alive') is False for x in tries)
    noisy = sum(bool(x.get('talk') and x['talk'].get('baseline', 0) > NOISY_REST) for x in tries)
    streams = [x['stream'] for x in tries if 'stream' in x]
    stalled = sum(st['packets_after'] <= st['packets_before'] for st in streams)
    return (f'{name}: heard {heard}/{n}' + (f' ({codes})' if codes else '') + (f', connection dropped {dropped}/{n}' if dropped else '')
            + (f', judge noisy in {noisy}/{n}' if noisy else '')
            + (f", camera stream max gap {max(st['max_gap_ms'] for st in streams):.0f} ms" + (f', stopped {stalled}/{n}' if stalled else '') if streams else ''))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('tests', nargs='*', metavar='test',
                    help='; '.join(f'{k}: {v}' for k, v in TESTS.items()) + ' (default: all)')
    ap.add_argument('--repeat', type=int, default=3)
    a = ap.parse_args()
    bad = [t for t in a.tests if t not in TESTS]
    if bad:
        sys.exit(f'unknown test {bad}; choose from {list(TESTS)}')
    names = a.tests or list(TESTS)
    cam = Camera()

    results = {}
    with vto.device_lock('camera.py ' + ' '.join(names), wait_s=LOCK_WAIT_S):
        listener = vto.Listener()
        try:
            for name in names:
                tries = results[name] = []
                for i in range(1, a.repeat + 1):
                    try:
                        x = run(name, cam, listener)
                    except (RuntimeError, OSError, AssertionError) as e:
                        x = {'talk': {'heard': False, 'error': repr(e)}}
                    tries.append(x)
                    print(line(name, i, x), flush=True)
                    time.sleep(1.0)
                print(summary(name, tries), flush=True)
        finally:
            listener.close()
    print('saved', vto.save_run('camera', {'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'results': results}))


if __name__ == '__main__':
    main()
