"""Self-check for vto.judge, the sound check. It never touches a doorbell: python test_judge.py

The levels are made up in the shape measured on 2026-12-16: a microphone muted for about as long as the sound,
with a short blip at the sweep's turnaround.
"""

import os

os.environ.update(VTO_HOST='test.invalid', VTO_PASSWORD='x')
import vto  # noqa: E402  (after the environment, which it reads at import)

LOUD = [1500, 2600, 1600, 1450, 900, 200, 3000, 1700, 3000, 1700]  # a loud room, 1 s before the talk: rest 1700
QUIET = [8] * 10
MUTE = [16, 14, 13, 17, 18, 25, 40, 296, 25, 21, 14, 15, 14, 13]  # 1.4 s at the floor, a turnaround blip in the middle


def talk(before: list[int], after: list[int]) -> list[int]:
    return before + after + before[-1:] * (40 - len(before) - len(after))  # 1 s before, 3 s after, as Listener.levels


def judge(lv: list[int], muting: bool = True) -> dict:
    return vto.judge(lv, muting=muting)


muted = talk(LOUD, [2300, 2900, 3200, 1900] + MUTE + [760, 3300, 2300, 3400])
h = judge(muted)
assert h['heard'] and h['how'] == 'muted' and h['onset_ms'] == 400, h
assert h['baseline'] == 1700, h
h = judge(muted, muting=False)  # the doorbell listening to another camera's speaker
assert not h['heard'] and h['how'] is None and h['onset_ms'] is None, h

assert not judge(talk(QUIET, [8] * 30))['heard'], 'a quiet room is already at the floor: nothing played proves nothing'
assert not judge(talk(LOUD, LOUD * 2))['heard'], 'a loud room that stays loud'
assert not judge(talk(LOUD, [2300, 2900] + [-1] * 14 + [3000] * 8))['heard'], 'a gap in the microphone stream is not muting'
assert not judge(talk(LOUD, [2300] * 4 + [13] * 4 + [1900] * 20))['heard'], 'a short dip is not muting'
assert not judge(talk(LOUD, [2300] * 16 + MUTE))['heard'], 'a dip that starts after max_onset (1.5 s) is not our sound'
assert judge(talk(LOUD, [2300] * 4 + [13] * 10 + [1900] * 12))['heard'], 'MUTED_S in all is enough'
assert not judge(talk(LOUD, [2300] * 4 + [13] * 9 + [1900] * 13))['heard'], 'a little less is not'

sweep = talk(QUIET, [8] * 5 + [400, 520, 900] + [8] * 10)  # the sweep in a quiet room
for muting in (True, False):
    h = judge(sweep, muting)
    assert h['heard'] and h['how'] == 'sweep' and h['onset_ms'] == 500, h
print('judge self-check ok')
