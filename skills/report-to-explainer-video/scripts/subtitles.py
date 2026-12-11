#!/usr/bin/env python3
"""Add subtitles to an explainer video from its narration.json (no ASR, no re-encode).

Each beat's text is cut into captions of at most two 42-character lines; a caption's
time is its share of the beat's characters. Writes <out>.srt and an MP4 with a soft
(toggleable) English subtitle track, copying the video and audio streams.

    python subtitles.py video/narration.json video/renders/explainer.mp4 \\
        reports/<report>.mp4
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

LINE, LINES = 42, 2


def chunks(text):
    """Split text into captions of at most LINES lines of LINE chars, at word breaks."""
    lines = textwrap.wrap(text, LINE)
    return ["\n".join(lines[i : i + LINES]) for i in range(0, len(lines), LINES)]


def ts(t):
    ms = round(t * 1000)
    h, m, s = ms // 3600000, ms // 60000 % 60, ms // 1000 % 60
    return f"{h:02}:{m:02}:{s:02},{ms % 1000:03}"


def srt(beats):
    out, n = [], 0
    for b in beats:
        caps = chunks(b["text"])
        total = sum(len(c) for c in caps)
        t = b["start"]
        for c in caps:
            dt = b["duration"] * len(c) / total
            n += 1
            out.append(f"{n}\n{ts(t)} --> {ts(t + dt)}\n{c}\n")
            t += dt
    return "\n".join(out)


def main():
    narration, video, out = map(Path, sys.argv[1:4])
    sub = out.with_suffix(".srt")
    sub.write_text(srt(json.loads(narration.read_text())["beats"]), encoding="utf-8")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
         "-i", str(video), "-i", str(sub), "-map", "0", "-map", "1",
         "-c", "copy", "-c:s", "mov_text",
         "-metadata:s:s:0", "language=eng", str(out)],
        check=True,
    )  # fmt: skip
    print(f"{out}  +  {sub}")


if __name__ == "__main__":
    assert ts(3661.5) == "01:01:01,500"
    caps = chunks("word " * 40)
    assert all(len(line) <= LINE for c in caps for line in c.split("\n"))
    assert srt([{"text": "a b", "start": 1.0, "duration": 2.0}]).startswith(
        "1\n00:00:01,000 --> 00:00:03,000\na b"
    )
    main()
