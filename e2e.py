"""Drive a go2rtc build against the doorbell and check that talking works, the way Frigate and the card use it.

A local go2rtc (any binary: a release, or a branch built with `go build`) gets the doorbell as a stream,
a Frigate-like RTSP client keeps reading its audio (so the source is already playing when a talk starts),
and each talk plays a test sound into the stream through go2rtc's /api/ffmpeg (the same RTSP backchannel
code path as a WebRTC microphone). The doorbell's own microphone tells whether the sound came out.

  python e2e.py --go2rtc C:/path/go2rtc.exe --layout original --talks 5 --gap 8
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

import vto
from vto import MAIN, ONVIF, Session, now

LAYOUTS = {
    # one source does everything: Frigate's audio keeps it playing, talking has to join it
    'original': ['{onvif}#media=audio#backchannel=1'],
    # what Frigate runs now: audio from a source without the speaker, a talk-only source opened per talk
    'talk-only': ['{main}#media=audio#backchannel=0', '{onvif}#media=audio#backchannel=1'],
}
INTERESTING = ('backchannel', 'reconnect', "can't", '[exec]', '[ffmpeg]', 'producer', 'consumer', 'panic', 'CONN state', 'wrong response', ' ERR ', ' WRN ',
               'RTSP/1.0 4', 'RTSP/1.0 5', 'TEARDOWN', 'SETUP', 'DESCRIBE rtsp://' + vto.HOST)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Go2rtc:
    def __init__(self, exe: str, layout: str, trace: bool, workdir: Path):
        self.api, self.rtsp = free_port(), free_port()
        user, pw = vto.credentials()
        auth = f'rtsp://{user}:{pw}@{vto.HOST}'
        srcs = [s.format(onvif=ONVIF.replace(f'rtsp://{vto.HOST}', auth), main=MAIN.replace(f'rtsp://{vto.HOST}', auth))
                for s in LAYOUTS[layout]]
        cfg = {
            'api': {'listen': f'127.0.0.1:{self.api}'},
            'rtsp': {'listen': f'127.0.0.1:{self.rtsp}'},
            'webrtc': {'listen': ''},
            'srtp': {'listen': ''},
            'log': {'format': 'text', 'level': 'debug' if trace else 'info', 'rtsp': 'trace' if trace else 'debug',
                    'streams': 'trace', 'exec': 'trace' if trace else 'debug', 'ffmpeg': 'trace' if trace else 'debug'},
            'streams': {'doorbell': srcs},
        }
        self.config = workdir / 'go2rtc.yaml'
        self.config.write_text(json.dumps(cfg))  # JSON is valid YAML
        self.lines: list[tuple[float, str]] = []
        self.proc = subprocess.Popen([exe, '-config', str(self.config)], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        threading.Thread(target=self._read, daemon=True).start()
        for _ in range(100):
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{self.api}/api', timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError('go2rtc did not start:\n' + '\n'.join(l for _, l in self.lines[-20:]))
        self.version = next((l for _, l in self.lines if 'version=' in l), '?')

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append((now(), vto.redact(line.rstrip())))

    def talk(self, wav: Path) -> tuple[int, str]:
        q = urllib.parse.urlencode({'dst': 'doorbell', 'file': wav.as_posix()})
        req = urllib.request.Request(f'http://127.0.0.1:{self.api}/api/ffmpeg?{q}', method='POST')
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode(errors='replace')[:300]
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors='replace')[:300]

    def log_between(self, t0: float, t1: float) -> list[str]:
        return [l for t, l in self.lines if t0 <= t <= t1 and any(k in l for k in INTERESTING)]

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.config.unlink(missing_ok=True)


class Consumer:
    """Reads the stream's audio from go2rtc like Frigate does, and measures gaps."""

    def __init__(self, port: int):
        self.s = Session(f'rtsp://127.0.0.1:{port}/doorbell?audio&backchannel=0', auth=False, paced=False, timeout=15)
        r = self.s.describe()
        if r.code != 200:
            raise RuntimeError(f'go2rtc DESCRIBE {r.code}: {r.body[:200]}')
        media = next(m for m in self.s.medias if m.kind == 'audio')
        r, self.ch = self.s.setup(media, 0)
        assert r.code == 200, f'go2rtc SETUP {r.code}'
        self.s.listen(self.ch)
        assert self.s.play().code == 200

    def max_gap_ms(self, t0: float, t1: float) -> float:
        ts = [t for t, _ in self.s.capture[self.ch] if t0 <= t <= t1]
        return max((b - a for a, b in zip(ts, ts[1:])), default=float('inf')) * 1000 if len(ts) > 1 else float('inf')

    def close(self):
        self.s.close()


def write_wav(path: Path, rate: int = 8000):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b''.join(x.to_bytes(2, 'little', signed=True) for x in vto.test_signal(rate)))


def plan(a) -> list[float]:
    """Start times of each talk, in seconds after the first."""
    if a.preset == 'burst':
        return [0, 2, 4]
    if a.preset == 'idle':
        return [0, 45, 50]
    if a.preset == 'parallel':
        return [0, 0]
    return [i * a.gap for i in range(a.talks)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--go2rtc', required=True, help='path to the go2rtc binary to test')
    ap.add_argument('--layout', choices=LAYOUTS, default='original')
    ap.add_argument('--no-consumer', action='store_true', help="don't keep the source playing (fresh session per talk)")
    ap.add_argument('--talks', type=int, default=5)
    ap.add_argument('--gap', type=float, default=8, help='seconds between talk starts')
    ap.add_argument('--preset', choices=('burst', 'idle', 'parallel'), help='burst: 3 talks 2 s apart; idle: talk, wait 45 s, talk twice; parallel: 2 at once')
    ap.add_argument('--trace', action='store_true', help='RTSP trace logs (saved redacted)')
    ap.add_argument('--owner', default='e2e.py')
    ap.add_argument('--runs', type=int, default=1, help='repeat with a fresh go2rtc each time')
    a = ap.parse_args()
    runs = [run_once(a) for _ in range(a.runs)]
    if a.runs > 1:
        for i in range(len(plan(a))):
            ok = sum(r['talks'][i]['heard'] for r in runs if i < len(r['talks']))
            print(f'talk {i + 1}: heard in {ok}/{len(runs)} runs')



def run_once(a) -> dict:
    starts = plan(a)
    run = {'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'args': vars(a), 'talks': []}
    with vto.device_lock(a.owner), tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        wav = tmp / 'sweep.wav'
        write_wav(wav)
        before = vto.frigate_snapshot()
        if vto.speaker_in_use_by_frigate(before):
            sys.exit('someone is talking through Frigate right now; try again later')
        vto.wait_backchannel_free(60)
        g = Go2rtc(a.go2rtc, a.layout, a.trace, tmp)
        consumer = listener = None
        try:
            run['go2rtc'] = g.version
            print('go2rtc:', g.version)
            if not a.no_consumer:
                consumer = Consumer(g.rtsp)
            listener = vto.Listener()
            time.sleep(3)
            base = now()
            results: dict[int, dict] = {}

            def one(i: int):
                time.sleep(max(0.0, base + starts[i] - now()))
                t = now()
                code, body = g.talk(wav)
                results[i] = {'start_s': round(t - base, 2), 'api': code, 'api_body': body if code != 200 else '',
                              'api_ms': round((now() - t) * 1000)}

            threads = [threading.Thread(target=one, args=(i,)) for i in range(len(starts))]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            time.sleep(5)
            for i in sorted(results):
                r = results[i]
                t = base + r['start_s']
                nxt = base + starts[i + 1] if i + 1 < len(starts) else t + 5
                h = listener.heard(t, duration=min(3.0, max(1.0, nxt - t - 0.8)), before=1.0, after=5.0, muting=True)
                r.update({k: h[k] for k in ('heard', 'how', 'peak', 'baseline', 'onset_ms', 'levels')})
                if consumer:
                    r['consumer_max_gap_ms'] = round(consumer.max_gap_ms(t - 0.5, min(nxt, t + 4)))
                r['log'] = g.log_between(t - 0.2, min(nxt, t + 4))
                run['talks'].append(r)
                gap = f", Frigate-like audio max gap {r['consumer_max_gap_ms']} ms" if consumer else ''
                errs = [l for l in r['log'] if any(k in l for k in ("can't", 'reconnect', 'failed', 'ERR', 'WRN'))]
                print(f"talk {i + 1} at {r['start_s']:5.1f} s: API {r['api']} in {r['api_ms']} ms, "
                      f"{'heard' if r['heard'] else 'NOT heard'}{' by ' + r['how'] if r['how'] else ''} (peak {r['peak']}, onset {r['onset_ms']} ms){gap}"
                      + (f'\n    ' + '\n    '.join(e[:200] for e in errs[:6]) if errs else '') + (f"\n    API: {r['api_body']}" if r['api_body'] else ''))
        finally:
            for c in (consumer, listener):
                if c:
                    c.close()
            g.stop()
            log = vto.RUNS / f'{time.strftime("%Y%m%d-%H%M%S")}-e2e-go2rtc.log'
            vto.RUNS.mkdir(exist_ok=True)
            log.write_text('\n'.join(l for _, l in g.lines), encoding='utf-8')
            run['log_file'] = log.name
        time.sleep(3)
        after = vto.frigate_snapshot()
    run['frigate_problems'] = vto.frigate_problems(before, after)
    ok = sum(t['heard'] for t in run['talks'])
    print(f'{ok}/{len(run["talks"])} talks heard. Frigate:', vto.frigate_verdict(before, after))
    print('saved', vto.save_run('e2e', run))
    return run


if __name__ == '__main__':
    main()
