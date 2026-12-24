#!/usr/bin/env python3
"""
MIM News autopost: Facebook page -> website.  (v2, 2026-12-23: self-healing catch-up, nothing is skipped for age or kind)

  check mode (--check)  : cheap. Asks Facebook for the list of posts (ids + times only), asks the website which of them it does not have yet,
                          prints work=true/false.
  run mode              : for every post the website does not have yet (newest first, at most MAX_PER_RUN, within RUN_BUDGET_MIN minutes):
                          video -> download -> audio -> transcript (faster-whisper) -> cover frame
                          text/photo/album -> caption (+ cover photo, + gallery of the other album photos)
                          -> Gemini (free tier) writes a Pinglish news item from ONLY those facts
                          -> POST to the website's /mim/v1/autopost/publish (with the true Facebook date)

Catch-up rule (the point of v2): a Facebook post is "done" only when the website HAS it. There is no age limit, no "ignore" for age and no
skip for kind (campaign, "not news", short, picture only, album, long video). Whatever the website does not have is made, oldest outage or not.
How far it looks back: normal runs walk the page feed from the newest post down until they reach a full page (100 posts) the website already has
and that is older than 3 days; so an outage of any length is caught up by itself. A full walk back to CATCHUP_FROM is done once a day (03:xx UTC),
whenever the website still reports a backlog, and when SWEEP=1, so even a hole in the middle gets filled.

Environment (GitHub Secrets / variables):
  FB_PAGE_ID, FB_PAGE_TOKEN   Facebook page id + page access token (required)
  MIM_KEY                     shared key for the website endpoint (required)
  MIM_URL                     default https://mimnews.com
  GEMINI_API_KEY              optional; without it items are saved as DRAFT with the raw caption/transcript
  GEMINI_MODEL                optional; default tries gemini-flash-lite-latest, gemini-flash-latest, gemini-3.5-flash-lite, gemini-3.5-flash
  WHISPER_MODEL               default small      WHISPER_LANG  optional (e.g. ur); empty = auto-detect
  CATCHUP_FROM                default 2026-10-01T00:00:00+0000   the oldest Facebook post that must be on the website
  MAX_PER_RUN                 default 40   (the time budget below normally stops a run first)
  MAX_VIDEO_MIN               default 15   longer videos: no transcript (caption only), still published
  RUN_BUDGET_MIN              default 30   no NEW post is started after this many minutes
  DRY_RUN=1                   print what would happen, publish nothing, mark nothing
  SWEEP=1                     walk the whole feed back to CATCHUP_FROM in this run
Never prints tokens or keys.
"""
import base64, json, os, re, subprocess, sys, tempfile, time
from datetime import datetime, timezone, timedelta
import requests

GRAPH = os.environ.get("GRAPH_BASE") or "https://graph.facebook.com/v21.0"
CATS = ["pakistan", "crime-report", "international", "education", "breaking-news", "blog"]

def env(k, d=""):
    v = os.environ.get(k)
    return v if v not in (None, "") else d

FB_PAGE_ID = env("FB_PAGE_ID"); FB_TOKEN = env("FB_PAGE_TOKEN")
MIM_KEY = env("MIM_KEY"); MIM_URL = env("MIM_URL", "https://mimnews.com").rstrip("/")
GEMINI_KEY = env("GEMINI_API_KEY"); GEMINI_MODEL = env("GEMINI_MODEL", "")
WHISPER_MODEL = env("WHISPER_MODEL", "small"); WHISPER_LANG = env("WHISPER_LANG")
CATCHUP_FROM = env("CATCHUP_FROM", "2026-10-01T00:00:00+0000")
MAX_PER_RUN = int(env("MAX_PER_RUN", "40"))
MAX_VIDEO_MIN = float(env("MAX_VIDEO_MIN", "15"))
RUN_BUDGET_MIN = float(env("RUN_BUDGET_MIN", "30"))        # no NEW post is started after this many minutes, so the job ends cleanly before its time limit
INCR_STOP_HOURS = float(env("INCR_STOP_HOURS", "72"))      # a normal walk stops at a fully known page that is older than this
VIDEO_TRIES = int(env("VIDEO_TRIES", "3"))                 # a video that fails this many runs is written from the caption instead (counted on the website, not by age)
POST_TRIES = int(env("POST_TRIES", "5"))                   # any post that fails this many runs gets a plain item from its caption
class GeminiDown(Exception):
    """Gemini did not answer at all: the rest of this run would fail the same way, so the run stops and every unfinished post waits for the next run."""
DRY = env("DRY_RUN") == "1"

def log(*a): print(*a, flush=True)

def safe_err(e):
    """Short error text with no URLs (URLs can carry tokens)."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        try: j = e.response.json(); m = (j.get("error") or {}).get("message") or str(j)[:200]
        except Exception: m = e.response.text[:200]
        return f"HTTP {e.response.status_code}: {m}"
    return type(e).__name__ + ": " + re.sub(r"https?://\S+", "<url>", str(e))[:200]

# ------------------------------------------------------------------ website
def retry(fn, tries=4):
    """Hosts (Hostinger, Facebook) sometimes reset a connection once; try again with a pause."""
    for i in range(tries):
        try: return fn()
        except (requests.ConnectionError, requests.Timeout) as e:
            if i == tries - 1: raise
            log(f"   (network hiccup: {type(e).__name__}; retry {i + 1}/{tries - 1})")
            time.sleep(4 * (i + 1))

SITE_WAITS = (15, 30, 60, 90, 120, 150)   # seconds between tries when the host firewall / website answers 403 or 5xx: a block of ~8 minutes is outlasted inside one run

MAX_HOPS = 3   # how many times in a row a run the firewall refuses is handed to a fresh GitHub machine before it counts as failed

def firewall_page(r):
    """The host's own block page (HTML), not a wrong key: that answers in JSON."""
    return r is not None and r.status_code == 403 and r.text.lstrip()[:15].lower().startswith(('<!doctype', '<html'))

def mim(path, payload, timeout=120):
    for attempt in range(len(SITE_WAITS) + 1):
        r = retry(lambda: requests.post(f"{MIM_URL}/wp-json/mim/v1/autopost/{path}", json=payload, headers={"X-MIM-Key": MIM_KEY, "User-Agent": "mim-autopost/1.0"}, timeout=timeout))
        firewall = firewall_page(r)
        if (r.status_code in (429, 502, 503, 504, 520, 521, 522, 523, 524) or firewall) and attempt < len(SITE_WAITS) and not (r.status_code == 429 and not firewall and r.headers.get("content-type", "").startswith("application/json")):
            why = f"HTTP {r.status_code}" + (f" firewall page '{re.sub(r'<[^>]+>', ' ', r.text)[:60].strip()}' server={r.headers.get('server', '?')}" if firewall else "")
            w = SITE_WAITS[attempt]; log(f"   (website busy: {why}; retry {attempt + 1}/{len(SITE_WAITS)} in {w}s)"); time.sleep(w); continue
        break
    if r.status_code in (423, 429): return r.status_code, r.json()
    r.raise_for_status(); return r.status_code, r.json()

def bump(pid):
    """Count one failed try of this post on the website (survives between runs). Returns the new count; 0 if the website could not be asked."""
    if DRY: return 0
    try: return int(mim("attempt", {"id": pid}, timeout=30)[1].get("count", 0))
    except Exception: return 0

# ----------------------------------------------------------------- facebook
POST_FIELDS = ("id,message,created_time,permalink_url,full_picture,status_type,"
               "attachments{media_type,type,target{id},media{image{src}},subattachments{media_type,target{id},media{image{src}}}}")

FB_WAITS = (5, 15, 40, 90)     # seconds between tries when Facebook itself stumbles

def fb_stumbled(r):
    """Facebook's own passing trouble ("An unknown error occurred", busy), never a wrong token or a missing post."""
    if r.status_code < 400: return False
    try: e = r.json().get("error") or {}
    except Exception: e = {}
    if e.get("code") in (190, 100, 10, 200, 803): return False
    return r.status_code in (500, 502, 503, 504) or bool(e.get("is_transient")) or e.get("code") in (1, 2, 4, 17, 32, 341, 613)

def fb_ask(url, **kw):
    """A whole run failed on 2026-12-24 because one of 50 calls got such an answer: now it is asked again."""
    for i in range(len(FB_WAITS) + 1):
        r = retry(lambda: requests.get(url, timeout=60, **kw))
        if not fb_stumbled(r) or i == len(FB_WAITS): break
        log(f"   (Facebook stumbled: HTTP {r.status_code}; retry {i + 1}/{len(FB_WAITS)} in {FB_WAITS[i]}s)"); time.sleep(FB_WAITS[i])
    r.raise_for_status(); return r.json()

def fb_get(path, **params):
    params["access_token"] = FB_TOKEN
    return fb_ask(f"{GRAPH}/{path}", params=params)

def list_pages(since):
    """Yield pages of {id, created_time} from the newest post downwards, not older than `since`."""
    j = fb_get(f"{FB_PAGE_ID}/published_posts", fields="id,created_time", limit=100, since=int(since.timestamp()))
    while True:
        data = j.get("data", [])
        yield data
        nxt = (j.get("paging") or {}).get("next")
        if not data or not nxt: return
        j = fb_ask(nxt)

def fetch_details(ids):
    """Full post data for these ids (25 per call). A post Facebook no longer returns is left out (and counted as a failed try)."""
    out = {}
    for i in range(0, len(ids), 25):
        chunk = ids[i:i + 25]
        try: out.update(fb_get("", ids=",".join(chunk), fields=POST_FIELDS))
        except Exception as e:
            log("   batch detail call failed:", safe_err(e), "-> one by one")
            for pid in chunk:
                try: out[pid] = fb_get(pid, fields=POST_FIELDS)
                except Exception as e2: log(f"   {pid}: {safe_err(e2)}"); bump(pid)
    return out

def post_kind(p):
    atts = (p.get("attachments") or {}).get("data") or []
    for a in atts:
        if a.get("media_type") == "video" or a.get("type") in ("video_inline", "video_direct_response", "video_autoplay"):
            return "video", (a.get("target") or {}).get("id")
    for a in atts:
        for s in ((a.get("subattachments") or {}).get("data") or []):
            if s.get("media_type") == "video": return "video", (s.get("target") or {}).get("id")
    return ("photo" if p.get("full_picture") else "text"), None

def gallery_urls(p):
    """Album / carousel: the picture addresses after the first one (the first is the cover)."""
    urls = []
    for a in (p.get("attachments") or {}).get("data") or []:
        for s in ((a.get("subattachments") or {}).get("data") or []):
            u = (((s.get("media") or {}).get("image")) or {}).get("src")
            if u and s.get("media_type") != "video": urls.append(u)
    return urls[1:13] if len(urls) >= 2 else []

def parse_time(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)

# -------------------------------------------------------------------- media
def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)

def download(url, dest, limit_mb=500):
    n = 0
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                n += len(chunk)
                if n > limit_mb * 1048576: raise RuntimeError("video too large")
                f.write(chunk)
    return n

def duration(path):
    try: return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path]).stdout.strip())
    except Exception: return 0.0

def frame_b64(video, at):
    out = video + ".jpg"
    run(["ffmpeg", "-y", "-ss", str(max(0.5, at)), "-i", video, "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "4", out])
    with open(out, "rb") as f: return base64.b64encode(f.read()).decode()

_whisper = None
def transcribe(video):
    global _whisper
    from faster_whisper import WhisperModel
    if _whisper is None: _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    wav = video + ".wav"
    run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav])
    # Decode the 16 kHz mono wav ourselves: faster-whisper's own file reader (PyAV) breaks on some version combinations.
    import wave, numpy as np
    with wave.open(wav, "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segs, info = _whisper.transcribe(audio, language=WHISPER_LANG or None, vad_filter=True, beam_size=5)
    text = " ".join(s.text.strip() for s in segs).strip()
    return text, info.language, float(getattr(info, "language_probability", 0) or 0)

# ------------------------------------------------------------------- writing
PROMPT = """You are the desk editor of MIM News, a Pakistani news website. Write ONE short news item from the material below.

RULES (strict):
- Language: Pinglish = Roman Urdu in English letters, the way Pakistani newsrooms type it (e.g. "Karachi mein aaj ...", "wazir-e-azam ne kaha ke ..."). Names, places, numbers, dates must stay exactly as in the material.
- Write EVERYTHING in English (Latin) letters. Never output any Urdu/Arabic-script or Hindi/Devanagari-script character, not even a single word such as police or discount in Urdu script. Transliterate every word completely, also parts of words.
- Use ONLY facts that appear in the material. Do NOT add details, quotes, causes, or numbers that are not there. If something is unclear, leave it out.
- No clickbait, no opinion, no emojis, no hashtags. Neutral news tone. Attribute claims ("... ke mutabiq", "... ne kaha").
- "title": 8 to 22 words, plain headline, no quotes around it.
- "paragraphs": 1 to 6 short paragraphs (1 to 3 sentences each). The first paragraph answers who/what/where/when. If the material is short, write fewer and shorter paragraphs: never pad it.
- "category": exactly one of: {cats}.
- Always write the item, whatever the material is (news, greeting, announcement, advert, political message, personal post): report what the post says, neutrally, with attribution. Never answer with skip.
Return ONLY JSON: {{"title": "...", "paragraphs": ["..."], "category": "..."}}

POST CAPTION:
{caption}

VIDEO TRANSCRIPT (auto-generated, may contain mistakes; language: {lang}):
{transcript}
"""

# Arabic/Urdu script and Devanagari (Hindi). Everything that must never reach the website.
NONLATIN = re.compile("[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff\u0900-\u097f]")
ARABIC = NONLATIN   # old name, kept for tools that import it

def _text_of(item): return " ".join([str(item.get("title", ""))] + [str(x) for x in item.get("paragraphs", [])])

def gemini_write(caption, transcript, lang):
    item = _gemini_call(caption, transcript, lang, "")
    if item and item.get("skip"):
        item = _gemini_call(caption, transcript, lang, "\n\nYou must NOT skip. Write the item anyway from what the post says.") or item
    if item and not item.get("skip"):
        text = _text_of(item)
        for attempt in range(2):                      # one or two corrective retries if Urdu/Hindi script slipped in
            if not NONLATIN.search(text): break
            words = sorted(set(re.findall(r"\S*" + NONLATIN.pattern + r"\S*", text)))[:8]
            log(f"   gemini used Urdu/Hindi script ({len(NONLATIN.findall(text))} chars): retrying in Roman letters")
            again = _gemini_call(caption, transcript, lang, "\n\nYour previous answer contained words in Urdu or Hindi script: " + ", ".join(words) + ". Rewrite the WHOLE item again using Latin letters only.")
            if not again or again.get("skip"): break
            item = again; text = _text_of(item)
        if NONLATIN.search(text):                     # last resort: transliterate only the leftover words (names etc.), then by rule
            item = _transliterate_leftovers(item)
            if NONLATIN.search(_text_of(item)): item["_urdu_script"] = True
    return item

_WHY_SEEN = set()

# Every model has its own free allowance per day (seen 2026-12-24: the "lite" ones 500 answers, the "flash" ones 20, Gemma much more).
# While 1,000 old posts were being caught up they used up everything by the evening, and fresh news had to wait until the next day.
# So: a model whose day is used up is left alone for the rest of the run, and one good model is kept for fresh posts only.
MODELS_FAST = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite"]
MODELS_FRESH_ONLY = ["gemini-3.1-flash-lite"]
MODELS_RESERVE = ["gemma-4-26b-a4b-it", "gemma-4-31b-it", "gemini-flash-latest", "gemini-3-flash-preview", "gemini-3.5-flash"]   # slower or few per day
FRESH_HOURS = float(env("FRESH_HOURS", "48") or 48)
_USED_UP = set()
_OLD_POST = False      # True while a post older than FRESH_HOURS is being written

def gemini_models():
    names = [GEMINI_MODEL] + MODELS_FAST + ([] if _OLD_POST else MODELS_FRESH_ONLY) + MODELS_RESERVE
    return [m for m in dict.fromkeys(names) if m and m not in _USED_UP]

def is_old(p, now=None):
    try: return ((now or datetime.now(timezone.utc)) - parse_time(p["created_time"])).total_seconds() > FRESH_HOURS * 3600
    except Exception: return False

def day_used_up(model, r):
    """429 because the free allowance of the DAY is gone (not of the minute): waiting some seconds cannot help."""
    if r.status_code != 429 or "PerDay" not in r.text: return False
    _USED_UP.add(model); return True

def answer_json(r):
    """The JSON object out of a model's answer; thinking parts and text around it are left out (Gemma sends both)."""
    parts = r.json()["candidates"][0]["content"]["parts"]
    t = "".join(x.get("text", "") for x in parts if not x.get("thought"))
    try: o = json.loads(t)
    except ValueError: o = json.loads(t[t.index("{"):t.rindex("}") + 1])
    if isinstance(o, list): o = next((x for x in o if isinstance(x, dict)), None)      # Gemma sometimes puts the item into a list
    if not isinstance(o, dict): raise ValueError("no JSON object in the answer")          # the next model is asked
    return o

def gemini_why(model, r):
    """Logs once per model why Gemini refused (which limit is used up, or overloaded). Never logs the key."""
    try:
        err = r.json().get("error", {})
        quota = [f"{v.get('quotaId')}={v.get('quotaValue')}" for d in err.get("details", []) for v in d.get("violations", [])]
        msg = " ".join(str(err.get("message", "")).split())[:200]
    except Exception:
        quota, msg = [], ""
    key = (model, r.status_code, tuple(quota))
    if key not in _WHY_SEEN:
        _WHY_SEEN.add(key)
        log(f"   gemini {model}: HTTP {r.status_code} {' '.join(quota)} {msg}")

def _gemini_json(prompt):
    """One small JSON call, same model fallback list as the news writer."""
    if not GEMINI_KEY: return None
    base = env('GEMINI_BASE', 'https://generativelanguage.googleapis.com/v1beta')
    models = gemini_models()
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    for model in models:
        for attempt in range(3):
            try: r = requests.post(f"{base}/models/{model}:generateContent", headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=120 if model.startswith("gemma") else 60)
            except (requests.ConnectionError, requests.Timeout): time.sleep(5); continue
            if r.status_code in (404, 400, 403): break
            if r.status_code in (429, 500, 503):
                gemini_why(model, r)
                if day_used_up(model, r): break
                time.sleep(8 * (attempt + 1)); continue
            try: return answer_json(r)
            except Exception: break
    return None

# ---- rule-based transliteration: the last safety net, so that a leftover word can never turn a post into a draft again.
_AR = {"ا": "a", "آ": "aa", "أ": "a", "إ": "i", "ء": "", "ئ": "y", "ؤ": "w", "ب": "b", "پ": "p", "ت": "t", "ٹ": "t", "ث": "s", "ج": "j", "چ": "ch", "ح": "h",
       "خ": "kh", "د": "d", "ڈ": "d", "ذ": "z", "ر": "r", "ڑ": "r", "ز": "z", "ژ": "zh", "س": "s", "ش": "sh", "ص": "s", "ض": "z", "ط": "t", "ظ": "z", "ع": "a",
       "غ": "gh", "ف": "f", "ق": "q", "ک": "k", "ك": "k", "گ": "g", "ل": "l", "م": "m", "ن": "n", "ں": "n", "و": "o", "ہ": "h", "ھ": "h", "ۃ": "h", "ة": "h",
       "ی": "i", "ي": "i", "ے": "e", "ۓ": "e", "ە": "h", "ٰ": "a", "َ": "a", "ِ": "i", "ُ": "u", "ً": "", "ٍ": "", "ٌ": "", "ّ": "", "ْ": "", "ٔ": "",
       "۔": ".", "،": ",", "؟": "?", "؛": ";", "٪": "%", "٫": ".", "٬": ",", "ـ": "", "؍": "/"}
_AR.update({chr(0x0660 + i): str(i) for i in range(10)}); _AR.update({chr(0x06f0 + i): str(i) for i in range(10)})
_DV_C = {"क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
         "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p", "फ": "f", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
         "ष": "sh", "स": "s", "ह": "h", "ळ": "l", "क़": "q", "ख़": "kh", "ग़": "gh", "ज़": "z", "ड़": "r", "ढ़": "rh", "फ़": "f", "य़": "y"}
_DV_V = {"अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo", "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ऑ": "o", "ऍ": "e"}
_DV_M = {"ा": "a", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ॉ": "o", "ॅ": "e"}
_DV_X = {"ं": "n", "ँ": "n", "ः": "h", "़": "", "्": "", "।": ".", "॥": ".", "ॐ": "om"}
_DV_X.update({chr(0x0966 + i): str(i) for i in range(10)})
# words seen in real leftovers, checked by hand (spelled the way the newsroom writes them)
_KNOWN = {"عطیہ": "atiya", "مخیر": "mukhayyir", "نشست": "nashist", "بیرون": "bairoon", "عائد": "ayid", "متعارف": "mutaarif", "تقریب": "taqreeb",
          "لوث": "lawwis", "راج": "raj", "دوران": "douran", "गिरफ्तार": "giraftar", "दौरान": "douran"}

def _rule_translit(tok):
    """Latin letters stay; Urdu/Arabic and Hindi letters become Latin by a fixed table. Always returns Latin only."""
    for k in sorted(_KNOWN, key=len, reverse=True):
        if k in tok: tok = tok.replace(k, _KNOWN[k])
    out, i = [], 0
    while i < len(tok):
        ch = tok[i]
        if ch in _AR: out.append(_AR[ch])
        elif ch in _DV_V: out.append(_DV_V[ch])
        elif ch in _DV_C or tok[i:i + 2] in _DV_C:
            c = _DV_C.get(tok[i:i + 2]) or _DV_C[ch]; i += 2 if tok[i:i + 2] in _DV_C else 1
            nxt = tok[i] if i < len(tok) else ""
            out.append(c)
            if nxt in _DV_M: out.append(_DV_M[nxt]); i += 1
            elif nxt == "्": i += 1
            elif i < len(tok) and tok[i] in _DV_C: out.append("a")          # inner inherent vowel
            elif i < len(tok) and tok[i] not in _DV_X and NONLATIN.match(tok[i]): out.append("a")
            continue
        elif ch in _DV_M: out.append(_DV_M[ch])
        elif ch in _DV_X: out.append(_DV_X[ch])
        elif NONLATIN.match(ch): pass                                       # an unknown letter of these scripts is dropped, never kept
        else: out.append(ch)
        i += 1
    return "".join(out)

def _transliterate_leftovers(item):
    """Replace every word that still has an Urdu/Arabic/Hindi letter. Whole tokens go to Gemini (up to 3 tries, only the still-unfixed ones);
    what Gemini does not fix is transliterated by rule. After this no such letter is left, so the post is never a draft because of it."""
    texts = [str(item.get("title", ""))] + [str(x) for x in item.get("paragraphs", [])]
    tokre = re.compile(r"\S*" + NONLATIN.pattern + r"\S*")
    words = sorted({m for t in texts for m in tokre.findall(t)})
    if not words: return item
    log(f"   transliterating {len(words)} leftover word(s) with Urdu/Hindi letters")
    fixed = {}
    for attempt in range(3):
        todo = [w for w in words if w not in fixed]
        if not todo or not GEMINI_KEY: break
        prompt = ("Transliterate each of these words or phrases into Roman Urdu (Latin letters only, Pakistani newsroom spelling, capitalise names). "
                  "Some are mixed: Latin letters followed or preceded by Urdu/Hindi letters; return the whole word in Latin letters. "
                  "Keep any punctuation attached to a word. Return ONLY a JSON object that maps each input string exactly to its Latin-letter version.\n"
                  + json.dumps(todo, ensure_ascii=False))
        mp = _gemini_json(prompt)
        if not isinstance(mp, dict): continue
        for w in todo:
            v = mp.get(w)
            if isinstance(v, str) and v.strip() and not NONLATIN.search(v): fixed[w] = v.strip()
    n_rule = 0
    for w in words:
        if w not in fixed: fixed[w] = _rule_translit(w); n_rule += 1
    if n_rule: log(f"   {n_rule} word(s) transliterated by rule")
    def fix(t):
        for w in sorted(fixed, key=len, reverse=True): t = t.replace(w, fixed[w])
        return NONLATIN.sub("", t)                   # nothing of these scripts may stay, whatever happened above
    out = dict(item); out["title"] = fix(texts[0]); out["paragraphs"] = [fix(t) for t in texts[1:]]
    return out

def _gemini_call(caption, transcript, lang, extra):
    if not GEMINI_KEY: return None
    body = {"contents": [{"parts": [{"text": PROMPT.format(cats=", ".join(CATS), caption=caption or "(none)", transcript=(transcript or "(none)")[:12000], lang=lang or "unknown") + extra}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    base = env('GEMINI_BASE', 'https://generativelanguage.googleapis.com/v1beta')
    # Model names are retired from time to time (gemini-2.5-* is closed to new keys). Try the configured one first, then the "latest" aliases.
    # Always the fast "lite" model first. (Tried 2026-11-20: sending corrective retries to the stronger flash models first made them time out
    # again and again, 60 s each, so retries became slow and less reliable. They stay in the list only as fallbacks.)
    models = gemini_models()
    for model in models:
        url = f"{base}/models/{model}:generateContent"
        for attempt in range(3):
            try:
                r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=120 if model.startswith("gemma") else 60)
            except (requests.ConnectionError, requests.Timeout) as e:
                log(f"   gemini {model}: {type(e).__name__}"); time.sleep(5); continue
            if r.status_code in (404, 400, 403): log(f"   gemini {model}: HTTP {r.status_code} (not usable), trying next"); break
            if r.status_code in (429, 500, 503):
                gemini_why(model, r)
                if day_used_up(model, r): break
                time.sleep(8 * (attempt + 1)); continue
            r.raise_for_status()
            try:
                return answer_json(r)
            except Exception as e:
                log(f"   gemini {model}: unreadable answer ({type(e).__name__}), trying next"); break
    log("   gemini: no model answered (rate limited / unavailable)"); return None

def fallback_item(caption, transcript):
    """No LLM: raw material, ALWAYS saved as draft."""
    first = (caption or transcript or "MIM News report").strip().split("\n")[0]
    title = re.sub(r"\s+", " ", first)[:110]
    paras = [p.strip() for p in (caption or "").split("\n") if p.strip()]
    if transcript:
        sents = re.split(r"(?<=[.!?۔])\s+", transcript)
        for i in range(0, len(sents), 3): paras.append(" ".join(sents[i:i + 3]))
    return {"title": title, "paragraphs": paras[:10] or [title], "category": "blog"}

def minimal_item(p, kind):
    """A post with no words at all (picture or video only): a plain, true item with the date, so that it is on the website too."""
    when = parse_time(p["created_time"]).strftime("%d %b %Y") if p.get("created_time") else ""
    what = {"video": "video", "photo": "tasveer", "text": "post"}.get(kind, "post")
    return {"title": f"MIM News ki {what} ({when})", "category": "blog",
            "paragraphs": [f"Yeh {what} MIM News ke Facebook page par {when} ko share ki gayi thi. Is mein koi alag tehreer maujood nahi thi."]}

def quality_ok(item, src_len=10 ** 6):
    if not item or item.get("skip"): return False
    t = (item.get("title") or "").strip(); ps = [p for p in (item.get("paragraphs") or []) if isinstance(p, str) and p.strip()]
    if item.get("_urdu_script"): return False
    need = 120 if src_len >= 200 else max(15, int(src_len * 0.5))      # a one-line caption must not be padded to 120 characters
    if not (8 <= len(t) <= 170): return False
    if not ps or sum(len(p) for p in ps) < need: return False
    if item.get("category") not in CATS: item["category"] = "blog"
    return True

# --------------------------------------------------------------------- main
def new_posts(want_details=True):
    """Returns (todo, total, enabled). todo = full data of the next MAX_PER_RUN posts the website does not have (newest first);
    total = how many the website lacks in what was looked at."""
    if env("REDO_DRAFTS") == "1" and not DRY:
        _, dj = mim("redo-drafts", {}); log(f"redo: trashed {len(dj.get('trashed', []))} unfinished autopost draft(s); they will be rebuilt below")
    if env("BACKFILL") == "1" and not DRY:
        _, uj = mim("unignore", {"all": True}); log(f"backfill: forgot {uj.get('cleared')} ignored ids, looking at them again")
    since = parse_time(CATCHUP_FROM); now = datetime.now(timezone.utc)
    unseen, first, enabled, full, pages, looked = [], True, True, env("SWEEP") == "1", 0, 0
    for page in list_pages(since):
        page = [p for p in page if p.get("created_time") and parse_time(p["created_time"]) >= since]
        if not page: break
        pages += 1; looked += len(page)
        code, j = mim("seen", {"ids": [p["id"] for p in page]})
        if first:
            first = False; enabled = j.get("enabled", True)
            if not enabled: log("website says autopost is switched off"); return [], 0, False
            if int(j.get("backlog") or 0) > 0 or (now.hour == 3 and now.minute < 30): full = True
        seen = set(j.get("seen", []))
        miss = [p for p in page if p["id"] not in seen]
        unseen += miss
        oldest = parse_time(page[-1]["created_time"])
        if not full and not miss and (now - oldest).total_seconds() > INCR_STOP_HOURS * 3600: break
    if first: return [], 0, True                                  # Facebook returned no post at all
    unseen.sort(key=lambda p: p["created_time"], reverse=True)    # NEWEST FIRST: today's news never waits behind an old backlog (the site shows each post under its own Facebook time)
    log(f"looked at {looked} post(s) on {pages} page(s){' (full walk)' if full else ''}: the website lacks {len(unseen)}")
    if not want_details: return unseen, len(unseen), True
    ids = [p["id"] for p in unseen[:MAX_PER_RUN]]
    det = fetch_details(ids)
    return [det[i] for i in ids if i in det], len(unseen), True

def process(p):
    pid = p["id"]; kind, vid = post_kind(p); caption = (p.get("message") or "").strip()
    log(f"- {pid} [{kind}] {p.get('created_time', '')[:16]} {caption[:60]!r}")
    transcript, lang, image_b64 = "", "", ""
    image_url = p.get("full_picture") or ""
    status = "publish"
    if kind == "video" and vid:
        try:
            info = fb_get(vid, fields="source,length,picture,permalink_url")
            src = info.get("source"); length = float(info.get("length") or 0)
            image_url = image_url or info.get("picture") or ""
            if not src: log("   no video source link -> caption only")
            elif length and length / 60 > MAX_VIDEO_MIN: log(f"   video {length/60:.0f} min > {MAX_VIDEO_MIN:g}: no transcript")
            elif DRY: log(f"   [dry] would download + transcribe {length:.0f}s video")
            else:
                with tempfile.TemporaryDirectory() as td:
                    path = os.path.join(td, "v.mp4"); mb = download(src, path) / 1048576
                    d = duration(path) or length; log(f"   downloaded {mb:.1f} MB, {d:.0f}s; transcribing ({WHISPER_MODEL})")
                    try:
                        transcript, lang, prob = transcribe(path)
                        log(f"   transcript: {len(transcript)} chars, language={lang} ({prob:.2f})")
                    except subprocess.CalledProcessError:
                        # ffmpeg could not take any audio out of this file (e.g. a silent video with no audio track): never fixes itself.
                        log("   video has no usable audio -> no transcript, using the caption only")
                    if not image_url and d: image_b64 = frame_b64(path, d * 0.15)
        except Exception as e:
            # A failed video step is retried on the next runs, counted ON THE WEBSITE (not by the post's age: an old backlog post must get its tries too).
            n = bump(pid)
            if n < VIDEO_TRIES:
                log(f"   video step failed (try {n}/{VIDEO_TRIES}):", safe_err(e), "-> will retry next run"); return False
            log(f"   video step failed {n} times:", safe_err(e), "-> giving up on the video, using the caption only")
            transcript, lang = "", ""
    if DRY: log("   [dry] would write + publish"); return
    material = (caption + " " + transcript).strip()
    item = None
    if material:
        try: item = gemini_write(caption, transcript, lang)
        except Exception as e: log("   gemini failed:", safe_err(e))
        if item is None and GEMINI_KEY:
            # No model answered at all (rate limit, outage, network): not the post's fault. It is NOT saved; it waits for the next run, however old it is.
            log("   no AI answer -> not saved, will retry in the next run"); raise GeminiDown()
        if item and item.get("skip"): item = None; log("   editor still said skip -> using the caption text")
    if not material:
        item = minimal_item(p, kind); log("   no words in this post -> plain item with cover")
    elif not quality_ok(item, len(material)):
        if item and not item.get("skip") and item.get("_urdu_script") and quality_ok(dict(item, _urdu_script=False), len(material)):
            if item.get("category") not in CATS: item["category"] = "blog"
            status = "draft"; log("   AI text still has Urdu/Hindi letters -> DRAFT (AI text kept)")      # cannot happen any more after the rule step; kept as a guard
        else:
            raw = fallback_item(caption, transcript)
            if NONLATIN.search(_text_of(raw)): raw = _transliterate_leftovers(raw)
            item = raw
            status = "draft" if not GEMINI_KEY else "publish"
            log(f"   AI text not usable -> the caption text itself, {status}")
    if env("FORCE_STATUS") == "draft": status = "draft"   # testing only
    payload = {"fb_id": pid, "fb_url": p.get("permalink_url") or "", "date": p.get("created_time") or "", "title": item["title"], "paragraphs": item["paragraphs"],
               "category": item.get("category", "blog"), "status": status, "is_video": kind == "video"}
    if image_b64: payload["image_b64"] = image_b64
    elif image_url: payload["image_url"] = image_url
    gal = gallery_urls(p)
    if gal: payload["gallery"] = gal
    code, j = mim("publish", payload)
    log(f"   -> {j.get('status') or j}  {j.get('link', '')}  cover={j.get('has_cover')}{'  gallery=' + str(len(gal)) if gal else ''}")
    if code in (423, 429): raise SystemExit(0)

def report_status(result, detail="", backlog=None):
    """Tell the website how this run ended ("ok" or a problem name) and how many posts it still lacks. Best effort: it must never break the run.
    The website turns /health red when one problem lasts more than 90 minutes, which also catches the silent case where runs succeed but nothing gets published."""
    if DRY: return
    try:
        body = {"result": result, "detail": str(detail)[:160]}
        if backlog is not None: body["backlog"] = int(backlog)
        mim("status", body, timeout=30)
    except Exception: pass

TOKEN_WORDS = re.compile(r"access token|oauthexception|session has been invalidated|\(#190\)|error validating|token.*expired|expired.*token", re.I)

def main():
    miss = [k for k, v in (("FB_PAGE_ID", FB_PAGE_ID), ("FB_PAGE_TOKEN", FB_TOKEN), ("MIM_KEY", MIM_KEY)) if not v]
    if miss:
        if "--check" in sys.argv:   # not set up yet: stay quiet (no failing runs / emails), just flag it
            log(f"::warning::autopost is not set up yet, missing: {', '.join(miss)}")
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a") as f: f.write("work=false\n")
            return
        log("missing settings:", ", ".join(miss)); sys.exit(2)
    check = "--check" in sys.argv
    try: todo, total, enabled = new_posts(want_details=not check)
    except Exception as e:
        msg = safe_err(e); log("check failed:", msg)
        out = os.environ.get("GITHUB_OUTPUT")
        if check and out and firewall_page(getattr(e, "response", None)) and int(env("HOP", "0") or 0) < MAX_HOPS:
            # the firewall refuses one machine's address, not the next one's: end quietly and let the workflow start a fresh machine
            log("::warning::the website firewall refuses this GitHub machine; handing over to a fresh one (nothing is lost)")
            with open(out, "a") as f: f.write("work=false\nblocked=true\n")
            return
        if TOKEN_WORDS.search(msg):
            log("::error::FACEBOOK TOKEN PROBLEM: the page token no longer works (password change, access removed, or Facebook security reset). "
                "FIX: double-click autopost\\setup-facebook.bat or refresh-facebook-token.bat (see RECOVERY.md). Nothing is lost: when the token works again, every post the website lacks is caught up by itself, however long it was down.")
            report_status("facebook_token", msg)
        else: report_status("check_failed", msg)
        sys.exit(1)
    work = total > 0 and enabled
    if check:
        if not total and enabled: report_status("ok", backlog=0)      # nothing is waiting, so nothing can be stuck
        log(f"new posts: {total}")
        for p in todo[:10]: log(f"   queue: {p['created_time'][:16]} {p['id'].split('_')[-1]}")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f: f.write(f"work={'true' if work else 'false'}\n")
        return
    if not total: log("nothing new")
    todo = sorted(todo, key=is_old)                    # fresh news first, then the old ones; the order inside each group stays
    t0 = time.time(); gemini_down = False; failed = 0; last_err = ""; done = 0
    if todo and GEMINI_KEY and not DRY and _gemini_json('Reply with exactly this JSON: {"ok": true}') is None:
        gemini_down = True; log("Gemini is not answering right now: no post is started (no video is downloaded for nothing). Everything waits for the next run, nothing is lost.")
        todo = []
    for p in todo:
        if (time.time() - t0) / 60 > RUN_BUDGET_MIN:
            log(f"time budget of {RUN_BUDGET_MIN:g} min used: not starting more posts in this run, the rest waits for the next run"); break
        global _OLD_POST
        _OLD_POST = is_old(p)
        try:
            if process(p) is not False: done += 1
        except SystemExit: raise
        except GeminiDown:
            if _OLD_POST:                              # fresh news is all done; only the catching up of old posts pauses. That is no fault
                log("today's free AI allowance for OLD posts is used up: they go on after the daily reset. Fresh news keeps its own model."); break
            gemini_down = True; log("Gemini is not answering right now: stopping this run. Every unfinished post waits for the next run (nothing is lost)."); break
        except Exception as e:
            failed += 1; last_err = safe_err(e); log("   FAILED:", last_err)
            n = bump(p["id"])
            if n >= POST_TRIES:
                try:   # this post failed on many runs: give it a plain item from its caption so it is on the website too
                    kind = post_kind(p)[0]; cap = (p.get("message") or "").strip()
                    it = fallback_item(cap, "") if cap else minimal_item(p, kind)
                    if NONLATIN.search(_text_of(it)): it = _transliterate_leftovers(it)
                    mim("publish", {"fb_id": p["id"], "fb_url": p.get("permalink_url") or "", "date": p.get("created_time") or "", "title": it["title"], "paragraphs": it["paragraphs"],
                                    "category": "blog", "status": "publish" if GEMINI_KEY else "draft", "is_video": kind == "video", "image_url": p.get("full_picture") or ""})
                    log(f"   failed {n} times -> plain item from the caption published")
                except Exception as e2: log("   plain item also failed:", safe_err(e2))
    left = max(0, total - done)
    if left: log(f"{left} more waiting for the next run")
    report_status("gemini_down" if gemini_down else ("post_errors" if failed else "ok"),
                  "no Gemini model answered" if gemini_down else (f"{failed} post(s) failed: {last_err}" if failed else ""), backlog=left)

if __name__ == "__main__":
    main()
