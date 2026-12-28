"""Build the one-time sound-effects library in assets/sfx/ with the ElevenLabs Sound Effects API.

Usage: python pipeline/make_sfx.py            # make only the files that are missing
       python pipeline/make_sfx.py --force    # make every file again

Writes assets/sfx/<kind>_<n>.mp3 (whoosh, impact, riser) and assets/sfx/library.json with the prompts.
The build (pipeline/pop.py) picks them up by file name and skips sound design if the folder is empty.
Runs in GitHub Actions (.github/workflows/sfx.yml) where ELEVENLABS_API_KEY is set. About 18 requests.

If ElevenLabs refuses (Dec 28: the API key lacks the sound_generation permission, a 401), every file is
synthesised here instead (filtered noise sweeps and sub-bass hits, model "synth" in library.json), so the
pop style always has its sounds. Once the key has that permission, run with --force to remake them with
ElevenLabs. --synth makes the synthetic set without calling the API.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, iso, run  # noqa: E402

OUT = ROOT / "assets" / "sfx"
API = "https://api.elevenlabs.io/v1/sound-generation"
MODELS = ["eleven_text_to_sound_v2", None]   # documented model; None lets the API pick its default

LIBRARY = [
    # kind, seconds, prompt
    ("whoosh", 0.5, "fast clean air whoosh transition, cinematic swish, no music, dry"),
    ("whoosh", 0.5, "quick swoosh past the camera, short whip pan transition sound, dry"),
    ("whoosh", 0.5, "short deep whoosh, heavy air movement, film trailer transition, dry"),
    ("whoosh", 0.5, "soft breathy whoosh, subtle transition swish, clean"),
    ("whoosh", 0.5, "sharp whip whoosh with a little low end, video edit transition"),
    ("whoosh", 0.5, "airy wind whoosh, fast pass by, documentary transition"),
    ("whoosh", 0.5, "metallic tinged swoosh, fast and short, cinematic cut transition"),
    ("whoosh", 0.5, "low rumble whoosh, quick and punchy, trailer style transition"),
    ("impact", 1.5, "deep cinematic boom impact with sub bass tail, trailer hit, no music"),
    ("impact", 1.5, "heavy sub drop, low frequency boom, cinematic hit"),
    ("impact", 1.5, "big orchestral style low hit, thump with short reverb tail"),
    ("impact", 1.5, "punchy metallic impact slam with low boom, cinematic"),
    ("impact", 1.5, "distant thunder like boom hit, deep and short, cinematic"),
    ("impact", 1.5, "dull heavy thud impact with sub bass, documentary hit"),
    ("riser", 2.5, "tension riser, rising whoosh and noise building to a peak, cinematic, no music"),
    ("riser", 2.5, "reverse cymbal swell rising into a hit, cinematic build"),
    ("riser", 2.5, "dark suspense riser, low drone rising in pitch, builds fast at the end"),
    ("riser", 2.5, "airy rising whoosh build up, trailer riser, ends at the peak"),
]


SR_SFX = 44100


def _svf_bandpass(x, f, q=1.2, sr=SR_SFX):
    """Time-varying state-variable band-pass; f is an array of centre frequencies (Hz)."""
    out = np.zeros_like(x)
    low = band = 0.0
    for i in range(len(x)):
        g = 2 * np.sin(np.pi * min(f[i], sr / 6) / sr)
        high = x[i] - low - band / q
        band += g * high
        low += g * band
        out[i] = band
    return out


def _lowpass(x, fc, sr=SR_SFX):
    a = np.exp(-2 * np.pi * fc / sr)
    out = np.zeros_like(x)
    y = 0.0
    for i in range(len(x)):
        y = (1 - a) * x[i] + a * y
        out[i] = y
    return out


def synth(kind, n, seconds):
    """Stereo float32 array for one sound effect (deterministic per kind and n)."""
    rng = np.random.default_rng(1000 * ["whoosh", "impact", "riser"].index(kind) + n)
    N = int(seconds * SR_SFX)
    t = np.arange(N) / SR_SFX
    u = t / seconds
    if kind == "whoosh":
        peak = 0.5 + 0.15 * rng.random()
        env = np.where(u < peak, (u / peak) ** 2.2, ((1 - u) / (1 - peak)) ** 1.6)
        lo, hi = 250 + 300 * rng.random(), 1800 + 2500 * rng.random()
        f = lo + (hi - lo) * np.sin(np.pi * np.clip(u / (2 * peak), 0, 1)) ** 2
        f = np.where(u > peak, hi - (hi - lo) * 0.6 * (u - peak) / (1 - peak), f)
        noise = rng.standard_normal(N)
        y = _svf_bandpass(noise, f, q=0.9 + 1.2 * rng.random()) * env
        if n % 3 == 2:   # a little low end on some
            y += 0.6 * _lowpass(rng.standard_normal(N), 180) * env
        pan = np.clip(0.5 + (u - peak) * (1.2 if n % 2 else -1.2), 0, 1)
        st = np.stack([y * np.cos(pan * np.pi / 2), y * np.sin(pan * np.pi / 2)], axis=1)
    elif kind == "impact":
        f0, f1 = 110 + 40 * rng.random(), 32 + 14 * rng.random()
        tau = 0.35 + 0.25 * rng.random()
        f = f1 + (f0 - f1) * np.exp(-t / 0.08)
        body = np.sin(2 * np.pi * np.cumsum(f) / SR_SFX) * np.exp(-t / tau)
        attack = np.minimum(t / 0.003, 1)
        click = _lowpass(rng.standard_normal(N), 2500 + 2000 * rng.random()) * np.exp(-t / 0.018) * 3.0
        rumble = _lowpass(rng.standard_normal(N), 140) * np.exp(-t / (0.5 + 0.4 * rng.random())) * 4.0
        y = np.tanh(1.6 * (body + click + (0.6 if n % 2 else 0.3) * rumble) * attack)
        st = np.stack([y, y], axis=1)
        st[:, 1] = np.roll(st[:, 1], int(0.0004 * SR_SFX))
    else:   # riser: builds to its loudest point at the very end
        env = u ** (2.5 + rng.random())
        f = 200 * (1 + 25 * u ** 2)
        noise = _svf_bandpass(rng.standard_normal(N), f, q=1.5) * env
        tone = np.sin(2 * np.pi * np.cumsum(90 * (1 + 3 * u ** 1.5)) / SR_SFX) * env * (0.5 if n % 2 else 0.25)
        y = noise + tone
        st = np.stack([y, np.roll(y, int(0.006 * SR_SFX))], axis=1)
    k = int(0.006 * SR_SFX)
    st[-k:] *= np.linspace(1, 0, k)[:, None]
    st /= max(np.abs(st).max(), 1e-6)
    return (st * 0.7).astype(np.float32)


def write_synth(kind, n, seconds, dest):
    import wave
    st = synth(kind, n, seconds)
    wav = dest.with_suffix(".synth.wav")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR_SFX)
        w.writeframes((np.clip(st, -1, 1) * 32767).astype("<i2").tobytes())
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", wav, "-c:a", "libmp3lame", "-b:a", "160k", dest])
    wav.unlink()
    return "synth"


def generate(prompt, seconds, dest):
    key = os.environ["ELEVENLABS_API_KEY"]
    last = None
    for model in MODELS:
        body = {"text": prompt, "duration_seconds": seconds, "prompt_influence": 0.5}
        if model:
            body["model_id"] = model
        for attempt in range(4):
            r = requests.post(API, params={"output_format": "mp3_44100_128"},
                              headers={"xi-api-key": key, "Content-Type": "application/json"}, json=body, timeout=120)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            break
        if r.status_code == 200 and len(r.content) > 1000:
            dest.write_bytes(r.content)
            return model or "default"
        last = f"{r.status_code}: {r.text[:300]}"
        if r.status_code in (401, 402):
            break
    raise RuntimeError(f"ElevenLabs sound generation failed ({last})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--synth", action="store_true", help="synthesise every file, no API calls")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    lib_path = OUT / "library.json"
    lib = json.loads(lib_path.read_text()) if lib_path.exists() else {"files": {}}
    counts, made, failed = {}, 0, 0
    api_ok = not args.synth and bool(os.environ.get("ELEVENLABS_API_KEY"))
    for kind, seconds, prompt in LIBRARY:
        n = counts.get(kind, 0)
        counts[kind] = n + 1
        name = f"{kind}_{n:02d}.mp3"
        dest = OUT / name
        if dest.exists() and not args.force:
            continue
        model = None
        if api_ok:
            try:
                model = generate(prompt, seconds, dest)
                # trim leading silence so the build can line the sound up exactly
                tmp = dest.with_suffix(".tmp.mp3")
                run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", dest, "-af",
                     "silenceremove=start_periods=1:start_threshold=-50dB", "-c:a", "libmp3lame", "-b:a", "160k", tmp])
                tmp.replace(dest)
            except Exception as e:  # noqa: BLE001
                print(f"{name}: {e}")
                if "401" in str(e) or "402" in str(e):
                    print("ElevenLabs refused sound generation; synthesising the rest of the library instead")
                    api_ok = False
        if model is None:
            try:
                model = write_synth(kind, n, seconds, dest)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"{name}: synth failed: {e}")
                continue
        lib["files"][name] = {"kind": kind, "seconds": seconds, "prompt": prompt, "model": model, "made_at": iso()}
        made += 1
        print(f"made {name} ({model})")
    lib["note"] = ("Made by pipeline/make_sfx.py with the ElevenLabs Sound Effects API, or synthesised when the API "
                   "refuses (model synth). Used by pipeline/pop.py.")
    lib_path.write_text(json.dumps(lib, indent=2) + "\n")
    print(json.dumps({"made": made, "failed": failed}))
    sys.exit(1 if failed and not made else 0)


if __name__ == "__main__":
    main()
