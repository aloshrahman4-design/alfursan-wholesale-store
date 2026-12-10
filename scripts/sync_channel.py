"""Copy new posts from PUBLIC Telegram channels to the wholesale store.

No bot, no token, no Cloudinary, no Firebase key: it reads each channel's
public web page (https://t.me/s/<channel>), downloads the photos, and writes

    products.json  +  img/<channel>_<post>_<n>.jpg

to the `catalog` branch of this repository. index.html loads that file from
raw.githubusercontent.com and shows it together with the older products that
are in Firestore. The `catalog` branch is rewritten as a single commit every
time, so the repository does not grow with every photo, and `main` (what
Netlify deploys) is never touched by the sync.

Channels and their settings are in catalog/config.json:

    "mode": "photos"  every photo is a separate model (one product per photo)
    "mode": "albums"  one product per album
    "category"        the section the products go in
    "since"           posts older than this are ignored
    "keep_days"       products older than this are dropped from the site

A post containing #مخفي or #hide is skipped. Edited/deleted posts from the
last days are picked up because the recent pages are re-read on every run.

Run:  python scripts/sync_channel.py            (one sync)
      python scripts/sync_channel.py --watch 330 (check every minute, 330 min)
Python standard library only (Pillow, if installed, makes the photos smaller).
"""

import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "catalog", "config.json")
DATA = os.environ.get("CATALOG_DIR") or os.path.join(ROOT, "data")  # checkout of the catalog branch
IMG_DIR = os.path.join(DATA, "img")
PRODUCTS_PATH = os.path.join(DATA, "products.json")
STATE_PATH = os.path.join(DATA, "state.json")
DATA_BRANCH = "catalog"

UA = "Mozilla/5.0 (compatible; store-catalog-sync/2.0)"
MAX_IMAGES = 10
LOOKBACK_DAYS = 4        # after the first import, re-read the last few days only
PHOTO_KEY = 100          # photo-mode product key = post id * 100 + photo number


def log(*a):
    print(*a, flush=True)


def fetch(url, binary=False, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
                return data if binary else data.decode("utf-8", "replace")
        except Exception as e:  # network hiccup: back off and retry
            last = e
            time.sleep(2 * (i + 1))
    raise last


def parse_dt(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


# ───────────────────────── reading the channel page ─────────────────────────

def clean_text(fragment):
    s = re.sub(r"<br\s*/?>", "\n", fragment or "")
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    s = re.sub(r"[ \t‏‎]+", " ", s)
    return "\n".join(line.strip() for line in s.split("\n")).strip()


def parse_page(page_html):
    """Return (posts, id_of_the_previous_page). Each post is one message or album."""
    posts = []
    for ch in page_html.split('class="tgme_widget_message_wrap')[1:]:
        m = re.search(r'data-post="([^"/]+)/(\d+)"', ch)
        if not m:
            continue
        tm = re.search(r'<time[^>]*datetime="([^"]+)"', ch)
        txt = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', ch, re.S)
        photos = re.findall(
            r'tgme_widget_message_photo_wrap[^"]*"[^>]*?background-image:url\(\'([^\']+)\'\)', ch)
        thumbs = re.findall(  # a video post: its thumbnail is the picture
            r'tgme_widget_message_video_thumb"[^>]*?background-image:url\(\'([^\']+)\'\)', ch)
        # each photo of an album links to its own message id
        ids = [int(x) for x in re.findall(r'href="https://t\.me/[^/"]+/(\d+)\?single"', ch)]
        images = list(dict.fromkeys(photos + thumbs))[:MAX_IMAGES]
        posts.append({"id": int(m.group(2)), "date": tm.group(1) if tm else "",
                      "text": clean_text(txt.group(1)) if txt else "",
                      "images": images, "ids": ids})
    prev = re.search(r'<link rel="prev" href="[^"]*before=(\d+)"', page_html)
    return posts, (int(prev.group(1)) if prev else None)


def read_channel(channel, stop_at, max_pages):
    found, before, pages, complete = {}, None, 0, False
    while pages < max_pages:
        page_posts, prev = parse_page(
            fetch(f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")))
        pages += 1
        for p in page_posts:
            found[p["id"]] = p
        oldest = parse_dt(min(page_posts, key=lambda p: p["id"])["date"]) if page_posts else None
        if not page_posts or prev is None or (oldest and oldest < stop_at):
            complete = True
            break
        before = prev
    return sorted(found.values(), key=lambda p: p["id"]), pages, complete


# ────────────────────────────── making products ──────────────────────────────

def shrink(path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((1000, 1000))
            im.save(path, "JPEG", quality=78, optimize=True, progressive=True)
    except Exception:
        pass  # Pillow missing or odd file: keep the original


def save_image(name, url):
    """Download once; return the path relative to the catalog branch, or None."""
    rel = f"img/{name}.jpg"
    full = os.path.join(DATA, rel)
    if not os.path.exists(full):
        try:
            data = fetch(url, binary=True)
        except Exception as e:
            log(f"  ! photo {name} failed: {e}")
            return None
        with open(full, "wb") as f:
            f.write(data)
        shrink(full)
    return rel


def hidden(post):
    return bool(re.search(r"#(مخفي|hide)", post["text"]))


def build_products(ch, posts):
    out = {}
    for post in posts:
        if not post["images"] or hidden(post):
            continue
        base = f"{ch['name']}_{post['id']}"
        if ch["mode"] == "photos":
            for i, url in enumerate(post["images"]):
                path = save_image(f"{base}_{i}", url)
                if not path:
                    continue
                msg = post["ids"][i] if i < len(post["ids"]) else post["id"] + i
                key = post["id"] * PHOTO_KEY + i
                out[key] = product(ch, key, [path], post, msg)
        else:
            paths = [p for p in (save_image(f"{base}_{i}", u) for i, u in enumerate(post["images"])) if p]
            if paths:
                key = post["id"] * PHOTO_KEY
                out[key] = product(ch, key, paths, post, post["id"])
    return out


def product(ch, key, images, post, msg_id):
    return {"key": key, "id": f"tg_{ch['name']}_{key}", "channel": ch["name"],
            "name": "موديل جديد", "description": "", "category": ch["category"],
            "images": images, "video": "", "createdAt": post["date"],
            "link": f"https://t.me/{ch['name']}/{msg_id}"}


# ─────────────────────────────────── sync ───────────────────────────────────

def load_config():
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    channels = []
    for it in cfg.get("channels", []):
        name = re.sub(r"^(https?://)?t\.me/(s/)?", "", str(it.get("channel", "")).strip().lstrip("@")).strip("/")
        if name and name not in [c["name"] for c in channels]:
            channels.append({"name": name, "since": parse_dt(it.get("since")) or datetime(1970, 1, 1, tzinfo=timezone.utc),
                             "mode": it.get("mode", "photos"), "category": it.get("category", "منوعات")})
    return channels, float(cfg.get("keep_days", 45))


def sync():
    channels, keep_days = load_config()
    os.makedirs(IMG_DIR, exist_ok=True)
    try:
        state = json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception:
        state = {}
    try:
        old = json.load(open(PRODUCTS_PATH, encoding="utf-8"))
    except Exception:
        old = []
    now = time.time()
    oldest_kept = datetime.fromtimestamp(now - keep_days * 86400, timezone.utc)

    products = []
    for ch in channels:
        mine = {p["key"]: p for p in old if p.get("channel") == ch["name"]}
        st = state.get(ch["name"], {})
        if st.get("mode") != ch["mode"]:  # first run, or the channel's mode changed
            st, mine = {"mode": ch["mode"]}, {}
        start = max(ch["since"], oldest_kept)
        stop_at = start if not st.get("imported") else max(
            start, datetime.fromtimestamp(now - LOOKBACK_DAYS * 86400, timezone.utc))
        try:
            posts, pages, complete = read_channel(ch["name"], stop_at, 10 if st.get("imported") else 200)
        except Exception as e:
            log(f"[{ch['name']}] ! could not read the channel: {e}")
            posts, complete = [], False
        if not posts:
            log(f"[{ch['name']}] no posts read — is t.me/{ch['name']} public? Keeping its products.")
            products.extend(mine.values())
            state[ch["name"]] = st
            continue
        log(f"[{ch['name']}] {len(posts)} posts ({pages} pages), newest #{posts[-1]['id']} at {posts[-1]['date'][:16]}")
        window = [p for p in posts if (parse_dt(p["date"]) or start) >= start]
        if not complete:
            # the oldest page read may start in the middle of an album: keep what we had for it
            first = window[0]["id"] if window else posts[-1]["id"] + 1
            window = [p for p in window if p["id"] > first]
        lo = window[0]["id"] if window else posts[-1]["id"] + 1
        merged = {k: v for k, v in mine.items() if k // PHOTO_KEY < lo}
        merged.update(build_products(ch, window))
        products.extend(merged.values())
        if complete:
            st["imported"] = True
        state[ch["name"]] = st

    products = [p for p in products if (parse_dt(p["createdAt"]) or oldest_kept) >= oldest_kept]
    products.sort(key=lambda p: (p["createdAt"], p["key"]), reverse=True)

    used = {os.path.basename(i) for p in products for i in p["images"]}
    for fn in os.listdir(IMG_DIR):
        if fn not in used:
            os.remove(os.path.join(IMG_DIR, fn))

    new_json = json.dumps(products, ensure_ascii=False, indent=0) + "\n"
    changed = not os.path.exists(PRODUCTS_PATH) or open(PRODUCTS_PATH, encoding="utf-8").read() != new_json
    if changed:
        with open(PRODUCTS_PATH, "w", encoding="utf-8") as f:
            f.write(new_json)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    log(f"products.json: {len(products)} products" + ("" if changed else " (no change)"))
    return changed


# ─────────────────────── publishing to the catalog branch ───────────────────────

def git(*args):
    return subprocess.run(["git", *args], cwd=DATA, capture_output=True, text=True)


def publish():
    """Replace the catalog branch with ONE commit holding the current files."""
    git("checkout", "-q", "--orphan", "next")
    git("add", "-A")
    if git("commit", "-q", "-m", "Catalog from the Telegram channels").returncode != 0:
        log("  ! nothing to commit")
        return
    for _ in range(4):
        if git("push", "-q", "-f", "origin", f"next:{DATA_BRANCH}").returncode == 0:
            log("  published to the site")
            git("branch", "-q", "-M", "next", DATA_BRANCH)
            return
        time.sleep(5)
    log("  ! push failed, will retry next round")


def first_pages_signature(channels):
    parts = []
    for ch in channels:
        try:
            parts.append(fetch(f"https://t.me/s/{ch['name']}"))
        except Exception as e:
            parts.append(f"error {e}")
    sig = [[(p["id"], p["text"], p["images"]) for p in parse_page(x)[0]] for x in parts]
    return hashlib.sha1(json.dumps(sig, ensure_ascii=False).encode()).hexdigest()


def watch(minutes, every=60, full_every=15 * 60):
    end = time.time() + minutes * 60
    last_sig, last_full = None, 0.0
    while time.time() < end:
        try:
            channels, _ = load_config()
            sig = first_pages_signature(channels)
            if sig != last_sig or time.time() - last_full > full_every:
                log(datetime.now(timezone.utc).strftime("%H:%M:%S"),
                    "channel changed" if sig != last_sig else "periodic check")
                if sync():
                    publish()
                last_sig, last_full = sig, time.time()
        except Exception as e:
            log("  ! round failed:", e)
        time.sleep(every)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--watch":
        watch(float(sys.argv[2]))
    else:
        if sync() and os.environ.get("PUBLISH"):
            publish()
