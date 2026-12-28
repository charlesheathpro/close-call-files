"""Build the one-time sound-effects library in assets/sfx/ with the ElevenLabs Sound Effects API.

Usage: python pipeline/make_sfx.py            # make only the files that are missing
       python pipeline/make_sfx.py --force    # make every file again

Writes assets/sfx/<kind>_<n>.mp3 (whoosh, impact, riser) and assets/sfx/library.json with the prompts.
The build (pipeline/pop.py) picks them up by file name and skips sound design if the folder is empty.
Runs in GitHub Actions (.github/workflows/sfx.yml) where ELEVENLABS_API_KEY is set. About 18 requests.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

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
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    lib_path = OUT / "library.json"
    lib = json.loads(lib_path.read_text()) if lib_path.exists() else {"files": {}}
    counts, made, failed = {}, 0, 0
    for kind, seconds, prompt in LIBRARY:
        n = counts.get(kind, 0)
        counts[kind] = n + 1
        name = f"{kind}_{n:02d}.mp3"
        dest = OUT / name
        if dest.exists() and not args.force:
            continue
        try:
            model = generate(prompt, seconds, dest)
            # trim leading silence so the build can line the sound up exactly
            tmp = dest.with_suffix(".tmp.mp3")
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", dest, "-af",
                 "silenceremove=start_periods=1:start_threshold=-50dB", "-c:a", "libmp3lame", "-b:a", "160k", tmp])
            tmp.replace(dest)
            lib["files"][name] = {"kind": kind, "seconds": seconds, "prompt": prompt, "model": model, "made_at": iso()}
            made += 1
            print(f"made {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"{name}: {e}")
            if "401" in str(e) or "402" in str(e):
                break
    lib["note"] = "Made by pipeline/make_sfx.py with the ElevenLabs Sound Effects API. Used by pipeline/pop.py."
    lib_path.write_text(json.dumps(lib, indent=2) + "\n")
    print(json.dumps({"made": made, "failed": failed}))
    sys.exit(1 if failed and not made else 0)


if __name__ == "__main__":
    main()
