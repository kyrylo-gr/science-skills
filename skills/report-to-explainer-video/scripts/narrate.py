#!/usr/bin/env python3
"""Narrate an explainer-video beat script with Kokoro fp32 or Chatterbox Turbo.

Drop-in for the report-to-explainer-video skill's narrate.py: same script format and
outputs (assets/voice/<beat>.wav, assets/cues.js, narration.json, <audio> tags on
stdout, so build_index.py works after `> narr.log`). Each beat is synthesised as ONE
utterance, so prosody is not broken at [cue] markers; cue times come from word
timestamps:
  kokoro  Kokoro-82M fp32 (PyTorch, misaki G2P); native per-token timestamps.
  turbo   Chatterbox Turbo 350M; Whisper (large-v3-turbo) word timestamps on the
          generated audio. Whisper also gives a character error rate (CER); a beat
          above --max-cer is regenerated (best of --tries), which catches dropped or
          invented phrases.
Run time: see SKILL.md section 0.

    python narrate.py script.txt --project video --engine kokoro \
        > video/narr.log
"""

import argparse
import difflib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch

SR_OUT = 48000
MARK = re.compile(r"\[([A-Za-z][\w-]*)\]")
DEV = "cuda" if torch.cuda.is_available() else "cpu"


def trim(x, sr, thresh_db=-45.0, keep=0.03):
    """Sample range (a, b) without edge silence, keeping `keep` s of margin."""
    thr = 10 ** (thresh_db / 20) * max(1e-9, float(np.max(np.abs(x))))
    idx = np.where(np.abs(x) > thr)[0]
    if len(idx) == 0:
        return 0, 0
    return max(0, idx[0] - int(keep * sr)), min(len(x), idx[-1] + int(keep * sr))


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def cue_times(text, cue_word, words):
    """Map each cue (index of the word it precedes in `text`) to a time.

    words: [(word, start_s)]. Matching is on the lowercase alphanumeric character
    stream, so tokenisation differences do not matter; a replaced span (e.g. Whisper
    wrote '4' for 'four') takes the start time of its counterpart, a dropped span the
    time of what follows it.
    """
    ws = text.split()
    ref, ref_word = "", []
    for i, w in enumerate(ws):
        ref += norm(w)
        ref_word += [i] * len(norm(w))
    hyp, hyp_t = "", []
    for w, t in words:
        hyp += norm(w)
        hyp_t += [t] * len(norm(w))
    hyp_t.append(hyp_t[-1] if hyp_t else 0.0)  # sentinel for spans dropped at the end
    char_t = [0.0] * len(ref)
    for op, i1, i2, j1, _j2 in difflib.SequenceMatcher(
        None, ref, hyp, autojunk=False
    ).get_opcodes():
        for k in range(i1, i2):
            char_t[k] = hyp_t[j1 + (k - i1)] if op == "equal" else hyp_t[j1]
    first_char = {}
    for k, wi in enumerate(ref_word):
        first_char.setdefault(wi, k)
    return {c: char_t[first_char[wi]] for c, wi in cue_word.items()}


def cer(ref, hyp):
    """Character error rate on the lowercase alphanumeric stream (ignores spaces, -)."""
    r, h = norm(ref), norm(hyp)
    d = np.arange(len(h) + 1)
    for i in range(1, len(r) + 1):
        prev, d[0] = d.copy(), i
        d[1:] = np.minimum(
            prev[1:] + 1, prev[:-1] + (np.frombuffer(h.encode(), "u1") != ord(r[i - 1]))
        )
        d = np.minimum.accumulate(d - np.arange(len(h) + 1)) + np.arange(
            len(h) + 1
        )  # insertions
    return d[len(h)] / max(1, len(r))


class Whisper:
    def __init__(self):
        from transformers import pipeline

        self.p = pipeline(
            "automatic-speech-recognition",
            model="openai/whisper-large-v3-turbo",
            torch_dtype=torch.float16 if DEV == "cuda" else torch.float32,
            device=DEV,
        )

    def __call__(self, x, sr):
        out = self.p(
            {"raw": x, "sampling_rate": sr},
            return_timestamps="word",
            generate_kwargs={"language": "en"},
        )
        return out["text"], [(c["text"], c["timestamp"][0]) for c in out["chunks"]]

    def cer(self, ref, hyp):
        """CER after Whisper's English normaliser, so '4' equals 'four'."""
        return cer(self.p.tokenizer.normalize(ref), self.p.tokenizer.normalize(hyp))


class KokoroTTS:
    sr = 24000

    def __init__(self, voice, speed):
        from kokoro import KPipeline

        self.p, self.voice, self.speed = (
            KPipeline(
                lang_code="a" if voice[0] == "a" else "b",
                repo_id="hexgrad/Kokoro-82M",
                device=DEV,
            ),
            voice,
            speed,
        )

    def __call__(self, text):
        audio, words, off = [], [], 0.0
        for r in self.p(text, voice=self.voice, speed=self.speed):
            x = r.audio.cpu().numpy()
            words += [
                (t.text, off + t.start_ts) for t in r.tokens if t.start_ts is not None
            ]
            audio.append(x)
            off += len(x) / self.sr
        return np.concatenate(audio), words


class TurboTTS:
    def __init__(self, ref_wav):
        from chatterbox.tts_turbo import ChatterboxTurboTTS

        self.m = ChatterboxTurboTTS.from_pretrained(device=DEV)
        self.sr, self.ref = self.m.sr, ref_wav

    def __call__(self, text):
        return self.m.generate(text, audio_prompt_path=self.ref).squeeze(
            0
        ).cpu().numpy(), None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("script", help="beat script file (id|text with [cue] markers)")
    ap.add_argument("--project", required=True, help="HyperFrames project directory")
    ap.add_argument("--engine", choices=["kokoro", "turbo"], required=True)
    ap.add_argument("--voice", default="af_heart", help="kokoro voice")
    ap.add_argument("--speed", type=float, default=1.0, help="kokoro speed")
    ap.add_argument(
        "--ref",
        default=None,
        help="turbo: reference voice wav, ~10 s (default: built-in voice)",
    )
    ap.add_argument(
        "--tries", type=int, default=3, help="turbo: max generations per beat"
    )
    ap.add_argument(
        "--max-cer", type=float, default=0.05, help="turbo: regenerate above this CER"
    )
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--start", type=float, default=0.6, help="first beat start (s)")
    ap.add_argument("--gap", type=float, default=0.45, help="silence between beats (s)")
    ap.add_argument("--tail", type=float, default=2.8, help="hold after last beat (s)")
    a = ap.parse_args()

    torch.manual_seed(a.seed)
    proj = Path(a.project)
    vdir = proj / "assets" / "voice"
    vdir.mkdir(parents=True, exist_ok=True)
    tts = KokoroTTS(a.voice, a.speed) if a.engine == "kokoro" else TurboTTS(a.ref)
    asr = Whisper() if a.engine == "turbo" else None

    beats = []
    for raw in Path(a.script).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            bid, text = line.split("|", 1)
            beats.append((bid.strip(), text.strip()))

    cues, report, t, t_synth, t_audio, t_run = {}, [], a.start, 0.0, 0.0, time.time()
    for bid, marked in beats:
        # cue -> index of the word it precedes, in the marker-free text
        plain, cue_word = "", {}
        for tok in re.split(r"(\[[A-Za-z][\w-]*\])", marked):
            if m := MARK.fullmatch(tok):
                if m.group(1) in cues or m.group(1) in cue_word:
                    sys.exit(f"duplicate cue name: {m.group(1)}")
                cue_word[m.group(1)] = len(plain.split())
            else:
                plain += tok
        plain = re.sub(r"\s+", " ", plain).strip()

        best = None
        for k in range(a.tries if asr else 1):
            t0 = time.time()
            x, words = tts(plain)
            t_synth += time.time() - t0
            if not asr:  # kokoro: deterministic, native timestamps, no CER check
                best = (float("nan"), x, words, None)
                break
            hyp, asr_words = asr(x, tts.sr)
            e = asr.cer(plain, hyp)
            if best is None or e < best[0]:
                best = (e, x, words or asr_words, hyp)
            if e <= a.max_cer:
                break
            print(f"  {bid}: try {k + 1} CER {e:.2f}: {hyp!r}", file=sys.stderr)
        e, x, words, hyp = best
        t_audio += len(x) / tts.sr
        i0, i1 = trim(x, tts.sr)
        x = x[i0:i1]
        offs = {
            c: max(0.0, s - i0 / tts.sr)
            for c, s in cue_times(plain, cue_word, words).items()
        }

        rawp, out = vdir / f"{bid}.raw.wav", vdir / f"{bid}.wav"
        sf.write(rawp, x, tts.sr)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(rawp),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=7",
                "-ar",
                str(SR_OUT),
                str(out),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        rawp.unlink()
        dur = round(sf.info(out).duration, 3)
        cues[f"{bid}_start"], cues[f"{bid}_end"] = round(t, 3), round(t + dur, 3)
        for c, o in offs.items():
            cues[c] = round(t + o, 3)
        report.append(
            {
                "id": bid,
                "start": round(t, 3),
                "duration": dur,
                "text": plain,
                "asr": hyp,
                "cer": round(e, 3) if asr else None,
                "cues": {c: round(t + o, 3) for c, o in offs.items()},
            }
        )
        print(
            f"  {bid}: {dur:.2f} s  CER {e:.2f}  [{time.time() - t_run:.0f} s]",
            file=sys.stderr,
        )
        t += dur + a.gap

    total = round(t - a.gap + a.tail, 2)
    cues["total"] = total
    (proj / "assets" / "cues.js").write_text(
        "// generated by narrate.py; do not edit, re-run it\n"
        f"window.CUES = {json.dumps(cues, indent=2)};\n",
        encoding="utf-8",
    )
    mean_cer = float(np.mean([b["cer"] for b in report])) if asr else float("nan")
    (proj / "narration.json").write_text(
        json.dumps(
            {
                "engine": a.engine,
                "total": total,
                "mean_cer": round(mean_cer, 4),
                "real_time_factor": round(t_synth / t_audio, 3),
                "wall_s": round(time.time() - t_run),
                "beats": report,
            },
            indent=2,
        )
    )
    print(
        f"total duration: {total} s  mean CER {mean_cer:.3f}  "
        f"RTF {t_synth / t_audio:.3f}  wall {time.time() - t_run:.0f} s\n"
    )
    for b in report:
        print(
            f'<audio id="{b["id"]}" class="clip" src="assets/voice/{b["id"]}.wav" '
            f'data-start="{b["start"]}" data-duration="{b["duration"]}" '
            f'data-track-index="2" data-volume="1"></audio>'
        )


if __name__ == "__main__":
    # self-check: Whisper writing '4' for 'four' still lands the cue on 'four'
    ct = cue_times(
        "we see four times ten",
        {"q": 2},
        [("we", 0.0), ("see", 0.3), ("4", 0.6), ("times", 0.9), ("ten", 1.2)],
    )
    assert ct == {"q": 0.6}, ct
    assert (
        cer("quasiparticles here", "quasi-particles here") == 0
        and abs(cer("abcd", "abd") - 0.25) < 1e-9
    )
    main()
