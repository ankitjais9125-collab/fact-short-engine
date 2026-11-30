#!/usr/bin/env python3
"""
Jarvis Video Engine - FREE Hindi "fact short" renderer (GitHub Actions friendly).

Usage:
    python render.py jobs/<id>.json [--out out/<id>]

Writes <out>/final.mp4 on success, <out>/error.txt on failure (exit code 1).

Job JSON contract:
{"id":"str","title":"Devanagari title","format":"9:16"|"16:9",
 "voice":"hi-IN-MadhurNeural"|"hi-IN-SwaraNeural"|"own","music":true,
 "scenes":[{"text":"Hindi sentence","image_prompt":"English photoreal prompt","highlight":"optional word"}]}
Optional user voice next to the job: jobs/<id>.m4a | .mp3 | .wav (used when voice == "own").
Optional, non-contract extra per scene: "image_url" (use this image instead of generating one).
"""
import argparse
import asyncio
import base64
import concurrent.futures as cf
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import wave
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
FONTS = ROOT / "fonts"
SFX = ROOT / "sfx"
MUSIC = ROOT / "music"

FPS = 30
SR = 48000
XFADE = 0.30          # transition length (s)
SCENE_GAP = 0.15      # silence after each TTS sentence (s)
SS = 2                # supersampling of stills for jitter-free Ken Burns
TTS_RATE = os.environ.get("TTS_RATE", "+8%")
CAP_FONT = "Mukta ExtraBold"
TITLE_FONT = "Noto Sans Devanagari Black"
CF_MODEL = "@cf/black-forest-labs/flux-1-schnell"

T0 = time.time()


def log(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def run(cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(map(str, cmd))[:400]}\n{p.stderr[-3000:]}")
    return p


def probe_duration(path):
    p = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(p.stdout.strip())


def decode_audio(path, channels=1):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", str(channels),
                        "-ar", str(SR), "-"], capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"decode failed {path}: {p.stderr.decode()[-1500:]}")
    a = np.frombuffer(p.stdout, dtype=np.float32)
    return a.reshape(-1, channels) if channels > 1 else a


def write_wav(path, arr):
    arr = np.asarray(arr, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    pcm = (np.clip(arr, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(pcm.shape[1])
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


# --------------------------------------------------------------------------- assets (synthesized, license-free)

def synth_whoosh(path, dur=0.65, seed=7):
    rng = np.random.default_rng(seed)
    n = int(dur * SR)
    t = np.arange(n) / SR
    noise = rng.standard_normal(n).astype(np.float64)
    # cutoff sweeps up then down; Chamberlin state-variable band-pass, per-sample coefficients
    p = t / dur
    fc = 250 + 3800 * np.sin(np.pi * np.clip(p * 1.1, 0, 1)) ** 2
    f = 2 * np.sin(np.pi * fc / SR)
    q = 0.55
    low = band = 0.0
    out = np.empty(n)
    for i in range(n):
        high = noise[i] - low - q * band
        band += f[i] * high
        low += f[i] * band
        out[i] = band
    env = np.sin(np.pi * np.clip(p, 0, 1)) ** 1.6 * np.exp(-1.2 * p)
    out = out * env
    out /= np.max(np.abs(out)) + 1e-9
    pan = np.clip(p, 0, 1)
    st = np.stack([out * np.cos(pan * np.pi / 2), out * np.sin(pan * np.pi / 2)], 1) * 0.9
    write_wav(path, st)


def synth_pad(path, seconds=32):
    # Am - F - C - G, 8 s each, soft detuned sines with slow swell; loops seamlessly.
    chords = [[220.00, 261.63, 329.63, 110.00], [174.61, 220.00, 261.63, 87.31],
              [196.00, 261.63, 329.63, 130.81], [196.00, 246.94, 293.66, 98.00]]
    n = int(seconds * SR)
    t = np.arange(n) / SR
    seg = seconds / len(chords)
    out = np.zeros((n, 2))
    for ci, ch in enumerate(chords):
        # raised-cosine window centered on the chord, wraps around for a seamless loop
        center = (ci + 0.5) * seg
        d = (t - center + seconds / 2) % seconds - seconds / 2
        w = np.where(np.abs(d) < seg, 0.5 * (1 + np.cos(np.pi * d / seg)), 0.0)
        for k, fr in enumerate(ch):
            for det, side in ((-0.6, 0), (0.6, 1)):
                ph = 2 * np.pi * (fr + det) * t
                tone = np.sin(ph) + 0.25 * np.sin(2 * ph) + 0.08 * np.sin(3 * ph)
                out[:, side] += w * tone * (0.6 if k == 3 else 0.35)
    trem = 0.85 + 0.15 * np.sin(2 * np.pi * t / 8.0)
    out *= trem[:, None]
    # gentle low-pass (one-pole) to soften
    a = 0.12
    for s in range(2):
        y = np.empty(n); acc = 0.0
        x = out[:, s]
        for i in range(n):
            acc += a * (x[i] - acc); y[i] = acc
        out[:, s] = y
    out /= np.max(np.abs(out)) + 1e-9
    tmp = path.with_suffix(".wav")
    write_wav(tmp, out * 0.7)
    run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp), "-c:a", "libmp3lame", "-b:a", "128k", str(path)])
    tmp.unlink()


def ensure_assets():
    SFX.mkdir(exist_ok=True); MUSIC.mkdir(exist_ok=True)
    wh = SFX / "whoosh.wav"
    pad = MUSIC / "ambient_pad.mp3"
    if not wh.exists():
        log("synthesizing whoosh"); synth_whoosh(wh)
    if not pad.exists():
        log("synthesizing music pad"); synth_pad(pad)
    return wh, pad


# --------------------------------------------------------------------------- voice

PUNCT_RE = re.compile(r"[।॥,\.!\?;:\"“”'‘’\(\)\[\]{}…–—]+")


def clean_word(w):
    w = w.replace("{", "").replace("}", "").replace("\\", "")
    w = PUNCT_RE.sub("", w).strip().strip("-")   # keep inner hyphens: दाएँ-बाएँ
    return w or None


def proportional_words(text, start, dur):
    toks = [t for t in text.split() if clean_word(t)]
    if not toks:
        return []
    weights = [len(clean_word(t)) + 1 for t in toks]
    tot = sum(weights)
    words, t = [], start
    for tok, wgt in zip(toks, weights):
        d = dur * wgt / tot
        words.append({"start": t, "end": t + d, "text": clean_word(tok)})
        t += d
    return words


async def _edge_one(text, voice, out):
    import edge_tts
    words = []
    com = edge_tts.Communicate(text, voice, rate=TTS_RATE, boundary="WordBoundary")
    with open(out, "wb") as f:
        async for ch in com.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                s = ch["offset"] / 1e7
                words.append({"start": s, "end": s + ch["duration"] / 1e7, "text": ch["text"]})
    if os.path.getsize(out) < 500:
        raise RuntimeError("edge-tts returned no audio")
    return words


def tts_scene(text, voice, out, idx):
    """Returns (audio_path, words-with-relative-times or None)."""
    last = None
    for attempt in range(4):
        try:
            words = asyncio.run(_edge_one(text, voice, out))
            return out, words
        except Exception as e:  # network / rate limit
            last = e
            log(f"edge-tts scene {idx} attempt {attempt + 1} failed: {e}")
            time.sleep(2 + attempt * 3)
    # fallback 1: gTTS (free, Google Translate voice)
    try:
        from gtts import gTTS
        gTTS(text=text, lang="hi").save(str(out))
        log(f"scene {idx}: used gTTS fallback")
        return out, None
    except Exception as e:
        log(f"gTTS fallback failed: {e}")
    # fallback 2: espeak-ng (robotic, offline)
    if shutil.which("espeak-ng"):
        wav = Path(str(out) + ".wav")
        run(["espeak-ng", "-v", "hi", "-s", "150", "-w", str(wav), text])
        log(f"scene {idx}: used espeak-ng fallback")
        return wav, None
    raise RuntimeError(f"All TTS engines failed for scene {idx}: {last}")


# --------------------------------------------------------------------------- images

def cf_generate(prompt, out):
    acc = os.environ.get("CF_ACCOUNT_ID", "").strip()
    tok = os.environ.get("CF_API_TOKEN", "").strip()
    if not acc or not tok:
        raise RuntimeError("CF_ACCOUNT_ID / CF_API_TOKEN not set")
    url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/{CF_MODEL}"
    last = None
    for attempt in range(3):
        try:
            r = requests.post(url, headers={"Authorization": f"Bearer {tok}"},
                              json={"prompt": prompt[:2000], "steps": 4,
                                    "seed": random.randint(1, 2**31 - 1)}, timeout=90)
            ct = r.headers.get("content-type", "")
            if r.status_code == 200 and ct.startswith("image/"):
                data = r.content
            else:
                j = r.json()
                if not j.get("success", r.status_code == 200) or "result" not in j:
                    raise RuntimeError(f"HTTP {r.status_code}: {str(j.get('errors') or j)[:300]}")
                data = base64.b64decode(j["result"]["image"])
            Image.open(io.BytesIO(data)).verify()
            out.write_bytes(data)
            return out
        except Exception as e:
            last = e
            log(f"  flux attempt {attempt + 1} failed: {e}")
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"flux failed: {last}")


def download_image(url, out):
    r = requests.get(url, timeout=60, headers={"User-Agent": "jarvis-video-engine/1.0 (render bot)"})
    r.raise_for_status()
    Image.open(io.BytesIO(r.content)).verify()
    out.write_bytes(r.content)
    return out


def placeholder(prompt, out, W, H, idx):
    rnd = random.Random(idx * 97 + 3)
    c1 = np.array([rnd.randint(10, 60), rnd.randint(20, 70), rnd.randint(60, 120)], float)
    c2 = np.array([rnd.randint(120, 200), rnd.randint(40, 90), rnd.randint(20, 70)], float)
    y = np.linspace(0, 1, H)[:, None, None]
    x = np.linspace(0, 1, W)[None, :, None]
    g = (c1 * (1 - (0.7 * y + 0.3 * x)) + c2 * (0.7 * y + 0.3 * x)).astype(np.uint8)
    img = Image.fromarray(np.broadcast_to(g, (H, W, 3)).copy())
    d = ImageDraw.Draw(img)
    try:
        f = ImageFont.load_default(size=max(28, min(W, H) // 24))
    except TypeError:
        f = ImageFont.load_default()
    words, lines, cur = prompt.split(), [], ""
    for w in words[:40]:
        if len(cur) + len(w) > 26:
            lines.append(cur); cur = w
        else:
            cur = (cur + " " + w).strip()
    lines.append(cur)
    y0 = H // 5
    for ln in lines[:8]:
        d.text((W // 2, y0), ln, font=f, fill=(255, 255, 255, 200), anchor="mm")
        y0 += int(min(W, H) / 17)
    img.save(out, quality=92)
    return out


def get_image(scene, idx, work, W, H, fmt):
    raw = work / f"raw_{idx:02d}.jpg"
    suffix = "photorealistic, cinematic, sharp, " + ("9:16 vertical" if fmt == "9:16" else "16:9 horizontal")
    prompt = f"{scene.get('image_prompt') or scene.get('text', '')}, {suffix}"
    try:
        if scene.get("image_url"):
            return download_image(scene["image_url"], raw), "url"
        return cf_generate(prompt, raw), "flux"
    except Exception as e:
        log(f"scene {idx}: image fallback to placeholder ({e})")
        return placeholder(scene.get("image_prompt") or "", raw, W, H, idx), "placeholder"


def compose_still(src, out, W, H):
    """Cover the WxH frame; if aspect differs, blurred-fill background + contained foreground."""
    im = Image.open(src).convert("RGB")
    iw, ih = im.size
    ta, ia = W / H, iw / ih
    if abs(ia - ta) / ta < 0.04:
        im = im.resize((W, H), Image.LANCZOS)
    else:
        s = max(W / iw, H / ih)
        bg = im.resize((math.ceil(iw * s), math.ceil(ih * s)), Image.BILINEAR)
        bx, by = (bg.width - W) // 2, (bg.height - H) // 2
        bg = bg.crop((bx, by, bx + W, by + H))
        small = bg.resize((W // 8, H // 8), Image.BILINEAR).filter(ImageFilter.GaussianBlur(6))
        bg = small.resize((W, H), Image.BILINEAR)
        bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.35)
        s2 = min(W / iw, H / ih)
        fg = im.resize((round(iw * s2), round(ih * s2)), Image.LANCZOS)
        bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
        im = bg
    im.save(out, quality=90)
    return out


# --------------------------------------------------------------------------- title banner (red brush strip)

def make_brush_strip(out, w, h, seed=11):
    """Red paint-brush strip built from many overlapping 'bristle' strokes (no text, text is drawn by libass)."""
    S = 2
    W2, H2 = w * S, h * S
    rng = random.Random(seed)
    mask = Image.new("L", (W2, H2), 0)
    md = ImageDraw.Draw(mask)
    pad_y = int(H2 * 0.10)
    nb = 46
    for i in range(nb):
        y = pad_y + (H2 - 2 * pad_y) * (i + rng.random() * 0.6) / nb
        th = rng.randint(int(H2 * 0.05), int(H2 * 0.11))
        x0 = rng.randint(int(W2 * 0.005), int(W2 * 0.07))
        x1 = W2 - rng.randint(int(W2 * 0.005), int(W2 * 0.07))
        wob = rng.uniform(-H2 * 0.02, H2 * 0.02)
        md.line([(x0, y), (W2 // 2, y + wob), (x1, y + rng.uniform(-H2 * 0.03, H2 * 0.03))], fill=255, width=th)
        # dry-brush flecks at the ends
        for _ in range(3):
            fx = rng.choice([rng.randint(0, int(W2 * 0.09)), W2 - rng.randint(0, int(W2 * 0.09))])
            md.line([(fx, y), (fx + rng.randint(-60, 60), y + rng.randint(-4, 4))], fill=255, width=max(2, th // 3))
    mask = mask.filter(ImageFilter.GaussianBlur(3)).point(lambda v: 255 if v > 110 else 0)
    color = Image.new("RGBA", (W2, H2), (205, 18, 28, 255))
    cd = ImageDraw.Draw(color)
    for _ in range(90):  # streak texture
        y = rng.randint(0, H2)
        shade = rng.choice([(168, 8, 16, 255), (232, 42, 42, 255), (186, 12, 20, 255), (214, 28, 34, 255)])
        cd.line([(0, y), (W2, y + rng.randint(-8, 8))], fill=shade, width=rng.randint(2, 9))
    color.putalpha(mask)
    color = color.rotate(-1.2, resample=Image.BICUBIC, expand=False)
    shadow = Image.new("RGBA", color.size, (0, 0, 0, 0))
    shadow.putalpha(color.split()[3].point(lambda v: int(v * 0.55)))
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    base = Image.new("RGBA", color.size, (0, 0, 0, 0))
    base.alpha_composite(shadow, (10, 12))
    base.alpha_composite(color)
    base.resize((w, h), Image.LANCZOS).save(out)
    return out


def text_width(text, size, font_file):
    try:
        f = ImageFont.truetype(str(font_file), size)
        asc, desc = f.getmetrics()
        # libass maps "font size" to ascent+descent, not to the em square -> scale accordingly
        return f.getlength(text) * size / (asc + desc)
    except Exception:
        return len(text) * size * 0.5


def split_title(title, max_chars=16):
    words = title.split()
    if len(title) <= max_chars or len(words) < 2:
        return [title]
    best, bi = None, 1
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        sc = max(len(a), len(b))
        if best is None or sc < best:
            best, bi = sc, i
    return [" ".join(words[:bi]), " ".join(words[bi:])]


# --------------------------------------------------------------------------- captions (ASS / libass, HarfBuzz shaping)

def ass_time(t):
    t = max(0, t)
    h = int(t // 3600); m = int(t % 3600 // 60); s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def chunk_words(words, max_words=3, max_chars=18):
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or sum(len(x["text"]) + 1 for x in cur) + len(w["text"]) > max_chars):
            chunks.append(cur); cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(path, W, H, title, scenes_words, scene_bounds, highlights):
    k = min(W, H) / 1080.0
    vertical = H > W
    cap_size = int(round((140 if vertical else 104) * k))
    cap_y = int(H * (0.665 if vertical else 0.80))
    title_lines = split_title(title, 14 if vertical else 34) if title else [""]
    t_max = int((150 if vertical else 120) * k)
    t_size = t_max
    tf = FONTS / "NotoSansDevanagari-Black.ttf"
    limit = W * (0.82 if vertical else 0.56)
    widest = max(text_width(l, 100, tf) for l in title_lines) or 1
    t_size = max(int(60 * k), min(t_max, int(100 * limit / widest)))
    t_y = int(H * (0.175 if vertical else 0.16))
    hdr = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{CAP_FONT},{cap_size},&H00FFFFFF,&H000000FF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,{max(4, int(10 * k))},{max(2, int(5 * k))},5,{int(60 * k)},{int(60 * k)},0,1
Style: Title,{TITLE_FONT},{t_size},&H0000E6FF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,{max(4, int(9 * k))},{max(2, int(4 * k))},5,{int(40 * k)},{int(40 * k)},0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    # title banner text, first ~3 s
    ttxt = r"\N".join(l.replace("{", "").replace("}", "") for l in title_lines)
    ev.append(f"Dialogue: 5,{ass_time(0.05)},{ass_time(3.1)},Title,,0,0,0,,"
              f"{{\\an5\\pos({W // 2},{t_y})\\fad(120,250)\\fscx70\\fscy70\\t(0,180,\\fscx106\\fscy106)\\t(180,280,\\fscx100\\fscy100)}}{ttxt}")
    YEL, WHT, HLC = "&H00E6FF&", "&HFFFFFF&", "&H3D5AFF&"   # yellow, white, keyword red-orange
    for si, words in enumerate(scenes_words):
        if not words:
            continue
        s_start, s_end = scene_bounds[si]
        hl = set(clean_word(h) for h in (highlights[si] or "").split() if clean_word(h))
        chunks = chunk_words(words)
        for ci, ch in enumerate(chunks):
            nxt_start = chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else s_end
            for wi, w in enumerate(ch):
                st = w["start"] if wi else (ch[0]["start"] if ci else max(s_start, ch[0]["start"] - 0.05))
                if wi + 1 < len(ch):
                    en = ch[wi + 1]["start"]
                else:
                    en = nxt_start if nxt_start - w["end"] < 0.8 else w["end"] + 0.5
                if en - st < 0.04:
                    en = st + 0.04
                parts = []
                for wj, x in enumerate(ch):
                    base = HLC if x["text"] in hl else WHT
                    if wj == wi:
                        parts.append(f"{{\\c{YEL}\\fscx110\\fscy110}}{x['text']}{{\\c{base}\\fscx100\\fscy100}}")
                    else:
                        parts.append(f"{{\\c{base}}}{x['text']}")
                pop = r"\fscx82\fscy82\t(0,90,\fscx100\fscy100)" if wi == 0 else ""
                ev.append(f"Dialogue: 1,{ass_time(st)},{ass_time(en)},Cap,,0,0,0,,{{\\an5\\pos({W // 2},{cap_y}){pop}}}" + " ".join(parts))
    Path(path).write_text(hdr + "\n".join(ev) + "\n", encoding="utf-8")
    return title_lines, t_size, t_y


# --------------------------------------------------------------------------- audio mix

def mix_audio(out, total, voice_tracks, cut_times, music_on, whoosh_path, pad_path):
    n = int(math.ceil(total * SR))
    voice = np.zeros(n, np.float32)
    for start, arr in voice_tracks:
        i0 = int(start * SR)
        seg = arr[: max(0, n - i0)]
        voice[i0:i0 + len(seg)] += seg
    # normalize voice to ~ -18 dBFS RMS (speech parts)
    act = np.abs(voice) > 0.01
    rms = np.sqrt(np.mean(voice[act] ** 2)) if act.any() else 0.1
    voice *= 0.125 / (rms + 1e-9)
    mixL = voice.copy(); mixR = voice.copy()
    if music_on:
        pad = decode_audio(pad_path, 2)
        reps = int(math.ceil(n / len(pad)))
        music = np.tile(pad, (reps, 1))[:n]
        music /= (np.sqrt(np.mean(music ** 2)) + 1e-9)
        # sidechain-style ducking envelope from voice
        win = int(0.05 * SR)
        e = np.sqrt(np.convolve(voice ** 2, np.ones(win) / win, mode="same"))
        gate = (e > 0.02).astype(np.float32)
        # attack 60 ms / release 400 ms smoothing (block-wise for speed)
        blk = 240
        g = gate[: len(gate) // blk * blk].reshape(-1, blk).max(1)
        sm = np.empty_like(g); acc = 0.0
        a_up, a_dn = 1 - math.exp(-blk / (0.06 * SR)), 1 - math.exp(-blk / (0.4 * SR))
        for i, v in enumerate(g):
            acc += (a_up if v > acc else a_dn) * (v - acc); sm[i] = acc
        sm = np.repeat(sm, blk)
        sm = np.pad(sm, (0, n - len(sm)), mode="edge")
        un, du = 10 ** (-24 / 20), 10 ** (-34 / 20)    # music RMS relative to full-scale
        mg = un + (du - un) * sm
        fade = np.ones(n); fl = int(1.5 * SR)
        fade[-fl:] = np.linspace(1, 0, fl)
        fade[:int(0.5 * SR)] = np.linspace(0, 1, int(0.5 * SR))
        mixL += music[:, 0] * mg * fade; mixR += music[:, 1] * mg * fade
    wh = decode_audio(whoosh_path, 2) * 0.22
    for t in cut_times:
        i0 = max(0, int(t * SR))
        seg = wh[: max(0, n - i0)]
        mixL[i0:i0 + len(seg)] += seg[:, 0]; mixR[i0:i0 + len(seg)] += seg[:, 1]
    raw = out.with_name("mix_raw.wav")
    st = np.stack([mixL, mixR], 1)
    st /= max(1.0, np.max(np.abs(st)) / 0.95)
    write_wav(raw, st)
    # two-pass loudnorm to -14 LUFS
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(raw), "-af",
                        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr, re.S)
    if m:
        j = json.loads(m.group(0))
        af = (f"loudnorm=I=-14:TP=-1.5:LRA=11:measured_I={j['input_i']}:measured_TP={j['input_tp']}:"
              f"measured_LRA={j['input_lra']}:measured_thresh={j['input_thresh']}:offset={j['target_offset']}:linear=true")
    else:
        af = "loudnorm=I=-14:TP=-1.5:LRA=11"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-af", af, "-ar", str(SR), str(out)])
    return out


# --------------------------------------------------------------------------- main render

KB_MOVES = ["zin", "pan_r", "zout", "pan_up", "zin_tl", "pan_l", "zin_br", "pan_down"]
TRANSITIONS = ["slideleft", "smoothup", "fade", "slideup", "circleopen", "smoothleft", "fadeblack", "wipeleft", "zoomin"]


def kb_filter(move, N, W, H):
    p = f"(on/{max(1, N - 1)})"
    cx, cy = "(iw/2-(iw/zoom/2))", "(ih/2-(ih/zoom/2))"
    if move == "zin":
        z, x, y = f"1.0+0.16*{p}", cx, cy
    elif move == "zout":
        z, x, y = f"1.16-0.16*{p}", cx, cy
    elif move == "pan_r":
        z, x, y = "1.14", f"(iw-iw/zoom)*{p}", cy
    elif move == "pan_l":
        z, x, y = "1.14", f"(iw-iw/zoom)*(1-{p})", cy
    elif move == "pan_up":
        z, x, y = "1.14", cx, f"(ih-ih/zoom)*(1-{p})"
    elif move == "pan_down":
        z, x, y = "1.14", cx, f"(ih-ih/zoom)*{p}"
    elif move == "zin_tl":
        z, x, y = f"1.02+0.16*{p}", f"(iw-iw/zoom)*0.3", f"(ih-ih/zoom)*0.3"
    else:  # zin_br
        z, x, y = f"1.02+0.16*{p}", f"(iw-iw/zoom)*0.7", f"(ih-ih/zoom)*0.7"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d={N}:s={W}x{H}:fps={FPS}"


def render(job_path, out_dir):
    job_path = Path(job_path)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    jid = str(job.get("id") or job_path.stem)
    fmt = job.get("format", "9:16")
    W, H = (1080, 1920) if fmt != "16:9" else (1920, 1080)
    scenes = [s for s in job.get("scenes", []) if (s.get("text") or "").strip()]
    if not scenes:
        raise ValueError("job has no scenes with text")
    voice = job.get("voice", "hi-IN-MadhurNeural")
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "work"; work.mkdir(exist_ok=True)
    log(f"job {jid}: {len(scenes)} scenes, {fmt}, voice={voice}")
    whoosh, pad = ensure_assets()

    # ---- images (parallel) + voice (parallel)
    with cf.ThreadPoolExecutor(3) as ex:
        img_futs = [ex.submit(get_image, s, i, work, W, H, fmt) for i, s in enumerate(scenes)]
        own_audio = None
        if voice == "own":
            for ext in (".m4a", ".mp3", ".wav", ".aac", ".ogg"):
                cand = job_path.with_suffix(ext)
                if cand.exists():
                    own_audio = cand; break
            if not own_audio:
                raise FileNotFoundError(f"voice=own but no jobs/{job_path.stem}.m4a/.mp3/.wav found")
        else:
            with cf.ThreadPoolExecutor(3) as tex:
                tts_futs = [tex.submit(tts_scene, s["text"], voice, work / f"voice_{i:02d}.mp3", i)
                            for i, s in enumerate(scenes)]
                tts_res = [f.result() for f in tts_futs]
        imgs = [f.result() for f in img_futs]
    log("images:", ", ".join(k for _, k in imgs))

    # ---- timings
    voice_tracks, scene_words, durs = [], [], []
    if own_audio:
        a = decode_audio(own_audio)
        adur = len(a) / SR
        lens = [max(1, len(re.sub(r"\s+", "", s["text"]))) for s in scenes]
        tot = sum(lens)
        durs = [adur * l / tot for l in lens]
        durs[-1] += 0.6
        voice_tracks.append((0.0, a))
        t = 0.0
        for s, d in zip(scenes, durs):
            scene_words.append(proportional_words(s["text"], t, d if s is not scenes[-1] else d - 0.6))
            t += d
    else:
        t = 0.0
        for i, (s, (apath, words)) in enumerate(zip(scenes, tts_res)):
            a = decode_audio(apath)
            ad = len(a) / SR
            d = max(1.4, ad + SCENE_GAP)
            if i == len(scenes) - 1:
                d += 0.6
            voice_tracks.append((t, a))
            if words:
                ws = [{"start": t + w["start"], "end": t + w["end"], "text": clean_word(w["text"])}
                      for w in words if clean_word(w["text"])]
            else:
                ws = proportional_words(s["text"], t + 0.05, ad - 0.1)
            scene_words.append(ws)
            durs.append(d)
            t += d
    starts = list(np.cumsum([0] + durs[:-1]))
    total = float(sum(durs))
    bounds = [(st, st + d) for st, d in zip(starts, durs)]
    log(f"total duration {total:.2f}s")

    # ---- stills
    stills = []
    with cf.ThreadPoolExecutor(2) as ex:
        futs = [ex.submit(compose_still, p, work / f"still_{i:02d}.jpg", W * SS, H * SS) for i, (p, _) in enumerate(imgs)]
        stills = [f.result() for f in futs]

    # ---- captions + banner
    ass = work / "subs.ass"
    title = (job.get("title") or "").strip()
    title_lines, t_size, t_y = build_ass(ass, W, H, title, scene_words, bounds, [s.get("highlight") for s in scenes])
    have_title = bool(title)
    if have_title:
        line_h = int(t_size * 1.08)
        bh = line_h * len(title_lines) + int(t_size * 0.75)
        bw = int(W * (0.94 if H > W else 0.62))
        banner = make_brush_strip(work / "banner.png", bw, bh)

    # ---- audio
    cut_times = [max(0, st - 0.12) for st in starts[1:]] + ([0.0] if have_title else [])
    mix = mix_audio(work / "mix.wav", total, voice_tracks, cut_times, bool(job.get("music", True)), whoosh, pad)
    log("audio mixed")

    # ---- video graph
    cmd = ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-stats"]
    fc = []
    n = len(stills)
    for i, sp in enumerate(stills):
        L = durs[i] + (XFADE if i < n - 1 else 0)
        N = int(round(L * FPS))
        cmd += ["-i", str(sp)]
        fc.append(f"[{i}:v]{kb_filter(KB_MOVES[i % len(KB_MOVES)], N, W, H)},setsar=1,format=yuv420p,settb=AVTB[v{i}]")
    prev = "v0"
    for i in range(1, n):
        off = starts[i]
        tr = TRANSITIONS[(i - 1) % len(TRANSITIONS)]
        fc.append(f"[{prev}][v{i}]xfade=transition={tr}:duration={XFADE}:offset={off:.3f}[x{i}]")
        prev = f"x{i}"
    idx = n
    if have_title:
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", "3.3", "-i", str(banner)]
        by = t_y - bh // 2
        fc.append(f"[{idx}:v]format=rgba,fade=in:st=0:d=0.18:alpha=1,fade=out:st=2.95:d=0.3:alpha=1[bn]")
        fc.append(f"[{prev}][bn]overlay=x=(W-w)/2:y={by}:eof_action=pass[ov]")
        prev = "ov"; idx += 1
    fontsdir = str(FONTS).replace("\\", "/").replace(":", "\\:")
    assp = str(ass).replace("\\", "/").replace(":", "\\:")
    fc.append(f"[{prev}]ass=filename='{assp}':fontsdir='{fontsdir}',format=yuv420p[vout]")
    cmd += ["-i", str(mix)]
    a_idx = idx
    final = out_dir / "final.mp4"
    tmp_final = Path(tempfile.mkdtemp(prefix="jve_")) / "final.mp4"   # local disk: +faststart rewrite is safe
    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", f"{a_idx}:a",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-t", f"{total:.3f}", "-movflags", "+faststart", str(tmp_final)]
    (work / "ffmpeg_cmd.txt").write_text(" ".join(cmd))
    log("encoding video ...")
    t_enc = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"final ffmpeg failed:\n{p.stderr[-4000:]}")
    shutil.move(str(tmp_final), str(final))
    vdur = probe_duration(final)
    if vdur < total * 0.98:
        raise RuntimeError(f"output too short: {vdur:.2f}s vs expected {total:.2f}s")
    el = time.time() - T0
    log(f"DONE {final} duration={vdur:.2f}s encode={time.time() - t_enc:.1f}s total={el:.1f}s "
        f"({el / vdur:.2f} s render per s video)")
    (out_dir / "render_info.json").write_text(json.dumps({
        "id": jid, "duration": vdur, "render_seconds": round(el, 1), "images": [k for _, k in imgs],
        "format": fmt, "voice": voice}, ensure_ascii=False, indent=1))
    if not os.environ.get("KEEP_WORK"):
        shutil.rmtree(work, ignore_errors=True)
    return final


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    jid = Path(a.job).stem
    out = Path(a.out or f"out/{jid}")
    out.mkdir(parents=True, exist_ok=True)
    try:
        render(a.job, out)
    except Exception as e:
        msg = f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}"
        (out / "error.txt").write_text(msg, encoding="utf-8")
        print(msg, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
