"""
Skimmer: collects final download links by following
listing -> card -> download button -> option -> generate -> server link.

Storage: MongoDB (local, or a free MongoDB Atlas cluster).
    Put MONGODB_URI in a .env file next to this script (see .env.example),
    or set it as an environment variable, or pass --mongo-uri.
    Default if none is set: mongodb://localhost:27017

Setup:
    uv init skimmer && cd skimmer
    uv add playwright pymongo python-dotenv
    uv run playwright install chromium

Usage:
    uv run skimmer.py --base https://REAL-SITE --pages 1 --headed   # test one page
    uv run skimmer.py --base https://REAL-SITE --pages 50            # 50 pages, one by one
    uv run skimmer.py --base https://REAL-SITE --pages 1 --csv links.csv   # also export a CSV
"""

import argparse
import csv
import os
import random
from datetime import datetime, timezone
import time

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

try:  # load MONGODB_URI etc. from a local .env file (real env vars still win)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ---- Selectors (taken from the HTML you shared) -----------------------------
CARD_LINK_SEL = "article.generate-columns h2.entry-title a"
QUALITY_BTN_SEL = "div.xp-download-wrap a.xp-download-btn"
OPTION_SEL = 'div.entry-inner p a[target="_blank"][rel*="nofollow"]'
GEN_BTN_SEL = "button#download"
SERVER_SEL = 'a.btn.btn-success.btn-lg[target="_blank"]'

COLUMNS = ["card_url", "title", "quality", "download_link", "servers"]


# ---- Storage (MongoDB) ---------------------------------------------------------
class Store:
    """Saves one document per (card_url, quality)."""

    def __init__(self, uri, db_name="skimmer", collection="links", client=None):
        if client is None:
            from pymongo import MongoClient

            client = MongoClient(uri, serverSelectionTimeoutMS=8000)
            client.admin.command("ping")  # fail fast if the URI is wrong
        self.client = client
        self.col = client[db_name][collection]
        self.col.create_index([("card_url", 1), ("quality", 1)], unique=True)
        self.meta = client[db_name]["meta"]
        self.label = f"MongoDB ({db_name}.{collection})"

    def get_progress(self, base):
        """Last listing page fully completed for this site (0 if none)."""
        d = self.meta.find_one({"_id": base})
        return d["last_page"] if d else 0

    def set_progress(self, base, page_no):
        self.meta.update_one(
            {"_id": base}, {"$set": {"last_page": page_no}}, upsert=True
        )

    def done(self):
        cur = self.col.find({}, {"card_url": 1, "quality": 1, "_id": 0})
        return {(d["card_url"], d["quality"]) for d in cur}

    def save(self, card_url, title, quality, link, servers):
        self.col.update_one(
            {"card_url": card_url, "quality": quality},
            {
                "$set": {"title": title, "download_link": link, "servers": servers},
                "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )

    def export_csv(self, path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(COLUMNS)
            for d in self.col.find().sort("created_at", 1):
                w.writerow([d.get(c, "") for c in COLUMNS])

    def count(self):
        return self.col.count_documents({})

    def close(self):
        self.client.close()


# ---- Helpers -----------------------------------------------------------------
def pause(lo, hi):
    time.sleep(random.uniform(lo, hi))


def close_extra_tabs(context, keep):
    for pg in list(context.pages):
        if pg != keep:
            try:
                pg.close()
            except Exception:
                pass


# ---- Step 1: ONE listing page -> cards ----------------------------------------
def get_page_cards(page, base, n):
    """Cards on listing page n, or None when there are no more pages."""
    url = f"{base}/" if n == 1 else f"{base}/page/{n}/"
    resp = page.goto(url, wait_until="domcontentloaded")
    if resp is None or resp.status >= 400:
        print(f"Listing page {n}: HTTP {resp.status if resp else '?'}, no more pages.")
        return None
    found = page.eval_on_selector_all(
        CARD_LINK_SEL,
        "els => els.map(e => ({title: e.textContent.trim(), url: e.href}))",
    )
    seen, cards = set(), []
    for c in found:
        if c["url"] not in seen and not c["url"].endswith("#"):
            seen.add(c["url"])
            cards.append(c)
    if not cards:
        print(f"Listing page {n}: no cards, no more pages.")
        return None
    return cards


# ---- Step 2: card -> options page --------------------------------------------
def find_options_page(context, deadline_s=25):
    """Poll every open tab until one shows the options list (handles slow
    new tabs, same-tab redirects and ad tabs that open first)."""
    end = time.time() + deadline_s
    while time.time() < end:
        for pg in list(context.pages):
            try:
                if pg.locator(OPTION_SEL).count() > 0:
                    return pg
            except Exception:
                pass
        time.sleep(0.5)
    return None


def open_download_page(page, card_url, index):
    context = page.context
    page.goto(card_url, wait_until="domcontentloaded")
    btn = page.locator(QUALITY_BTN_SEL).nth(index)
    btn.wait_for(state="visible", timeout=20000)
    try:
        with context.expect_page(timeout=15000):  # click may open a new tab
            btn.click(timeout=15000)
    except PWTimeout:
        pass  # no new tab: same-tab redirect or slow load
    target = find_options_page(context)
    if target is None:
        raise RuntimeError(
            "options list never appeared after clicking the download button"
        )
    target.wait_for_load_state("domcontentloaded")
    return target


# ---- Step 3: options page -> generate page -----------------------------------
def pick_option(page, preferred):
    options = page.locator(OPTION_SEL)
    wanted = options.filter(has_text=preferred)
    link = wanted.first if wanted.count() else options.first
    href = link.get_attribute("href", timeout=5000)

    if href and href != "#" and not href.startswith("javascript"):
        page.goto(href, wait_until="domcontentloaded")
        return page

    with page.context.expect_page(timeout=15000) as info:
        link.click(timeout=10000)
    target = info.value
    target.wait_for_load_state("domcontentloaded")
    return target


# ---- Debug helper: what did the site actually show us? -----------------------
def dump_state(context, tag, save_dir=""):
    for i, pg in enumerate(list(context.pages)):
        try:
            text = " ".join(pg.inner_text("body", timeout=2000).split())[:160]
            print(
                f"      [debug] tab{i}: {pg.url} | title={pg.title()!r} | text={text!r}"
            )
            if save_dir:
                os.makedirs(save_dir, exist_ok=True)
                base = os.path.join(save_dir, f"{tag}_tab{i}")
                pg.screenshot(path=base + ".png")
                with open(base + ".html", "w", encoding="utf-8") as f:
                    f.write(pg.content())
        except Exception:
            pass


# ---- Bot-check detection (detect and back off; we do not try to defeat it) ----
class BotCheck(Exception):
    """The site is showing a security / bot verification page."""


def is_challenge(page):
    try:
        title = (page.title() or "").lower()
        if "just a moment" in title or "attention required" in title:
            return True
        text = " ".join(page.inner_text("body", timeout=1500).split()).lower()[:400]
        return any(
            k in text
            for k in (
                "performing security verification",
                "verify you are human",
                "checking your browser",
                "security check to access",
            )
        )
    except Exception:
        return False


# ---- Step 4 + 5: click generate, read the server button's href ---------------
SERVERS_READY_JS = """
(sel) => [...document.querySelectorAll(sel)].some(
    a => /^https?:/i.test(a.getAttribute('href') || '')
)
"""
SERVERS_JS = """
(sel) => [...document.querySelectorAll(sel)].map(a => ({
    id: a.id || '',
    label: a.textContent.trim(),
    href: a.getAttribute('href') || ''
})).filter(x => /^https?:/i.test(x.href))
"""


def generate_and_extract(page, context, server_name):
    """Click Generate, then READ (never click) the href of the chosen server button."""
    end, seen_challenge = time.time() + 30, None
    while True:
        if page.locator(GEN_BTN_SEL).is_visible():
            break
        if is_challenge(page):
            seen_challenge = seen_challenge or time.time()
            if time.time() - seen_challenge > 6:
                raise BotCheck(f"security verification page at {page.url}")
        else:
            seen_challenge = None
        if time.time() > end:
            raise RuntimeError("generate button never appeared")
        time.sleep(0.5)

    def close_stray(p):
        if p != page:
            try:
                p.close()
            except Exception:
                pass

    context.on("page", close_stray)
    try:
        ready = False
        for _ in range(3):  # first click is sometimes eaten by an ad
            if page.locator(GEN_BTN_SEL).is_visible():
                page.click(GEN_BTN_SEL)
            try:
                page.wait_for_function(SERVERS_READY_JS, arg=SERVER_SEL, timeout=8000)
                ready = True
                break
            except Exception:
                continue
        if not ready:
            raise RuntimeError("server links never appeared")
    finally:
        context.remove_listener("page", close_stray)

    servers = page.evaluate(SERVERS_JS, SERVER_SEL)
    if not servers:
        raise RuntimeError("no server links found")

    chosen = next(
        (s for s in servers if server_name.lower() in s["label"].lower()), None
    )
    if chosen is None:
        chosen = next((s for s in servers if s["id"] == "fsl"), servers[0])
    return chosen["href"], [(s["label"], s["href"]) for s in servers]


# ---- Process one card (all its qualities) -----------------------------------
def process_card(page, context, card, args, store, done, q_filter):
    ok = fail = 0
    try:
        page.goto(card["url"], wait_until="domcontentloaded")
        qualities = page.eval_on_selector_all(
            QUALITY_BTN_SEL, "els => els.map(e => e.textContent.trim())"
        )
    except Exception as e:
        print("  FAIL (card)", card["title"], "|", str(e).splitlines()[0])
        return 0, 1

    for i, quality in enumerate(qualities):
        if q_filter and not any(q in quality.lower() for q in q_filter):
            continue
        if (card["url"], quality) in done:
            continue
        try:
            options_page = open_download_page(page, card["url"], i)
            gen_page = pick_option(options_page, args.preferred)
            link, servers = generate_and_extract(gen_page, context, args.server)
            extra = " | ".join(f"{l}: {h}" for l, h in servers) if args.servers else ""
            store.save(card["url"], card["title"], quality, link, extra)
            done.add((card["url"], quality))
            ok += 1
            args.blocks = 0
            print("  OK  ", card["title"], "|", quality)
        except Exception as e:
            fail += 1
            args.blocks = args.blocks + 1 if isinstance(e, BotCheck) else 0
            print("  FAIL", card["title"], "|", quality, "|", str(e).splitlines()[0])
            dump_state(
                context,
                f"fail_{fail}_{int(time.time())}",
                "debug" if args.debug else "",
            )
        finally:
            close_extra_tabs(context, keep=page)
        if args.blocks >= args.max_blocks:
            break  # stop hammering a site that is challenging us
        pause(args.delay, args.delay + 2)
    return ok, fail


# ---- Main --------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Skimmer: collect final download links, page by page."
    )
    ap.add_argument("--base", required=True, help="Site root, e.g. https://example.com")
    ap.add_argument(
        "--start",
        type=int,
        default=0,
        help="First listing page. Default 0 = resume after the last completed page",
    )
    ap.add_argument(
        "--pages",
        type=int,
        default=50,
        help="How many listing pages to process (default 50)",
    )
    ap.add_argument(
        "--server",
        default="FSL Server",
        help="Server button text whose link to save (default 'FSL Server')",
    )
    ap.add_argument(
        "--preferred",
        default="V-Cloud [Resumable]",
        help="Option text to pick on the options page",
    )
    ap.add_argument(
        "--qualities",
        default="",
        help="Only these qualities, comma-separated, e.g. 720p",
    )
    ap.add_argument(
        "--servers",
        action="store_true",
        help="Also save every server link in an extra column",
    )
    ap.add_argument(
        "--mongo-uri",
        default=os.environ.get("MONGODB_URI", "mongodb://localhost:27017"),
        help="MongoDB connection string (default: $MONGODB_URI or localhost)",
    )
    ap.add_argument("--db-name", default="skimmer", help="MongoDB database name")
    ap.add_argument("--collection", default="links", help="MongoDB collection name")
    ap.add_argument(
        "--csv", default="", help="Also export the collection to this CSV after the run"
    )
    ap.add_argument("--headed", action="store_true", help="Show the browser window")
    ap.add_argument(
        "--max-blocks",
        type=int,
        default=3,
        help="Stop the run after this many bot-check pages in a row (default 3)",
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        help="On failure, also save screenshots + HTML to ./debug",
    )
    ap.add_argument(
        "--delay", type=float, default=2.0, help="Base delay between items, seconds"
    )
    args = ap.parse_args()
    args.blocks = 0

    base = args.base.rstrip("/")
    args.preferred = args.preferred.strip()
    args.server = args.server.strip()
    q_filter = [q.strip().lower() for q in args.qualities.split(",") if q.strip()]

    store = Store(args.mongo_uri, args.db_name, args.collection)
    done = store.done()
    start = args.start if args.start > 0 else store.get_progress(base) + 1
    last = start + args.pages - 1
    print(f"Storage: {store.label} | {len(done)} links already saved")
    print(f"Processing listing pages {start} to {last}, one page at a time\n")

    ok = fail = 0
    clean = True  # True while every page so far finished with no failures
    reached_end = False

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not args.headed,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],  # needed in Docker / low memory
        )
        context = browser.new_context()
        page = context.new_page()

        for n in range(start, last + 1):
            try:
                cards = get_page_cards(page, base, n)
            except Exception as e:
                print(
                    f"Listing page {n}: error loading it ({str(e).splitlines()[0]}). Stopping."
                )
                break
            if cards is None:
                reached_end = True
                break

            print(f"=== Page {n}/{last}: {len(cards)} cards ===")
            page_ok = page_fail = 0
            for card in cards:
                o, f_ = process_card(page, context, card, args, store, done, q_filter)
                page_ok += o
                page_fail += f_
                if args.blocks >= args.max_blocks:
                    break
            ok += page_ok
            fail += page_fail

            if args.blocks >= args.max_blocks:
                print(
                    f"\nSTOPPED: the site showed its security verification page "
                    f"{args.blocks} times in a row. Not continuing from this network."
                )
                break

            if page_fail == 0 and clean:
                store.set_progress(base, n)  # safe resume point
            else:
                clean = False  # a failed page is retried on the next run
            print(f"--- Page {n} done: {page_ok} saved, {page_fail} failed ---\n")
            pause(1.5, 3)

        browser.close()

    if args.csv:
        store.export_csv(args.csv)
        print(f"Exported CSV -> {args.csv}")
    if reached_end:
        print("Reached the last page of the site.")
    print(
        f"Done. {ok} saved this run, {fail} failed, {store.count()} total in MongoDB."
    )
    if fail:
        print("Some items failed. Run again to retry them (saved ones are skipped).")
    store.close()


if __name__ == "__main__":
    main()
