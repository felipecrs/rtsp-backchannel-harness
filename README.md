# rtsp-backchannel-harness

Tests two-way audio over the ONVIF RTSP backchannel on a doorbell or camera that has its own microphone. The speaker plays a loud square-wave sweep and the device's own microphone reports whether it came out, so nobody has to stand there and listen. Runs can go unattended. `probe.py` and `e2e.py` test the doorbell's own speaker. `camera.py` tests another ONVIF camera's speaker, with the doorbell's microphone as the judge.

It was written to chase [AlexxIT/go2rtc#2817](https://github.com/AlexxIT/go2rtc/issues/2817), where go2rtc's first talk to a Dahua doorbell sometimes failed. A proposed fix is in [AlexxIT/go2rtc#2849](https://github.com/AlexxIT/go2rtc/pull/2849).

It was built and checked on a Dahua DHI-VTO2202F-P-S2, firmware 4.600.0000000.4.R, and the RTSP paths in `vto.py` are that doorbell's. For another model, change `MAIN` there.

The sound is loud and the speaker is busy while a scenario runs, so nobody can talk through the doorbell at the same time.

## What you need

- Python 3, standard library only.
- The doorbell's audio encoding set to G.711 (PCMA or PCMU). The harness decodes its microphone and can't decode AAC. The unit above ran PCMA at 16 kHz.
- For `e2e.py`: a go2rtc binary, and `ffmpeg` on the `PATH` (go2rtc runs it to play the sound file).
- Optional: [`hab`](https://github.com/balloob/home-assistant-build-cli) logged in to a Home Assistant that runs a Frigate app. See [Frigate extras](#frigate-extras).

## Settings

| Variable | Meaning |
|---|---|
| `VTO_HOST` | Required. The doorbell's address, for example `192.168.1.40`. |
| `VTO_USER` | RTSP user. Default `admin`. |
| `VTO_PASSWORD` | RTSP password. If unset, the harness tries to read it from Frigate's config through `hab`, and stops with a message when it can't. It is never stored or printed. |
| `VTO_LOCK` | Lock file. Default `vto-<host>.lock` in the system temp directory, so every checkout on the machine shares one lock per doorbell. |
| `VTO_MIN_CONNECT_INTERVAL` | Seconds between new connections. Default `0.6`. The doorbell answers 503 to faster ones. |

```powershell
$env:VTO_HOST = '192.168.1.40'
$env:VTO_PASSWORD = '...'
python probe.py --list
```

On Linux or macOS, use `export VTO_HOST=192.168.1.40`.

## probe.py: raw RTSP scenarios

Each scenario opens its own RTSP sessions to the doorbell and prints one line of facts.

```sh
python probe.py --list              # what there is
python probe.py                     # every quick scenario, a few seconds each
python probe.py exclusive replay    # only these, by name
python probe.py replay --repeat 5   # default is 3
```

`--slow` adds scenarios that hold the speaker for up to 2 minutes. `--disruptive` adds one that opens many sessions and may disturb other viewers of the doorbell.

After the scenarios it prints whether Frigate kept streaming (or `not checked`) and saves the full run to `runs/` as JSON, with credentials redacted.

```text
$ python probe.py exclusive
exclusive          second with Require: [404, 404, 404] (refusal takes 44 ms max); without: 200
Frigate: kept streaming
saved runs/20261213-013955-probe.json
```

## e2e.py: a go2rtc build against the doorbell

Starts a local go2rtc with the doorbell as a stream, keeps an RTSP reader on its audio (so the source is already playing when a talk starts, as it is in Frigate), and plays the sweep into the stream through go2rtc's `/api/ffmpeg`. That is the same RTSP backchannel code path a WebRTC microphone takes.

```sh
python e2e.py --go2rtc /path/to/go2rtc --layout original --talks 5 --gap 8
```

For each talk it reports go2rtc's API status and time, whether the sound was heard (by which test, peak level and onset), the longest gap in the reader's audio, and go2rtc's log lines about errors. With `--runs N` it restarts go2rtc each time and counts how many runs heard each talk.

- `--layout original`: one source carries both the microphone and the speaker.
- `--layout talk-only`: audio comes from a source without the speaker, and a second, talk-only source is opened per talk.
- `--preset burst|idle|parallel`: three talks 2 s apart; a talk, 45 s idle, two more; two at once.
- `--no-consumer`: no reader, so each talk starts a fresh session.
- `--trace`: RTSP trace logs, saved redacted.

Runs take 1 to 5 minutes.

## camera.py: talk flows on any ONVIF camera

Runs the same flows against a camera with a speaker. The camera plays the sweep and the doorbell's microphone judges it, so the doorbell must be able to hear the camera: put them in one room, or point the camera's speaker at the doorbell. It needs `VTO_HOST` and the doorbell's password as above, plus the camera:

| Variable | Meaning |
|---|---|
| `CAM_URL` | The camera's RTSP URL, for example `rtsp://192.168.1.36/ch0`. Don't put the login in it. |
| `CAM_USER`, `CAM_PASSWORD` | The camera's digest login. Leave both unset if it has none. |

```sh
python camera.py                                  # all five tests, 3 tries each
python camera.py standard                         # one test
python camera.py late-none late-track --repeat 5
```

| Test | What it does |
|---|---|
| `standard` | `SETUP` the speaker, `PLAY`, talk. |
| `exclusive` | A second talk session while one is playing. |
| `late-none` | `SETUP` the speaker in a playing session, then no `PLAY`. |
| `late-session` | The same, then `PLAY` of the session. |
| `late-track` | The same, then `PLAY` of the speaker track. |

Each try prints one line and each test ends with a summary line:

```text
$ python camera.py standard --repeat 1
standard #1: SETUP 200, PLAY 200, heard (peak 2040, rest 8)
standard: heard 1/1 (SETUP [200]; PLAY [200])
```

The speaker is the first `a=sendonly` audio track whose codec is PCMU, PCMA or L16. A camera can offer several speaker codecs (the Thingino offers AAC, PCMU and PCMA, all `sendonly`), and the harness encodes only those three. The camera's SDP needs `a=rtpmap` lines for that. The tests that need a playing session set up the first track that is not `sendonly` (the camera's video, on the Thingino), read it, and check that it streams before the late `SETUP`. Their lines also show that stream's packet count before and after the talk and its longest gap, so a stall shows. A try whose `rest` level is above 50 is marked as noisy: the doorbell was hearing the room, so don't trust its result.

### Results

Run on 2026-12-13, judged by the doorbell's microphone. The Thingino column comes from `camera.py`, the Dahua one from `probe.py` (`exclusive` and `replay`).

| | Thingino camera, LIVE555 2025.10.13 | Dahua DHI-VTO2202F-P-S2 |
|---|---|---|
| Second talk session while one plays | Heard in 3 of 3 tries | `404` |
| Late speaker `SETUP`, no `PLAY` | `200`, silent in 3 of 3 tries | Plays |
| Late speaker `SETUP`, then `PLAY` of the session or the track | Heard in 6 of 6 tries | `500` in 6 of 6 tries, then the connection drops |
| Camera stream during a late `SETUP` | No `PLAY`: stalled 1.7 s and 2.1 s in 2 of 3 tries. With `PLAY`: longest gap 143 ms in 6 of 6 tries. | Microphone gap at most 135 ms, with no second `PLAY` |

The heard and silent rows for the Thingino come from a night run (doorbell microphone at rest, level 8) in which the second-session and late tests did not yet read the camera's video. The stream row comes from a later run with the video playing. The doorbell heard the room then (rest level up to 1,178), so that run's heard results were unusable, and the heard rows still need a rerun in a quiet room. `camera.py` now marks such tries as noisy.

## How it hears the sound

A second RTSP session plays the doorbell's microphone. It doesn't ask for the speaker, so it never takes it. The level is measured every 100 ms. A talk counts as heard by one of two tests, and the output and the saved JSON say which (`heard by sweep`, `"how": "muted"`).

- `sweep`: the level, at least 60 and 8 times the resting level, starts within 1.5 s of the talk and holds for 0.2 s. A car or a voice outside doesn't pass that. The microphone filters a steady tone or noise from its own speaker. Only loud square-wave sweeps get through: the level goes from 8 at rest to 70 to 2,200. In a louder room the sweep is lost in the noise.
- `muted`: while its own speaker plays, the doorbell mutes its microphone. The level drops to the floor (about 8) for about as long as the sound. It starts 0.4 to 0.6 s after the talk request, with a short blip where the sweep turns around, at about 1.2 to 1.3 s. This happened in 9 of 9 talks on 2026-12-16, with the room at 100 to 4,000 before each talk, and the sweep test missed all 9.

`muted` counts only when the room is noisy (resting level above 50) and the level drops to 30 or less within 1.5 s of the talk and stays there for 1.0 s in all, within 2.0 s of the first drop. In a quiet room the level is already about 8, so a drop to 8 means nothing. `probe.py` and `e2e.py` use it, because there the doorbell is the speaker. `camera.py` doesn't: the doorbell listens to another camera's speaker and doesn't mute.

`muted` is weaker evidence than `sweep`, since a noisy room that goes quiet on its own looks the same. Replayed over the 405 saved doorbell talks, it counted 93 of the 96 noisy-room talks the sweep test had missed, and changed none of the 299 quiet-room talks (7 of those answered API 500 and played nothing). The false-positive rate comes from the 27 noisy-room talks saved while another camera's speaker played, when the doorbell doesn't mute: 3 passed the rule, at resting levels 59, 68 and 536. `python test_judge.py` checks the rule on made-up levels.

## Frigate extras

Both scripts work without Frigate. When `hab` is installed and finds a started Frigate app, they also:

- read the doorbell's password from Frigate's config, if `VTO_PASSWORD` isn't set;
- refuse to start while someone talks through Frigate;
- compare Frigate's go2rtc streams from the doorbell before and after, to show that Frigate kept receiving.

Otherwise they print one `note: Frigate checks skipped (...)` line and carry on.

## Locking

Each run takes the lock file first, so two runs never use the doorbell at once. It then waits until the speaker is free. A lock older than 20 minutes counts as stale, and a lock file still being written counts as held for 5 s. `python test_lock.py` checks this without a doorbell. WSL has its own temp directory, so set `VTO_LOCK` to the same path in both to share a lock between Windows and WSL.

## What the doorbell does

Checked on 2026-12-12 and 2026-12-13, firmware 4.600.0000000.4.R, while Frigate kept streaming from it.

| Behavior | Result |
|---|---|
| Speaker is exclusive | A connection that sends `Require: www.onvif.org/ver20/backchannel` holds the speaker from its `DESCRIBE`. Any other connection with the header gets `404` (12 of 12), even when the first only plays the microphone. Without the header it gets `200`. |
| Speaker added to a playing session | `SETUP` of the speaker track after `PLAY` returns `200` and the sound comes out. The microphone keeps streaming, with at most a 135 ms gap (normally about 60 ms). |
| Second `PLAY` after that `SETUP`, as ONVIF asks | `500` in 6 of 6 tries, for the session URL and the track URL alike (2026-12-13). The speaker stays silent and the doorbell drops the connection. Without it, the sound came out in 3 of 3 tries. |
| Talk cycles in one session | `SETUP` the speaker, talk, `TEARDOWN` the track URL: worked 3 times in a row, microphone gap at most 160 ms. |
| Session with only the speaker track | Works. |
| Speaker codecs | PCMU and PCMA at 8 and 16 kHz, and L16 at 8 and 16 kHz, all play. AAC is offered but untested. |
| Releasing the speaker | Free about 0.1 s after a `TEARDOWN`, and 0.05 s after a connection drops without one. Asking again right after a `TEARDOWN` worked 12 of 12 times. |
| Idle playing session | Dropped after about 80 s, though its `SETUP` reply announces `timeout=60`. A `GET_PARAMETER` every 30 s kept one alive past 100 s. |
| Second `DESCRIBE` on one connection | `400`, then the doorbell closes the connection. |
| Connection rate | Faster than one new connection per 250 to 500 ms gets `503` and dropped connections for several seconds. One per 500 ms is fine. |
| Keepalive in a playing session | `OPTIONS`, `GET_PARAMETER` and `SET_PARAMETER` all return `200`. |

Two go2rtc behaviors the harness measured on this doorbell (go2rtc builds `41e43dc` and master `c57d773`, 2026-12-12):

- The first talk on a source that is already playing failed in 2 of 5 runs on `41e43dc` and 1 of 5 on master. The second talk worked in 5 of 5 runs on both. That is [#2817](https://github.com/AlexxIT/go2rtc/issues/2817).
- Talks that start within about 4 s of the previous one are often silent, on every build and from a raw RTSP client too. The cause is unknown: go2rtc sends the same audio each time.
