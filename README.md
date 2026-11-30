# Jarvis Video Engine (FREE Hindi Fact-Short renderer)

GitHub Actions par chalne wala free render engine. Aap `jobs/<id>.json` push karo → Actions video banata hai → GitHub Release `video-<id>` me `final.mp4` mil jaata hai.

Style: har sentence ke liye ek photoreal AI image (Cloudflare Flux), slow zoom/pan (Ken Burns), quick transitions, bade bold Hindi captions (current word yellow, keyword red-orange, thick black outline), pehle ~3 sec red brush strip par yellow title, whoosh SFX har cut par, halka background music voice ke neeche duck, loudness -14 LUFS. Output 1080x1920 (9:16) ya 1920x1080 (16:9), H.264 + AAC.

---

## Setup (ek baar, ~10 min)

1. **Repo banao**: GitHub par naya repo (private bhi chalega) banao, aur is folder ki saari files usme push karo (`render.py`, `requirements.txt`, `fonts/`, `sfx/`, `music/`, `.github/workflows/render.yml`, `jobs/`).
2. **Cloudflare free account**: https://dash.cloudflare.com → sign up.
   - **Account ID**: dashboard ke right side / URL me dikhta hai (32-char hex).
   - **API Token**: My Profile → API Tokens → *Create Token* → template **"Workers AI"** (ya Custom: *Account → Workers AI → Read + Edit*) → token copy karo.
3. **Repo secrets**: repo → Settings → Secrets and variables → Actions → *New repository secret*:
   - `CF_ACCOUNT_ID` = aapka account ID
   - `CF_API_TOKEN` = aapka token
4. **Workflow permission**: repo → Settings → Actions → General → *Workflow permissions* → **Read and write permissions** select karo → Save. (Release banane ke liye zaroori.)
5. Done. Ab koi bhi `jobs/<id>.json` main branch par push karo.

> Secrets na ho to bhi render fail nahi hota: image ki jagah gradient placeholder aa jaata hai.

## Job file format (`jobs/<id>.json`)

```json
{
  "id": "railway",
  "title": "45 डिग्री में भी रेल पटरी क्यों नहीं मुड़ती?",
  "format": "9:16",
  "voice": "hi-IN-MadhurNeural",
  "music": true,
  "scenes": [
    {"text": "Hindi sentence", "image_prompt": "English photoreal prompt", "highlight": "optional word"}
  ]
}
```

- `format`: `"9:16"` (Shorts/Reels, 1080x1920) ya `"16:9"` (1920x1080).
- `voice`: `"hi-IN-MadhurNeural"` (male), `"hi-IN-SwaraNeural"` (female) — free Microsoft Edge TTS, word-level caption timing ke saath. Ya `"own"`: apni recording `jobs/<id>.m4a` (ya `.mp3` / `.wav`) **usi commit me ya pehle** push karo; scene timing har scene ke text ki length ke hisaab se baant di jaati hai.
- `highlight`: us scene ka keyword (caption me red-orange dikhega).
- Optional extra (contract ke bahar, chahe to ignore karo): scene me `"image_url"` do to Flux ki jagah wahi image use hogi.
- Ek scene = ek sentence = ek image. 8–30 scenes theek hai (~1–3 min video).

## Result kaise milega

- Success: Release tag **`video-<id>`**, asset **`final.mp4`**
  `https://github.com/<user>/<repo>/releases/download/video-<id>/final.mp4`
  (API: `GET /repos/<user>/<repo>/releases/tags/video-<id>` → `assets[].browser_download_url`. Private repo me token ke saath `assets[].url` + `Accept: application/octet-stream`.)
- Failure: Release tag **`video-<id>-error`**, asset **`error.txt`** (reason ke saath).
- Same `id` dobara push karoge to purani release delete hokar nayi ban jaati hai.
- Release pehle draft banti hai, `final.mp4` upload hone ke baad hi publish hoti hai — matlab release dikhi = video ready.

## Manual run / local test

```bash
sudo apt install ffmpeg        # libass wala ffmpeg chahiye (Ubuntu/Debian ka default theek hai)
pip install -r requirements.txt
export CF_ACCOUNT_ID=... CF_API_TOKEN=...   # optional
python render.py jobs/railway.json           # -> out/railway/final.mp4
```
Actions tab → *render-video* → *Run workflow* se bhi kisi job file ka naam dekar chala sakte ho.

## Kaise kaam karta hai (short)

1. Images: Cloudflare Workers AI `@cf/black-forest-labs/flux-1-schnell` (REST, `steps: 4`, prompt + "photorealistic, cinematic, sharp, 9:16 vertical"), 3 retry, fail par placeholder. Image 9:16 na ho to blurred-fill background.
2. Voice: edge-tts (per scene, WordBoundary timings) → fail ho to gTTS → espeak-ng.
3. Captions: ASS subtitles, libass + HarfBuzz se render — isliye matra/conjunct (क्ष, त्र, र्म, ड़, ँ) sahi bante hain. Fonts: Mukta ExtraBold (captions), Noto Sans Devanagari Black (title), dono OFL (`fonts/LICENSES/`).
4. Audio: voice + synthesized ambient pad (sidechain-style ducking) + synthesized whoosh → 2-pass loudnorm -14 LUFS.
5. Video: ffmpeg zoompan (2x supersampled stills, no jitter) + xfade transitions + banner overlay + ass → H.264 CRF 21, AAC 192k, faststart.

## Limits

- Cloudflare free tier: roz 10,000 "neurons" free; Flux schnell ek image ≈ kuch dozen neurons, to roz ~100-200 images tak aaram se (exact pricing Cloudflare dashboard me check karo).
- GitHub Actions: public repo free unlimited; private repo me 2,000 min/month free. 1 min video ≈ 1.5–3 min runner time.
- Release asset max 2 GB (hamari video ~25–60 MB).
- edge-tts unofficial free service hai; kabhi rate-limit ho to gTTS fallback chalta hai (tab word-highlight timing estimate hoti hai).
- `sfx/` aur `music/` files code se synthesize hui hain (koi license issue nahi). Delete kar doge to `render.py` dobara bana dega.
