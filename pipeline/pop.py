"""Pop v2 style for the renderer: cold open, smooth push-ins, impact hits, freeze-frame callouts,
sound design and the seamless loop ending.

Everything here is switched by the "style" block in config/channel.json. With "style.enabled"
false (or the block missing) build.py renders exactly as before. CCF_STYLE=on / off overrides
the switch for local tests.

Spec fields this module reads (all optional; old specs without them keep rendering):
  "hook_card": "Six words or fewer"           on-screen hook text (else derived from "hook")
  "cold_open": {"start": s, "end": e}         source seconds, 1.0 to 1.5 s, played first under the hook;
                                              optional "layout" / "crop_x"; false turns the auto pick off
  "impacts": [{"t": out_s} | {"source": src_s}, "label": "2 to 4 words", "x": 0..1, "y": 0..1, "r": 0..1]
                                              at most 4; x, y are fractions of the 9:16 output frame
"""
import hashlib
import json
import math
import os
import re
import subprocess
from pathlib import Path

import numpy as np

from common import FONTS, ROOT, run

W, H, FPS, SR = 1080, 1920, 30, 48000
FRAME_BYTES = W * H * 3

DEFAULTS = {
    "enabled": False,
    "dry_voice": True,            # no room echo on the narrator; voice chain HPF 80 Hz, +2.5 dB at 3.5 kHz, light comp
    "captions": "pop",            # "pop" = 1 to 3 words, heavy font, spoken word in accent colour; "classic" = old look
    "caption_font": "Anton",
    "caption_accent": "#FFD400",
    "caption_cap_height": 0.065,  # fraction of frame height
    "caption_outline": 7,
    "caption_center_y": 0.62,     # keep between 0.55 and 0.70 (Shorts UI sits in the bottom 25% and right 15%)
    "caption_max_words": 3,
    "caption_max_chars": 14,
    "hook_card": True,
    "hook_max_words": 6,
    "hook_secs": 2.2,
    "hook_center_y": 0.26,
    "cold_open": True,            # honour spec "cold_open"
    "auto_cold_open": True,       # pick the most active 1.2 s from the spec's shots when the spec has none
    "cold_open_secs": 1.2,
    "push_in": True,
    "push_in_min_shot": 3.5,      # seconds; shots at least this long get a slow push-in
    "push_in_to": 1.07,
    "impacts": True,
    "impact_scale": 1.15,
    "impact_ramp": 0.15,
    "impact_hold": 0.5,
    "shake_frames": 6,
    "shake_px": 8,
    "freeze_secs": 1.0,
    "sfx": True,
    "sfx_dir": "assets/sfx",
    "sfx_db": {"whoosh": -18, "impact": -6, "riser": -12},   # level relative to the -16 LUFS voice
    "music_gap_lufs": -21,        # music level in gaps; the voice ducks it to about -27 under speech
    "music_duck": {"threshold": 0.05, "ratio": 4, "attack": 15, "release": 350},
    "music_hard_end": True,
    "loudnorm": {"I": -14, "TP": -1, "LRA": 9},
    "loop_end": True,
    "loop_hold": 0.5,
}


def style(cfg):
    """Resolved style dict, or {} when the new style is off."""
    st = (cfg or {}).get("style") or {}
    env = os.environ.get("CCF_STYLE", "").lower()
    if env == "off" or (not st.get("enabled") and env != "on"):
        return {}
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in st.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    out["enabled"] = True
    return out


def clean_text(t):
    """On-screen text never carries dashes (channel rule)."""
    t = re.sub(r"\s*(?:\u2014|\u2013|--)\s*", " ", t or "")
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- hook card


def hook_text(spec, st):
    """Six words or fewer for the opening card, or None."""
    n = int(st.get("hook_max_words", 6))
    if spec.get("hook_card"):
        words = clean_text(spec["hook_card"]).split()
        return " ".join(words[:n]) if words else None
    hook = clean_text(re.sub(r"\[[^\]]*\]", " ", spec.get("hook") or ""))
    if not hook:
        return None
    if len(hook.split()) <= n:
        return hook
    # first sentence, then first clause, if short enough to stand alone
    for part in (re.split(r"(?<=[.!?])\s+", hook)[0], re.split(r"[,;:]\s+", hook)[0]):
        w = part.strip().split()
        if 2 <= len(w) <= n:
            return " ".join(w).rstrip(",;:")
    return None


# ---------------------------------------------------------------- cold open


def _gray_frames(src, a, b, fps=8, width=160, height=90):
    res = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
                          "-i", str(src), "-an", "-vf", f"fps={fps},scale={width}:{height},format=gray",
                          "-f", "rawvideo", "-"], capture_output=True)
    buf = np.frombuffer(res.stdout, dtype=np.uint8)
    n = buf.size // (width * height)
    return buf[: n * width * height].reshape(n, height, width)


def auto_cold_open(src, spec, cand, secs=1.2, fps=8):
    """The `secs` window with the most frame-to-frame motion across the shots the spec uses."""
    shots = [s for line in (spec.get("line_shots") or []) for s in line] or list(spec.get("segments") or [])
    cuts = sorted((cand or {}).get("scene_cuts") or [])
    seen, best = [], None
    win = max(int(round(secs * fps)), 2)
    for sh in shots:
        a, b = float(sh["start"]), float(sh["end"])
        if b - a < secs + 0.1 or any(abs(a - x) < 0.05 and abs(b - y) < 0.05 for x, y in seen):
            continue
        seen.append((a, b))
        fr = _gray_frames(src, a, b, fps)
        if len(fr) < win + 1:
            continue
        lay = sh.get("layout", "auto")
        if lay == "crop":
            vw = int(fr.shape[1] * 9 / 16)
            x0 = int((fr.shape[2] - vw) * float(sh.get("crop_x", 0.5)))
            fr = fr[:, :, max(x0, 0):max(x0, 0) + vw]
        f = fr.astype(np.int16)
        d = np.abs(f[1:] - f[:-1]).mean(axis=(1, 2))          # d[i]: change from sample i to i+1
        bright = fr.mean(axis=(1, 2))
        med = float(np.median(d)) if d.size else 0.0
        for i in range(0, len(d) - win + 1):
            seg = d[i:i + win]
            t0 = a + i / fps
            t1 = t0 + secs
            if t1 > b + 1e-3:
                break
            if seg.max() > max(28.0, 4 * med + 6):             # a hard cut or flash inside the window
                continue
            if any(t0 - 0.15 < c < t1 + 0.15 for c in cuts):
                continue
            if bright[i:i + win + 1].min() < 18:                 # fade or black
                continue
            score = float(seg.mean())
            if best is None or score > best[0]:
                best = (score, t0, t1, sh)
    if not best:
        return None
    _, t0, t1, sh = best
    return {"start": round(t0, 3), "end": round(t1, 3), "layout": sh.get("layout", "auto"),
            "crop_x": sh.get("crop_x", 0.5), "_score": round(best[0], 2), "_auto": True}


def resolve_cold_open(spec, cand, src, st):
    if not st.get("cold_open"):
        return None
    co = spec.get("cold_open")
    if co is False:
        return None
    if isinstance(co, dict) and "start" in co and "end" in co:
        a, b = float(co["start"]), float(co["end"])
        b = min(b, a + 2.0)
        if b - a < 0.5:
            return None
        lay = co.get("layout")
        cx = co.get("crop_x")
        if lay is None:   # borrow framing from the shot that holds it
            shots = [s for line in (spec.get("line_shots") or []) for s in line] or list(spec.get("segments") or [])
            host = next((s for s in shots if float(s["start"]) - 0.2 <= a <= float(s["end"])), shots[0] if shots else {})
            lay = host.get("layout", "auto")
            cx = host.get("crop_x", 0.5) if cx is None else cx
        return {"start": a, "end": b, "layout": lay, "crop_x": 0.5 if cx is None else cx}
    if st.get("auto_cold_open"):
        return auto_cold_open(src, spec, cand, float(st.get("cold_open_secs", 1.2)))
    return None


# ---------------------------------------------------------------- shot timing and impacts


def frame_counts(parts):
    out = []
    for p in parts:
        r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
                 "stream=nb_read_packets", "-of", "csv=p=0", p])
        out.append(int(r.stdout.strip().split(",")[0]))
    return out


def shot_ranges(shots, counts):
    """[(out_start, out_end, shot)] in seconds from the real frame counts of each cut segment."""
    out, f = [], 0
    for sh, n in zip(shots, counts):
        out.append((f / FPS, (f + n) / FPS, sh))
        f += n
    return out


def resolve_impacts(spec, ranges, total, st, co_end=0.0):
    if not st.get("impacts"):
        return []
    res = []
    for imp in (spec.get("impacts") or [])[:4]:
        t = None
        if imp.get("t") is not None:
            t = float(imp["t"])
        elif imp.get("source") is not None:
            s = float(imp["source"])
            for a, b, sh in ranges:
                if sh.get("_cold"):
                    continue
                sa = float(sh["start"])
                sp = float(sh.get("speed", 1.0))
                if sa <= s < sa + (b - a) * sp:
                    t = a + (s - sa) / sp
                    break
        if t is None or t < co_end + 0.1 or t > total - 1.0:
            print(f"impact {imp} skipped: not inside the planned footage")
            continue
        label = clean_text(imp.get("label") or "")
        r = {"t": round(t, 3), "x": min(max(float(imp.get("x", 0.5)), 0.05), 0.95),
             "y": min(max(float(imp.get("y", 0.45)), 0.08), 0.85), "r": float(imp.get("r", 0.14)),
             "label": " ".join(label.split()[:5]) or None}
        if r["label"]:
            fs = t + float(st.get("impact_ramp", 0.15))
            fe = fs + float(st.get("freeze_secs", 1.0))
            if fe > total - float(st.get("loop_hold", 0.5)) - 0.1:
                r["label"] = None
            else:
                r["freeze"] = [round(fs, 3), round(fe, 3)]
        res.append(r)
    res.sort(key=lambda r: r["t"])
    return res


# ---------------------------------------------------------------- picture pass


def _label_image(text, accent, size=124):
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), size)
    text = text.upper()
    l, t, r, b = font.getbbox(text, stroke_width=8)
    img = Image.new("RGBA", (r - l + 28, b - t + 24), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.text((14 - l, 12 - t), text, font=font, fill=accent, stroke_width=8, stroke_fill=(0, 0, 0, 255))
    return np.asarray(img)


def _paste(frame, rgba, x, y):
    h, w = rgba.shape[:2]
    x, y = int(x), int(y)
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + w, W), min(y + h, H)
    if x1 <= x0 or y1 <= y0:
        return
    src = rgba[y0 - y:y1 - y, x0 - x:x1 - x]
    a = src[..., 3:4].astype(np.uint16)
    dst = frame[y0:y1, x0:x1]
    dst[:] = ((src[..., :3].astype(np.uint16) * a + dst.astype(np.uint16) * (255 - a)) // 255).astype(np.uint8)


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


class Picture:
    """Per-frame scale/offset plan: push-ins on long shots, impact punch-ins and shake,
    freeze-frame callouts, and the loop hold at the end."""

    def __init__(self, ranges, impacts, total, st):
        self.st = st
        self.total = total
        self.n = int(round(total * FPS))
        self.ranges = ranges
        self.impacts = impacts
        self.push = []
        if st.get("push_in"):
            lim = float(st.get("push_in_min_shot", 3.5))
            to = float(st.get("push_in_to", 1.07))
            for a, b, sh in ranges:
                if b - a >= lim and not sh.get("_cold"):
                    self.push.append((a, b, to))
        self.loop_from = self.n - int(round(float(st.get("loop_hold", 0.5)) * FPS)) if st.get("loop_end") else self.n
        rng = np.random.default_rng(7)
        self.shake = []
        for imp in impacts:
            k = int(st.get("shake_frames", 6))
            px = float(st.get("shake_px", 8))
            ang = rng.uniform(0, 2 * np.pi, k)
            self.shake.append([(px * (1 - i / k) * math.cos(ang[i]), px * (1 - i / k) * math.sin(ang[i]))
                               for i in range(k)])

    def needed(self):
        return bool(self.push or self.impacts or self.loop_from < self.n)

    def transform(self, t, f):
        """(scale, cx, cy, dx, dy) for output time t / frame f."""
        s, cx, cy, dx, dy = 1.0, W / 2, H / 2, 0.0, 0.0
        for a, b, to in self.push:
            if a <= t < b:
                s *= 1 + (to - 1) * (t - a) / (b - a)
        st = self.st
        ramp, hold = float(st.get("impact_ramp", 0.15)), float(st.get("impact_hold", 0.5))
        peak = float(st.get("impact_scale", 1.15))
        for imp, sh in zip(self.impacts, self.shake):
            t0 = imp["t"]
            frz = (imp["freeze"][1] - imp["freeze"][0]) if imp.get("freeze") else 0.0
            end = t0 + ramp + frz + hold
            if t0 <= t < end + 0.12:
                if t < t0 + ramp:
                    k = (t - t0) / ramp
                    k = 1 - (1 - k) ** 3
                elif t < end:
                    k = 1.0
                else:
                    k = 1 - (t - end) / 0.12
                s *= 1 + (peak - 1) * k
                cx, cy = imp["x"] * W, imp["y"] * H
                i = f - int(round(t0 * FPS))
                if 0 <= i < len(sh):
                    dx, dy = sh[i]
        return s, cx, cy, dx, dy

    def freeze_at(self, t):
        for imp in self.impacts:
            fr = imp.get("freeze")
            if fr and fr[0] <= t < fr[1]:
                return imp
        return None


def render_video(footage, ass, fontsdir, audio, out, total, pic, accent="#FFD400"):
    """Decode the cut footage, apply the picture plan in numpy/OpenCV (sub-pixel, so push-ins stay smooth),
    and pipe frames straight into the final encode with the captions burned in."""
    import cv2
    n = pic.n
    reader = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(footage), "-an",
                               "-vf", f"fps={FPS}", "-frames:v", str(n), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                              stdout=subprocess.PIPE, bufsize=FRAME_BYTES * 2)
    writer = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                               "-i", str(audio), "-filter_complex",
                               f"[0:v]setpts=PTS-STARTPTS,subtitles='{ass}':fontsdir='{fontsdir}'[v]",
                               "-map", "[v]", "-map", "1:a", "-t", f"{total}", "-r", str(FPS),
                               "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-profile:v", "high",
                               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", str(SR),
                               "-movflags", "+faststart", str(out)], stdin=subprocess.PIPE)
    acc = hex_rgb(accent)
    labels = {}
    for imp in pic.impacts:
        if imp.get("label"):
            size = 124
            lab = _label_image(imp["label"], acc, size)
            while lab.shape[1] > W * 0.85 - 60 and size > 60:
                size -= 8
                lab = _label_image(imp["label"], acc, size)
            labels[id(imp)] = lab
    first, last, held, held_for = None, None, None, None
    try:
        for f in range(n):
            t = f / FPS
            raw = reader.stdout.read(FRAME_BYTES)
            if len(raw) == FRAME_BYTES:
                last = raw
            elif last is None:
                raise RuntimeError("footage decoded no frames")
            raw = last
            if f >= pic.loop_from and first is not None:
                writer.stdin.write(first)
                continue
            frz = pic.freeze_at(t)
            if frz is not None:
                if held_for != id(frz):   # ints: compare by value (an `is` test re-grabbed every frame)
                    held_for, held = id(frz), _apply(cv2, np.frombuffer(raw, np.uint8).reshape(H, W, 3),
                                                     pic.transform(t, f))
                img = held.copy()
                prog = min((t - frz["freeze"][0]) / 0.3, 1.0)
                prog = 1 - (1 - prog) ** 2
                c = (int(frz["x"] * W), int(frz["y"] * H))
                r = int(frz["r"] * W)
                if prog > 0.02:
                    cv2.ellipse(img, c, (r, r), -90, 0, 360 * prog, (0, 0, 0), 24, cv2.LINE_AA)
                    cv2.ellipse(img, c, (r, r), -90, 0, 360 * prog, acc, 14, cv2.LINE_AA)
                lab = labels.get(id(frz))
                if lab is not None and prog > 0.5:
                    lh, lw = lab.shape[:2]
                    lx = max(min(c[0] - lw / 2, W * 0.85 - lw), 40)
                    ly = c[1] - r - lh - 16
                    if ly < 220:
                        ly = c[1] + r + 16
                    ly = min(ly, H * 0.75 - lh)
                    _paste(img, lab, lx, ly)
                writer.stdin.write(img.tobytes())
                continue
            tr = pic.transform(t, f)
            if abs(tr[0] - 1) < 1e-4 and abs(tr[3]) < 1e-3 and abs(tr[4]) < 1e-3:
                outb = raw
            else:
                outb = _apply(cv2, np.frombuffer(raw, np.uint8).reshape(H, W, 3), tr).tobytes()
            if first is None:
                first = outb
            writer.stdin.write(outb)
        writer.stdin.close()
    finally:
        reader.stdout.close()
        reader.kill()
        reader.wait()
    if writer.wait() != 0:
        raise RuntimeError("final encode failed")


def _apply(cv2, img, tr):
    s, cx, cy, dx, dy = tr
    M = np.array([[s, 0, (1 - s) * cx + dx], [0, s, (1 - s) * cy + dy]], dtype=np.float32)
    return cv2.warpAffine(img, M, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


# ---------------------------------------------------------------- sound design


def sfx_library(st):
    d = Path(st.get("sfx_dir", "assets/sfx"))
    d = d if d.is_absolute() else ROOT / d
    d = Path(os.environ.get("CCF_SFX_DIR", d))
    lib = {}
    for kind in ("whoosh", "impact", "riser"):
        lib[kind] = sorted(list(d.glob(f"{kind}_*.mp3")) + list(d.glob(f"{kind}_*.wav")))
    return lib if any(lib.values()) else {}


_SFX_CACHE = {}


def _load(path):
    if path not in _SFX_CACHE:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-ar", str(SR), "-ac", "2",
                            "-f", "f32le", "-"], capture_output=True)
        x = np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, 2).copy()
        _SFX_CACHE[path] = x
    return _SFX_CACHE[path]


def _level_db(x):
    """Loudness stand-in: the loudest 400 ms RMS window, in dBFS."""
    m = x.mean(axis=1)
    win = int(0.4 * SR)
    if len(m) <= win:
        rms = float(np.sqrt(np.mean(m ** 2)) + 1e-9)
    else:
        c = np.concatenate([[0.0], np.cumsum(m.astype(np.float64) ** 2)])
        rms = float(np.sqrt(((c[win:] - c[:-win]) / win).max()) + 1e-9)
    return 20 * math.log10(rms)


def _env_peak(x):
    m = np.abs(x).max(axis=1)
    k = int(0.03 * SR)
    sm = np.convolve(m, np.ones(k) / k, mode="same")
    return int(sm.argmax()), m


def sfx_track(events, total, st, seed, work):
    """Write a stereo wav with the sound effects placed, or return None if there is no library.

    events: [(kind, time_s)]. whoosh peaks on the cut, riser peaks into the time, impact starts on it."""
    lib = sfx_library(st)
    if not lib or not events:
        return None
    n = int(total * SR)
    buf = np.zeros((n, 2), dtype=np.float32)
    ref = -16.0
    counters = {}
    placed = []
    for kind, t in events:
        files = lib.get(kind) or []
        if not files:
            continue
        i = counters.get(kind, 0)
        counters[kind] = i + 1
        h = int(hashlib.md5(f"{seed}{kind}".encode()).hexdigest(), 16)
        x = _load(files[(h + i) % len(files)])
        if not len(x):
            continue
        g = 10 ** ((ref + float(st["sfx_db"].get(kind, -18)) - _level_db(x)) / 20)
        pk, m = _env_peak(x)
        if kind == "whoosh":
            start = int(t * SR) - pk
        elif kind == "riser":
            start = int(t * SR) - pk
        else:
            onset = int(np.argmax(m > 0.1 * m.max()))
            start = int(t * SR) - onset
        a, b = max(start, 0), min(start + len(x), n)
        if b <= a:
            continue
        buf[a:b] += x[a - start:b - start] * g
        placed.append([kind, round(t, 2)])
    if not placed:
        return None
    # tiny fade on the last 10 ms so the hard end does not click
    k = int(0.01 * SR)
    buf[-k:] *= np.linspace(1, 0, k, dtype=np.float32)[:, None]
    import soundfile as sf
    out = Path(work) / "sfx.wav"
    sf.write(out, buf, SR)
    with open(Path(work) / "sfx.json", "w") as f:
        json.dump(placed, f)
    return out


def sfx_events(ranges, impacts, co_end):
    """Whoosh on every hard cut, a riser into the first impact (or the cold-open cut), an impact per hit."""
    cuts = [round(a, 3) for a, b, sh in ranges[1:]]
    ev = []
    riser_t = None
    if impacts and impacts[0]["t"] >= 1.5:
        riser_t = impacts[0]["t"]
    elif co_end:
        riser_t = co_end
    if riser_t:
        ev.append(("riser", riser_t))
    hits = [imp["t"] for imp in impacts]
    for c in cuts:
        if riser_t and abs(c - riser_t) < 0.3:
            continue
        if any(abs(c - h) < 0.4 for h in hits):
            continue
        ev.append(("whoosh", c))
    ev += [("impact", h) for h in hits]
    return ev


def two_pass_loudnorm(raw, final, ln):
    I, TP, LRA = ln.get("I", -14), ln.get("TP", -1), ln.get("LRA", 9)
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", raw, "-af",
             f"loudnorm=I={I}:TP={TP}:LRA={LRA}:print_format=json", "-f", "null", "-"], check=False)
    err = r.stderr or ""
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if m:
        j = json.loads(m.group(0))
        af = (f"loudnorm=I={I}:TP={TP}:LRA={LRA}:measured_I={j['input_i']}:measured_TP={j['input_tp']}:"
              f"measured_LRA={j['input_lra']}:measured_thresh={j['input_thresh']}:offset={j['target_offset']}:"
              "linear=true:print_format=summary")
    else:
        af = f"loudnorm=I={I}:TP={TP}:LRA={LRA}"
    # AAC can overshoot a few tenths of a dB; a gentle limiter keeps the encoded true peak under -1 dBTP
    af += ",alimiter=limit=0.83:attack=2:release=50:level=disabled"
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", raw, "-af", af, "-ar", SR, final])
    return m and json.loads(m.group(0))
