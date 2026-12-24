"""Which Google models answer on this key today, and is the text good enough? Prints status and text only, never the key."""
import json, os, time
os.environ.setdefault("MIM_KEY", "unused")
import requests
import autopost as ap
B = "https://generativelanguage.googleapis.com/v1beta"; H = {"x-goog-api-key": ap.GEMINI_KEY}
names, tok = [], ""
while True:
    j = requests.get(f"{B}/models", headers=H, params={"pageSize": 200, "pageToken": tok}, timeout=60).json()
    names += [m["name"].split("/")[-1] for m in j.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
    tok = j.get("nextPageToken", "")
    if not tok: break
print("MODELS", len(names), " ".join(names))
cap = "Sindh Education Minister ka bayan"
tr = ("Sindh ke Wazir-e-Taleem Syed Sardar Shah ne kaha hai ke soobay ke tamam school Monday ko mamool ke mutabiq khulenge. "
      "Unhon ne kaha ke social media par chuttiyon mein izafe ka jo notification gardish kar raha hai woh jaali hai.")
prompt = ap.PROMPT.format(cats=", ".join(ap.CATS), caption=cap, transcript=tr, lang="ur")
skip = ("image", "tts", "audio", "live", "robotics", "computer", "embedding", "veo", "lyria", "aqa", "nano", "deep-research", "native")
for m in names:
    if any(s in m for s in skip): continue
    t = time.time()
    for cfg in ({"temperature": 0.2, "responseMimeType": "application/json"}, {"temperature": 0.2}):
        try: r = requests.post(f"{B}/models/{m}:generateContent", headers=H, json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}, timeout=90)
        except Exception as e: print(f"{m}: {type(e).__name__}"); break
        if r.status_code == 400 and "responseMimeType" in cfg: continue
        if r.status_code != 200:
            e = r.json().get("error", {}); q = [f"{v.get('quotaId','')[:60]}={v.get('quotaValue')}" for d in e.get("details", []) for v in d.get("violations", [])]
            print(f"{m}: HTTP {r.status_code} {' '.join(q) or str(e.get('message'))[:90]}")
        else:
            try:
                x = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"] if not p.get("thought")); x = x[x.find("{"):x.rfind("}") + 1]; o = json.loads(x)
                print(f"{m}: OK {time.time()-t:.0f}s quality={ap.quality_ok(o)} script={bool(ap.NONLATIN.search(ap._text_of(o)))} | {o.get('title')} | {str(o.get('paragraphs'))[:230]}")
            except Exception as e: print(f"{m}: OK but unreadable ({type(e).__name__})")
        break
