"""
Skimmer: collects final download links by following
listing -> card -> download button -> option -> generate -> server link.

Storage: MongoDB (local, or a free MongoDB Atlas cluster).
    Set MONGODB_URI in the environment (or pass --mongo-uri).
    Default: mongodb://localhost:27017

Setup:
    uv init skimmer && cd skimmer
    uv add playwright pymongo
    uv run playwright install chromium

Usage:
    uv run skimmer.py --base https://REAL-SITE --pages 1 --headed
    MONGODB_URI="mongodb+srv://user:pass@cluster/..." uv run skimmer.py --base https://REAL-SITE --pages 50
    uv run skimmer.py --base https://REAL-SITE --pages 1 --csv links.csv   # also export a CSV
"""

import argparse
import csv
import os
import random
from datetime import datetime, timezone
import time

from playwright.sync_api import sync_playwright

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
        self.label = f"MongoDB ({db_name}.{collection})"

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


# ---- Step 1: listing pages -> cards ------------------------------------------
def collect_cards(page, base, start, pages):
    cards, seen = [], set()
    for n in range(start, start + pages):
        url = f"{base}/" if n == 1 else f"{base}/page/{n}/"
        resp = page.goto(url, wait_until="domcontentloaded")
        if resp is None or resp.status >= 400:
            print(f"Listing page {n}: HTTP {resp.status if resp else '?'}, stopping.")
            break
        found = page.eval_on_selector_all(
            CARD_LINK_SEL,
            "els => els.map(e => ({title: e.textContent.trim(), url: e.href}))",
        )
        found = [
            c for c in found if c["url"] not in seen and not c["url"].endswith("#")
        ]
        if not found:
            print(f"Listing page {n}: no cards, stopping.")
            break
        for c in found:
            seen.add(c["url"])
        cards += found
        print(f"Listing page {n}: {len(found)} cards")
        pause(1.5, 3)
    return cards


# ---- Step 2: card -> options page --------------------------------------------
def open_download_page(page, card_url, index):
    page.goto(card_url, wait_until="domcontentloaded")
    btn = page.locator(QUALITY_BTN_SEL).nth(index)
    try:
        with page.context.expect_page(timeout=4000) as info:
            btn.click()
        target = info.value  # click opened a new tab
    except Exception:
        target = page  # same-tab redirect
    target.wait_for_load_state("domcontentloaded")
    return target


# ---- Step 3: options page -> generate page -----------------------------------
def pick_option(page, preferred):
    options = page.locator(OPTION_SEL)
    wanted = options.filter(has_text=preferred)
    link = wanted.first if wanted.count() else options.first
    href = link.get_attribute("href")

    if href and href != "#" and not href.startswith("javascript"):
        page.goto(href, wait_until="domcontentloaded")
        return page

    with page.context.expect_page() as info:
        link.click()
    target = info.value
    target.wait_for_load_state("domcontentloaded")
    return target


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
    page.wait_for_selector(GEN_BTN_SEL, state="visible", timeout=30000)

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


# ---- Main --------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Skimmer: collect final download links.")
    ap.add_argument("--base", required=True, help="Site root, e.g. https://example.com")
    ap.add_argument(
        "--start", type=int, default=1, help="First listing page (default 1)"
    )
    ap.add_argument(
        "--pages", type=int, default=1, help="How many listing pages (default 1)"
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
        "--csv", default="", help="Also export the table to this CSV after the run"
    )
    ap.add_argument("--headed", action="store_true", help="Show the browser window")
    ap.add_argument(
        "--delay", type=float, default=2.0, help="Base delay between items, seconds"
    )
    args = ap.parse_args()

    base = args.base.rstrip("/")
    args.preferred = args.preferred.strip()
    args.server = args.server.strip()
    q_filter = [q.strip().lower() for q in args.qualities.split(",") if q.strip()]

    store = Store(args.mongo_uri, args.db_name, args.collection)
    done = store.done()
    print(f"Storage: {store.label} | {len(done)} links already saved\n")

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

        cards = collect_cards(page, base, args.start, args.pages)
        print(f"\nTotal cards: {len(cards)}\n")

        ok = fail = 0
        for card in cards:
            try:
                page.goto(card["url"], wait_until="domcontentloaded")
                qualities = page.eval_on_selector_all(
                    QUALITY_BTN_SEL, "els => els.map(e => e.textContent.trim())"
                )
            except Exception as e:
                print("FAIL (card)", card["title"], e)
                fail += 1
                continue

            for i, quality in enumerate(qualities):
                if q_filter and not any(q in quality.lower() for q in q_filter):
                    continue
                if (card["url"], quality) in done:
                    continue

                try:
                    options_page = open_download_page(page, card["url"], i)
                    gen_page = pick_option(options_page, args.preferred)
                    link, servers = generate_and_extract(gen_page, context, args.server)
                    extra = (
                        " | ".join(f"{l}: {h}" for l, h in servers)
                        if args.servers
                        else ""
                    )
                    store.save(card["url"], card["title"], quality, link, extra)
                    done.add((card["url"], quality))
                    ok += 1
                    print("OK  ", card["title"], "|", quality)
                except Exception as e:
                    fail += 1
                    print(
                        "FAIL", card["title"], "|", quality, "|", str(e).splitlines()[0]
                    )
                finally:
                    close_extra_tabs(context, keep=page)
                pause(args.delay, args.delay + 2)

        browser.close()

    if args.csv:
        store.export_csv(args.csv)
        print(f"Exported CSV -> {args.csv}")
    print(
        f"\nDone. {ok} saved this run, {fail} failed, {store.count()} total in MongoDB."
    )
    store.close()


if __name__ == "__main__":
    main()
