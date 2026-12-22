#!/usr/bin/env python3
"""Read-only audit: lists EVERY post of the Facebook page since SINCE (default 2026-10-01): id, time, kind, number of pictures, caption length, first words.
Publishes nothing, changes nothing. Output goes to the run log; compare it with the website's list (post meta _mim_fb_id + the ignored list)."""
import os, sys, json, requests
from datetime import datetime, timezone
GRAPH = os.environ.get("GRAPH_BASE") or "https://graph.facebook.com/v21.0"
PID, TOK = os.environ["FB_PAGE_ID"], os.environ["FB_PAGE_TOKEN"]
SINCE = datetime.fromisoformat(os.environ.get("SINCE") or "2026-10-01").replace(tzinfo=timezone.utc)
fields = ("id,message,created_time,permalink_url,full_picture,status_type,"
          "attachments{media_type,type,target{id},subattachments{media_type,target{id}}}")
url, params, n = f"{GRAPH}/{PID}/published_posts", {"fields": fields, "limit": 100, "access_token": TOK}, 0
done = False
while url and not done:
    r = requests.get(url, params=params, timeout=60); r.raise_for_status(); j = r.json(); params = None
    for p in j.get("data", []):
        t = datetime.strptime(p["created_time"], "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)
        if t < SINCE: done = True; break
        atts = (p.get("attachments") or {}).get("data") or []
        kinds = sorted({a.get("media_type") or a.get("type") or "?" for a in atts})
        subs = sum(len(((a.get("subattachments") or {}).get("data")) or []) for a in atts)
        msg = (p.get("message") or "").strip().replace("\n", " ")
        print("AUDIT|" + json.dumps({"id": p["id"], "t": p["created_time"], "status_type": p.get("status_type"), "kinds": kinds, "subs": subs,
                                    "pic": bool(p.get("full_picture")), "len": len(msg), "head": msg[:50]}, ensure_ascii=False)); n += 1
    url = (j.get("paging") or {}).get("next")
print("AUDIT-TOTAL", n)
