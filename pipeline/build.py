"""Build a vertical Short from a spec.

Steps: download source, cut and frame each segment at 1080x1920, record the
narration, lay out captions, hook, location card and outcome card, mix audio,
then run the sync, loudness and dead-air checks. Writes build.json and a render
frame sheet next to the spec. The MP4 goes to the GitHub release "renders".

Usage:
  python pipeline/build.py                 # build every Short that needs it
  python pipeline/build.py <short_id> ...  # build specific Shorts
  python pipeline/build.py --local ...     # do not upload to the release
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

import numpy as np
import requests
import soundfile as sf
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (CANDIDATES, FONTS, ROOT, SHORTS, WORK, config, ffprobe, iso, load_json, media_duration,  # noqa: E402
                    run, save_json, short_dirs, short_state)
import pop as popmod  # noqa: E402

W, H, FPS = 1080, 1920, 30
SR = 48000
GAP = 0.22          # pause between narration lines
LEAD = 0.05         # narration starts this soon
TAIL = 0.2          # end right after the last word so the Short rolls straight into its replay
FG_SHIFT = -110     # fit layout: footage sits a little above center
RELEASE_TAG = "renders"

# ---------------------------------------------------------------- narration


ELEVEN_OUT = {"out": ""}   # set once ElevenLabs refuses in this run, so later Shorts skip straight to the fallback


class Voice:
    def __init__(self, cfg):
        self.engine = os.environ.get("CCF_TTS", cfg.get("engine", "kokoro"))
        if self.engine == "kokoro" and "voice" not in cfg and cfg.get("fallback"):
            cfg = cfg["fallback"]   # CCF_TTS=kokoro with the main config: use the fallback narrator's settings
        self.cfg = cfg
        self.k = None

    def settings(self):
        """voice_settings for the request. v3/v4 models get no speed setting (it changes the read)."""
        s = dict(self.cfg.get("voice_settings") or {"stability": 0.45, "similarity_boost": 0.8, "style": 0.15,
                                                    "use_speaker_boost": True,
                                                    "speed": float(self.cfg.get("speed", 1.0))})
        if re.search(r"v[34]", self.cfg.get("model_id", "")):
            s.pop("speed", None)
        return s

    def keep_tags(self, t):
        """Keep only the audio tags listed in voice.allowed_tags; drop the rest."""
        allowed = {x.lower() for x in self.cfg.get("allowed_tags", [])}
        t = TAG_RE.sub(lambda m: m.group(0) if m.group(0)[1:-1].strip().lower() in allowed else " ", t)
        return re.sub(r"\s+", " ", t).strip()

    def _kokoro(self):
        if self.k is None:
            from kokoro_onnx import Kokoro
            mdir = Path(os.environ.get("KOKORO_DIR", Path.home() / ".cache" / "kokoro"))
            self.k = Kokoro(str(mdir / "kokoro-v1.0.onnx"), str(mdir / "voices-v1.0.bin"))
        return self.k

    def _eleven(self, text, dest, prev_text=None, next_text=None):
        vid = self.cfg["voice_id"]
        body = {
            "text": self.keep_tags(text),
            "model_id": self.cfg.get("model_id", "eleven_multilingual_v2"),
            "voice_settings": self.settings(),
        }
        if prev_text:
            body["previous_text"] = strip_tags(prev_text)
        if next_text:
            body["next_text"] = strip_tags(next_text)
        for attempt in range(4):
            r = requests.post(f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
                              params={"output_format": "mp3_44100_128"},
                              headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"], "Content-Type": "application/json"},
                              json=body, timeout=120)
            if r.status_code == 429 or r.status_code >= 500:
                import time
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise RuntimeError(f"ElevenLabs {r.status_code}: {r.text[:300]}")
            break
        mp3 = Path(str(dest) + ".mp3")
        mp3.write_bytes(r.content)
        raw = Path(str(dest) + ".raw.wav")
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", mp3, "-ar", SR, "-ac", 1, raw])
        x, sr = sf.read(raw, dtype="float32")
        sf.write(dest, trim_silence(x, sr, thresh=0.006), sr)
        mp3.unlink()
        raw.unlink()
        return media_duration(dest)

    def full_take(self, lines, work):
        """Whole script in one ElevenLabs request with character timing.

        Returns (wav_path, per-line list of word timings in seconds)."""
        import base64
        spoken = [self.keep_tags(speakable(l)) for l in lines]
        full = " ".join(spoken)
        settings = self.settings() if self.cfg.get("voice_settings") else {"stability": 0.45, "similarity_boost": 0.8}
        body = {"text": full, "model_id": self.cfg.get("model_id", "eleven_v4"), "voice_settings": settings}
        key = hashlib.md5(json.dumps([self.cfg["voice_id"], body], sort_keys=True).encode()).hexdigest()
        cache = WORK / "tts_cache" / f"{key}.json"
        if cache.exists():
            j = json.loads(cache.read_text())
            return self._from_take(j, full, spoken, work)
        r = None
        for attempt in range(4):
            r = requests.post(f"https://api.elevenlabs.io/v1/text-to-speech/{self.cfg['voice_id']}/with-timestamps",
                              params={"output_format": "mp3_44100_128"},
                              headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"],
                                       "Content-Type": "application/json"},
                              json=body, timeout=180)
            if r.status_code == 429 or r.status_code >= 500:
                import time
                time.sleep(5 * (attempt + 1))
                continue
            break
        if r.status_code != 200:
            raise RuntimeError(f"ElevenLabs {r.status_code}: {r.text[:300]}")
        j = r.json()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(j))
        return self._from_take(j, full, spoken, work)

    def _from_take(self, j, full, spoken, work):
        import base64
        mp3 = work / "voice_full.mp3"
        mp3.write_bytes(base64.b64decode(j["audio_base64"]))
        wav = work / "voice_full.wav"
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", mp3, "-ar", SR, "-ac", 1, wav])
        al = j.get("alignment") or j.get("normalized_alignment") or {}
        chars = al.get("characters") or []
        st = al.get("character_start_times_seconds") or []
        en = al.get("character_end_times_seconds") or []
        # map each character of our text to an alignment index by walking both strings
        amap, k = [None] * len(full), 0
        # If the alignment leaves the audio tags out, skip their characters so the letters of
        # "[tense]" cannot match letters of the next words and pull their caption times early.
        skip = set()
        if "[" not in chars:
            for m in TAG_RE.finditer(full):
                skip.update(range(m.start(), m.end()))
        for i, ch in enumerate(full):
            if i in skip:
                continue
            look = k
            while look < len(chars) and look < k + 40 and chars[look] != ch:
                look += 1
            if look < len(chars) and chars[look] == ch:
                amap[i] = look
                k = look + 1
        dur = media_duration(wav)

        def t_at(i, end=False):
            for d in range(0, 60):
                for idx in ((i - d, i + d) if not end else (i + d, i - d)):
                    if 0 <= idx < len(full) and amap[idx] is not None:
                        return (en if end else st)[amap[idx]]
            return None

        out, offset = [], 0
        for line in spoken:
            words = []
            for a, b in word_spans(line):
                ws, we = t_at(offset + a), t_at(offset + b - 1, end=True)
                words.append([ws, we])
            offset += len(line) + 1
            out.append(words)
        # fill any gaps by interpolation
        flat = [w for line in out for w in line]
        for idx, w in enumerate(flat):
            if w[0] is None:
                w[0] = flat[idx - 1][1] if idx else 0.0
            if w[1] is None or w[1] < w[0]:
                w[1] = min(w[0] + 0.3, dur)
        return wav, out

    def say(self, text, dest, prev_text=None, next_text=None):
        """Write a 48 kHz mono wav for one line and return its duration."""
        text = speakable(text)
        if self.engine == "elevenlabs":
            return self._eleven(text, dest, prev_text and speakable(prev_text), next_text and speakable(next_text))
        if self.engine == "test":
            dur = max(0.8, len(text.split()) / 2.6)
            t = np.linspace(0, dur, int(SR * dur), endpoint=False)
            audio = 0.2 * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))
            sf.write(dest, audio.astype(np.float32), SR)
            return dur
        samples, sr = self._kokoro().create(text, voice=self.cfg["voice"], speed=float(self.cfg.get("speed", 1.0)),
                                            lang="en-us")
        samples = trim_silence(np.asarray(samples, dtype=np.float32), sr)
        tmp = Path(str(dest) + ".raw.wav")
        sf.write(tmp, samples, sr)
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", tmp, "-ar", SR, "-ac", 1, dest])
        tmp.unlink()
        return media_duration(dest)


def trim_silence(x, sr, thresh=0.01, pad=0.04):
    idx = np.where(np.abs(x) > thresh)[0]
    if idx.size == 0:
        return x
    a = max(idx[0] - int(pad * sr), 0)
    b = min(idx[-1] + int(pad * sr), len(x))
    return x[a:b]


NUM_WORDS = {"MH-60": "M H sixty", "MH-65": "M H sixty-five", "HC-130": "H C one thirty", "HH-60": "H H sixty",
             "C-130": "C one thirty", "F/A-18": "F A eighteen", "F-35": "F thirty-five", "USCGC": "Coast Guard Cutter"}


def speakable(text):
    """Small fixes so the voice reads aircraft names and units naturally."""
    for k, v in NUM_WORDS.items():
        text = text.replace(k, v)
    text = re.sub(r"\bmph\b", "miles per hour", text)
    text = re.sub(r"\bft\b", "feet", text)
    text = re.sub(r"\bnm\b", "nautical miles", text)
    return text


# ---------------------------------------------------------------- source and footage


TAG_RE = re.compile(r"\[[^\]\n]{1,60}\]")


def strip_tags(text):
    """Remove ElevenLabs audio tags like [tense] for captions and on-screen text."""
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", text or "")).strip()


def word_spans(text):
    """(start, end) character spans of words in text, skipping audio tags."""
    spans, i = [], 0
    for m in re.finditer(r"\[[^\]\n]{1,60}\]|\S+", text):
        if not m.group(0).startswith("["):
            spans.append((m.start(), m.end()))
    return spans


def fetch_source(cand):
    src = cand["source_file"]["src"]
    dest = WORK / "src" / (cand["id"] + ".mp4")
    if dest.exists() and dest.stat().st_size > 10000:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    ua = {"User-Agent": "CloseCallFilesBuilder/1.0 (+https://charlessheath.com)"}
    with requests.get(src, stream=True, timeout=180, headers=ua) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return dest


def has_audio(path):
    return any(s["codec_type"] == "audio" for s in ffprobe(path)["streams"])


def audio_end(path):
    """Duration of the audio stream (some sources have audio shorter than the video)."""
    for s in ffprobe(path)["streams"]:
        if s["codec_type"] == "audio":
            try:
                return float(s.get("duration"))
            except (TypeError, ValueError):
                return None
    return 0.0


def video_size(path):
    v = next(s for s in ffprobe(path)["streams"] if s["codec_type"] == "video")
    w, h = int(v["width"]), int(v["height"])
    rot = int((v.get("tags") or {}).get("rotate", 0) or 0)
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if abs(rot) in (90, 270):
        w, h = h, w
    return w, h


def detect_crop(src, a, b):
    """Find black bars baked into this stretch of footage; returns 'w:h:x:y' or None."""
    found = []
    span = max(b - a, 0.5)
    for frac in (0.2, 0.5, 0.8):
        t = a + span * frac
        res = run(["ffmpeg", "-hide_banner", "-ss", f"{max(t - 0.5, 0):.2f}", "-i", src, "-t", 1,
                   "-vf", "cropdetect=limit=24:round=2:reset=0", "-an", "-f", "null", "-"], check=False)
        m = re.findall(r"crop=(\d+:\d+:\d+:\d+)", res.stderr or "")
        if m:
            found.append(m[-1])
    if not found:
        return None
    best = max(set(found), key=found.count)
    w, h, _, _ = map(int, best.split(":"))
    return best if w > 64 and h > 64 else None


def segment_filter(seg, sw, sh, crop=None):
    zoom = float(seg.get("zoom", 1.0))
    speed = float(seg.get("speed", 1.0))
    layout = seg.get("layout", "auto")
    portrait = sh > sw
    if layout == "auto":
        layout = "crop" if portrait else "fit"
    # square the pixels first so anamorphic SD footage (720x480 at 8:9 or 32:27) keeps its true shape
    pts = (f"crop={crop}," if crop else "") + "scale='trunc(iw*sar/2)*2':ih,setsar=1," + f"setpts=(PTS-STARTPTS)/{speed}"
    dur = float(seg.get("_dur") or 0)
    push = float(seg.get("push", 0.0)) if dur else 0.0  # off by default: per-frame rescaling looked shaky (owner, Oct 27)
    grow = f"(1+{push}*min(t/{dur:.3f},1))" if push else "1"
    if layout == "crop":
        cx = float(seg.get("crop_x", 0.5))
        sh2 = int(H * zoom)
        cw2 = int(W * zoom) // 2 * 2
        cover = (f"scale=w={cw2}:h={sh2}:force_original_aspect_ratio=increase" if not push else
                 f"scale=w='max(trunc({cw2}*{grow}/2)*2\\,trunc(iw*{sh2}*{grow}/ih/2)*2)':h=-2:eval=frame")
        vf = (f"{pts},fps={FPS},{cover},"
              f"crop={W}:{H}:x='(iw-{W})*{cx}':y='(ih-{H})/2',setsar=1,format=yuv420p")
    else:
        fw = int(W * zoom) // 2 * 2
        vf = (f"{pts},fps={FPS},split[a][b];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=28:3,"
              f"eq=brightness=-0.16:saturation=0.8[bg];"
              f"[b]scale=w='trunc({fw}*{grow}/2)*2':h=-2:eval=frame[fg];"
              f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2+({FG_SHIFT}):eval=frame,setsar=1,format=yuv420p")
    af = f"asetpts=PTS-STARTPTS,{atempo(speed)}aresample={SR},aformat=channel_layouts=stereo"
    return vf, af


def atempo(speed):
    if abs(speed - 1.0) < 1e-3:
        return ""
    parts, s = [], speed
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    parts.append(f"atempo={s:.4f}")
    return ",".join(parts) + ","


def cut_segments(src, segments, work):
    fw, fh = video_size(src)
    audio = has_audio(src)
    a_end = audio_end(src) if audio else 0.0
    parts = []
    for i, seg in enumerate(segments):
        out = work / f"seg{i:02d}.mp4"
        crop = detect_crop(src, float(seg["start"]), float(seg["end"]))
        sw, sh = fw, fh
        if crop:
            cw, ch, _, _ = map(int, crop.split(":"))
            if cw >= fw - 8 and ch >= fh - 8:
                crop = None
            else:
                sw, sh = cw, ch
        vf, af = segment_filter(seg, sw, sh, crop)
        a, b = float(seg["start"]), float(seg["end"])
        if seg.get("_dur"):
            b = min(b, a + float(seg["_dur"]) * float(seg.get("speed", 1.0)) + 0.05)
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", a, "-to", b, "-i", src]
        # Use silence where the source audio track ends before this segment does.
        seg_audio = audio and (a_end is None or b <= a_end - 0.05)
        if not seg_audio:
            cmd += ["-f", "lavfi", "-t", f"{b - a + 0.5:.3f}", "-i", f"anullsrc=r={SR}:cl=stereo"]
        fc = f"[0:v]{vf}[v];" + (f"[0:a]{af}[a]" if seg_audio else f"[1:a]{af}[a]")
        if seg.get("_dur"):
            cmd += ["-t", f"{float(seg['_dur']):.3f}"]
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-shortest",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "pcm_s16le", out]
        run(cmd)
        parts.append(out)
    lst = work / "concat.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    joined = work / "footage.mkv"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", 0, "-i", lst, "-c", "copy",
         joined])
    return joined, (fw, fh), audio


# ---------------------------------------------------------------- text layout (ASS)


def ass_color(hex_rgb, alpha=0):
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(t):
    t = max(t, 0)
    hh = int(t // 3600)
    mm = int(t % 3600 // 60)
    ss = t % 60
    return f"{hh}:{mm:02d}:{ss:05.2f}"


def esc(text):
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def chunk_words(line, max_words=3, max_chars=18):
    words = line.split()
    chunks, cur = [], []
    for w in words:
        trial = " ".join(cur + [w])
        if cur and (len(cur) >= max_words or len(trial) > max_chars):
            chunks.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
        # end a chunk at sentence or clause punctuation
        if re.search(r"[.,;:!?]$", w) and len(cur) >= 1:
            chunks.append(" ".join(cur))
            cur = []
    if cur:
        chunks.append(" ".join(cur))
    return chunks


ASS_CAP_RATIO = 0.49     # libass: Anton cap height is 0.49 x the ASS font size (measured)
ASS_WIDTH_RATIO = 0.577  # libass width / PIL width at the same nominal size (measured)
_FONT_CACHE = {}


def text_width(text, size, font="Anton-Regular.ttf"):
    """Rendered width in frame pixels of `text` at ASS font size `size`."""
    if font not in _FONT_CACHE:
        _FONT_CACHE[font] = ImageFont.truetype(str(FONTS / font), 100)
    return _FONT_CACHE[font].getlength(text) * size / 100 * ASS_WIDTH_RATIO


def build_ass(spec, timeline, total, credit_line=None, st=None, hook=None, hook_end=None):
    """Minimal text: captions, a brief location tag, and a compact outcome panel.

    With the pop style (st): 1 to 3 word captions in a heavy font, spoken word in the accent colour,
    centred between 55% and 70% of the frame height and clear of the right-side Shorts buttons, and a
    hook card on screen from frame 0."""
    st = st or {}
    pop = st.get("captions") == "pop"
    orange = ass_color("#FF5A1F")
    white = ass_color("#FFFFFF")
    black = ass_color("#000000")
    ink = ass_color("#0B0E12", 0x55)
    hi = ass_color(st.get("caption_accent", "#FFD400")) if pop else orange
    cap_size = int(round(H * float(st.get("caption_cap_height", 0.065)) / ASS_CAP_RATIO)) if pop else 116
    cap_x0, cap_x1 = 60, int(W * 0.85) - 10          # caption box, clear of the right 15%
    cap_cx = (cap_x0 + cap_x1) // 2
    cap_cy = int(H * float(st.get("caption_center_y", 0.62)))
    max_w = cap_x1 - cap_x0
    styles = [
        # name, font, size, primary, outline colour, back, bold, borderstyle, outline, shadow, align, mL, mR, mV
        ("Cap", st.get("caption_font", "Anton") if pop else "Anton", cap_size, white, black,
         ass_color("#000000", 0x60 if pop else 0x90), 0, 1, int(st.get("caption_outline", 7)) if pop else 5,
         3 if pop else 2, 5 if pop else 2, 90, 90, 560),
        ("Loc", "Inter", 34, white, ink, black, 1, 3, 10, 0, 8, 120, 120, 210),
        ("Hook", "Anton", 150, white, black, ass_color("#000000", 0x50), 0, 1, 8, 4, 5, 60, 60, 0),
        ("OutLabel", "Anton", 50, orange, black, black, 0, 1, 0, 0, 7, 0, 0, 0),
        ("OutText", "Inter", 54, white, black, black, 1, 1, 0, 0, 7, 0, 0, 0),
        ("Box", "Inter", 20, black, black, black, 0, 1, 0, 0, 7, 0, 0, 0),
    ]
    out = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0",
           "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
           "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
           "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
           "MarginL, MarginR, MarginV, Encoding"]
    for (n, f, sz, pc, oc, bc, bold, bs, o, sh, al, ml, mr, mv) in styles:
        out.append(f"Style: {n},{f},{sz},{pc},{pc},{oc},{bc},{-1 if bold else 0},0,0,0,100,100,0,0,{bs},{o},{sh},"
                   f"{al},{ml},{mr},{mv},1")
    out += ["", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]

    caps = []

    def ev(layer, a, b, style, text):
        if style == "Cap":
            caps.append([a, b, text])
            return
        out.append(f"Dialogue: {layer},{ass_time(a)},{ass_time(b)},{style},,0,0,0,,{text}")

    outcome_start = timeline[-1]["start"]
    lc = spec["location_card"]
    loc_text = esc(f"{lc['place']}  |  {lc['date']}".upper())
    if pop and hook:
        # hook card: on screen from frame 0, no fade in, hard cut out; location tag follows it
        hook_end = min(hook_end or float(st.get("hook_secs", 2.2)), outcome_start - 0.3)
        words = esc(hook.upper()).split()
        # one or two lines, whichever lets the text be biggest (cap height up to 8% of the frame)
        cands = [[" ".join(words)]] + [[" ".join(words[:k]), " ".join(words[k:])] for k in range(1, len(words))]
        best = None
        for ls in cands:
            widest = max(text_width(l, 100) for l in ls)
            size = min(int(100 * (W - 140) / widest), int(H * 0.08 / ASS_CAP_RATIO))
            if best is None or size > best[0] * 1.15:
                best = (size, ls)
        size, lines_ = best
        hl = hi
        last = lines_[-1].split()
        lines_[-1] = " ".join(last[:-1] + [r"{\1c" + hl + "&}" + last[-1]]) if len(last) > 1 or len(lines_) > 1 else lines_[-1]
        hy = int(H * float(st.get("hook_center_y", 0.25)))
        ev(4, 0.0, hook_end, "Hook", r"{\an5\pos(540," + str(hy) + r")\fs" + str(size) + "}" + r"\N".join(lines_))
        ev(3, hook_end, min(hook_end + 2.4, outcome_start - 0.3), "Loc", r"{\fad(0,250)}" + loc_text)
    else:
        ev(3, 0.2, min(2.8, outcome_start - 0.3), "Loc", r"{\fad(150,250)}" + loc_text)
    max_words = int(st.get("caption_max_words", 3)) if pop else 3
    max_chars = int(st.get("caption_max_chars", 14)) if pop else 15
    for item in (timeline if not spec.get("outcome_card") else timeline[:-1]):
        words = item["words"]
        groups, cur = [], []
        for wd in words:
            trial = " ".join(x["w"] for x in cur + [wd])
            if cur and (len(cur) >= max_words or len(trial) > max_chars):
                groups.append(cur)
                cur = []
            cur.append(wd)
            if re.search(r"[.,;:!?]$", wd["w"]):
                groups.append(cur)
                cur = []
        if cur:
            groups.append(cur)
        for gi, g in enumerate(groups):
            g_end = g[-1]["e"]
            nxt = groups[gi + 1][0]["s"] if gi + 1 < len(groups) else item["end"] + 0.25
            g_end = max(g_end, min(nxt, g_end + 0.35))
            if pop:
                gtext = " ".join(esc(clean_dashes(o["w"]).upper()) for o in g)
                wpx = text_width(gtext, cap_size)
                fit = min(1.0, max_w / wpx) if wpx else 1.0
                fs = int(100 * fit)
                place = r"{\an5\pos(" + f"{cap_cx},{cap_cy}" + r")" + (f"\\fscx{fs}\\fscy{fs}" if fs < 100 else "") + "}"
            for wi, wd in enumerate(g):
                a = wd["s"] if wi else g[0]["s"]
                b = g[wi + 1]["s"] if wi + 1 < len(g) else g_end
                parts = []
                for wj, other in enumerate(g):
                    t = esc((clean_dashes(other["w"]) if pop else other["w"]).upper())
                    parts.append(r"{\1c" + hi + "&}" + t + r"{\1c" + white + "&}" if wj == wi else t)
                if pop:
                    bounce = (r"{\fscx" + str(int(fs * 0.86)) + r"\fscy" + str(int(fs * 0.86)) + r"\t(0,80,\fscx" + str(fs)
                              + r"\fscy" + str(fs) + r")}") if wi == 0 else ""
                    ev(1, a, b, "Cap", place + bounce + " ".join(parts))
                    continue
                pop_ = r"{\fscx92\fscy92\t(0,70,\fscx100\fscy100)}" if wi == 0 else ""
                ev(1, a, b, "Cap", pop_ + " ".join(parts))
    caps.sort(key=lambda c: c[0])
    for i, (a, b, text) in enumerate(caps):
        if i + 1 < len(caps):
            b = min(b, caps[i + 1][0])
        if b - a > 0.02:
            out.append(f"Dialogue: 1,{ass_time(a)},{ass_time(b)},Cap,,0,0,0,,{text}")
    if spec.get("outcome_card"):
        # Outcome: a compact panel in the lower middle, footage stays visible above it
        lines = wrap(esc(strip_tags(spec["outcome"])), 30)
        n = lines.count(r"\N") + 1
        top = 1000
        height = 70 + 66 * n + 40
        a, b = outcome_start - 0.05, total
        ev(4, a, b, "Box", r"{\an7\pos(60," + str(top) + r")\1c&H0B0E12&\1a&H38&\fad(200,0)\p1}"
           + f"m 0 0 l 960 0 960 {height} 0 {height}" + r"{\p0}")
        ev(5, a, b, "Box", r"{\an7\pos(60," + str(top) + r")\1c" + orange + r"&\1a&H00&\fad(200,0)\p1}"
           + f"m 0 0 l 10 0 10 {height} 0 {height}" + r"{\p0}")
        ev(5, a, b, "OutLabel", r"{\an7\pos(100," + str(top + 22) + r")\fad(200,0)}HOW IT ENDED")
        ev(5, a, b, "OutText", r"{\an7\pos(100," + str(top + 92) + r")\q2\fad(250,0)}" + lines)
    return "\n".join(out) + "\n"


def clean_dashes(t):
    return re.sub(r"\u2014|\u2013|--", " ", t).strip() or t


def wrap(text, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width and cur:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return r"\N".join(lines)


# ---------------------------------------------------------------- audio


def narration_track(spec, voice, work):
    lines = list(spec["narration"]) + [spec["outcome"]]
    timeline = []
    if voice.engine == "elevenlabs" and voice.cfg.get("single_take", True):
        wav, word_times = voice.full_take(lines, work)
        x, sr = sf.read(wav, dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        last_end = 0.0
        for text, times in zip(lines, word_times):
            cap_words = strip_tags(text).split()
            spoken_n = len(times)
            if spoken_n and len(cap_words) == spoken_n:
                words = [{"w": w, "s": LEAD + a, "e": LEAD + b} for w, (a, b) in zip(cap_words, times)]
            else:  # spoken form differs (e.g. MH-60 read as M H sixty): spread caption words over the line
                a = LEAD + (times[0][0] if times else last_end)
                b = LEAD + (times[-1][1] if times else last_end + 1)
                wts = [max(len(w), 2) for w in cap_words] or [1]
                t, words = a, []
                for w, wt in zip(cap_words, wts):
                    d = (b - a) * wt / sum(wts)
                    words.append({"w": w, "s": t, "e": t + d})
                    t += d
            for wd in words:  # keep times moving forward so captions never overlap
                wd["s"] = max(wd["s"], LEAD + last_end)
                wd["e"] = max(wd["e"], wd["s"] + 0.08)
                last_end = wd["e"] - LEAD
            timeline.append({"text": strip_tags(text), "start": round(words[0]["s"], 3) if words else last_end,
                             "end": round(words[-1]["e"], 3) if words else last_end,
                             "words": [{k: (round(v, 3) if k != "w" else v) for k, v in wd.items()} for wd in words]})
        total = max(timeline[-1]["end"] + TAIL, LEAD + len(x) / sr + 0.2)
        buf = np.zeros(int(SR * (total + 0.5)), dtype=np.float32)
        a = int(LEAD * SR)
        buf[a:a + len(x)] += x[: len(buf) - a]
        voice_wav = work / "voice.wav"
        sf.write(voice_wav, buf, SR)
        return voice_wav, timeline, round(total, 3)

    t = LEAD
    clips = []
    for i, text in enumerate(lines):
        wav = work / f"line{i:02d}.wav"
        d = voice.say(strip_tags(text) if voice.engine != "elevenlabs" else text, wav,
                      prev_text=" ".join(lines[:i])[-400:] or None,
                      next_text=lines[i + 1] if i + 1 < len(lines) else None)
        cap = strip_tags(text).split()
        wts = [max(len(w), 2) for w in cap] or [1]
        tt, words = t, []
        for w, wt in zip(cap, wts):
            dd = d * wt / sum(wts)
            words.append({"w": w, "s": round(tt, 3), "e": round(tt + dd, 3)})
            tt += dd
        timeline.append({"text": strip_tags(text), "start": round(t, 3), "end": round(t + d, 3), "words": words})
        clips.append((t, wav))
        t += d + GAP
    total = timeline[-1]["end"] + TAIL
    buf = np.zeros(int(SR * (total + 0.5)), dtype=np.float32)
    for start, wav in clips:
        x, sr = sf.read(wav, dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        a = int(start * SR)
        buf[a:a + len(x)] += x[: len(buf) - a]
    voice_wav = work / "voice.wav"
    sf.write(voice_wav, buf, SR)
    return voice_wav, timeline, round(total, 3)


def pick_music():
    files = sorted((ROOT / "assets" / "music").glob("*.mp3")) + sorted((ROOT / "assets" / "music").glob("*.m4a"))
    return files


# ---------------------------------------------------------------- checks


def measure(path):
    res = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-filter_complex", "ebur128=peak=true", "-f", "null",
               "-"], check=False)
    err = res.stderr or ""
    summary = err[err.rfind("Summary:"):]
    i = re.search(r"I:\s+(-?[0-9.]+) LUFS", summary)
    p = re.search(r"Peak:\s+(-?[0-9.]+|-inf) dBFS", summary)
    return (float(i.group(1)) if i else None), (float(p.group(1)) if p and p.group(1) != "-inf" else None)


def silences(path, noise="-45dB", d=1.0):
    res = run(["ffmpeg", "-hide_banner", "-i", path, "-af", f"silencedetect=noise={noise}:d={d}", "-f", "null", "-"],
              check=False)
    starts = [float(x) for x in re.findall(r"silence_start: (-?[0-9.]+)", res.stderr or "")]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", res.stderr or "")]
    return list(zip(starts, ends + [None] * (len(starts) - len(ends))))


def blacks(path):
    res = run(["ffmpeg", "-hide_banner", "-i", path, "-vf", "blackdetect=d=0.4:pix_th=0.06", "-an", "-f", "null", "-"],
              check=False)
    return re.findall(r"black_start:([0-9.]+) black_end:([0-9.]+)", res.stderr or "")


def freezes(path):
    res = run(["ffmpeg", "-hide_banner", "-i", path, "-vf", "freezedetect=n=0.002:d=2.5", "-an", "-f", "null", "-"],
              check=False)
    return re.findall(r"freeze_start: ([0-9.]+)", res.stderr or "")


def run_checks(out, total, timeline):
    info = ffprobe(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    vd = float(v.get("duration") or info["format"]["duration"])
    ad = float(a.get("duration") or 0) if a else 0
    lufs, peak = measure(out)
    sil = silences(out)
    blk = blacks(out)
    frz = freezes(out)
    checks = {
        "resolution": {"ok": (int(v["width"]), int(v["height"])) == (W, H), "value": f"{v['width']}x{v['height']}"},
        "duration": {"ok": 12 <= vd <= 178, "value": round(vd, 2)},  # Shorts allow up to 3 minutes
        "av_sync": {"ok": a is not None and abs(vd - ad) < 0.15, "value": round(vd - ad, 3)},
        "fits_narration": {"ok": vd >= timeline[-1]["end"] + 0.1, "value": round(vd - timeline[-1]["end"], 2)},
        "loudness": {"ok": lufs is not None and -15.5 <= lufs <= -12.5, "value": lufs},
        "true_peak": {"ok": peak is not None and peak <= -0.8, "value": peak},
        "dead_air": {"ok": not sil, "value": [[round(s, 2), round(e, 2) if e else None] for s, e in sil]},
        "starts_talking": {"ok": timeline[0]["start"] <= 0.3, "value": timeline[0]["start"]},
        "black_frames": {"ok": not blk, "value": blk},
        "frozen_frames": {"ok": True, "warn": bool(frz), "value": frz},
    }
    return checks


def render_sheet(out, dest, total, timeline):
    times = [0.3, 1.5, 3.0] + [total * f for f in (0.25, 0.4, 0.55, 0.7)] + \
            [timeline[-1]["start"] - 0.8, timeline[-1]["start"] + 0.6, total - 0.2]
    tiles = []
    tmp = WORK / "rsheet"
    tmp.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(times):
        f = tmp / f"{i}.jpg"
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(t, 0):.2f}", "-i", out, "-frames:v", 1,
             "-vf", "scale=270:480", f], check=False)
        if f.exists():
            tiles.append((t, Image.open(f).convert("RGB")))
    cols = 5
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 270, rows * 480), (17, 20, 24))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(str(FONTS / "Inter-Variable.ttf"), 18)
    for i, (t, img) in enumerate(tiles):
        x, y = (i % cols) * 270, (i // cols) * 480
        sheet.paste(img, (x, y))
        draw.rectangle([x, y, x + 64, y + 24], fill=(255, 90, 31))
        draw.text((x + 5, y + 2), f"{t:.1f}s", fill="white", font=font)
    sheet.save(dest, quality=78)


# ---------------------------------------------------------------- main build


def credit_line_for(cand):
    branch = cand.get("branch") or ""
    who = {"Coast Guard": "U.S. Coast Guard", "Navy": "U.S. Navy", "Army": "U.S. Army", "Air Force": "U.S. Air Force",
           "Marines": "U.S. Marine Corps", "Space Force": "U.S. Space Force", "NASA": "NASA"}.get(
               branch, cand.get("unit_name") or "U.S. government")
    via = {"dvids": "DVIDS", "nasa": "", "commons": "WIKIMEDIA COMMONS"}.get(cand.get("source", "dvids"), "")
    return f"FOOTAGE: {who.upper()}" + (f" VIA {via}" if via else "")


MUSIC_DIR = ROOT / "assets" / "music"


def music_library():
    lib = load_json(MUSIC_DIR / "library.json", {"tracks": []})
    return [t for t in lib.get("tracks", []) if (MUSIC_DIR / t["file"]).exists()]


def pick_track(spec, tracks):
    if not tracks:
        return None
    want = spec.get("music")
    for t in tracks:
        if t["id"] == want:
            return t
    mood = spec.get("music_mood")
    pool = [t for t in tracks if mood and mood in t.get("moods", [])] or tracks
    return pool[int(hashlib.md5(spec["short_id"].encode()).hexdigest(), 16) % len(pool)]


def music_bed(track, resolve_time, work, xfade=1.5):
    """Music file whose lift lands at `resolve_time` or later.

    Library tracks build tension for `resolve_at` seconds (34 s) and then lift. A longer Short repeats
    the tension section, crossfaded, before the full track, so the music never starts late or in silence."""
    src = MUSIC_DIR / track["file"]
    R = float(track.get("resolve_at", 0))
    if R <= xfade * 2 or resolve_time <= R:
        return src, R
    k = math.ceil((resolve_time - R) / (R - xfade))
    dest = work / f"music_bed_{track['id']}_{k}.wav"
    if not dest.exists():
        ins, fc, last = [], [], None
        for i in range(k + 1):
            ins += ["-i", src]
            trim = f"atrim=0:{R}," if i < k else ""
            fc.append(f"[{i}:a]{trim}asetpts=PTS-STARTPTS,aresample={SR},aformat=channel_layouts=stereo[p{i}]")
        last = "[p0]"
        for i in range(1, k + 1):
            out = f"[x{i}]"
            fc.append(f"{last}[p{i}]acrossfade=d={xfade}:c1=tri:c2=tri{out}")
            last = out
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *ins, "-filter_complex", ";".join(fc),
             "-map", last, dest])
    return dest, k * (R - xfade) + R


def mix_audio(spec, cfg, footage, src_audio, voice_wav, timeline, total, work, st=None, sfx_wav=None):
    """Broadcast-style mix: voice on top, music and location sound ducked under it.

    Voice: high-pass, a little presence, gentle compression.
    Music: carved out of the voice band, ducked by the voice, its lift lined up with the outcome line.
    Location sound (rotor, wind, water): low and ducked, so the footage still feels real.
    Two-pass loudness to -14 LUFS with a true-peak limiter."""
    st = st or {}
    mixcfg = cfg.get("mix", {})
    music_lufs = float(mixcfg.get("music_lufs", -25))
    if st:
        music_lufs = float(st.get("music_gap_lufs", music_lufs))
    src_lufs = float(mixcfg.get("location_lufs", -30))
    keep_src = spec.get("keep_source_audio", True) and src_audio
    track = pick_track(spec, music_library())
    outcome_start = timeline[-1]["start"]

    inputs = ["-i", voice_wav, "-i", footage]
    if st.get("dry_voice"):
        # dry, close narrator: no room echo; high-pass 80 Hz, +2.5 dB presence at 3.5 kHz, light compression
        chain = ("highpass=f=80,equalizer=f=3500:t=q:w=1.0:g=2.5,"
                 "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=120:makeup=1.5,")
    else:
        chain = ("highpass=f=85,equalizer=f=250:t=q:w=1.2:g=-2,equalizer=f=3200:t=q:w=1.0:g=2.5,"
                 "acompressor=threshold=-20dB:ratio=3:attack=6:release=90:makeup=2,"
                 + (f"aecho=1.0:1.0:{mixcfg.get('room_delays', '28|47|71|103|149')}:{mixcfg.get('room_decays', '0.16|0.12|0.09|0.06|0.04')},"
                    if mixcfg.get("voice_room", True) else ""))
    fc = [f"[0:a]atrim=0:{total},asetpts=PTS-STARTPTS,{chain}"
          "loudnorm=I=-16:TP=-2:LRA=6,aformat=channel_layouts=stereo,asplit=3[vo][k1][k2]"]
    beds = []
    if keep_src:
        fc.append(f"[1:a]atrim=0:{total},asetpts=PTS-STARTPTS,highpass=f=40,lowpass=f=9000,"
                  f"loudnorm=I={src_lufs}:TP=-8:LRA=11[loc0]")
        fc.append("[loc0][k1]sidechaincompress=threshold=0.025:ratio=5:attack=20:release=400[loc]")
        beds.append("[loc]")
    else:
        fc.append("[k1]anullsink")
    if track:
        lead = float(mixcfg.get("resolve_lead", 0.15))
        bed, resolve_at = music_bed(track, outcome_start + lead, work)
        offset = resolve_at - outcome_start + lead
        inputs += ["-stream_loop", "-1", "-i", bed]
        head = f"atrim=start={offset:.3f}," if offset > 0 else f"adelay={int(-offset * 1000)}:all=1,"
        # pop style: music starts at full level and cuts hard at the end (a 20 ms fade only, against clicks),
        # so the replay starts clean
        fades = ("afade=t=in:st=0:d=0.05,afade=t=out:st={:.3f}:d=0.02".format(max(total - 0.02, 0))
                 if st.get("music_hard_end") else
                 f"afade=t=in:st=0:d=0.25,afade=t=out:st={max(total - 0.3, 0):.2f}:d=0.3")
        fc.append(f"[2:a]{head}asetpts=PTS-STARTPTS,atrim=0:{total},aformat=channel_layouts=stereo,"
                  "highpass=f=45,equalizer=f=2800:t=q:w=1.3:g=-5,"
                  f"loudnorm=I={music_lufs}:TP=-6:LRA=9,{fades}[mus0]")
        if st:
            dk = st.get("music_duck") or {}
            fc.append(f"[mus0][k2]sidechaincompress=threshold={dk.get('threshold', 0.05)}:ratio={dk.get('ratio', 4)}:"
                      f"attack={dk.get('attack', 15)}:release={dk.get('release', 350)}:makeup=1[mus]")
        else:
            fc.append("[mus0][k2]sidechaincompress=threshold=0.03:ratio=4:attack=35:release=500:makeup=1[mus]")
        beds.append("[mus]")
    else:
        fc.append("[k2]anullsink")
    if sfx_wav:
        idx = inputs.count("-i")
        inputs += ["-i", sfx_wav]
        fc.append(f"[{idx}:a]atrim=0:{total},asetpts=PTS-STARTPTS,aformat=channel_layouts=stereo[sfx]")
        beds.append("[sfx]")
    fc.append(f"[vo]{''.join(beds)}amix=inputs={1 + len(beds)}:normalize=0:duration=first[mix]")
    raw = work / "mix_raw.wav"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", ";".join(fc),
         "-map", "[mix]", "-ar", SR, raw])
    final = work / "mix.wav"
    if st.get("loudnorm"):
        meas = popmod.two_pass_loudnorm(raw, final, st["loudnorm"])
        with open(work / "mix.json", "w") as f:
            json.dump({"track": track and track["id"], "loudnorm_pass1": meas, "sfx": bool(sfx_wav)}, f)
        return final
    lufs, _ = measure(raw)
    gain = -14.0 - (lufs if lufs is not None else -14.0)
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", raw, "-af",
         f"volume={gain:.2f}dB,alimiter=limit=0.75:attack=3:release=60:level=disabled", "-ar", SR, final])
    with open(work / "mix.json", "w") as f:
        json.dump({"track": track and track["id"], "pre_lufs": lufs, "gain_db": round(gain, 2)}, f)
    return final


MIN_SHOT = 2.2      # seconds; shorter cuts read as jumpy (owner, Oct 27)
MIN_SPEED = 0.9     # slower than this stutters


def extend_shots(shots, cand, extra):
    """Lengthen each shot by up to `extra` seconds without crossing a scene cut or the clip end."""
    cuts = sorted((cand or {}).get("scene_cuts") or [])
    dur = float((cand or {}).get("duration") or 1e9)
    out = []
    for sh in shots:
        sh = dict(sh)
        a, b = float(sh["start"]), float(sh["end"])
        cap = min(b + extra, dur - 0.1)
        nxt = [x for x in cuts if a + 0.3 < x]
        if nxt:
            cap = min(cap, max(b, nxt[0] - 0.15))
        sh["end"] = round(max(b, cap), 2)
        out.append(sh)
    return out


def plan_shots(spec, timeline, total, cand=None, lead_in=0.0):
    """Give every narration line its own shots, cut to that line's time window.

    Window i runs from line i's first word to line i+1's first word (line 0 from 0,
    the last line to the end). A line uses as many of its listed shots as fit at
    MIN_SHOT seconds each, in order, with equal shares. Shots are never slowed
    below MIN_SPEED; if a shot is too short the line uses fewer, longer shots."""
    starts = [float(lead_in)] + [t["start"] for t in timeline[1:]]   # lead_in: seconds taken by a cold open
    ends = starts[1:] + [total]
    out = []
    for i, shots0 in enumerate(spec["line_shots"]):
        win = max(ends[i] - starts[i], 0.3)
        best = None
        for extra in (0.0, 1.0, 2.0, 3.5):
            shots = extend_shots(shots0, cand, extra) if extra else shots0
            lens = [float(x["end"]) - float(x["start"]) for x in shots]
            for n in range(1, len(shots) + 1):
                share = win / n + 0.08
                if n > 1 and share < 1.5:
                    break
                rest = sorted(range(1, len(shots)), key=lambda k: -lens[k])
                pool = sorted([0] + rest[:n - 1])
                if all(lens[k] / share >= MIN_SPEED for k in pool):
                    score = abs(share - 3.0) + 0.3 * n
                    if best is None or score < best[0]:
                        best = (score, pool, share)
            if best is not None:
                break
        if best is None:
            # Fallback (Dec 4): equal shares failed because one shot is short. Use every shot,
            # each for a share proportional to its length, as long as none is slowed below MIN_SPEED.
            shots = extend_shots(shots0, cand, 3.5)
            lens = [float(x["end"]) - float(x["start"]) for x in shots]
            tot = sum(lens)
            if tot >= MIN_SPEED * win:
                for sh, ln in zip(shots, lens):
                    sh = dict(sh)
                    dur = ln * win / tot
                    sh["speed"] = round(min(1.0, tot / win), 3)
                    sh["_dur"] = round(dur, 3)
                    out.append(sh)
                continue
            raise RuntimeError(f"line {i + 1}: shots are {', '.join(f'{x:.1f}' for x in lens)}s even after extending, "
                               f"but the line needs {win:.1f}s; give that line longer or more shots")
        _, chosen, share = best
        for k in chosen:
            sh = dict(shots[k])
            avail = float(sh["end"]) - float(sh["start"])
            sh["speed"] = round(min(1.0, avail / share), 3)
            sh["_dur"] = round(share, 3)
            out.append(sh)
    return out


def build_one(d, voice_cfg, cfg, upload=True):
    spec = load_json(d / "spec.json")
    sid = spec["short_id"]
    cand = load_json(CANDIDATES / f"{spec['candidate_id']}.json")
    work = WORK / sid
    work.mkdir(parents=True, exist_ok=True)
    voice = Voice(voice_cfg)
    if voice.engine == "elevenlabs" and ELEVEN_OUT["out"] and voice_cfg.get("fallback"):
        voice = Voice(voice_cfg["fallback"])

    import time as _time
    t0 = _time.time()
    marks = []

    def mark(name):
        marks.append(f"{name} {_time.time() - t0:.0f}s")

    src = fetch_source(cand)
    mark("source")
    try:
        voice_wav, timeline, total = narration_track(spec, voice, work)
    except RuntimeError as e:
        # ElevenLabs out of credits or key refused: narrate with the fallback voice so the Short still
        # ships, and try ElevenLabs again on the next build run (Brian comes back on his own once
        # credits are added).
        if voice.engine != "elevenlabs" or not voice_cfg.get("fallback") or not re.search(
                r"ElevenLabs (401|402|429).*|quota|credit", str(e), re.I):
            raise
        ELEVEN_OUT["out"] = str(e)[:200]
        voice = Voice(voice_cfg["fallback"])
        voice_wav, timeline, total = narration_track(spec, voice, work)
    st = popmod.style(cfg)   # {} when the pop style is off: everything below renders as before
    cold, co_dur, shots = None, 0.0, None
    if spec.get("line_shots"):
        if st:
            cold = popmod.resolve_cold_open(spec, cand, src, st)
        if cold:
            co_dur = round(float(cold["end"]) - float(cold["start"]), 3)
            first_win = (timeline[1]["start"] if len(timeline) > 1 else total) - co_dur
            if first_win < 1.8:
                print(f"{sid}: cold open dropped, line 1 is too short to follow it ({first_win:.1f}s)")
                cold, co_dur = None, 0.0
            else:
                try:
                    shots = plan_shots(spec, timeline, total, cand, lead_in=co_dur)
                except RuntimeError as e:
                    print(f"{sid}: cold open dropped ({e})")
                    cold, co_dur = None, 0.0
        if shots is None:
            shots = plan_shots(spec, timeline, total, cand)
    else:
        shots = spec["segments"]
    mark("voice+plan")
    segs = ([{**cold, "_dur": co_dur, "speed": 1.0, "_cold": True}] if cold else []) + list(shots)
    footage, (sw, sh), src_audio = cut_segments(src, segs, work)
    mark("cut")
    fdur = media_duration(footage)
    if fdur < total - 0.05:
        raise RuntimeError(f"footage is {fdur:.1f}s but the narration needs {total:.1f}s; add or lengthen segments")

    ranges, impacts, sfx_wav, pic = [], [], None, None
    if st:
        ranges = popmod.shot_ranges(segs, popmod.frame_counts([work / f"seg{i:02d}.mp4" for i in range(len(segs))]))
        impacts = popmod.resolve_impacts(spec, ranges, total, st, co_dur)
        if st.get("sfx"):
            sfx_wav = popmod.sfx_track(popmod.sfx_events(ranges, impacts, co_dur), total, st, sid, work)
        pic = popmod.Picture(ranges, impacts, total, st)

    ass = work / "overlay.ass"
    hook = popmod.hook_text(spec, st) if st.get("hook_card") else None
    ass.write_text(build_ass(spec, timeline, total, spec.get("credit_overlay") or credit_line_for(cand), st=st,
                             hook=hook, hook_end=max(float(st.get("hook_secs", 2.2)), co_dur) if st else None))

    audio = mix_audio(spec, cfg, footage, src_audio, voice_wav, timeline, total, work, st=st, sfx_wav=sfx_wav)
    mark("mix")
    fontsdir = str(FONTS).replace(":", r"\:")
    out = work / f"{sid}.mp4"
    try:
        import cv2  # noqa: F401
        have_cv2 = True
    except ImportError:
        have_cv2 = False
        if pic and pic.needed():
            print("opencv missing: push-ins, impacts and the loop hold are skipped")
    if pic and pic.needed() and have_cv2:
        popmod.render_video(footage, ass, fontsdir, audio, out, total, pic, st.get("caption_accent", "#FFD400"))
    else:
        run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", footage, "-i", audio, "-filter_complex",
             f"[0:v]trim=0:{total},setpts=PTS-STARTPTS,subtitles='{ass}':fontsdir='{fontsdir}'[v]",
             "-map", "[v]", "-map", "1:a", "-t", total, "-r", FPS,
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-profile:v", "high", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "192k", "-ar", SR, "-movflags", "+faststart", out])

    mark("render")
    checks = run_checks(out, total, timeline)
    mark("checks")
    print(f"{sid} timing: " + ", ".join(marks))
    sheet = d / "render_sheet.jpg"
    render_sheet(out, sheet, total, timeline)
    ok = all(c["ok"] for c in checks.values())
    asset_url = None
    if ok and upload:
        asset_url = publish_render(out, f"{sid}-r{spec.get('revision', 1)}.mp4")
    result = {
        "short_id": sid,
        "revision": spec.get("revision", 1),
        "status": "ok" if ok else "checks_failed",
        "built_at": iso(),
        "duration": total,
        "source_resolution": f"{sw}x{sh}",
        "voice": voice.engine,
        **({"style": {"name": "pop-v2", "hook_card": hook,
                      "cold_open": cold and {k: v for k, v in cold.items() if k in ("start", "end", "_auto")},
                      "push_ins": len(pic.push) if pic else 0, "impacts": impacts,
                      "sfx": load_json(work / "sfx.json", []) if sfx_wav else [],
                      "loop_hold": bool(pic and pic.loop_from < pic.n)}} if st else {}),
        "timeline": [{k: v for k, v in t.items() if k != "wav"} for t in timeline],
        "checks": checks,
        "failed_checks": [k for k, c in checks.items() if not c["ok"]],
        "render_sheet": f"data/shorts/{sid}/render_sheet.jpg",
        "asset_url": asset_url,
        "local_path": str(out),
    }
    save_json(d / "build.json", result)
    return result


def publish_render(path, name):
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return None
    named = path.with_name(name)
    if named != path:
        named.write_bytes(path.read_bytes())
    # GitHub caps a release at 1000 assets. When one fills up, roll over to renders-2, renders-3, ...
    # (asset_url in build.json records the exact release, so upload.py follows it.)
    for n in range(1, 50):
        tag = RELEASE_TAG if n == 1 else f"{RELEASE_TAG}-{n}"
        if subprocess.run(["gh", "release", "view", tag], capture_output=True).returncode != 0:
            run(["gh", "release", "create", tag, "--title", "Rendered Shorts" + ("" if n == 1 else f" {n}"),
                 "--notes", "Rendered Shorts waiting for QA and upload. Built automatically."])
        r = subprocess.run(["gh", "release", "upload", tag, str(named), "--clobber"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return f"https://github.com/{repo}/releases/download/{tag}/{name}"
        if "file_count limited" not in (r.stdout + r.stderr):
            raise RuntimeError(f"gh release upload {tag} failed: {(r.stderr or r.stdout)[-800:]}")
        print(f"release {tag} is full; trying the next one")
    raise RuntimeError("all render releases are full")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--max", type=int, default=16)
    args = ap.parse_args()
    cfg = config()
    if args.ids:
        dirs = [SHORTS / i for i in args.ids]
    else:
        dirs = [d for d in short_dirs() if short_state(d) == "needs_build"]
        # Dec 4: retry Shorts that failed only on the ElevenLabs quota, newest first, now that
        # the narrator can be Kokoro. Skipped while the engine is still ElevenLabs.
        if cfg["voice"].get("engine") != "elevenlabs":
            quota = [d for d in short_dirs() if short_state(d) == "build_failed"
                     and "ElevenLabs" in str((load_json(d / "build.json") or {}).get("error", ""))]
            dirs += sorted(quota, key=lambda d: d.name, reverse=True)
    dirs = dirs[: args.max]
    revoice = []
    if not args.ids and cfg["voice"].get("engine") == "elevenlabs":
        # Passed Shorts narrated by the fallback voice while ElevenLabs was out: re-render the ones next in
        # line for upload with the main narrator. The new render replaces the old only if it passes every check.
        try:
            from upload import ready_shorts
        except Exception:  # noqa: BLE001
            ready_shorts = lambda: []  # noqa: E731
        def stale(d):
            b = load_json(d / "build.json") or {}
            old_voice = b.get("voice", "kokoro") != "elevenlabs" and b.get("built_at", "") >= "2026-12-04"
            # Dec 28: owner approved the pop v2 style; passed Shorts rendered before it are re-rendered in it
            old_style = (cfg.get("style") or {}).get("enabled") and not b.get("style")
            return old_voice or old_style
        revoice = [d for d in ready_shorts() if stale(d)][: int(cfg.get("revoice_per_run", 12))]
    print(f"{len(dirs)} to build, {len(revoice)} to re-voice")
    failures = 0
    for d in dirs:
        try:
            r = build_one(d, cfg["voice"], cfg, upload=not args.local)
            print(f"{d.name}: {r['status']} {r['duration']}s failed={r['failed_checks']}")
        except Exception as e:
            failures += 1
            spec = load_json(d / "spec.json") or {}
            save_json(d / "build.json", {"short_id": d.name, "revision": spec.get("revision", 1), "status": "error",
                                         "built_at": iso(), "error": str(e)[-1500:]})
            print(f"{d.name}: ERROR {e}")
    for d in revoice:
        if ELEVEN_OUT["out"]:
            print("ElevenLabs is out; re-voicing waits for the next run")
            break
        old = load_json(d / "build.json")
        try:
            r = build_one(d, cfg["voice"], cfg, upload=not args.local)
            if r["status"] != "ok" or r.get("voice") != "elevenlabs":
                save_json(d / "build.json", old)
                print(f"{d.name}: re-voice kept the old render ({r['status']}, {r.get('voice')})")
            else:
                print(f"{d.name}: re-voiced with the main narrator")
        except Exception as e:  # noqa: BLE001
            save_json(d / "build.json", old)
            print(f"{d.name}: re-voice failed, old render kept: {e}")
            traceback.print_exc()
    print(json.dumps({"built": len(dirs), "errors": failures}))


if __name__ == "__main__":
    main()
