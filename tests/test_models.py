"""Offline: a small fake of Google's service. python tests/test_models.py"""
import http.server, json, os, sys, threading, time
from datetime import datetime, timedelta, timezone
seen, used_up, minute, odd = [], set(), {}, []


fb = {"calls": 0, "bad": 0, "error": {}}


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):                                    # Facebook
        fb["calls"] += 1; code, o = 200, {"data": [], "ok": 1}
        if fb["bad"] > 0: fb["bad"] -= 1; code, o = 500 if fb["error"].get("code") == 1 else 400, {"error": fb["error"]}
        b = json.dumps(o).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        m = self.path.split("/models/")[1].split(":")[0]; seen.append(m)
        self.rfile.read(int(self.headers["Content-Length"]))
        if m in used_up: code, o = 429, {"error": {"details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "500"}]}], "message": "quota"}}
        elif minute.get(m, 0) > 0: minute[m] -= 1; code, o = 429, {"error": {"details": [{"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}], "message": "slow down"}}
        else:
            item = json.dumps({"title": "Karachi mein barish ka imkan", "paragraphs": ["x" * 130], "category": "blog"})
            text = [{"text": "let me think {", "thought": True}, {"text": "Here it is:\n```json\n" + item + "\n```"}] if m.startswith("gemma") else [{"text": item}]
            if m == "gemma-4-31b-it": text = [{"text": "[" + item + "]"}]
            if m == "gemma-4-26b-a4b-it" and odd: text = [{"text": "[1, 2]"}]
            code, o = 200, {"candidates": [{"content": {"parts": text}}]}
        b = json.dumps(o).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update(GRAPH_BASE=f"http://127.0.0.1:{srv.server_port}", GEMINI_BASE=f"http://127.0.0.1:{srv.server_port}", GEMINI_API_KEY="test", MIM_KEY="t", FB_PAGE_ID="1", FB_PAGE_TOKEN="t", MIM_URL="http://127.0.0.1:9", GEMINI_MODEL="", DRY_RUN="")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import autopost as ap
ap.time.sleep = lambda s: None


def reset(old=False): seen.clear(); ap._USED_UP.clear(); ap._OLD_POST = old
def write(): return ap.gemini_write("Karachi mein barish", "", "ur")


used_up |= {"gemini-flash-lite-latest", "gemini-3.5-flash-lite"}
reset(); assert write()["title"]; assert seen == ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], seen      # one try each, then the kept model
seen.clear(); write(); assert seen == ["gemini-3.1-flash-lite"], seen                                     # the used-up ones are not asked again in this run
reset(old=True); assert write()["title"]; assert "gemini-3.1-flash-lite" not in seen and seen[-1].startswith("gemma"), seen                # an old post never touches it
odd.append(1); reset(old=True); assert write()["title"] and seen[-1] == "gemma-4-31b-it", seen; odd.clear()                                  # a useless answer: the next model; an item inside a list: taken out
reset(); minute["gemini-flash-lite-latest"] = 1; used_up.clear(); write(); assert seen == ["gemini-flash-lite-latest"] * 2, seen           # a limit of the minute: wait and ask again
now = datetime.now(timezone.utc); t = lambda h: {"id": f"1_{h}", "created_time": (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S+0000")}
assert [ap.is_old(t(h)) for h in (1, 47, 49, 900)] == [False, False, True, True]
# the whole run: fresh ones first; when only the old ones find no AI, that is no alarm
done, said = [], []
def run(posts):
    done.clear(); said.clear(); reset()
    ap.new_posts = lambda want_details=True: (posts, len(posts), True)
    def process(p):
        if ap.gemini_write("x", "", "ur") is None: raise ap.GeminiDown()
        done.append(p["id"])
    ap.process = process; ap.report_status = lambda result, detail="", backlog=None: said.append((result, backlog)); sys.argv = ["autopost.py"]; ap.main()
run([t(900), t(2), t(800), t(1)]); assert done == ["1_2", "1_1", "1_900", "1_800"] and said == [("ok", 0)], (done, said)
used_up |= set(ap.MODELS_FAST + ap.MODELS_RESERVE); run([t(900), t(2)]); assert done == ["1_2"] and said == [("ok", 1)], (done, said)
used_up |= set(ap.MODELS_FRESH_ONLY); run([t(900), t(2)]); assert done == [] and said[0][0] == "gemini_down", (done, said)               # nothing at all answers: this must raise the alarm
# Facebook stumbles twice: asked again; a dead token: told at once; stumbling for ever: a real failure
fb.update(calls=0, bad=2, error={"code": 1, "message": "An unknown error occurred"}); assert ap.fb_get("x")["ok"] and fb["calls"] == 3, fb
fb.update(calls=0, bad=9, error={"code": 190, "message": "Error validating access token"})
try: ap.fb_get("x"); raise SystemExit("a dead token was not reported")
except ap.requests.HTTPError: assert fb["calls"] == 1, fb
fb.update(calls=0, bad=99, error={"code": 1, "message": "An unknown error occurred"})
try: ap.fb_get("x"); raise SystemExit("an endless fault was hidden")
except ap.requests.HTTPError: assert fb["calls"] == 5, fb
print("all model and Facebook tests passed")
