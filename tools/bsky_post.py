"""Post the day's queue to Bluesky, automatically.

Runs on GitHub every 20 minutes. It opens this site's own Queue page in a headless browser, so the
posts are exactly what the Queue shows (same wording, same images), and posts the ones that came due
since the last run. Optional game posts are skipped. Nothing here costs money: Bluesky's API is free.

Env: BSKY_HANDLE, BSKY_APP_PASSWORD (GitHub secret). State: bsky_state.json (kept in the Actions cache).
Safety: only posts due in the last WINDOW minutes are sent, so a lost state file can never cause a flood,
and at most MAX_PER_RUN posts go out per run.
"""
import base64
import datetime as dt
import functools
import http.server
import json
import os
import re
import sys
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "https://bsky.social/xrpc/"
WINDOW, MAX_PER_RUN = int(os.environ.get("BSKY_WINDOW", 45)), 3
STATE = os.environ.get("BSKY_STATE", "bsky_state.json")


def xrpc(method, body=None, token=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(API + method, data=data, method="POST" if data is not None else "GET")
    req.add_header("Content-Type", ctype)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")


def facets(text):
    """Clickable links and hashtags (Bluesky needs byte offsets)."""
    out, b = [], text.encode()
    for m in re.finditer(rb"https?://[^\s]+", b):
        out.append({"index": {"byteStart": m.start(), "byteEnd": m.end()},
                    "features": [{"$type": "app.bsky.richtext.facet#link", "uri": m.group().decode()}]})
    for m in re.finditer(rb"(?<![\w#])#([A-Za-z][A-Za-z0-9_]{1,40})", b):
        out.append({"index": {"byteStart": m.start(), "byteEnd": m.end()},
                    "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": m.group(1).decode()}]})
    return out


def fit(text, limit=300):
    """Bluesky allows 300 characters; drop body lines (never the hook or link) until it fits."""
    if len(text) <= limit:
        return text
    parts = text.split("\n\n")
    if len(parts) >= 3:
        body = parts[1].split("\n")
        while len(body) > 1 and len("\n\n".join([parts[0], "\n".join(body)] + parts[2:])) > limit:
            body = body[:-1]
        text = "\n\n".join([parts[0], "\n".join(body)] + parts[2:])
    text = re.sub(r"\s#\w+\s*$", "", text) if len(text) > limit else text
    return text[:limit]


def serve():
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=ROOT)
    h.log_message = lambda *a: None
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_address[1]


def queue_items():
    from playwright.sync_api import sync_playwright
    port = serve()
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1200, "height": 1600})
        pg.route(re.compile(r"https?://(?!127\.0\.0\.1).*"), lambda r: r.abort())   # site files only; no analytics, ads or outside calls
        pg.goto(f"http://127.0.0.1:{port}/#queue")
        pg.wait_for_function("Array.isArray(window.__QUEUE)", timeout=120000)
        items = pg.evaluate("""async () => { const now = Date.now(), out = [];
          for (const it of window.__QUEUE) { if (it.opt || !it.t) continue;
            const text = typeof it.text === 'function' ? it.text() : it.text; if (!text) continue;
            out.push({key: it.key, t: it.t, label: it.label, text, kind: it.kind, w: it.w, h: it.h}); }
          return out; }""")
        due = [i for i in items if 0 <= (time.time() * 1000 - i["t"]) <= WINDOW * 60000]
        for i in due:   # draw the image for each due post, as the Queue would
            i["img"] = pg.evaluate("""async (key) => { const it = window.__QUEUE.find(x => x.key === key); if (!it) return null;
              if (it.file && !it.blob) { try { const r = await fetch(it.file); if (r.ok) it.blob = await r.blob(); } catch (e) {} }   // slate images are ready-made files
              for (let k = 0; k < 40 && !it.blob; k++) await new Promise(r => setTimeout(r, 250));   // the Queue draws each image itself
              let blob = it.blob; if (!blob) { const svg = it.svg || (it.make ? await it.make() : null); if (!svg) return null; try { blob = await window.__svgPng(svg, it.w, it.h); } catch (e) { return null; } }
              if (blob.size > 900000) { const img = new Image(); img.src = URL.createObjectURL(blob); await img.decode();
                const c = document.createElement('canvas'); c.width = it.w; c.height = it.h; c.getContext('2d').drawImage(img, 0, 0);
                blob = await new Promise(r => c.toBlob(r, 'image/jpeg', .88)); }
              const buf = new Uint8Array(await blob.arrayBuffer()); let s = ''; for (let i = 0; i < buf.length; i += 32768) s += String.fromCharCode(...buf.subarray(i, i + 32768));
              return {type: blob.type, b64: btoa(s)}; }""", i["key"])
        b.close()
    return due


def main():
    handle, pw = os.environ.get("BSKY_HANDLE"), os.environ.get("BSKY_APP_PASSWORD")
    if not os.path.exists(STATE):
        json.dump({}, open(STATE, "w"))
    if os.environ.get("BSKY_DRY"):   # test: show what would post, post nothing
        for i in queue_items():
            print("WOULD POST", i["label"], len(fit(i["text"])), "chars,", (len(i["img"]["b64"]) * 3 // 4 // 1024) if i.get("img") else 0, "KB image")
            print(fit(i["text"]))
        return 0
    if not handle or not pw:
        print("bluesky: no BSKY_APP_PASSWORD secret yet; nothing posted")
        return 0
    try:
        st = json.load(open(STATE))
    except Exception:
        st = {}
    d0 = dt.datetime.now(ZoneInfo("America/New_York")).date()   # the queue's day is Eastern time
    today = d0.isoformat()
    st = {k: v for k, v in st.items() if v >= (d0 - dt.timedelta(days=2)).isoformat()}
    due = [i for i in queue_items() if f"{today}:{i['key']}" not in st]
    due.sort(key=lambda i: i["t"])
    print(f"bluesky: {len(due)} posts due")
    if not due:
        json.dump(st, open(STATE, "w"))
        return 0
    sess = xrpc("com.atproto.server.createSession", {"identifier": handle, "password": pw})
    tok, did = sess["accessJwt"], sess["did"]
    try:   # never post the same thing twice, even if the posted list was lost on a restart
        feed = xrpc(f"app.bsky.feed.getAuthorFeed?actor={did}&limit=50", token=tok)
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).isoformat()
        seen = {(x["post"]["record"].get("text") or "").split("\n")[0] for x in feed.get("feed", [])
                if (x["post"]["record"].get("createdAt") or "") >= cut[:19]}   # only today's posts; daily posts can repeat their opening line
    except Exception:
        seen = set()
    for i in due[:MAX_PER_RUN]:
        text = fit(i["text"])
        if text.split("\n")[0] in seen:
            st[f"{today}:{i['key']}"] = today
            print("bluesky: already posted, skipping", i["label"])
            continue
        rec = {"$type": "app.bsky.feed.post", "text": text, "createdAt": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
               "langs": ["en"], "facets": facets(text)}
        if i.get("img"):
            blob = xrpc("com.atproto.repo.uploadBlob", raw=base64.b64decode(i["img"]["b64"]), token=tok, ctype=i["img"]["type"])["blob"]
            rec["embed"] = {"$type": "app.bsky.embed.images", "images": [{"image": blob, "alt": i["label"][:300],
                                                                           "aspectRatio": {"width": i["w"], "height": i["h"]}}]}
        r = xrpc("com.atproto.repo.createRecord", {"repo": did, "collection": "app.bsky.feed.post", "record": rec}, token=tok)
        st[f"{today}:{i['key']}"] = today
        print("bluesky: posted", i["label"], r.get("uri"))
        time.sleep(5)
    json.dump(st, open(STATE, "w"))
    return 0


def loop(minutes):
    """Stay awake and check every 20 minutes (GitHub's own timer is too unreliable for this), pulling fresh site data each time."""
    import subprocess
    end = time.time() + minutes * 60
    while True:
        subprocess.run(["git", "-C", ROOT, "pull", "-q", "--ff-only"], check=False)
        try:
            main()
        except Exception as x:   # one bad check never stops the loop
            print("bluesky: check failed:", x)
        if time.time() + 20 * 60 > end:
            return 0
        time.sleep(20 * 60)


if __name__ == "__main__":
    sys.exit(loop(float(os.environ["BSKY_LOOP_MIN"])) if os.environ.get("BSKY_LOOP_MIN") else main())
