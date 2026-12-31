"""Discover every automation channel, check whether it is still on YouTube, and
publish the results for the portal.

Nothing identifying is written in the clear:
  * channels.enc — AES-GCM ciphertext; the key lives only in the user's browser
  * status.json  — keyed by SHA-256 of the channel ID

Run by .github/workflows/sync.yml every 30 minutes.
"""
import base64
import hashlib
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

GH_TOKEN = os.environ["GH_TOKEN"]
YT_KEY = os.environ["YT_API_KEY"]
ENC_KEY = os.environ["PORTAL_ENC_KEY"] if "PORTAL_ENC_KEY" in os.environ else os.environ["ENC_KEY"]
OWNER = "zahraishandsome-svg"
# The owner's private list (a secret, because every repo here is public): "channels" = uploaded from the laptop,
# "emails" = {YouTube channel id: Gmail} for EVERY channel. The app must show the Gmail on each card (owner 2026-12-31).
MAN = json.loads(os.environ.get("MANUAL_CHANNELS", "").strip() or "{}")
EMAILS = MAN.get("emails", {})
REPO_RE = re.compile(r"^tiktok-yt-automation(-\d+)?$")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")


def gh(path, raw=False):
    req = urllib.request.Request("https://api.github.com" + path)
    req.add_header("Authorization", "token " + GH_TOKEN)
    req.add_header("Accept", "application/vnd.github.raw" if raw
                   else "application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=40) as r:
        data = r.read()
    return data if raw else json.loads(data)


def yt(path, **params):
    params["key"] = YT_KEY
    url = f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=40) as r:
        return json.load(r)


TODAY = time.strftime("%Y-%m-%d", time.gmtime())
today_runs = {}     # channel_id -> [(slot, status), …] for today
today_up = {}       # channel_id -> uploads recorded today


def _today_report(label, info):
    """What happened to today's uploads for one channel.

    'skipped' is not a miss — it is the per-day guard firing after a slot already
    succeeded, which is exactly what the retry jobs are supposed to hit."""
    expected = int(info.get("per_day") or 1)
    uploaded = today_up.get(label, 0)
    rows = today_runs.get(label, [])

    # A slot gets several attempts a day: the scheduled run, then a retry 90 minutes
    # later from a fresh IP. Only the outcome of the slot as a whole matters — if any
    # attempt uploaded, the earlier no_content/failed was recovered and is not an issue.
    # Without this ch8 read "1 video missed" on a day it posted both videos, because its
    # 09:00 run found nothing and the 10:30 retry succeeded.
    succeeded = {slot for slot, st in rows if st == "success"}

    issues, seen = [], set()
    for slot, st in sorted(rows):
        if slot in succeeded or slot in seen:
            continue
        if st == "no_content":
            issues.append({"slot": slot, "why": "no new video to post"})
            seen.add(slot)
        elif st == "failed":
            issues.append({"slot": slot, "why": "upload failed"})
            seen.add(slot)
    # a slot that never ran at all is only a miss once its time has passed; the
    # portal knows the schedule, so just report the raw numbers and let it decide
    return {"expected": expected, "uploaded": uploaded, "issues": issues}


# ── 1. every automation repo ───────────────────────────────────────────────
repos = []
page = 1
while True:
    batch = gh(f"/user/repos?per_page=100&page={page}&affiliation=owner")
    if not batch:
        break
    repos += [r["name"] for r in batch if REPO_RE.match(r["name"]) and not r.get("archived")]
    page += 1
repos.sort()
print("automation repos:", repos)


# ── 2. channels.yaml + newest upload from each repo's database ─────────────
found = {}          # label -> {"tiktok":…, "video":…}
for repo in repos:
    try:
        cfg = yaml.safe_load(gh(f"/repos/{OWNER}/{repo}/contents/channels.yaml", raw=True))
    except Exception as e:
        print(f"  {repo}: no channels.yaml ({e})")
        continue

    wanted = {}
    for ch in (cfg or {}).get("channels", []):
        if not ch.get("enabled", True):
            continue
        if not (ch.get("tiktok_username") or "").strip():
            continue          # an emptied slot waiting for a new channel
        # Publish the upload schedule so the portal can count down to the next one.
        # slot_publish_times_utc is {slot_number: "HH:MM"}; keep it ordered by slot.
        times = ch.get("slot_publish_times_utc") or {}
        slots = [str(times[k]).strip() for k in sorted(times)
                 if re.fullmatch(r"\d{1,2}:\d{2}", str(times[k]).strip())]
        wanted[ch["id"]] = {"tiktok": "@" + ch["tiktok_username"], "slots": slots,
                            "per_day": int(ch.get("videos_per_day") or len(slots) or 1),
                            # which Google account owns the channel — encrypted like the
                            # rest of the list, so the public repo still reveals nothing
                            "email": (ch.get("owner_email") or "").strip()}
    if not wanted:
        continue

    try:
        listing = gh(f"/repos/{OWNER}/{repo}/contents/data")
    except Exception:
        listing = []
    for f in listing:
        if not f["name"].endswith(".db"):
            continue
        try:
            blob = gh(f"/repos/{OWNER}/{repo}/contents/data/{f['name']}", raw=True)
        except Exception:
            continue
        tmp = Path(tempfile.gettempdir()) / f["name"]
        tmp.write_bytes(blob)
        try:
            con = sqlite3.connect(tmp)
            rows = con.execute(
                "SELECT channel_id, youtube_video_id, posted_at FROM posted_videos "
                "WHERE status='uploaded' AND youtube_video_id IS NOT NULL "
                "ORDER BY posted_at DESC").fetchall()
            try:
                for cid, slot, st in con.execute(
                        "SELECT channel_id, slot, status FROM runs WHERE run_date=?",
                        (TODAY,)):
                    if cid in wanted:
                        today_runs.setdefault(cid, []).append((slot, st))
                for cid, cnt in con.execute(
                        "SELECT channel_id, COUNT(*) FROM posted_videos "
                        "WHERE status='uploaded' AND youtube_video_id IS NOT NULL "
                        "AND youtube_video_id != 'already_on_yt' AND posted_at LIKE ? "
                        "GROUP BY channel_id", (TODAY + "%",)):
                    if cid in wanted:
                        today_up[cid] = max(today_up.get(cid, 0), cnt)
            except Exception as e:
                print(f"    {f['name']}: no runs/today data ({e})")
            con.close()
        except Exception:
            continue
        # a repo can hold several databases (old + current); keep the newest upload
        for cid, vid, at in rows:
            if cid not in wanted:
                continue
            prev = found.get(cid)
            if prev is None or (at or "") > prev["at"]:
                found[cid] = {"tiktok": wanted[cid]["tiktok"],
                              "slots": wanted[cid]["slots"],
                              "per_day": wanted[cid]["per_day"],
                              "email": wanted[cid]["email"],
                              "video": vid, "at": at or ""}

print("channels with an upload to identify them:", sorted(found))


# ── 3. resolve each to a YouTube channel ───────────────────────────────────
channels = []
vids = [v["video"] for v in found.values()]
snip = {}
for i in range(0, len(vids), 50):
    try:
        for it in yt("videos", part="snippet", id=",".join(vids[i:i + 50])).get("items", []):
            snip[it["id"]] = it["snippet"]
    except Exception as e:
        print("  videos.list failed:", e)

# previously published list: a channel whose videos have vanished (terminated) can
# still be identified from it, so it stays on the dashboard with the right badge
prev_ids = {}
try:
    env = json.loads(Path("channels.enc").read_text(encoding="utf-8"))
    key0 = base64.urlsafe_b64decode(ENC_KEY + "=" * (-len(ENC_KEY) % 4))
    plain = AESGCM(key0).decrypt(base64.b64decode(env["nonce"]),
                                 base64.b64decode(env["data"]), None)
    prev_ids = {c["label"]: c["id"] for c in json.loads(plain)["channels"]}
except Exception:
    pass

for label, info in sorted(found.items(), key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0)):
    short = label.replace("channel_", "ch")
    s = snip.get(info["video"])
    if s:
        cid = s["channelId"]
    elif short in prev_ids:
        cid = prev_ids[short]
        print(f"  {short}: video gone, reusing the known channel id")
    else:
        print(f"  {short}: could not resolve (video {info['video']} unavailable)")
        continue
    channels.append({"label": short, "id": cid, "tiktok": info["tiktok"],
                     "slots": info.get("slots") or [],
                     "email": EMAILS.get(cid) or info.get("email") or "",
                     "today": _today_report(label, info)})
print("resolved:", [c["label"] for c in channels])
if not channels:
    raise SystemExit("resolved no channels — refusing to publish an empty list")


# ── 4. is each one still on YouTube? ───────────────────────────────────────
def api_probe(cid):
    """The reliable half: the uploads playlist is "UU" + the channel id, and it 404s
    with playlistNotFound once the channel is gone, while a channel that merely has
    not been indexed by the Data API yet still answers. Verified against both dead and
    live channels — dead: channels.list 0 + playlistItems 404; live: 1 + OK."""
    try:
        yt("playlistItems", part="snippet", playlistId="UU" + cid[2:], maxResults=1)
        return "alive"
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read())["error"]["errors"][0]["reason"]
        except Exception:
            reason = ""
        return "gone" if e.code == 404 and reason == "playlistNotFound" else "unknown"
    except Exception:
        return "unknown"


def page_probe(cid):
    """The descriptive half — it can name the channel and spell out a termination, but
    YouTube does not answer consistently: a terminated channel has come back from this
    with a normal-looking page and a title, which is why it can no longer decide on its
    own whether a channel is alive."""
    req = urllib.request.Request(f"https://www.youtube.com/channel/{cid}",
                                 headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            html = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return ("missing", "") if e.code == 404 else ("unknown", "")
    except Exception:
        return ("unknown", "")
    if "has been terminated" in html:
        return ("terminated", "")
    i, j = html.find("<title>"), html.find("</title>")
    title = html[i + 7:j].replace(" - YouTube", "").strip() if 0 <= i < j else ""
    return ("ok", title if title.lower() != "youtube" else "")


def probe(cid):
    api = api_probe(cid)
    page, title = page_probe(cid)

    if api == "gone":
        # the channel is definitively off YouTube; the page says why when it can
        return {"status": "terminated" if page == "terminated" else "gone"}
    if page == "terminated":
        return {"status": "terminated"}
    if api == "alive":
        return {"status": "indexing", "title": title} if title else {"status": "indexing"}
    if page == "missing":
        return {"status": "missing"}
    return {"status": "unknown"}


status = {}
for c in channels:
    status[hashlib.sha256(c["id"].encode()).hexdigest()] = probe(c["id"])
    time.sleep(1.5)
# moved into the automation -> shown with the workflow channels only (owner 2026-12-18)
manual = [dict(c, email=EMAILS.get(c.get("id"), "")) for c in MAN.get("channels", [])
          if c.get("id") not in {x["id"] for x in channels}]
status["_no_email"] = sum(1 for c in channels + manual if not c["email"])   # the nightly check reads this count
print("channels without an email:", status["_no_email"])
status["_checked"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
print(json.dumps({k[:8] + "…": v for k, v in status.items() if not k.startswith("_")}, indent=1))


# ── 5. publish ─────────────────────────────────────────────────────────────
key = base64.urlsafe_b64decode(ENC_KEY + "=" * (-len(ENC_KEY) % 4))
nonce = os.urandom(12)
blob = AESGCM(key).encrypt(nonce, json.dumps({"channels": channels}).encode(), None)
Path("channels.enc").write_text(
    json.dumps({"v": 1,
                "nonce": base64.b64encode(nonce).decode(),
                "data": base64.b64encode(blob).decode(),
                "count": len(channels),
                "updated": status["_checked"]}, indent=1),
    encoding="utf-8")
Path("status.json").write_text(json.dumps(status, indent=1), encoding="utf-8")
print(f"published {len(channels)} channels")


# ── 6. manually uploaded channels (owner 2026-12-18) ───────────────────────
# Twyce's "Manual" view. The list lives only in the MANUAL_CHANNELS secret and is
# published encrypted like channels.enc; rewritten only when the list changes.
if MAN:
    mlist = manual
    old = None
    try:
        env0 = json.loads(Path("manual.enc").read_text(encoding="utf-8"))
        old = json.loads(AESGCM(key).decrypt(base64.b64decode(env0["nonce"]),
                                             base64.b64decode(env0["data"]), None))["channels"]
    except Exception:
        pass
    if old != mlist:
        n2 = os.urandom(12)
        Path("manual.enc").write_text(json.dumps({"v": 1, "nonce": base64.b64encode(n2).decode(),
            "data": base64.b64encode(AESGCM(key).encrypt(n2, json.dumps({"channels": mlist}).encode(), None)).decode(),
            "count": len(mlist)}, indent=1), encoding="utf-8")
    print(f"manual channels: {len(mlist)}" + (" (updated)" if old != mlist else ""))
