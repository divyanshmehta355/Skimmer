"""
Skimmer: collects final download links by following
listing -> card -> download button -> option -> generate -> server link.

Light on resources: ONE shared Chromium, a few isolated browser contexts
(one per worker), images/fonts/media skipped, contexts recycled regularly.
Also: pipelined listing pages, batched MongoDB writes, resume, live dashboard (rich),
and a startup menu that can wipe the database and re-scrape from page 1.

Platform sync: before a card is scraped, its title is normalised (trim + lowercase) and looked up
in the backend-owned `synced_titles` collection. Titles already there are skipped. That
collection is READ-ONLY for Skimmer: it is only ever queried, never written, indexed or dropped.

Storage: MongoDB (local or Atlas). Put MONGODB_URI in a .env file
(see .env.example), or set it as an environment variable, or pass --mongo-uri.

Setup:
    uv add playwright pymongo python-dotenv rich
    uv run playwright install chromium

Usage:
    uv run skimmer.py --base https://REAL-SITE --pages 1 --start 1 --headed   # test
    uv run skimmer.py --base https://REAL-SITE --pages 500                    # full run
    uv run skimmer.py --base https://REAL-SITE --pages 500 --plain            # no dashboard
    uv run skimmer.py --base https://REAL-SITE --pages 500 --wipe             # wipe DB, restart at page 1
"""

import argparse
import asyncio
import collections
import csv
import json
import os
import random
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone

from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright

try:  # load MONGODB_URI etc. from a local .env file (real env vars still win)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    import rich  # noqa: F401

    HAS_RICH = True
except ImportError:
    HAS_RICH = False

# ---- Selectors (taken from the HTML you shared) -----------------------------
CARD_LINK_SEL = "article.generate-columns h2.entry-title a"
QUALITY_BTN_SEL = "div.xp-download-wrap a.xp-download-btn"
OPTION_SEL = 'div.entry-inner p a[target="_blank"][rel*="nofollow"]'
GEN_BTN_SEL = "button#download"
SERVER_SEL = 'a.btn.btn-success.btn-lg[target="_blank"]'

# Only these servers are ever saved, in priority order. Anything else is ignored.
ALLOWED_SERVERS = ("FSL Server", "FSLv2 Server")

COLUMNS = ["card_url", "title", "quality", "server", "download_link"]


def fmt_dur(sec):
    sec = int(max(sec, 0))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ==== UI ========================================================================
class PlainUI:
    """Simple line-by-line output (used with --plain, or when not in a terminal)."""

    def start(self, info):
        print(
            f"Site: {info['site']} | Storage: {info['storage']} | {info['workers']} worker(s)"
        )
        print(f"Listing pages {info['start']} to {info['last']}\n")

    def stop(self):
        pass

    def update(self, **kw):
        pass

    def worker_init(self, name):
        pass

    def worker(self, name, status, detail=""):
        pass

    def worker_result(self, name, ok, fail):
        pass

    def log(self, level, text):
        print(f"[{datetime.now():%H:%M:%S}] {level.upper():5} {text}", flush=True)

    def summary(self, s):
        print(
            f"\nDone in {fmt_dur(s['elapsed'])}. {s['saved']} saved this run, "
            f"{s['failed']} failed, {s.get('skipped', 0)} skipped (already on the platform), "
            f"{s['total']} total in MongoDB."
        )
        for line in s.get("notes", []):
            print(line)


LEVELS = {  # icon, style
    "ok": ("✔", "green"),
    "fail": ("✘", "red"),
    "info": ("•", "cyan"),
    "page": ("▣", "magenta"),
    "warn": ("!", "yellow"),
    "debug": ("…", "dim"),
}


class RichUI:
    """Live terminal dashboard."""

    def __init__(self, console=None):
        from rich.console import Console

        self.console = console or Console()
        self.lock = threading.Lock()
        self.t0 = time.time()
        self.info = {}
        self.stats = dict(
            saved=0,
            failed=0,
            pages_done=0,
            total_pages=1,
            current_page=0,
            blocks=0,
            max_blocks=3,
            buffered=0,
            skipped=0,
        )
        self.workers = {}
        self.logs = collections.deque(maxlen=14)
        self.live = None

    def start(self, info):
        from rich.live import Live

        self.info = info
        self.t0 = time.time()
        self.live = Live(
            get_renderable=self.render,
            console=self.console,
            refresh_per_second=8,
            transient=False,
        )
        self.live.start()

    def stop(self):
        if self.live:
            self.live.stop()
            self.live = None

    def update(self, **kw):
        with self.lock:
            self.stats.update(kw)

    def worker_init(self, name):
        from rich.spinner import Spinner

        with self.lock:
            self.workers[name] = dict(
                active=False,
                detail="",
                ok=0,
                fail=0,
                spinner=Spinner("dots", text="", style="cyan"),
            )

    def worker(self, name, status, detail=""):
        from rich.text import Text

        with self.lock:
            w = self.workers.get(name)
            if not w:
                return
            w["active"] = bool(status)
            w["detail"] = detail
            w["spinner"].update(text=Text(" " + status, style="cyan"))

    def worker_result(self, name, ok, fail):
        with self.lock:
            w = self.workers.get(name)
            if w:
                w["ok"] += ok
                w["fail"] += fail

    def log(self, level, text):
        with self.lock:
            self.logs.append((datetime.now().strftime("%H:%M:%S"), level, text))

    def render(self):
        from rich import box
        from rich.align import Align
        from rich.console import Group
        from rich.panel import Panel
        from rich.progress_bar import ProgressBar
        from rich.table import Table
        from rich.text import Text

        with self.lock:
            st = dict(self.stats)
            info = dict(self.info)
            workers = {k: dict(v) for k, v in self.workers.items()}
            logs = list(self.logs)

        elapsed = time.time() - self.t0
        rate = st["saved"] / max(elapsed / 60, 1 / 60)
        done, total = st["pages_done"], max(st["total_pages"], 1)
        eta = fmt_dur((total - done) * (elapsed / done)) if done else "…"

        header = Panel(
            Align.center(
                Group(
                    Text.assemble(
                        ("◆ SKIMMER", "bold magenta"), ("  link crawler", "dim")
                    ),
                    Text(
                        f"{info.get('site', '')}  ·  {info.get('storage', '')}  ·  "
                        f"{info.get('workers', '')} workers",
                        style="cyan",
                    ),
                )
            ),
            box=box.ROUNDED,
            border_style="magenta",
        )

        bar = ProgressBar(
            total=total,
            completed=min(done, total),
            width=None,
            complete_style="magenta",
            finished_style="green",
        )
        grid = Table.grid(expand=True, padding=(0, 2))
        for _ in range(4):
            grid.add_column()
        grid.add_row(
            Text.assemble(("Saved   ", "dim"), (str(st["saved"]), "bold green")),
            Text.assemble(
                ("Failed  ", "dim"),
                (str(st["failed"]), "bold red" if st["failed"] else "bold"),
            ),
            Text.assemble(("Rate  ", "dim"), (f"{rate:.1f} links/min", "bold cyan")),
            Text.assemble(("Elapsed  ", "dim"), (fmt_dur(elapsed), "bold")),
        )
        grid.add_row(
            Text.assemble(
                ("Page    ", "dim"), (f"{st['current_page']}", "bold magenta")
            ),
            Text.assemble(("Pages done  ", "dim"), (f"{done}/{total}", "bold")),
            Text.assemble(("ETA   ", "dim"), (eta, "bold")),
            Text.assemble(
                ("Bot checks  ", "dim"),
                (
                    f"{st['blocks']}/{st['max_blocks']}",
                    "bold yellow" if st["blocks"] else "bold",
                ),
            ),
        )
        grid.add_row(
            Text.assemble(
                ("DB total ", "dim"),
                (f"{info.get('db_base', 0) + st['saved']}", "bold cyan"),
            ),
            Text.assemble(("Write queue  ", "dim"), (str(st["buffered"]), "bold")),
            Text.assemble(("Synced skips  ", "dim"), (str(st["skipped"]), "bold")),
            Text(""),
        )
        progress = Panel(
            Group(
                Text.assemble(
                    ("Pages ", "bold"),
                    (f"{done}/{total}", "magenta"),
                    (f"  {done / total:.0%}", "dim"),
                ),
                bar,
                Text(""),
                grid,
            ),
            title="Progress",
            title_align="left",
            border_style="cyan",
            box=box.ROUNDED,
        )

        t = Table(
            box=box.SIMPLE_HEAD, expand=True, header_style="bold cyan", pad_edge=False
        )
        t.add_column("Worker", width=7)
        t.add_column("Status", ratio=3, no_wrap=True)
        t.add_column("Working on", ratio=6, no_wrap=True, overflow="ellipsis")
        t.add_column("OK", justify="right", width=5, style="green")
        t.add_column("Fail", justify="right", width=5, style="red")
        for name in sorted(workers):
            w = workers[name]
            status = w["spinner"] if w["active"] else Text("idle", style="dim")
            t.add_row(
                name,
                status,
                Text(w["detail"], overflow="ellipsis", no_wrap=True),
                str(w["ok"]),
                str(w["fail"]),
            )
        wpanel = Panel(
            t, title="Workers", title_align="left", border_style="cyan", box=box.ROUNDED
        )

        lines = []
        for ts, level, text in logs:
            icon, style = LEVELS.get(level, ("•", "white"))
            lines.append(
                Text.assemble(
                    (ts + " ", "dim"),
                    (icon + " ", style),
                    (text, style if level in ("fail", "warn") else "default"),
                    no_wrap=True,
                    overflow="ellipsis",
                )
            )
        while len(lines) < 14:
            lines.append(Text(""))
        logpanel = Panel(
            Group(*lines),
            title="Activity",
            title_align="left",
            border_style="magenta",
            box=box.ROUNDED,
        )

        footer = Align.center(
            Text(
                "Ctrl+C stops safely · progress is saved after every completed page",
                style="dim",
            )
        )
        return Group(header, progress, wpanel, logpanel, footer)

    def summary(self, s):
        from rich import box
        from rich.panel import Panel
        from rich.text import Text

        body = Text.assemble(
            ("Finished in ", "dim"),
            (fmt_dur(s["elapsed"]), "bold"),
            "\n",
            ("Saved this run  ", "dim"),
            (str(s["saved"]), "bold green"),
            "\n",
            ("Failed          ", "dim"),
            (str(s["failed"]), "bold red" if s["failed"] else "bold"),
            "\n",
            ("Skipped (synced) ", "dim"),
            (str(s.get("skipped", 0)), "bold"),
            "\n",
            ("Total in MongoDB ", "dim"),
            (str(s["total"]), "bold cyan"),
        )
        for line in s.get("notes", []):
            body.append("\n" + line, style="yellow")
        self.console.print(
            Panel(body, title="Summary", border_style="magenta", box=box.ROUNDED)
        )


ui = PlainUI()


# ==== Storage (MongoDB) ==========================================================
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
        self.cards = client[db_name]["cards"]
        self.label = f"MongoDB ({db_name}.{collection})"

    def done_cards(self, sig):
        """Cards fully finished under the same quality filter (skipped on reruns)."""
        return {d["_id"] for d in self.cards.find({"sig": sig}, {"_id": 1})}

    def get_progress(self, base):
        d = self.meta.find_one({"_id": base})
        return d["last_page"] if d else 0

    def set_progress(self, base, page_no):
        self.meta.update_one(
            {"_id": base}, {"$set": {"last_page": page_no}}, upsert=True
        )

    def done(self):
        """(card_url, quality) pairs already saved. Served from the unique index alone (covered query)."""
        cur = self.col.find({}, {"card_url": 1, "quality": 1, "_id": 0}).hint(
            [("card_url", 1), ("quality", 1)]
        )
        return {(d["card_url"], d["quality"]) for d in cur}

    def bulk(self, links, cards):
        """One round trip per collection. Links first, then the 'card finished' marks."""
        from pymongo import UpdateOne

        if links:
            self.col.bulk_write(
                [
                    UpdateOne(
                        {"card_url": d["card_url"], "quality": d["quality"]},
                        {
                            "$set": {
                                "title": d["title"],
                                "download_link": d["download_link"],
                                "server": d["server"],
                            },
                            "$setOnInsert": {"created_at": d["at"]},
                        },
                        upsert=True,
                    )
                    for d in links
                ],
                ordered=False,
            )
        if cards:
            self.cards.bulk_write(
                [
                    UpdateOne({"_id": url}, {"$set": {"sig": sig}}, upsert=True)
                    for url, sig in cards
                ],
                ordered=False,
            )

    def stats(self, base):
        """(links, finished cards, last completed page). Counts come from collection metadata (O(1))."""
        return (
            self.col.estimated_document_count(),
            self.cards.estimated_document_count(),
            self.get_progress(base),
        )

    def wipe(self):
        """Drop Skimmer's own collections (links, cards, meta) and rebuild the index."""
        for c in (self.col, self.cards, self.meta):
            c.drop()
        self.col.create_index([("card_url", 1), ("quality", 1)], unique=True)

    def export_csv(self, path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(COLUMNS)
            for d in self.col.find().sort(
                "_id", 1
            ):  # ObjectId = insertion order, uses the _id index
                w.writerow([d.get(c, "") for c in COLUMNS])

    def count(self):
        return self.col.estimated_document_count()

    def close(self):
        self.client.close()


# ==== Platform sync: read-only view of `synced_titles` ===============================
# Same whitespace set as JavaScript's String.prototype.trim(), so we match the backend's
# `title.trim().toLowerCase()` exactly (Python's own strip() differs on a few exotic characters).
JS_WHITESPACE = (
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def normalize_title(title):
    """title.trim().toLowerCase(): the platform's definition of 'same video'."""
    return (title or "").strip(JS_WHITESPACE).lower()


class SyncedTitles:
    """READ-ONLY access to the backend-owned `synced_titles` collection.

    The only operations this class ever performs are find() and list_collection_names().
    It has no insert, update, delete, index or drop code, and Store.wipe() never touches it.
    """

    def __init__(self, client, db_name, name="synced_titles"):
        self._client, self._db_name, self.name = client, db_name, name
        self._col = client[db_name][name]

    def collection_exists(self):
        try:
            return self.name in self._client[self._db_name].list_collection_names()
        except Exception:
            return True  # can't tell (permissions): don't raise a false alarm

    def existing(self, normalized_titles):
        """Which of these normalised titles are already on the platform."""
        titles, found = list(normalized_titles), set()
        for i in range(0, len(titles), 500):
            cur = self._col.find(
                {"normalized_title": {"$in": titles[i : i + 500]}},
                {"normalized_title": 1, "_id": 0},
            )  # covered by the unique index
            found.update(d["normalized_title"] for d in cur)
        return found


async def lookup_synced(synced, normalized_titles, attempts=5):
    """One query for a whole listing page, with retries. Raises if it keeps failing:
    we never scrape blind, because a title may already be on the platform."""
    delay = 1
    for i in range(attempts):
        try:
            return await asyncio.to_thread(synced.existing, normalized_titles)
        except Exception as e:
            if i == attempts - 1:
                raise
            ui.log(
                "warn",
                f"synced_titles lookup failed, retrying in {delay}s: {str(e).splitlines()[0]}",
            )
            await asyncio.sleep(delay)
            delay *= 2


async def split_synced(synced, cards):
    """-> (cards to scrape, cards already on the platform)."""
    norm = [normalize_title(c["title"]) for c in cards]
    existing = await lookup_synced(synced, set(norm))
    keep, skipped = [], []
    for c, nt in zip(cards, norm):
        (skipped if nt in existing else keep).append(c)
    return keep, skipped


# ==== Batched, order-safe writer ====================================================
class BatchWriter:
    """Buffers results and writes them in bulk (every 40 links or 2 seconds).

    Safety rules:
      * links are always written BEFORE the 'card finished' marks;
      * the page resume marker is only written after a flush (see PageTracker).
    A crash can therefore only cause some items to be scraped again, never lost-but-marked-done.
    """

    def __init__(self, store, max_items=40, max_age=2.0):
        self.store, self.max_items, self.max_age = store, max_items, max_age
        self.links = {}  # (card_url, quality) -> doc (dedupes within a batch)
        self.cards = {}  # card_url -> sig
        self.lock = asyncio.Lock()
        self.ticker = self.kick = None
        self.closed = False

    def start(self):
        self.ticker = asyncio.create_task(self._tick())

    def add_link(self, card_url, title, quality, link, server):
        self.links[(card_url, quality)] = dict(
            card_url=card_url,
            title=title,
            quality=quality,
            download_link=link,
            server=server,
            at=datetime.now(timezone.utc),
        )
        self._after_add()

    def add_card(self, card_url, sig):
        self.cards[card_url] = sig
        self._after_add()

    def _after_add(self):
        ui.update(buffered=len(self.links) + len(self.cards))
        if len(self.links) >= self.max_items and (
            self.kick is None or self.kick.done()
        ):
            self.kick = asyncio.create_task(self._safe_flush())

    async def _tick(self):
        while not self.closed:
            await asyncio.sleep(self.max_age)
            await self._safe_flush()

    async def _safe_flush(self):
        try:
            await self.flush()
        except Exception as e:
            ui.log("warn", f"DB write failed, will retry: {str(e).splitlines()[0]}")

    async def flush(self):
        async with self.lock:
            if not self.links and not self.cards:
                return
            links, cards = self.links, self.cards
            self.links, self.cards = {}, {}
            try:
                await asyncio.to_thread(
                    self.store.bulk, list(links.values()), list(cards.items())
                )
            except Exception:
                links.update(self.links)  # put the batch back; newer entries win
                cards.update(self.cards)
                self.links, self.cards = links, cards
                raise
            ui.update(buffered=len(self.links) + len(self.cards))

    async def close(self):
        """Final flush. Returns True, or the path of a local backup if MongoDB kept failing."""
        self.closed = True
        if self.ticker:
            self.ticker.cancel()
            await asyncio.gather(self.ticker, return_exceptions=True)
        for attempt in range(3):
            try:
                await self.flush()
                return True
            except Exception:
                await asyncio.sleep(1 + attempt)
        path = f"skimmer_unsaved_{int(time.time())}.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for d in self.links.values():
                f.write(
                    json.dumps(
                        {k: (v.isoformat() if k == "at" else v) for k, v in d.items()}
                    )
                    + "\n"
                )
        return path


# ==== Helpers ====================================================================
async def apause(lo, hi):
    await asyncio.sleep(random.uniform(lo, hi))


async def close_extra_tabs(context, keep):
    for pg in list(context.pages):
        if pg != keep:
            try:
                await pg.close()
            except Exception:
                pass


# ---- Step 1: ONE listing page -> cards ----------------------------------------
async def get_page_cards(page, base, n):
    """Cards on listing page n, or None when there are no more pages."""
    url = f"{base}/" if n == 1 else f"{base}/page/{n}/"
    resp = await page.goto(url, wait_until="domcontentloaded")
    if resp is None or resp.status >= 400:
        ui.log(
            "info",
            f"Listing page {n}: HTTP {resp.status if resp else '?'}, no more pages.",
        )
        return None
    found = await page.eval_on_selector_all(
        CARD_LINK_SEL,
        "els => els.map(e => ({title: e.textContent.trim(), url: e.href}))",
    )
    seen, cards = set(), []
    for c in found:
        if c["url"] not in seen and not c["url"].endswith("#"):
            seen.add(c["url"])
            cards.append(c)
    if not cards:
        ui.log("info", f"Listing page {n}: no cards, no more pages.")
        return None
    return cards


# ---- Step 2: card -> options page --------------------------------------------
async def find_options_page(context, deadline_s=25):
    """Poll every open tab until one shows the options list. Works for new tabs,
    same-tab redirects and ad tabs, and returns the moment the list appears."""
    end = time.time() + deadline_s
    while time.time() < end:
        for pg in list(context.pages):
            try:
                if await pg.locator(OPTION_SEL).count() > 0:
                    return pg
            except Exception:
                pass
        await asyncio.sleep(0.2)
    return None


async def open_download_page(page, card_url, index, already_there=False):
    context = page.context
    if not already_there:
        await page.goto(card_url, wait_until="domcontentloaded")
    btn = page.locator(QUALITY_BTN_SEL).nth(index)
    await btn.wait_for(state="visible", timeout=20000)
    await btn.click(timeout=15000)
    target = await find_options_page(context)
    if target is None:
        raise RuntimeError(
            "options list never appeared after clicking the download button"
        )
    await target.wait_for_load_state("domcontentloaded")
    return target


# ---- Step 3: options page -> generate page -----------------------------------
async def pick_option(page, preferred):
    options = page.locator(OPTION_SEL)
    wanted = options.filter(has_text=preferred)
    link = wanted.first if await wanted.count() else options.first
    href = await link.get_attribute("href", timeout=5000)

    if href and href != "#" and not href.startswith("javascript"):
        await page.goto(href, wait_until="domcontentloaded")
        return page

    async with page.context.expect_page(timeout=15000) as info:
        await link.click(timeout=10000)
    target = await info.value
    await target.wait_for_load_state("domcontentloaded")
    return target


# ---- Debug helper: what did the site actually show us? -----------------------
async def dump_state(context, tag, save_dir=""):
    for i, pg in enumerate(list(context.pages)):
        try:
            text = " ".join((await pg.inner_text("body", timeout=2000)).split())[:160]
            ui.log(
                "debug",
                f"tab{i}: {pg.url} | title={await pg.title()!r} | text={text!r}",
            )
            if save_dir:
                os.makedirs(save_dir, exist_ok=True)
                base = os.path.join(save_dir, f"{tag}_tab{i}")
                await pg.screenshot(path=base + ".png")
                with open(base + ".html", "w", encoding="utf-8") as f:
                    f.write(await pg.content())
        except Exception:
            pass


# ---- Bot-check detection (detect and back off; we do not try to defeat it) ----
class BotCheck(Exception):
    """The site is showing a security / bot verification page."""


async def is_challenge(page):
    try:
        title = ((await page.title()) or "").lower()
        if "just a moment" in title or "attention required" in title:
            return True
        text = " ".join((await page.inner_text("body", timeout=1500)).split()).lower()[
            :400
        ]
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


def norm_label(text):
    """'Download [FSL Server]' -> 'fsl server' (ignores case, brackets, emoji, the word Download)."""
    t = re.sub(r"[^a-z0-9]+", " ", text.lower())
    t = re.sub(r"\bdownload\b", " ", t)
    return " ".join(t.split())


def choose_server(servers):
    """STRICT: only a button whose name equals an allowed server exactly.
    'FSL Server 2', 'FSL Server Resumable' or any other server never match."""
    for name in ALLOWED_SERVERS:
        want = norm_label(name)
        for srv in servers:
            if norm_label(srv["label"]) == want:
                return srv
    return None


async def generate_and_extract(page, context):
    """Click Generate, then READ (never click) the href of an allowed server button."""
    end, seen_challenge = time.time() + 30, None
    while True:
        if await page.locator(GEN_BTN_SEL).is_visible():
            break
        if await is_challenge(page):
            seen_challenge = seen_challenge or time.time()
            if time.time() - seen_challenge > 6:
                raise BotCheck(f"security verification page at {page.url}")
        else:
            seen_challenge = None
        if time.time() > end:
            raise RuntimeError("generate button never appeared")
        await asyncio.sleep(0.25)

    async def close_stray(p):
        if p != page:
            try:
                await p.close()
            except Exception:
                pass

    context.on("page", close_stray)
    try:
        ready = False
        for _ in range(3):  # first click is sometimes eaten by an ad
            if await page.locator(GEN_BTN_SEL).is_visible():
                await page.click(GEN_BTN_SEL)
            try:
                await page.wait_for_function(
                    SERVERS_READY_JS, arg=SERVER_SEL, timeout=8000
                )
                ready = True
                break
            except Exception:
                continue
        if not ready:
            raise RuntimeError("server links never appeared")
    finally:
        context.remove_listener("page", close_stray)

    chosen, servers = None, []
    for attempt in range(4):  # a late-filled button gets a short grace period
        servers = await page.evaluate(SERVERS_JS, SERVER_SEL)
        chosen = choose_server(servers)
        if chosen or attempt == 3:
            break
        await asyncio.sleep(0.5)
    if chosen is None:
        found = ", ".join(s["label"] for s in servers) or "none"
        raise RuntimeError(
            f"no allowed server ({' / '.join(ALLOWED_SERVERS)}) found; page had: {found}"
        )
    return chosen["href"], chosen["label"]


# ==== Run state ==================================================================
class RunState:
    def __init__(self, max_blocks):
        self.max_blocks = max_blocks
        self.blocks = 0  # consecutive bot-check pages
        self.ok = self.fail = 0
        self.skipped = 0  # titles already on the platform
        self.stop = threading.Event()  # abort: too many bot checks / Ctrl+C

    def success(self):
        self.blocks = 0
        self.ok += 1
        ui.update(saved=self.ok, blocks=0)

    def skip(self):
        self.skipped += 1
        ui.update(skipped=self.skipped)

    def failure(self, is_block):
        self.fail += 1
        self.blocks = self.blocks + 1 if is_block else 0
        if self.blocks >= self.max_blocks:
            self.stop.set()
        ui.update(failed=self.fail, blocks=self.blocks)


class PageTracker:
    """Marks pages complete in order; saves resume progress only across clean pages,
    and only AFTER the page's data has been flushed to MongoDB."""

    def __init__(self, store, base, first_page, writer):
        self.store, self.base, self.writer = store, base, writer
        self.next_page = first_page
        self.pending, self.okc, self.failc = {}, {}, {}
        self.clean = True
        self.pages_done = 0
        self.lock = asyncio.Lock()

    def register(self, n, size):
        self.pending[n], self.okc[n], self.failc[n] = size, 0, 0

    async def card_done(self, n, ok, fail):
        self.pending[n] -= 1
        self.okc[n] += ok
        self.failc[n] += fail
        if self.pending.get(self.next_page) != 0:
            return
        async with self.lock:
            last_clean = None
            while self.pending.get(self.next_page) == 0:
                p = self.next_page
                if self.failc[p] == 0 and self.clean:
                    last_clean = p
                else:
                    self.clean = False
                self.pages_done += 1
                ui.update(pages_done=self.pages_done)
                ui.log(
                    "page",
                    f"Page {p} complete: {self.okc[p]} saved, {self.failc[p]} failed",
                )
                self.next_page += 1
            if last_clean is not None:
                try:
                    await self.writer.flush()  # data first ...
                    await asyncio.to_thread(
                        self.store.set_progress, self.base, last_clean
                    )  # ... then the marker
                except Exception as e:
                    ui.log(
                        "warn", f"Resume point not saved yet: {str(e).splitlines()[0]}"
                    )


# ==== Browser setup (one shared Chromium, lean flags) ===============================
HEAVY_RE = re.compile(
    r"\.(png|jpe?g|gif|webp|svg|ico|woff2?|ttf|otf|mp4|webm|mp3)(\?|#|$)", re.I
)


async def block_heavy(route):
    await route.abort()


def launch_args(args):
    a = [
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--no-first-run",
        "--mute-audio",
        "--disable-dev-shm-usage",
    ]
    if hasattr(os, "geteuid") and os.geteuid() == 0:  # root / Docker needs this
        a.append("--no-sandbox")
    if not args.load_images:
        a.append("--blink-settings=imagesEnabled=false")
    return a


async def new_context(browser, args):
    ctx = await browser.new_context(
        viewport={"width": 1024, "height": 700}, service_workers="block"
    )
    ctx.set_default_timeout(30000)
    if not args.load_images:
        await ctx.route(HEAVY_RE, block_heavy)
    return ctx


# ==== Process one card (all its qualities) =========================================
async def process_card(
    page, context, n, card, args, writer, done, q_filter, state, name
):
    ok = fail = 0
    ui.worker(name, "Opening card", card["title"])
    try:
        await page.goto(card["url"], wait_until="domcontentloaded")
        qualities = await page.eval_on_selector_all(
            QUALITY_BTN_SEL, "els => els.map(e => e.textContent.trim())"
        )
    except Exception as e:
        state.failure(False)
        ui.log("fail", f"{name} card page: {card['title']} | {str(e).splitlines()[0]}")
        return 0, 1

    first = True
    for i, quality in enumerate(qualities):
        if state.stop.is_set():
            return ok, fail  # stopped: worker won't count this card as finished
        if q_filter and not any(q in quality.lower() for q in q_filter):
            continue
        if (card["url"], quality) in done:
            continue
        label = f"{card['title']} · {quality}"
        try:
            ui.worker(name, "Opening download page", label)
            options_page = await open_download_page(
                page, card["url"], i, already_there=first
            )
            first = False
            ui.worker(name, "Picking option", label)
            gen_page = await pick_option(options_page, args.preferred)
            ui.worker(name, "Generating link", label)
            link, server_label = await generate_and_extract(gen_page, context)
            writer.add_link(card["url"], card["title"], quality, link, server_label)
            done.add((card["url"], quality))
            state.success()
            ok += 1
            ui.log("ok", f"{name} {label}")
        except Exception as e:
            first = False
            state.failure(isinstance(e, BotCheck))
            fail += 1
            ui.log("fail", f"{name} {label} | {str(e).splitlines()[0]}")
            await dump_state(
                context, f"fail_{int(time.time())}", "debug" if args.debug else ""
            )
        finally:
            await close_extra_tabs(context, keep=page)
        if state.stop.is_set():
            return ok, fail
        ui.worker(name, "Cooling down", label)
        await apause(args.delay, args.delay + 1.0)

    if fail == 0 and qualities:
        writer.add_card(card["url"], args.sig)
    return ok, fail


# ==== Worker: own lightweight context in the shared browser ========================
async def worker(
    wid, browser, q, args, writer, done, done_cards, q_filter, state, tracker
):
    name = f"w{wid}"
    ui.worker_init(name)
    context = page = None
    handled = 0
    try:
        while True:
            item = await q.get()
            try:
                if item is None:
                    return
                n, card = item
                if state.stop.is_set():
                    continue  # skipped cards must NOT count as complete
                if (
                    card["url"] in done_cards
                ):  # finished in an earlier run: no page load at all
                    await tracker.card_done(n, 0, 0)
                    continue
                try:
                    if (
                        context is None or handled >= args.recycle
                    ):  # recycle = free memory
                        if context is not None:
                            await context.close()
                        context = await new_context(browser, args)
                        page = await context.new_page()
                        handled = 0
                    handled += 1
                    ok, fail = await process_card(
                        page,
                        context,
                        n,
                        card,
                        args,
                        writer,
                        done,
                        q_filter,
                        state,
                        name,
                    )
                except Exception as e:
                    state.failure(False)
                    ok, fail = 0, 1
                    ui.log("fail", f"{name} unexpected: {str(e).splitlines()[0]}")
                    context = page = None  # rebuild the context next time
                ui.worker_result(name, ok, fail)
                if not state.stop.is_set():
                    await tracker.card_done(n, ok, fail)
                ui.worker(name, "", "")
            finally:
                q.task_done()
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass


# ==== Startup menu: resume, or wipe everything and start over =======================
def ask(prompt, choices=None, default=None):
    if HAS_RICH:
        from rich.prompt import Prompt

        return (
            Prompt.ask(prompt, choices=choices, default=default)
            if choices
            else Prompt.ask(prompt)
        )
    while True:
        ans = input(f"{prompt} ").strip() or (default or "")
        if not choices or ans in choices:
            return ans


def confirm_wipe(store, db_name, links_n, cards_n):
    msg = (
        f"This PERMANENTLY deletes {links_n:,} saved links, {cards_n:,} finished-card marks and the "
        f"resume point from the '{db_name}' database (collections: links, cards, meta). "
        f"The platform's synced_titles collection is never touched. "
        f"It cannot be undone, and everything is re-scraped from page 1."
    )
    if HAS_RICH:
        from rich import box
        from rich.console import Console
        from rich.panel import Panel

        Console().print(
            Panel(msg, title="⚠  Wipe database", border_style="red", box=box.HEAVY)
        )
    else:
        print("\n!!! " + msg)
    return ask("Type WIPE to confirm (anything else cancels)").strip() == "WIPE"


def startup_menu(store, base, db_name, links_n, cards_n, last_page):
    """Returns 'resume', 'wipe' or 'quit'."""
    while True:
        resume_txt = (
            f"continue from page {last_page + 1}" if last_page else "start at page 1"
        )
        if HAS_RICH:
            from rich import box
            from rich.console import Console
            from rich.panel import Panel
            from rich.table import Table
            from rich.text import Text

            t = Table.grid(padding=(0, 3))
            t.add_column(style="dim")
            t.add_column(style="bold")
            t.add_row("Database", store.label)
            t.add_row("Links saved", f"{links_n:,}")
            t.add_row("Cards finished", f"{cards_n:,}")
            t.add_row("Resume point", f"page {last_page}" if last_page else "none")
            con = Console()
            con.print(
                Panel(
                    t,
                    title="◆ SKIMMER · existing data found",
                    border_style="magenta",
                    box=box.ROUNDED,
                )
            )
            con.print(
                Text.assemble(
                    ("  [1] ", "bold cyan"),
                    ("Resume       ", "bold"),
                    (resume_txt, "dim"),
                )
            )
            con.print(
                Text.assemble(
                    ("  [2] ", "bold red"),
                    ("Start fresh  ", "bold"),
                    ("wipe the database and re-scrape from page 1", "dim"),
                )
            )
            con.print(Text.assemble(("  [3] ", "bold"), ("Quit", "bold")))
        else:
            print(
                f"\nExisting data: {links_n} links, {cards_n} cards, resume point: page {last_page}"
            )
            print(
                f"  [1] Resume ({resume_txt})\n  [2] Start fresh (wipe database, re-scrape from page 1)\n  [3] Quit"
            )
        choice = ask("Choose", choices=["1", "2", "3"], default="1")
        if choice == "1":
            return "resume"
        if choice == "3":
            return "quit"
        if confirm_wipe(store, db_name, links_n, cards_n):
            return "wipe"
        print("Cancelled. Nothing was deleted.\n")


# ==== Main =======================================================================
async def amain(args):
    global ui
    base = args.base.rstrip("/")
    q_filter = [x.strip().lower() for x in args.qualities.split(",") if x.strip()]
    args.sig = ",".join(sorted(q_filter)) or "*"

    store = Store(args.mongo_uri, args.db_name, args.collection)
    links_n, cards_n, last_page = store.stats(base)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()

    action = "resume"
    if args.wipe:
        action = "wipe"
        if not args.yes:
            if not interactive:
                print(
                    "Refusing to wipe without confirmation in a non-interactive run. Add --yes to confirm."
                )
                store.close()
                return
            if not confirm_wipe(store, args.db_name, links_n, cards_n):
                print("Cancelled. Nothing was deleted.")
                store.close()
                return
    elif (
        (links_n or cards_n or last_page)
        and interactive
        and args.start == 0
        and not args.no_menu
        and not args.yes
    ):
        action = startup_menu(store, base, args.db_name, links_n, cards_n, last_page)
    if action == "quit":
        store.close()
        return

    if action == "wipe":
        store.wipe()
        links_n = cards_n = last_page = 0
        done, done_cards = set(), set()
        start = args.start if args.start > 0 else 1
    else:
        done = store.done()
        done_cards = store.done_cards(args.sig)
        start = args.start if args.start > 0 else last_page + 1
    last = start + args.pages - 1

    use_tui = HAS_RICH and not args.plain and sys.stdout.isatty()
    ui = RichUI() if use_tui else PlainUI()
    if not HAS_RICH and not args.plain and sys.stdout.isatty():
        print("Tip: run `uv add rich` for the live dashboard.\n")

    state = RunState(args.max_blocks)
    writer = BatchWriter(store)
    tracker = PageTracker(store, base, start, writer)
    q = asyncio.Queue(
        maxsize=args.workers * 3
    )  # small look-ahead keeps workers busy across pages

    loop = asyncio.get_running_loop()
    presses = {"n": 0}

    def on_sigint(signum, frame):
        presses["n"] += 1
        if presses["n"] > 1:
            signal.default_int_handler(signum, frame)  # second Ctrl+C: force quit

        def _first():
            state.stop.set()
            ui.log(
                "warn",
                "Ctrl+C: finishing current items, progress is saved… (press again to force quit)",
            )

        loop.call_soon_threadsafe(_first)

    signal.signal(signal.SIGINT, on_sigint)

    ui.update(total_pages=args.pages, max_blocks=args.max_blocks)
    ui.start(
        dict(
            site=base,
            storage=store.label,
            workers=args.workers,
            start=start,
            last=last,
            db_base=links_n,
        )
    )
    if action == "wipe":
        ui.log("warn", "Database wiped. Re-scraping from the beginning.")
    ui.log(
        "info",
        f"{len(done)} links and {len(done_cards)} cards already finished; starting at page {start}",
    )
    writer.start()
    synced = SyncedTitles(store.client, args.db_name, args.synced_collection)
    if synced.collection_exists():
        ui.log(
            "info",
            f"Sync check on: skipping titles found in {args.db_name}.{args.synced_collection} (read-only)",
        )
    else:
        ui.log(
            "warn",
            f"Collection '{args.synced_collection}' not found in '{args.db_name}': treating it as empty. "
            f"Check --synced-collection / --db-name if that is unexpected.",
        )
    t0 = time.time()

    notes, reached_end, sync_error = [], False, None
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=not args.headed, args=launch_args(args)
        )
        list_ctx = await new_context(browser, args)
        list_page = await list_ctx.new_page()
        tasks = [
            asyncio.create_task(
                worker(
                    i + 1,
                    browser,
                    q,
                    args,
                    writer,
                    done,
                    done_cards,
                    q_filter,
                    state,
                    tracker,
                )
            )
            for i in range(args.workers)
        ]
        try:
            for n in range(start, last + 1):
                if state.stop.is_set():
                    break
                ui.update(current_page=n)
                try:
                    cards = await get_page_cards(list_page, base, n)
                except Exception as e:
                    ui.log(
                        "warn",
                        f"Listing page {n}: could not load ({str(e).splitlines()[0]}). Stopping.",
                    )
                    break
                if cards is None:
                    reached_end = True
                    ui.update(total_pages=n - start)
                    break
                try:
                    keep, skipped = await split_synced(synced, cards)
                except Exception as e:
                    sync_error = str(e).splitlines()[0]
                    ui.log(
                        "warn",
                        f"Cannot read synced_titles: {sync_error}. Stopping instead of scraping blind.",
                    )
                    state.stop.set()
                    break
                tracker.register(n, len(cards))
                ui.log(
                    "info",
                    f"Page {n}: {len(keep)} cards queued"
                    + (
                        f", {len(skipped)} already on the platform (skipped)"
                        if skipped
                        else ""
                    ),
                )
                for _ in skipped:  # skipped = finished, but nothing is recorded:
                    state.skip()  # if the platform deletes the video later, a rerun picks it up again
                    await tracker.card_done(n, 0, 0)
                for c in keep:
                    await q.put((n, c))
                await apause(0.8, 1.6)
            await q.join()  # wait for everything queued to finish
        finally:
            for _ in tasks:
                await q.put(None)
            await asyncio.gather(*tasks, return_exceptions=True)
            await browser.close()

    saved = await writer.close()  # final flush
    if saved is not True:
        notes.append(
            f"WARNING: MongoDB writes kept failing. Unsaved results were written to {saved}"
        )

    if sync_error:
        notes.append(
            f"STOPPED: could not read synced_titles ({sync_error}). Nothing was scraped for the page "
            f"being checked. Fix the connection and run again to resume."
        )
    elif state.stop.is_set() and state.blocks >= state.max_blocks:
        notes.append(
            f"STOPPED: the site showed its security verification page {state.blocks} "
            f"times in a row. Not continuing from this network."
        )
    elif state.stop.is_set():
        notes.append("Stopped early. Run again to resume.")
    if reached_end:
        notes.append("Reached the last page of the site.")
    if state.fail:
        notes.append(
            "Some items failed. Run again to retry them (saved ones are skipped)."
        )
    if args.csv:
        store.export_csv(args.csv)
        notes.append(f"Exported CSV -> {args.csv}")

    ui.stop()
    ui.summary(
        dict(
            elapsed=time.time() - t0,
            saved=state.ok,
            failed=state.fail,
            skipped=state.skipped,
            total=store.count(),
            notes=notes,
        )
    )
    store.close()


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
        "--workers",
        type=int,
        default=4,
        help="Cards processed in parallel in ONE shared browser (default 4)",
    )
    ap.add_argument(
        "--recycle",
        type=int,
        default=40,
        help="Recreate a worker's browser context after this many cards, to free memory (default 40)",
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
        "--load-images",
        action="store_true",
        help="Load images/video/fonts (slower; default skips them)",
    )
    ap.add_argument(
        "--mongo-uri",
        default=os.environ.get("MONGODB_URI", "mongodb://localhost:27017"),
        help="MongoDB connection string (default: $MONGODB_URI or localhost)",
    )
    ap.add_argument("--db-name", default="skimmer", help="MongoDB database name")
    ap.add_argument(
        "--synced-collection",
        default="synced_titles",
        help="Platform-owned collection of already-synced titles, read-only (default 'synced_titles')",
    )
    ap.add_argument("--collection", default="links", help="MongoDB collection name")
    ap.add_argument(
        "--csv", default="", help="Also export the collection to this CSV after the run"
    )
    ap.add_argument("--headed", action="store_true", help="Show the browser window")
    ap.add_argument(
        "--plain", action="store_true", help="Plain log lines instead of the dashboard"
    )
    ap.add_argument(
        "--max-blocks",
        type=int,
        default=3,
        help="Stop the run after this many bot-check pages in a row (default 3)",
    )
    ap.add_argument(
        "--wipe",
        action="store_true",
        help="Wipe the Skimmer database (links, cards, progress) and re-scrape from page 1",
    )
    ap.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation prompts (needed for --wipe in non-interactive runs)",
    )
    ap.add_argument(
        "--no-menu",
        action="store_true",
        help="Don't show the startup menu; just resume",
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        help="On failure, also save screenshots + HTML to ./debug",
    )
    ap.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Base delay between items per worker, seconds",
    )
    args = ap.parse_args()
    args.preferred = args.preferred.strip()
    args.workers = max(1, args.workers)
    args.recycle = max(1, args.recycle)
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        print("\nForce quit. Progress up to the last completed page is saved.")


if __name__ == "__main__":
    main()
