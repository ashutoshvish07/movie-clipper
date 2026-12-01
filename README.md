# Movie → Social Pipeline

Drop a movie, get back a folder of fully-finished episodes — each with:

- A cinematic 1280×720 thumbnail
- A 2-second intro slate (`<page name>`)
- The scene itself, watermarked, with original audio ducked to 30%
- A Hindi voiceover mixed on top (gTTS)
- Burned-in Hindi subtitles (.srt)
- A 2-second outro slate (`Follow for more | <page name>`)
- `metadata.json` (title, hook, narration, caption)
- (Optionally) auto-posted or scheduled to Facebook

Built with **Python 3.11**, **Flask**, **FFmpeg**, **faster-whisper**,
**Groq (`llama-3.3-70b-versatile`)**, **gTTS**, **PySceneDetect**.

---

## Pipeline (9 stages)

1. **Movie Input** — drag/drop, Flask UI on localhost:5000
2. **Scene Detection** — `PySceneDetect` with min/max scene length (defaults 4–10 min)
3. **Transcribe** — `faster-whisper` (small, int8/CPU) on the full audio
4. **AI Script** — Groq generates `{hook, hindi_narration, subtitle_text, chapter_title, caption}` per scene
5. **AI Voice** — gTTS converts the Hindi narration to `voiceover.mp3`
6. **Auto Assembly** — FFmpeg cuts the scene, ducks original audio to 30%, mixes voiceover, adds intro/outro slates, watermarks page name
7. **Caption Layer** — `.srt` synced to voiceover length, burned in bottom-centre
8. **Thumbnail** — Pillow processes the middle frame: dark overlay, large title, gold episode badge, page name
9. **Export & Upload** — writes structured folder + (optional) Facebook Graph API upload, scheduled 1/day

---

## Setup

### Gaming Shorts

In the studio, choose **Shorts 9:16** and **Adaptive 10–35s**. Max clips is a ceiling. The editor can return fewer clips or skip footage that has no strong moment. Enter the verified game and, for local files, the footage creator when known. The studio can use the creator returned with a YouTube source. Groq adds transcript-based editorial analysis and metadata generation.

On **Publish**, open **Review** to preview each Short and confirm the basis for footage permission. Changes to the video or its publish metadata require a fresh review. Reviewed Shorts can be queued manually or automatically, depending on the upload settings. The queue checks for matching and overlapping footage before upload.

**Publish → Insights** shows YouTube views, engagement and retention when available. With the YouTube Analytics permission, the app refreshes metrics while running and gives modest preference to lengths, layouts and moment types with better measured retention and engagement.

### 1. Install FFmpeg
- Windows: <https://www.gyan.dev/ffmpeg/builds/> → add `bin/` to PATH
- macOS: `brew install ffmpeg`
- Linux: `sudo apt install ffmpeg`

Verify:

```bash
ffmpeg -version && ffprobe -version
```

### 2. Install Python deps

Auto-installs on first `python app.py`, or manually:

```bash
pip install -r requirements.txt
```

### 3. Edit `config.json`

```jsonc
{
  "GROQ_API_KEY": "gsk_xxx...",       // https://console.groq.com/keys
  "FB_PAGE_ID": "1234567890",         // optional — your FB Page ID
  "FB_ACCESS_TOKEN": "EAAB...",       // optional — Page access token
  "page_name": "CineVerse Hindi",
  "watermark_text": "CineVerse Hindi",
  "voiceover_language": "hi",
  "original_audio_volume": 0.3,
  "min_scene_minutes": 4,
  "max_scene_minutes": 10,
  "whisper_model": "small",
  "batch_size": 3
}
```

Missing Groq key → captions fall back to a generic Hindi line.
Missing FB credentials → Facebook upload buttons are hidden.

### 4. Run

```bash
python app.py
```

Browser auto-opens at <http://localhost:5000>.

### 5. Use

1. Drop a movie.
2. Watch the 9-stage stepper light up green as each stage completes.
3. When done, you're redirected to **Results**.
4. Per-clip: preview in modal, copy caption, download, **Post to FB**.
5. Or top-right **Upload All to Facebook** — schedules 1 per day starting tomorrow at 18:00 UTC.

---

## Output structure

```
output/<movie-name>/
├── index.html                    ← cinematic static preview
├── clip_01/
│   ├── clip_01_final.mp4         ← intro + body + outro
│   ├── clip_01_raw.mp4           ← raw scene cut
│   ├── clip_01.srt               ← burned subtitle file
│   ├── voiceover.mp3             ← Hindi gTTS audio
│   ├── thumbnail.jpg             ← 1280×720 cinematic
│   └── metadata.json             ← title, hook, caption, narration, timings
├── clip_02/
│   ...
```

---

## Facebook setup (optional)

1. Go to <https://developers.facebook.com> → create a Page-linked app.
2. From Graph API Explorer, get a **Page Access Token** with the
   `pages_manage_posts`, `pages_read_engagement`, and `publish_video` scopes.
3. Convert to a long-lived token (recommended).
4. Find your Page ID at <https://www.facebook.com/yourpage/about>.
5. Paste both into `config.json`.

Scheduled posts must be **≥10 minutes** and **≤6 months** in the future — the
"Upload All" route schedules at `tomorrow 18:00 UTC` and adds one day per clip.

---

## Config reference

| Key | Default | Meaning |
| --- | --- | --- |
| `GROQ_API_KEY` | — | Groq API key for chapter scripts. |
| `FB_PAGE_ID` | — | Facebook Page ID. |
| `FB_ACCESS_TOKEN` | — | Page access token. |
| `page_name` | `CineVerse Hindi` | Used in intro slate and brand. |
| `watermark_text` | `CineVerse Hindi` | Top-left watermark text. |
| `voiceover_language` | `hi` | gTTS language code. |
| `original_audio_volume` | `0.3` | How much original audio survives (0.0–1.0). |
| `min_scene_minutes` | `4` | Minimum scene length after coalescing. |
| `max_scene_minutes` | `10` | Cap — longer scenes are split evenly. |
| `whisper_model` | `small` | `tiny` / `base` / `small` / `medium` / `large-v3`. |
| `batch_size` | `3` | CPU pacing for parallel work. |

---

## Troubleshooting

**"FFmpeg not found on PATH"** — install FFmpeg, restart terminal.

**Whisper slow** — drop `whisper_model` to `base` or `tiny`. The `small` int8 CPU model is ~1× realtime on a modern laptop.

**Hindi text in thumbnail looks wrong** — install a Hindi-capable system font (Mangal/Lohit/Noto Sans Devanagari) so Pillow can render it.

**Voiceover empty** — gTTS needs internet. Check `errors.log`.

**Scenes too long/short** — tweak `min_scene_minutes` / `max_scene_minutes` and re-run.

**Facebook upload fails** — usually token scopes. Verify with:
```bash
curl "https://graph.facebook.com/v19.0/me?access_token=YOUR_TOKEN"
```

**Errors per clip** — failures are logged to `errors.log` and the clip is skipped, not aborting the whole movie.

---

## Project structure

```
movie-clipper/
├── app.py              # Flask + SSE + FB upload routes
├── clipper.py          # full pipeline (FFmpeg + Whisper + Groq + gTTS + Pillow)
├── social.py           # Facebook Graph API uploader
├── config.json
├── requirements.txt
├── README.md
├── templates/
│   ├── index.html      # drag-drop + vertical 9-stage stepper
│   └── results.html    # episode grid + FB upload buttons
├── static/
│   ├── style.css
│   ├── app.js
│   └── results.js
├── uploads/            # last uploaded movie
└── output/             # generated episodes
```
