"""Raw RTSP scenarios against the doorbell's backchannel. Run `python probe.py --list` to see them.

Each scenario prints one line of facts and the run is saved to runs/ (gitignored).
Quick scenarios hold the speaker for a few seconds; --slow ones for up to 2 minutes;
--disruptive ones may affect Frigate's streams and only run when asked.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import time

import vto
from vto import ONVIF, Session, describe_status, now

SCENARIOS: dict[str, tuple] = {}


def scenario(name: str, desc: str, slow: bool = False, disruptive: bool = False):
    def wrap(fn):
        SCENARIOS[name] = (fn, desc, slow, disruptive)
        return fn
    return wrap


@contextlib.contextmanager
def session(require=True, url=ONVIF):
    s = Session(url, require=require)
    try:
        yield s
    finally:
        s.close(wait=True)


def playing(s: Session, audio=True, backchannel=False) -> dict:
    """DESCRIBE, SETUP the mic and/or speaker tracks, PLAY. Returns the assigned channels."""
    r = s.describe()
    if r.code != 200:
        raise RuntimeError(f'DESCRIBE {r.code}')
    ch = {}
    if audio:
        r, ch['mic'] = s.setup(s.media('audio', 'recvonly'), 0)
        assert r.code == 200, f'SETUP mic {r.code}'
        s.listen(ch['mic'])
    if backchannel:
        r, ch['speaker'] = s.setup(s.media('audio', 'sendonly'), 2)
        assert r.code == 200, f'SETUP speaker {r.code}'
    assert s.play().code == 200
    return ch


def max_gap_ms(s: Session, channel: int, t_from: float, t_to: float) -> float:
    ts = [t for t, _ in s.capture[channel] if t_from <= t <= t_to]
    if len(ts) < 2:
        return float('inf')
    return max(b - a for a, b in zip(ts, ts[1:])) * 1000


def talk(s: Session, channel: int, listener: vto.Listener, codec=('PCMU', 8000)) -> dict:
    c = s.media('audio', 'sendonly').codec(*codec)
    t0 = s.send_audio(channel, c, vto.test_signal(c[2]))
    time.sleep(2.4)
    h = listener.heard(t0, muting=True)
    return {k: h[k] for k in ('heard', 'how', 'baseline', 'peak', 'onset_ms')}


def heard_str(h: dict) -> str:
    return f"{'heard' if h['heard'] else 'NOT heard'}{' by ' + h['how'] if h['how'] else ''} (peak {h['peak']}, rest {h['baseline']})"


# ---------------------------------------------------------------- scenarios

@scenario('exclusive', 'a second session asking for the speaker while one plays only the mic')
def exclusive(a):
    with session() as s:
        playing(s)
        time.sleep(0.5)
        second = [describe_status(True) for _ in range(a.repeat)]
        plain = describe_status(False)
    codes = [c for c, _ in second]
    return {'second_with_require': second, 'second_without_require': plain,
            'summary': f'second with Require: {codes} (refusal takes {max(ms for _, ms in second):.0f} ms max); without: {plain[0]}'}


@scenario('slot-holder', 'which step of a session takes the speaker: DESCRIBE, SETUP mic, SETUP speaker, PLAY')
def slot_holder(a):
    steps = ('after DESCRIBE', 'after SETUP mic', 'after SETUP speaker', 'after PLAY', 'after TEARDOWN')
    seen = {k: [] for k in steps}
    for _ in range(a.repeat):
        with session() as s:
            r = s.describe()
            if r.code != 200:
                seen.setdefault('own DESCRIBE refused', []).append(r.code)
                time.sleep(1)
                continue
            seen[steps[0]].append(describe_status(True)[0])
            s.setup(s.media('audio', 'recvonly'), 0)
            seen[steps[1]].append(describe_status(True)[0])
            s.setup(s.media('audio', 'sendonly'), 2)
            seen[steps[2]].append(describe_status(True)[0])
            s.play()
            seen[steps[3]].append(describe_status(True)[0])
        time.sleep(0.5)
        seen[steps[4]].append(describe_status(True)[0])
        vto.wait_backchannel_free(30)
    return {**seen, 'summary': ', '.join(f'{k}: {v}' for k, v in seen.items())}


@scenario('describe-release', 'how long a connection that only did DESCRIBE keeps the speaker after it closes')
def describe_release(a):
    out = []
    for send_teardown in [False, True] * a.repeat:
        s = Session(ONVIF, require=True)
        first = s.describe().code
        s.close(teardown=send_teardown, wait=False)  # go2rtc's failed talk session sends a TEARDOWN with no Session
        t, codes = now(), []
        while now() - t < 30:
            code = describe_status(True)[0]
            codes.append(code)
            if code == 200:
                break
        out.append({'own_describe': first, 'teardown_sent': send_teardown, 'busy_s': round(now() - t, 2), 'codes': codes})
    return {'runs': out, 'summary': '; '.join(
        f"{'with' if x['teardown_sent'] else 'no'} TEARDOWN: {x['codes']}" for x in out)}


@scenario('connect-rate', 'new connections at a fixed interval: from which rate the doorbell answers 503 or drops them')
def connect_rate(a):
    out = []
    for interval in (1.0, 0.5, 0.25, 0.1, 0.05):
        codes = []
        for _ in range(12):
            t = now()
            codes.append(describe_status(False, vto.MAIN, paced=False)[0])
            time.sleep(max(0.0, t + interval - now()))
        bad = sum(c != 200 for c in codes)
        out.append({'interval_s': interval, 'codes': codes})
        time.sleep(3)
        vto.wait_backchannel_free(30)
        if bad:
            break  # found the limit; going faster only stresses the doorbell more
    return {'runs': out, 'summary': '; '.join(
        f"every {x['interval_s'] * 1000:.0f} ms: {sum(c == 200 for c in x['codes'])}/12 ok {sorted(set(x['codes']))}" for x in out)}


@scenario('talk-before-play', 'speaker set up before PLAY (what go2rtc does with a fresh session), per codec')
def talk_before_play(a):
    out = {}
    for codec in a.codecs:
        L = vto.Listener()
        try:
            with session() as s:
                ch = playing(s, audio=True, backchannel=True)
                time.sleep(0.5)
                out['/'.join(map(str, codec))] = talk(s, ch['speaker'], L, codec)
        finally:
            L.close()
        vto.wait_backchannel_free(30)
    return {'codecs': out, 'summary': '; '.join(f'{k}: {heard_str(v)}' for k, v in out.items())}


@scenario('talk-during-play', 'speaker set up in a session that is already playing the mic (no reconnect)')
def talk_during_play(a):
    L = vto.Listener()
    try:
        with session() as s:
            ch = playing(s)
            time.sleep(1.0)
            t_setup = now()
            r, spk = s.setup(s.media('audio', 'sendonly'), 2)
            h = talk(s, spk, L) if r.code == 200 else None
            normal = max_gap_ms(s, ch['mic'], t_setup - 1, t_setup)
            gap = max_gap_ms(s, ch['mic'], t_setup, now())
            again = describe_status(True)[0]
    finally:
        L.close()
    return {'setup': r.code, 'talk': h, 'mic_max_gap_ms': gap, 'mic_normal_max_gap_ms': normal,
            'second_session_while_talking': again,
            'summary': f'SETUP {r.code}, {heard_str(h) if h else "no talk"}, mic stream max gap {gap:.0f} ms (normally {normal:.0f} ms)'}


@scenario('speaker-release', 'how long the speaker stays busy after a session that used it ends')
def speaker_release(a):
    out = []
    for used, wait in [(True, True), (True, False), (False, True)] * a.repeat:
        s = Session(ONVIF, require=True)
        ch = playing(s, backchannel=used)
        if used:
            c = s.media('audio', 'sendonly').codec('PCMU', 8000)
            s.send_audio(ch['speaker'], c, [0] * 8000)  # 1 s of silence through the speaker
        s.close(teardown=True, wait=wait)
        t, codes = now(), []
        while now() - t < 60:
            code = describe_status(True)[0]
            codes.append(code)
            if code == 200:
                break
            time.sleep(0.1)
        out.append({'speaker_used': used, 'waited_teardown': wait, 'busy_s': round(now() - t, 2),
                    'codes': sorted(set(codes))})
    return {'runs': out, 'summary': '; '.join(
        f"{'speaker used' if x['speaker_used'] else 'mic only'}, {'TEARDOWN answered' if x['waited_teardown'] else 'TEARDOWN not awaited'}: "
        f"busy {x['busy_s']} s {x['codes']}" for x in out)}


@scenario('replay', 'add the speaker to a playing session, with and without the second PLAY ONVIF asks for, then talk')
def replay(a):
    """ONVIF Streaming 5.3.2 says PLAY also starts the audio from client to server. Modes: no second PLAY,
    PLAY of the session, PLAY of the speaker track only, and PLAY then removing and re-adding the track."""
    out = []
    L = vto.Listener()
    try:
        for _ in range(a.repeat):
            for mode in ('none', 'session', 'track', 'readd'):
                x = {'mode': mode, 'play': None, 'talk': None}
                out.append(x)
                with session() as s:
                    try:
                        ch = playing(s)
                        time.sleep(1.0)
                        m = s.media('audio', 'sendonly')
                        track = f'{s.url}/{m.control}'
                        r, spk = s.setup(m, 2)
                        x['setup'] = r.code
                        t = now()
                        if mode in ('session', 'readd'):
                            x['play'] = s.play().code
                        elif mode == 'track':
                            x['play'] = s.request('PLAY', track).code
                        if mode == 'readd':
                            x['track_teardown'] = s.teardown(url=track).code
                            r, spk = s.setup(m, 2)
                            x['setup_again'] = r.code
                        time.sleep(0.5)
                        x['talk'] = talk(s, spk, L) if r.code == 200 else None
                        x['mic_max_gap_ms'] = max_gap_ms(s, ch['mic'], t, now())
                    except (OSError, RuntimeError, AssertionError) as e:
                        x['error'] = repr(e)
                    x['session_alive'] = s.closed_at is None
    finally:
        L.close()
    by_mode: dict[str, list] = {}
    for x in out:
        by_mode.setdefault(x['mode'], []).append(x)

    def result(x):
        if 'error' in x:
            return f"error after PLAY {x['play']}"
        return f"PLAY {x['play']}, {heard_str(x['talk']) if x['talk'] else 'no talk'}"
    return {'runs': out, 'summary': ' | '.join(f"{mode}: " + '; '.join(result(x) for x in xs) for mode, xs in by_mode.items())}


@scenario('cycle', 'add the speaker to a playing session, talk, release it with a track TEARDOWN; repeat')
def cycle(a):
    rounds = []
    L = vto.Listener()
    try:
        with session() as s:
            ch = playing(s)
            time.sleep(1.0)
            track = f'{s.url}/{s.media("audio", "sendonly").control}'
            for i in range(a.repeat):
                t = now()
                r, spk = s.setup(s.media('audio', 'sendonly'), 2)
                h = talk(s, spk, L) if r.code == 200 else None
                td = s.teardown(url=track)
                time.sleep(1.0)
                rounds.append({'setup': r.code, 'talk': h, 'track_teardown': td.code,
                               'mic_max_gap_ms': max_gap_ms(s, ch['mic'], t, now()),
                               'session_alive': s.closed_at is None,
                               'speaker_free_after': describe_status(True)[0] == 200})
                if s.closed_at is not None:
                    break
    finally:
        L.close()
    return {'rounds': rounds, 'summary': ' | '.join(
        f"#{i + 1}: SETUP {x['setup']}, {heard_str(x['talk']) if x['talk'] else 'no talk'}, track TEARDOWN {x['track_teardown']}, "
        f"mic gap {x['mic_max_gap_ms']:.0f} ms, speaker {'free' if x['speaker_free_after'] else 'still held'}"
        for i, x in enumerate(rounds))}


@scenario('speaker-only', 'a session with only the speaker track (what go2rtc\'s separate talk session does)')
def speaker_only(a):
    L = vto.Listener()
    try:
        with session() as s:
            ch = playing(s, audio=False, backchannel=True)
            h = talk(s, ch['speaker'], L)
    finally:
        L.close()
    return {'talk': h, 'summary': heard_str(h)}


@scenario('double-setup', 'SETUP the speaker twice in one session')
def double_setup(a):
    with session() as s:
        s.describe()
        r1, c1 = s.setup(s.media('audio', 'sendonly'), 2)
        r2, c2 = s.setup(s.media('audio', 'sendonly'), 4)
        p = s.play()
    return {'first': (r1.code, c1), 'second': (r2.code, c2), 'play': p.code,
            'summary': f'first {r1.code} (channel {c1}), second {r2.code} (channel {c2}), PLAY {p.code}'}


@scenario('keepalive', 'which keepalive requests a playing session accepts')
def keepalive(a):
    with session() as s:
        playing(s)
        out = {m: s.request(m, s.url + '/').code for m in ('OPTIONS', 'GET_PARAMETER', 'SET_PARAMETER')}
    return {**out, 'summary': ', '.join(f'{k} {v}' for k, v in out.items())}


@scenario('redial', 'end a playing session and ask for the speaker again right away (go2rtc\'s reconnect)')
def redial(a):
    out = []
    for refuse_first in (False, True):
        for wait in (False, True):
            codes = []
            for _ in range(a.repeat):
                s = Session(ONVIF, require=True)
                playing(s)
                time.sleep(0.5)
                if refuse_first:
                    describe_status(True)  # go2rtc's separate session, refused
                # connected before the TEARDOWN and unpaced, like go2rtc's reconnect. Pacing this
                # connection hid the 404 that follows a refusal (go2rtc PR 2849, 2026-12-12).
                nxt = Session(ONVIF, require=True, paced=False)
                s.close(teardown=True, wait=wait)
                codes.append(nxt.describe().code)
                nxt.close(teardown=False)
                time.sleep(1.0)
            out.append({'refused_first': refuse_first, 'wait_teardown_reply': wait, 'codes': codes})
    return {'runs': out, 'summary': '; '.join(
        f"{'after a refusal, ' if x['refused_first'] else ''}{'waiting' if x['wait_teardown_reply'] else 'not waiting'} for TEARDOWN: {x['codes']}"
        for x in out)}


@scenario('drop', 'close the TCP connection without TEARDOWN: how long the speaker stays taken', slow=True)
def drop(a):
    s = Session(ONVIF, require=True)
    playing(s, backchannel=True)
    time.sleep(0.5)
    s.close(teardown=False)
    t = now()
    while describe_status(True)[0] != 200 and now() - t < 120:
        time.sleep(0.5)
    held = now() - t
    return {'held_s': held, 'summary': f'speaker taken for {held:.1f} s after the connection dropped'}


@scenario('idle', 'a playing session that sends nothing back (no keepalive, no RTCP): when the doorbell drops it', slow=True)
def idle(a):
    with session() as s:
        ch = playing(s)
        t = now()
        last = 0
        while now() - t < 120 and s.closed_at is None:
            time.sleep(1)
            n = len(s.capture[ch['mic']])
            if n == last:
                break
            last = n
        alive = now() - t
    return {'alive_s': alive, 'closed_by_doorbell': s.closed_at is not None,
            'summary': f'still streaming after {alive:.0f} s' if alive >= 119 else f'stopped after {alive:.0f} s'}


@scenario('sessions', 'how many plain sessions the doorbell serves at once (Frigate keeps its own)', disruptive=True)
def sessions(a):
    opened, result = [], None
    try:
        for i in range(12):
            s = Session(vto.MAIN, require=False)
            opened.append(s)
            r = s.describe()
            if r.code != 200:
                result = f'refused DESCRIBE {r.code} at extra session {i + 1}'
                break
            r, ch = s.setup(s.media('audio', 'recvonly'), 0)
            p = s.play() if r.code == 200 else r
            if p.code != 200:
                result = f'refused {"SETUP" if r.code != 200 else "PLAY"} {p.code} at extra session {i + 1}'
                break
            s.listen(ch)
            time.sleep(0.5)
        dead = [i + 1 for i, s in enumerate(opened) if s.closed_at is not None]
    finally:
        for s in opened:
            s.close(wait=True)
    return {'result': result, 'dropped': dead,
            'summary': (result or f'{len(opened)} extra sessions all served') + (f'; dropped: {dead}' if dead else '')}


# ---------------------------------------------------------------- runner

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scenarios', nargs='*', help='names to run (default: every quick one)')
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--slow', action='store_true', help='also run the slow ones')
    ap.add_argument('--disruptive', action='store_true', help='also run the ones that may affect Frigate')
    ap.add_argument('--repeat', type=int, default=3)
    ap.add_argument('--codec', action='append', default=[], help='NAME/RATE for talk-before-play (default: all the doorbell offers but AAC)')
    ap.add_argument('--owner', default='probe.py')
    a = ap.parse_args()

    if a.list:
        for n, (_, d, slow, dis) in SCENARIOS.items():
            print(f'{n:18} {"[slow] " if slow else ""}{"[disruptive] " if dis else ""}{d}')
        return
    names = a.scenarios or [n for n, (_, _, slow, dis) in SCENARIOS.items() if (a.slow or not slow) and (a.disruptive or not dis)]
    for n in names:
        if SCENARIOS[n][3] and not a.disruptive:
            sys.exit(f'{n} is disruptive: pass --disruptive')
    a.codecs = [(c.split('/')[0].upper(), int(c.split('/')[1])) for c in a.codec] or \
        [('PCMU', 8000), ('PCMU', 16000), ('PCMA', 8000), ('PCMA', 16000), ('L16', 8000), ('L16', 16000)]

    run = {'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'scenarios': {}}
    with vto.device_lock(a.owner):
        before = vto.frigate_snapshot()
        if vto.speaker_in_use_by_frigate(before):
            sys.exit('someone is talking through Frigate right now; try again later')
        for n in names:
            waited = vto.wait_backchannel_free(60)
            fn = SCENARIOS[n][0]
            t = now()
            try:
                res = fn(a)
            except Exception as e:  # keep going: one broken scenario shouldn't hide the others
                res = {'error': repr(e), 'summary': f'ERROR {e!r}'}
            res['seconds'] = round(now() - t, 1)
            res['waited_for_speaker_s'] = round(waited, 1)
            run['scenarios'][n] = res
            print(f'{n:18} {res["summary"]}', flush=True)
            time.sleep(1.5)
        time.sleep(3)
        after = vto.frigate_snapshot()
    run['frigate_problems'] = vto.frigate_problems(before, after)
    print('Frigate:', vto.frigate_verdict(before, after))
    print('saved', vto.save_run('probe', run))


if __name__ == '__main__':
    main()
