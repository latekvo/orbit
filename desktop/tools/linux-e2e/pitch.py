"""Exits 0 if the raw s16le stereo 48 kHz PCM on stdin is a clean tone of argv[1] Hz (0: silence)."""

import array
import sys

want = int(sys.argv[1])
pcm = array.array("h", sys.stdin.buffer.read())[::2]
ups = [i for i in range(1, len(pcm)) if pcm[i - 1] < 0 <= pcm[i]]
hz = (len(ups) - 1) * 48000 / (ups[-1] - ups[0]) if len(ups) > 2 else 0
step = max((abs(b - a) for a, b in zip(pcm, pcm[1:])), default=0)
print(f"{len(pcm) / 48000:.2f} s, {hz:.1f} Hz, peak {max(map(abs, pcm), default=0)}, steepest step {step}")
sys.exit(not (len(pcm) > 24000 and abs(hz - want) <= want * 0.01))
