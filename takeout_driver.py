#!/usr/bin/env python3
"""Drive the Google Takeout download page in your own Chrome, one real click per part.

Attaches to a Chrome you started with --remote-debugging-port, so Google sees your normal signed-in
browser, not an automation-launched one. Chrome is told to save straight into --output-folder (the final
destination), so there is no separate move step: this script reads that folder to see what is done
(a finished file whose size equals the page's data-size), what is downloading (*.crdownload) and how fast.

If Google asks you to sign in again it waits for you, or types TAKEOUT_PASSWORD from .env with --auto-signin.

Setup (once):  python3 -m pip install playwright python-dotenv tqdm
(no `playwright install` needed: it attaches to your Chrome)
"""
import argparse
import atexit
import csv
import json
import os
import random
import re
import sys
import time
import traceback
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright
from tqdm import tqdm

ROW_SEL = "[data-download-uri][data-filename]"
SIGNIN_HOSTS = ("accounts.google.com",)
# Chrome's in-progress file: <part name>.crdownload, or <part name> (1).crdownload for a repeat. The page lists
# parts that are not takeout-*.zip too (e.g. a large single video), so match any name; folder_status() keeps
# only those whose base name is a part listed on the page.
PARTIAL_RE = re.compile(r"^(.+?)(?: \(\d+\))?\.crdownload$")
STALLED_AFTER_S = 120  # a .crdownload not written to for this long is reported as possibly stalled
WATCH_HOSTS = ("takeout.google.com", "accounts.google.com", "googleusercontent.com")  # HTTP errors logged from these
LOUD_STATUSES = (401, 403, 429)  # these (and any 5xx) also print on the console, not just to the log file
PARTS_CSV_HEADER = ["part", "size_bytes", "clicked_at", "first_seen_downloading_at", "finished_at", "seconds",
                    "avg_MB_per_s", "bytes_already_there_when_first_seen"]


def log(msg, console=True):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    if console:
        tqdm.write(line)  # prints above the progress bars without breaking them
    DIAG.record(line)


def strip_query(url):
    """A URL without its query string or fragment: those hold sign-in tokens and account IDs."""
    return url.split("?")[0].split("#")[0]


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def folder_status(folder, expected):
    """Read the download folder. `expected` maps part name -> byte size from the page's data-size.

    done:    finished files named like a part whose size matches exactly
    bad:     files named like a part whose size does NOT match (never re-clicked: that would duplicate it)
    partial: Chrome's *.crdownload files, with size and seconds since last write
    """
    now = time.time()
    done, bad, partial = [], [], []
    with os.scandir(folder) as it:
        for e in it:
            if not e.is_file():
                continue
            # os.stat on the file, not e.stat(): on Windows the DirEntry values come from the directory listing,
            # which can be stale for a file another process is still writing (seen: size and age frozen while
            # the file grew by ~7 MB/s). Suspected cause, not confirmed; the speed readout will show.
            try:
                st = os.stat(e.path)
            except FileNotFoundError:
                continue  # Chrome renamed or removed it since the listing (a part just finished); next poll sees it
            m = PARTIAL_RE.match(e.name)
            if m:
                # Only this export's parts; an unrelated old .crdownload must not count as in flight.
                if m.group(1) in expected:
                    partial.append({"name": e.name, "size": st.st_size, "age_s": int(now - st.st_mtime)})
            elif e.name in expected:
                (done if st.st_size == expected[e.name] else bad).append(e.name)
    return {"done": sorted(done), "bad": sorted(bad), "partial": partial}


def status_retry(folder, expected):
    while True:
        try:
            return folder_status(folder, expected)
        except OSError as e:
            log(f"cannot read {folder} ({e}); retrying in 5s")
            time.sleep(5)


def partial_names(status):
    """Takeout part names Chrome is downloading right now, taken from the .crdownload files."""
    found = set()
    for p in status["partial"]:
        m = PARTIAL_RE.match(p["name"])
        if m:
            found.add(m.group(1))
    return found


class Progress:
    """tqdm display: an overall bar in bytes with an ETA, and one bar per file downloading right now.

    Everything is derived from the folder status: a finished part counts its full size from the page's
    data-size, a .crdownload counts the bytes written so far. The overall ETA uses the average speed since
    the run started (tqdm smoothing=0), so sign-in pauses are included in it.
    """

    def __init__(self, expected, status):
        self.expected = expected
        self.files = {}  # part name -> (bar, screen position)
        self.overall = tqdm(total=sum(expected.values()), initial=self._bytes(status), desc="overall", unit="B",
                            unit_scale=True, unit_divisor=1000, position=0, smoothing=0, dynamic_ncols=True)

    @staticmethod
    def _live(status):
        """part name -> its .crdownload entry with the most bytes (a repeat download can leave two)."""
        done = set(status["done"])
        live = {}
        for p in status["partial"]:
            base = PARTIAL_RE.match(p["name"]).group(1)
            if base not in done and (base not in live or p["size"] > live[base]["size"]):
                live[base] = p
        return live

    def _bytes(self, status):
        return (sum(self.expected[n] for n in status["done"])
                + sum(p["size"] for p in self._live(status).values()))

    @staticmethod
    def _set(bar, value):
        delta = value - bar.n
        if delta > 0:
            bar.update(delta)
        elif delta < 0:  # a download was cancelled or restarted
            bar.n = value
            bar.refresh()

    def _free_position(self):
        used = {pos for _, pos in self.files.values()}
        pos = 1
        while pos in used:
            pos += 1
        return pos

    def update(self, status):
        live = self._live(status)
        for name in [n for n in self.files if n not in live]:
            self.files.pop(name)[0].close()  # finished (or gone): its line is cleared
        for name, p in live.items():
            if name not in self.files:
                pos = self._free_position()
                bar = tqdm(total=self.expected[name], initial=p["size"], desc=name, unit="B", unit_scale=True,
                           unit_divisor=1000, position=pos, leave=False, dynamic_ncols=True)
                self.files[name] = (bar, pos)
            bar = self.files[name][0]
            self._set(bar, p["size"])
            bar.set_postfix_str(f"no data for {p['age_s']}s, stalled?" if p["age_s"] >= STALLED_AFTER_S else "")
        self._set(self.overall, self._bytes(status))

    def close(self):
        for bar, _ in self.files.values():
            bar.close()
        self.overall.close()


class Diag:
    """What is kept for working out why a run stopped.

    A log file (everything printed, plus a quiet one-line heartbeat every minute and every HTTP error from
    Google), the last log lines and folder status in memory, a CSV with one row per finished part, and
    dump(), which writes a JSON snapshot and screenshots of the Google tabs when the run stops badly.
    """

    RECENT_LINES = 60
    HEARTBEAT_S = 60

    def __init__(self):
        self.dir = None
        self.logfile = None
        self.csv = None
        self.csv_writer = None
        self.recent = deque(maxlen=self.RECENT_LINES)
        self.run_stamp = time.strftime("%Y%m%d-%H%M%S")
        self.args = {}
        self.ctx = None
        self.page = None
        self.ui = None
        self.expected = {}
        self.status = None
        self.clicked = {}      # part -> time clicked (this run)
        self.first_seen = {}   # part -> (time, bytes) when it was first seen downloading
        self.finished = set()
        self.last_beat = (time.time(), None)  # (time, bytes done at that moment)
        self.last_signin = None               # (time, parts complete) at the previous sign-in prompt

    def open(self, log_dir, args):
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.logfile = open(self.dir / f"driver-{self.run_stamp}.log", "a", encoding="utf-8", buffering=1)
        csv_path = self.dir / "parts.csv"
        is_new = not csv_path.exists()
        self.csv = open(csv_path, "a", newline="", encoding="utf-8")
        self.csv_writer = csv.writer(self.csv)
        if is_new:
            self.csv_writer.writerow(PARTS_CSV_HEADER)
            self.csv.flush()
        self.args = dict(args)  # the password is never an argument: it only comes from the .env file
        atexit.register(self.close)

    def close(self):
        for f in (self.logfile, self.csv):
            if f is not None and not f.closed:
                f.close()

    def record(self, line):
        self.recent.append(line)
        if self.logfile is not None and not self.logfile.closed:
            self.logfile.write(line + "\n")

    def observe(self, status):
        """Called on every folder read: per-part timing rows and the quiet heartbeat."""
        self.status = status
        now = time.time()
        for name in partial_names(status):
            if name not in self.first_seen:
                size = max(p["size"] for p in status["partial"] if PARTIAL_RE.match(p["name"]).group(1) == name)
                self.first_seen[name] = (now, size)
        for name in status["done"]:
            if name in self.first_seen and name not in self.finished:
                self.finished.add(name)
                self._part_row(name, now)
        if now - self.last_beat[0] >= self.HEARTBEAT_S:
            self._heartbeat(status, now)

    def _part_row(self, name, now):
        if self.csv_writer is None:
            return
        first_t, first_bytes = self.first_seen[name]
        size = self.expected.get(name, 0)
        seconds = now - first_t
        rate = f"{(size - first_bytes) / seconds / 1e6:.2f}" if seconds > 0 else ""
        clicked_t = self.clicked.get(name)
        self.csv_writer.writerow([name, size, stamp(clicked_t) if clicked_t else "", stamp(first_t), stamp(now),
                                  f"{seconds:.0f}", rate, first_bytes])
        self.csv.flush()

    def _heartbeat(self, status, now):
        got = self.ui._bytes(status) if self.ui is not None else None
        prev_t, prev_bytes = self.last_beat
        self.last_beat = (now, got)
        speed = ""
        if got is not None and prev_bytes is not None:
            speed = f", {(got - prev_bytes) / (now - prev_t) / 1e6:.1f} MB/s combined"
        live = ", ".join(sorted(partial_names(status))) or "nothing"
        log(f"heartbeat: {len(status['done'])} parts complete, downloading: {live}{speed}", console=False)

    def signin_note(self):
        """How long since the previous sign-in prompt and how many parts finished since (answers: time or count?)."""
        now = time.time()
        complete = len(self.status["done"]) if self.status else 0
        if self.last_signin is None:
            note = "first sign-in prompt of this run"
        else:
            then, then_complete = self.last_signin
            note = f"previous prompt {(now - then) / 60:.1f} min ago, {complete - then_complete} part(s) finished since"
        self.last_signin = (now, complete)
        return note

    def _status_summary(self):
        s = self.status
        if s is None:
            return None
        return {"complete": len(s["done"]), "wrong_size": s["bad"],
                "downloading": [{"name": p["name"], "bytes": p["size"], "seconds_since_last_write": p["age_s"]}
                                for p in s["partial"]]}

    def dump(self, reason):
        """Write a snapshot of the run and the browser to the log folder. Never raises: it must not hide the real
        problem."""
        if self.dir is None:
            return
        try:
            base = f"stop-{time.strftime('%Y%m%d-%H%M%S')}"
            info = {"time": stamp(time.time()), "reason": reason, "args": self.args,
                    "folder_status": self._status_summary(), "tabs": [], "recent_log": list(self.recent)}
            if self.ctx is not None:
                for i, pg in enumerate(self.ctx.pages):
                    tab = {"index": i, "url": strip_query(pg.url)}
                    try:
                        tab["title"] = pg.title()
                    except Exception as e:  # noqa: BLE001 - a diagnostic must keep going
                        tab["title_error"] = str(e).splitlines()[0]
                    if any(h in pg.url for h in ("takeout.google.com", "accounts.google.com")):
                        shot = f"{base}-tab{i}.png"
                        try:
                            pg.screenshot(path=str(self.dir / shot), timeout=10000)
                            tab["screenshot"] = shot
                        except Exception as e:  # noqa: BLE001
                            tab["screenshot_error"] = str(e).splitlines()[0]
                    info["tabs"].append(tab)
            path = self.dir / f"{base}.json"
            path.write_text(json.dumps(info, indent=2, default=str), encoding="utf-8")
            log(f"diagnostics written to {path}")
        except Exception as e:  # noqa: BLE001
            log(f"could not write diagnostics: {e}")


DIAG = Diag()


def nap(seconds):
    """Sleep, but let Playwright process its events meanwhile (time.sleep would hold them until the next call,
    so response logging would be late)."""
    pg = DIAG.page
    try:
        if pg is not None and not pg.is_closed():
            pg.wait_for_timeout(seconds * 1000)
            return
    except PWError:
        pass
    time.sleep(seconds)


def on_response(resp):
    """Log HTTP errors from Google (401 sign-in redirects, 429 rate limiting, ...): host and path only."""
    try:
        if resp.status < 400:
            return
        u = urlsplit(resp.url)
        if not any(h in u.netloc for h in WATCH_HOSTS):
            return
        loud = resp.status in LOUD_STATUSES or resp.status >= 500
        log(f"  HTTP {resp.status} {resp.request.method} {u.netloc}{u.path}", console=loud)
    except Exception:  # noqa: BLE001 - logging must never break the run
        pass


def find_takeout_page(ctx):
    for p in ctx.pages:
        try:
            if "takeout.google.com" in p.url and p.locator(ROW_SEL).count() > 0:
                return p
        except PWError:
            continue
    return None


def read_rows(page):
    rows = page.eval_on_selector_all(
        ROW_SEL,
        "els => els.map(e => ({name: e.dataset.filename, index: Number(e.dataset.index),"
        " size: Number(e.dataset.size)}))",
    )
    return sorted(rows, key=lambda r: r["index"])


def signin_open(ctx, page):
    if any(h in p.url for p in ctx.pages for h in SIGNIN_HOSTS):
        return True
    return any(h in page.url for h in SIGNIN_HOSTS)


def signin_page(ctx, page):
    for p in list(ctx.pages) + [page]:
        try:
            if any(h in p.url for h in SIGNIN_HOSTS):
                return p
        except PWError:
            continue
    return None


def has_password_field(p):
    try:
        return p.locator('input[type="password"]:visible').count() > 0
    except PWError:
        return False


# Lists every input/button on the sign-in page (never field values) so a run shows what is really there.
DUMP_JS = ("els => els.map(e => ({tag: e.tagName, type: e.type, name: e.name, id: e.id,"
           " aria: e.getAttribute('aria-label'), text: e.innerText, visible: !!(e.offsetWidth || e.offsetHeight)}))")


def try_auto_signin(ctx, page, auto):
    """Type the password from .env into the sign-in page, once. Never retries a failed attempt."""
    delay = random.uniform(auto["min"], auto["max"])
    log(f"  auto sign-in: waiting {delay:.0f}s before typing")
    nap(delay)
    sp = signin_page(ctx, page)
    if sp is None:
        log("  auto sign-in: the sign-in page is gone (you may have done it already)")
        return
    if auto["verbose"]:
        try:
            log("  auto sign-in: page " + sp.url.split("?")[0] + " elements: "
                + json.dumps(sp.eval_on_selector_all("input, button", DUMP_JS)))
        except PWError as e:
            log(f"  auto sign-in: could not list the page elements ({str(e).splitlines()[0]})")
    if not has_password_field(sp):
        log("  auto sign-in: no visible password field (account chooser, email page or a verification step?). "
            "Leaving it to you.")
        return
    box = sp.locator('input[type="password"]:visible').first
    box.click()
    box.press_sequentially(auto["password"], delay=random.randint(50, 140))
    box.press("Enter")
    log("  auto sign-in: password submitted")
    nap(20)
    again = signin_page(ctx, page)
    if again is not None and has_password_field(again):
        auto["enabled"] = False
        log("  auto sign-in: still on a password page 20s later (wrong password or an extra step). Auto sign-in "
            "is now OFF for this run so it cannot lock the account. Finish the sign-in by hand.")


def click_download(page, name):
    # Find the row by comparing the name in the page, not by building a CSS selector from it: part names can
    # be any filename (a quote or backslash in one would break a selector).
    pos = page.eval_on_selector_all(ROW_SEL, "(els, n) => els.findIndex(e => e.dataset.filename === n)", name)
    if pos < 0:
        raise LookupError(f"no row for {name} on the page")
    row = page.locator(ROW_SEL).nth(pos)
    row.scroll_into_view_if_needed(timeout=15000)
    link = row.locator('a[href*="takeout/download"]').first
    try:
        link.click(timeout=15000)
        return "link"
    except PWError as e:
        log(f"  clicking the link failed ({str(e).splitlines()[0]}); trying the visible Download button")
        row.locator('[jsname="Rfwdsf"]').first.click(timeout=15000)
        return "button"


def download_started(read, name, partial_before):
    s = read()
    if name in s["done"]:
        return True
    # A new .crdownload counts only if it is this part's (another part's file appearing is not our click working).
    return any(p["name"] not in partial_before and PARTIAL_RE.match(p["name"]).group(1) == name
               for p in s["partial"])


def announce_signin(ctx, page, auto):
    if auto and auto["enabled"]:
        log(f"  >>> GOOGLE WANTS YOU TO SIGN IN ({DIAG.signin_note()}). Trying the password from .env. <<<")
        try_auto_signin(ctx, page, auto)
    else:
        log(f"  >>> GOOGLE WANTS YOU TO SIGN IN ({DIAG.signin_note()}). Complete it in Chrome; I will wait. <<<")


def ensure_list_page(ctx, page, home_url, signin_wait, auto):
    """Return a tab that is showing the list of parts, or None if it cannot get back to one.

    Handles the tab being mid-navigation, sitting on a sign-in page (waits, or types the password), or
    having left the list (reloads it once).
    """
    t0 = time.time()
    warned = reloaded = False
    while True:
        try:
            if not page.is_closed() and page.locator(ROW_SEL).count() > 0:
                return page
        except PWError:
            pass  # the tab is mid-navigation; look again
        found = find_takeout_page(ctx)
        if found is not None:
            return found
        waited = time.time() - t0
        if signin_open(ctx, page):
            if not warned:
                warned = True
                announce_signin(ctx, page, auto)
            if time.time() - t0 > signin_wait:
                return None
        elif waited > 15 and not reloaded:
            reloaded = True
            log("  the Takeout list is not showing; reloading it")
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(home_url, timeout=60000)
            except PWError as e:
                log(f"  reload failed ({str(e).splitlines()[0]})")
        elif waited > 90:
            return None
        nap(2)


def wait_for_start(ctx, page, read, name, partial_before, start_timeout, signin_wait, auto=None):
    """Wait for a new partial/done entry. Returns True once the download is under way."""
    t0 = time.time()
    warned = False
    deadline = t0 + start_timeout
    while time.time() < deadline:
        if download_started(read, name, partial_before):
            return True
        if signin_open(ctx, page):
            if not warned:
                warned = True
                announce_signin(ctx, page, auto)
            deadline = max(deadline, time.time() + signin_wait)
        nap(2)
    return False


def stop_reason(s, names, stall_min, missing_since):
    """Why a clicked, unfinished part means the run should stop, or None if all is well.

    A part is in trouble if it finished at the wrong size, if its .crdownload has had no new bytes for
    `stall_min` minutes (time since the last write, so a big file that is slow but moving is fine), or if it
    is neither finished nor downloading for 60 s (cancelled or failed). `missing_since` is kept by the caller.
    """
    done = set(s["done"])
    active = partial_names(s)
    now = time.time()
    for p in s["partial"]:
        base = PARTIAL_RE.match(p["name"]).group(1)
        if base in names and p["age_s"] > stall_min * 60:
            return f"{base} has not been written to for over {stall_min:.0f} minutes"
    for k in names:
        if k in s["bad"]:
            return f"{k} finished at a size different from the one the page lists"
        if k in done or k in active:
            missing_since.pop(k, None)
        elif now - missing_since.setdefault(k, now) > 60:
            return f"{k} is not complete and is no longer downloading (cancelled or failed)"
    return None


def drive(pw, args, auto):
    """Attach to Chrome and click through the parts. Returns the exit code."""
    try:
        browser = pw.chromium.connect_over_cdp(args.cdp)
    except PWError as e:
        log(f"Cannot attach to Chrome at {args.cdp}: {str(e).splitlines()[0]}")
        log("Start Chrome with --remote-debugging-port=9222 and a separate --user-data-dir, sign in, open the "
            "Takeout download page, then run this again.")
        return 1
    ctx = browser.contexts[0]
    DIAG.ctx = ctx
    ctx.on("response", on_response)
    # Observed: while attached, Playwright diverts downloads into %TEMP%\playwright-artifacts-*\ under a
    # GUID name. Put Chrome back to ordinary downloads into --output-folder. eventsEnabled=False so
    # Playwright is not told about them. Observed working: files land in the folder with their real names.
    cdp = browser.new_browser_cdp_session()
    cdp.send("Browser.setDownloadBehavior", {
        "behavior": "allow", "downloadPath": args.output_folder, "eventsEnabled": False,
    })
    log(f"Chrome downloads set to {args.output_folder}")
    page = find_takeout_page(ctx)
    if page is None:
        log("No open tab on takeout.google.com with download rows. Open the export's download page first.")
        return 1
    home_url = page.url
    DIAG.page = page
    rows = read_rows(page)
    expected = {r["name"]: r["size"] for r in rows}
    DIAG.expected = expected
    log(f"attached. {len(rows)} parts listed on the page")

    first = status_retry(args.output_folder, expected)
    log(f"{len(first['done'])} of {len(rows)} parts already complete "
        f"({sum(expected[n] for n in first['done']) / 1e9:.1f} of {sum(expected.values()) / 1e9:.1f} GB)")
    ui = Progress(expected, first)
    atexit.register(ui.close)
    DIAG.ui = ui

    def read():
        s = status_retry(args.output_folder, expected)
        ui.update(s)
        DIAG.observe(s)
        return s

    clicked = {}  # name -> time clicked
    DIAG.clicked = clicked
    missing_since = {}  # part name -> when it was first seen neither finished nor downloading
    clicks = 0
    for n, row in enumerate(rows, 1):
        name = row["name"]
        while True:
            s = read()
            done = set(s["done"])
            active = partial_names(s)
            if name in done or name in s["bad"] or name in active:
                break
            # In flight = clicked by this run and not finished yet, plus anything Chrome is already
            # downloading (e.g. started by an earlier run).
            inflight = ({k for k in clicked if k not in done} | active) - done
            reason = stop_reason(s, {k for k in clicked if k not in done}, args.stall_min, missing_since)
            if reason:
                log(f"{reason}. Stopping.")
                return 1
            if len(inflight) < args.max_inflight:
                break
            nap(5)
        s = read()
        if name in s["bad"]:
            log(f"{name} exists in {args.output_folder} but its size is not the {row['size']} bytes the page "
                "lists. Not clicking it again (that would create a duplicate). Check or delete that file, "
                "then run again. Stopping.")
            return 1
        if name in s["done"]:
            continue  # counted in the "already complete" line and the overall bar
        if name in partial_names(s):
            log(f"[{n}/{len(rows)}] already downloading {name}")
            continue

        # The page may have navigated, reloaded or gone to a sign-in page since the last click.
        page = ensure_list_page(ctx, page, home_url, args.signin_wait, auto)
        if page is None:
            log("Cannot get back to the Takeout list (sign-in not completed, or the tab is gone). Stopping; "
                "finished files are skipped on the next run.")
            return 1

        DIAG.page = page
        partial_before = {p["name"] for p in s["partial"]}
        log(f"[{n}/{len(rows)}] clicking {name} ({row['size'] / 1e9:.2f} GB)")
        try:
            how = click_download(page, name)
        except (PWError, LookupError) as e:
            log(f"Could not click {name}: {str(e).splitlines()[0]}. Stopping; finished files are skipped on "
                "the next run.")
            return 1
        clicks += 1
        clicked[name] = time.time()
        if not wait_for_start(ctx, page, read, name, partial_before, args.start_timeout,
                              args.signin_wait, auto):
            log(f"No download started within {args.start_timeout:.0f}s of clicking {name} (clicked via {how}).")
            log("Not clicking anything else. Check Chrome (pop-up / 'allow multiple downloads' prompt, sign-in "
                "page) and chrome://downloads, then run again; finished files are skipped.")
            return 1
        log(f"  download under way: {name}")
        if args.limit and clicks >= args.limit:
            log(f"limit of {args.limit} click(s) reached; stopping")
            return 0
        nap(args.click_gap)

    log("all parts clicked; waiting for the last files to finish")
    while True:
        s = read()
        done = set(s["done"])
        # Every part on the page, not just the ones this run clicked: some were already downloading.
        left = [r["name"] for r in rows if r["name"] not in done]
        if not left:
            log("finished: every part is in the destination folder at the size the page lists")
            return 0
        reason = stop_reason(s, set(left), args.stall_min, missing_since)
        if reason:
            log(f"{reason}. Stopping.")
            return 1
        nap(5)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cdp", default="http://127.0.0.1:9222", help="Chrome remote-debugging address")
    ap.add_argument("--output-folder", required=True,
                    help="folder Chrome saves into, and the folder this script reads to see what is done")
    ap.add_argument("--max-inflight", type=int, default=1, help="downloads running at once")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many clicks (0 = no limit); try 1 first")
    ap.add_argument("--click-gap", type=float, default=3.0, help="seconds between clicks")
    ap.add_argument("--start-timeout", type=float, default=90.0,
                    help="seconds to wait for a click to start a download")
    ap.add_argument("--signin-wait", type=float, default=900.0, help="seconds to wait for you to sign in")
    ap.add_argument("--stall-min", type=float, default=45.0,
                    help="stop if a download has had no new bytes for this many minutes")
    ap.add_argument("--auto-signin", action="store_true",
                    help="type TAKEOUT_PASSWORD from the .env file when Google asks you to sign in")
    ap.add_argument("--env-file", default=str(Path(__file__).with_name(".env")), help="where TAKEOUT_PASSWORD lives")
    ap.add_argument("--signin-delay-min", type=float, default=10.0, help="seconds to wait before typing, at least")
    ap.add_argument("--signin-delay-max", type=float, default=20.0, help="seconds to wait before typing, at most")
    ap.add_argument("--log-dir", default=str(Path(__file__).with_name("logs")),
                    help="where the log file, parts.csv and stop snapshots go (default: logs/ next to this script)")
    ap.add_argument("--verbose", action="store_true",
                    help="with --auto-signin, log every input and button on the sign-in page before typing")
    args = ap.parse_args()
    DIAG.open(args.log_dir, vars(args))
    log(f"logging to {DIAG.logfile.name}", console=True)

    if not Path(args.output_folder).is_dir():
        log(f"output folder {args.output_folder} does not exist. Check the path and that the drive is connected. "
            "Nothing was started.")
        return 1

    auto = None
    if args.auto_signin:
        from dotenv import dotenv_values  # imported here so it is only needed with --auto-signin
        password = dotenv_values(args.env_file).get("TAKEOUT_PASSWORD")
        if not password:
            log(f"--auto-signin needs TAKEOUT_PASSWORD=... in {args.env_file} (see .env.example). Nothing was started.")
            return 1
        auto = {"password": password, "min": args.signin_delay_min, "max": args.signin_delay_max,
                "enabled": True, "verbose": args.verbose}
        log("auto sign-in is ON (password loaded from the .env file; it is never printed)")

    with sync_playwright() as pw:
        # drive() returns while Chrome is still attached, so a stop can still be photographed in dump().
        try:
            code = drive(pw, args, auto)
        except KeyboardInterrupt:
            log("interrupted (Ctrl+C)")
            DIAG.dump("interrupted by user")
            return 130
        except Exception:  # noqa: BLE001 - report any crash, then stop
            log("UNCAUGHT ERROR:\n" + traceback.format_exc())
            DIAG.dump("uncaught exception")
            return 1
        if code != 0:
            DIAG.dump(f"stopped with exit code {code}")
        return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("stopped by user (Chrome left open)")
        sys.exit(130)
