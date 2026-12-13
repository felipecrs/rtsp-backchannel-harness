"""Self-check for vto.device_lock. It never touches a doorbell: python test_lock.py"""

import json
import os
import shutil
import tempfile
import time
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ.update(VTO_HOST='test.invalid', VTO_PASSWORD='x', VTO_LOCK=str(tmp / 'test.lock'))
import vto  # noqa: E402  (after the environment, which it reads at import)

LOCK = vto.LOCK


def refused() -> bool:
    """Would a run starting now be turned away? (A run that gets the lock releases it again.)"""
    try:
        with vto.device_lock('test'):
            return False
    except RuntimeError:
        return True


try:
    assert not refused() and not LOCK.exists(), 'a free lock is taken, then released'
    with vto.device_lock('test'):
        assert refused(), 'a held lock must be refused'
    assert not LOCK.exists(), 'the lock must be released'

    # the race: another run has created the file but not written its JSON yet
    LOCK.write_bytes(b'')
    assert refused() and LOCK.exists(), 'a fresh empty lock file must count as held, and stay'
    LOCK.write_text('{"own')
    assert refused(), 'a fresh half-written lock file must count as held'
    old = time.time() - vto.LOCK_UNWRITTEN_S - 5
    os.utime(LOCK, (old, old))
    assert not refused(), 'an old unreadable lock file is stale'

    LOCK.write_text(json.dumps({'owner': 'x', 'pid': 1, 'since': time.time()}))
    assert refused(), 'a fresh lock must be refused'
    LOCK.write_text(json.dumps({'owner': 'x', 'pid': 1, 'since': time.time() - vto.LOCK_STALE_S - 5}))
    assert not refused(), 'a lock older than LOCK_STALE_S is stale'
finally:
    shutil.rmtree(tmp, ignore_errors=True)
print('lock self-check ok')
