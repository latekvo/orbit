"""orbitd with Daemon keyword overrides: ``python orbitd_tuned.py '<json kwargs>' <orbitd args>``.

Same as the ``orbitd`` entry point (orbit.daemon.main) except for the timing knobs, e.g. to act as
a peer on the older 20 s / 60 s keepalive, and ``speaker``: a directory where each sound output that
is opened writes ``<n>.pcm`` at the rate a sound card would play it.
"""

import itertools
import json
import sys
import threading
import time
from pathlib import Path

from orbit.daemon import core, main
from orbit.daemon.audio import RATE

PERIOD = RATE // 100

overrides = json.loads(sys.argv.pop(1))
speaker = overrides.pop("speaker", None)
_Daemon = core.Daemon


class FileSpeaker:
    count = itertools.count()

    def __init__(self, pull):
        self._pull = pull
        self._file = Path(speaker, f"{next(self.count)}.pcm").open("wb", buffering=0)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._play)
        self._thread.start()

    def _play(self):
        start, n = time.monotonic(), 0
        while not self._stop.is_set():
            self._file.write(self._pull(PERIOD))
            n += 1
            time.sleep(max(0, start + n * PERIOD / RATE - time.monotonic()))

    def close(self):
        self._stop.set()
        self._thread.join()
        self._file.close()


if speaker:
    overrides["open_audio"] = FileSpeaker


class Tuned(_Daemon):
    def __init__(self, *args, **kwargs):
        kwargs.update(overrides)
        super().__init__(*args, **kwargs)


main.Daemon = Tuned
main.main()
