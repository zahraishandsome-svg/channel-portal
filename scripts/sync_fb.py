"""Facebook half of the portal (owner 2026-12-13).

Reads every Facebook page the owner's token can manage, with its latest videos/Reels and
their stats, adds the automation details (which TikTok feeds the page, when it posts, what
went up today) from fb_pages.yaml + data/<page>.db in the automation repos, and publishes
fb.enc - AES-GCM encrypted with the same key as channels.enc, so this public repo never
holds a page id, a token or a stat in the clear.

Run by .github/workflows/sync.yml every 30 minutes, after sync.py.
"""
import base64
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FB_TOKEN = os.environ.get("FB_USER_TOKEN", "").strip()
GH_TOKEN = os.environ["GH_TOKEN"]
ENC_KEY = os.environ["ENC_KEY"]
OWNER = "zahraishandsome-svg"
G = "https://graph.facebook.com/v23.0/"
MAX_VIDEOS = 100            # newest videos per page
TODAY = time.strftime("%Y-%m-%d", time.gmtime())


def fb(path, **params):
    params["access_token"] = params.get("access_token") or FB_TOKEN
    url = (path if path.startswith("http") else G + path + "?" + urllib.parse.urlencode(params))
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read())["error"]["message"]
        except Exception:
            msg = str(e)
        raise RuntimeError(msg[:200]) from None


def gh(path, raw=False):
    req = urllib.request.Request("https://api.github.com" + path)
    req.add_header("Authorization", "token " + GH_TOKEN)
    req.add_header("Accept", "application/vnd.github.raw" if raw else "application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=40) as r:
        data = r.read()
    return data if raw else json.loads(data)


# ── 1. automation details: fb_pages.yaml + the page's posting database ──────────
auto = {}                     # page_id -> {...}
for repo in ["tiktok-yt-automation"]:
    try:
        cfg = yaml.safe_load(gh(f"/repos/{OWNER}/{repo}/contents/fb_pages.yaml", raw=True)) or {}
    except Exception as e:
        print(f"{repo}: no fb_pages.yaml ({e})")
        continue
    for p in cfg.get("pages", []):
        info = {"key": p["id"], "tiktok": "@" + p.get("tiktok_username", ""),
                "slots": [str(s) for s in (p.get("post_times_utc") or [])],
                "per_day": int(p.get("per_day") or 1),
                "filter": p.get("content_filter") or "", "posted": {}, "today": 0, "last": None}
        try:
            blob = gh(f"/repos/{OWNER}/{repo}/contents/data/{p['id']}.db", raw=True)
            tmp = Path(tempfile.gettempdir()) / f"{p['id']}.db"
            tmp.write_bytes(blob)
            con = sqlite3.connect(tmp)
            for tid, vid, kind, reel, at, st in con.execute(
                    "SELECT tiktok_id, fb_video_id, kind, as_reel, posted_at, status FROM posted ORDER BY posted_at"):
                info["posted"][str(vid)] = {"tiktok_id": tid, "kind": kind, "at": at, "status": st}
                info["last"] = {"at": at, "video": str(vid), "status": st}
                if (at or "").startswith(TODAY):
                    info["today"] += 1
            info["judged"] = con.execute("SELECT COUNT(*), SUM(ok) FROM judged").fetchone()
            con.close()
        except Exception as e:
            print(f"  {p['id']}: no database yet ({e})")
        auto[str(p["page_id"])] = info
print("automated pages:", len(auto))

# ── 2. every page the token manages, with its newest videos ─────────────────────
if not FB_TOKEN:
    raise SystemExit("FB_USER_TOKEN missing - not publishing fb.enc")
accounts = fb("me/accounts", fields="id,name,access_token,followers_count,fan_count,link,picture{url}",
              limit=100).get("data", [])
pages = []
VFIELDS = ("id,description,title,created_time,length,permalink_url,views,picture,"
           "likes.summary(true).limit(0),comments.summary(true).limit(0)")
# owner 2026-12-13: the app shows only pages added to the workflow (fb_pages.yaml)
accounts = [a for a in accounts if str(a["id"]) in auto]
for a in accounts:
    pt = a.get("access_token")
    vids, url, err = [], None, None
    au0 = auto.get(str(a["id"]))
    try:
        # owner 2026-12-13: only the Reels this workflow posted, read one by one by id
        ids = [i for i in (au0 or {}).get("posted", {}) if i and i != "None"]
        r = {"data": []}
        for vid_id in ids:
            try:
                r["data"].append(fb(vid_id, access_token=pt, fields=VFIELDS))
            except Exception as e:
                print(f"  video {vid_id}: {e}")
        while True:
            for v in r.get("data", []):
                link = v.get("permalink_url") or ""
                vids.append({
                    "id": v["id"],
                    "title": (v.get("title") or v.get("description") or "").strip()[:300],
                    "published": v.get("created_time"),
                    "seconds": round(float(v.get("length") or 0), 1),
                    "views": v.get("views"),
                    "likes": (v.get("likes") or {}).get("summary", {}).get("total_count"),
                    "comments": (v.get("comments") or {}).get("summary", {}).get("total_count"),
                    "url": ("https://www.facebook.com" + link) if link.startswith("/") else link,
                    "reel": "/reel/" in link,
                    "thumb": v.get("picture") or "",
                })
            url = (r.get("paging") or {}).get("next")
            if not url or len(vids) >= MAX_VIDEOS:
                break
            r = fb(url)
    except Exception as e:
        err = str(e)
        print(f"  {a['name']}: videos failed ({err})")
    au = auto.get(str(a["id"]))
    if au:
        for v in vids:
            if v["id"] in au["posted"]:
                v["auto"] = True
    pages.append({
        "id": a["id"], "name": a.get("name"),
        "followers": a.get("followers_count") if a.get("followers_count") is not None else a.get("fan_count"),
        "link": a.get("link") or f"https://www.facebook.com/{a['id']}",
        "avatar": ((a.get("picture") or {}).get("data") or {}).get("url", ""),
        "videos": vids[:MAX_VIDEOS], "error": err,
        "auto": None if not au else {
            "tiktok": au["tiktok"], "slots": au["slots"], "per_day": au["per_day"], "filter": au["filter"],
            "today": au["today"], "last": au["last"], "total": len(au["posted"]),
            "judged": list(au.get("judged") or [])},
    })
    time.sleep(0.5)
pages.sort(key=lambda p: -(p["followers"] or 0))
print("pages:", [(p["name"], p["followers"], len(p["videos"])) for p in pages])
if not pages:
    raise SystemExit("no pages - not publishing an empty fb.enc")

# ── 3. publish ────────────────────────────────────────────────────────────────
updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
key = base64.urlsafe_b64decode(ENC_KEY + "=" * (-len(ENC_KEY) % 4))
nonce = os.urandom(12)
blob = AESGCM(key).encrypt(nonce, json.dumps({"pages": pages, "updated": updated, "sync_token": os.environ.get("SYNC_DISPATCH_TOKEN") or None}).encode(), None)
Path("fb.enc").write_text(json.dumps({"v": 1, "nonce": base64.b64encode(nonce).decode(),
                                      "data": base64.b64encode(blob).decode(),
                                      "count": len(pages), "updated": updated}, indent=1), encoding="utf-8")
print(f"published {len(pages)} Facebook pages")
