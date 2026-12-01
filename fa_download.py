import json
import os
import re
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

from common import (
    CONFIG_DIR, USER_AGENTS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS,
    _random_headers, _stream_download, sanitize_filename,
)

FA_BASE            = "https://www.furaffinity.net"
FA_COOKIES_FILE    = CONFIG_DIR / "fa_cookies.json"
FA_SUBMISSIONS_URL = f"{FA_BASE}/msg/submissions/"


def fa_save_cookies(session: "requests.Session"):
    """Persist session cookies and user-agent to disk (chmod 600)."""
    data = {
        "user_agent": session.headers.get("User-Agent", ""),
        "cookies": [
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in session.cookies
        ],
    }
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    FA_COOKIES_FILE.write_text(json.dumps(data))
    FA_COOKIES_FILE.chmod(0o600)


def fa_resume_session() -> "requests.Session | None":
    """
    Try to restore a previous FA session from saved cookies.
    Returns an authenticated requests.Session, or None if cookies are
    missing, unreadable, or no longer valid.
    """
    if not FA_COOKIES_FILE.exists():
        return None
    try:
        data = json.loads(FA_COOKIES_FILE.read_text())
    except Exception:
        return None

    session = requests.Session()
    session.headers.update({
        "User-Agent":                data.get("user_agent", random.choice(USER_AGENTS)),
        "Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language":           "en-US,en;q=0.5",
        "Accept-Encoding":           "gzip, deflate, br",
        "DNT":                       "1",
        "Connection":                "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Referer":                   f"{FA_BASE}/",
    })
    for c in data.get("cookies", []):
        session.cookies.set(
            c["name"], c["value"], domain=c.get("domain", ".furaffinity.net")
        )

    try:
        r = session.get(f"{FA_BASE}/", timeout=15)
        r.raise_for_status()
        if "/logout" in r.text:
            return session
    except Exception:
        pass
    return None


def _clone_session(base: "requests.Session") -> "requests.Session":
    """
    Return a fresh session with the base session's cookies AND headers (thread-safe copy).

    The User-Agent must stay the one the login browser used: Cloudflare binds
    `cf_clearance` to it, and a different UA gets 403 `cf-mitigated: challenge`
    on /view/ pages (seen 2026-12-01; inbox pages were not challenged yet).
    """
    s = requests.Session()
    s.cookies.update(base.cookies)
    s.headers.update(base.headers)
    s.headers["Referer"] = f"{FA_BASE}/"
    return s


def _fa_turnstile_click(page, log_fn, token_predicate) -> bool:
    """
    Locate and click the Cloudflare Turnstile checkbox, then wait for CF to fill
    the hidden response token. Returns True if solved, False otherwise. Emits
    diagnostic lines via log_fn (silent failures were impossible to debug before).
    Never raises — login can still proceed with a manual click if this fails.

    The CF <iframe> lives inside a CLOSED shadow root, so page.locator('iframe…')
    and frame_locator both return nothing. Frames are tracked at the browser level
    independent of shadow-DOM encapsulation, so we find it via page.frames instead.
    """
    # Wait for the CF challenge frame to appear in the browser's frame tree.
    cf_frame = None
    deadline = time.time() + 15
    while time.time() < deadline:
        cf_frame = next(
            (f for f in page.frames if "challenges.cloudflare.com" in (f.url or "")),
            None,
        )
        if cf_frame is not None:
            break
        time.sleep(0.5)

    if cf_frame is None:
        log_fn("Turnstile: no challenge frame found — skipping.")
        return False

    # Already solved? (token present from a prior attempt / managed auto-pass)
    try:
        if page.evaluate(token_predicate):
            log_fn("Turnstile: already solved (token present).")
            return True
    except Exception:
        pass

    # Primary: operate INSIDE the frame and force-click the real <input>
    # (opacity:0, on top). force=True bypasses the visibility check.
    try:
        cf_box = cf_frame.locator('input[type="checkbox"]').first
        cf_box.wait_for(state="attached", timeout=15_000)
        log_fn("Turnstile: checkbox found inside frame — clicking.")
        time.sleep(random.uniform(1.2, 2.5))
        cf_box.click(force=True, delay=random.randint(90, 200))
        page.wait_for_function(token_predicate, timeout=30_000)
        log_fn("Turnstile: solved (token received).")
        return True
    except Exception as exc:
        log_fn(f"Turnstile: in-frame click failed ({exc!r}) — trying iframe-element fallback.")

    # Fallback: get the owner <iframe> element handle (works through the closed
    # shadow root) and click its checkbox position via the page mouse —
    # ~20 px from the left, vertically centred in the 65 px widget.
    try:
        handle = cf_frame.frame_element()
        box    = handle.bounding_box()
        if box:
            time.sleep(random.uniform(0.8, 1.6))
            page.mouse.click(
                box["x"] + random.uniform(16.0, 24.0),
                box["y"] + random.uniform(28.0, 37.0),
                delay=random.randint(90, 200),
            )
            page.wait_for_function(token_predicate, timeout=30_000)
            log_fn("Turnstile: solved via iframe-element fallback (token received).")
            return True
        log_fn("Turnstile: iframe element had no bounding box — solve it manually.")
        return False
    except Exception as exc:
        log_fn(f"Turnstile: fallback failed ({exc!r}) — solve it manually.")
        return False


def fa_login(username: str, password: str, log_fn=print) -> "requests.Session":
    """
    Authenticate with FurAffinity via Camoufox (a patched Firefox build that removes all
    Playwright/Juggler automation fingerprints Cloudflare would otherwise detect).
    Transfers FA cookies to a requests.Session after login and closes the browser.
    Raises ValueError on login failure or timeout. `log_fn` receives progress lines
    (visible in the GUI's verbose console mode) for diagnosing the CF Turnstile step.
    """
    from camoufox.sync_api import Camoufox
    from playwright.sync_api import TimeoutError as PWTimeout, Error as PWError

    # humanize=True   — Camoufox moves the cursor on a natural arc before every click.
    # disable_coop=True — disables COOP so cross-origin CF Turnstile iframes are clickable.
    #   i_know_what_im_doing silences Camoufox's COOP LeakWarning (intentional here).
    # uBlock Origin is left enabled (camoufox's default addon): it had no effect on the
    # Turnstile click — the widget bbox is read fresh just before clicking, after the
    # page has settled — and a real user usually has an adblocker, so it aids the
    # fingerprint.
    with Camoufox(
        headless=False,
        humanize=True,
        i_know_what_im_doing=True,
        disable_coop=True,
    ) as browser:
        page = browser.new_page()
        try:
            page.goto(f"{FA_BASE}/login/", wait_until="domcontentloaded", timeout=60_000)

            # Wait for the login form to be present in the DOM first.
            page.wait_for_selector('input[name="name"]', timeout=120_000)

            # ── Credentials FIRST — type character-by-character (not fill) ──────
            # Doing this before the Turnstile click gives the challenge iframe
            # several seconds to finish loading its (async) inner content, and
            # matches natural human order (fill form, then tick the box).
            time.sleep(random.uniform(1.5, 3.0))
            page.click('input[name="name"]')
            time.sleep(random.uniform(0.25, 0.55))
            page.keyboard.type(username, delay=random.randint(60, 150))

            time.sleep(random.uniform(0.8, 1.8))
            page.click('input[name="pass"]')
            time.sleep(random.uniform(0.25, 0.55))
            page.keyboard.type(password, delay=random.randint(60, 150))

            # ── Cloudflare Turnstile auto-click ────────────────────────────────
            # Widget structure: shadow-root → iframe → #document → shadow-root →
            # <label class="mabZ4"><input type="checkbox"><span>…</span></label>.
            # Per CF's own CSS the real <input> is a 24×24 hit target with
            # opacity:0 and z-index:9999 sitting ON TOP of the visible box — so it
            # IS clickable but never "visible" to Playwright (that is why every
            # wait_for(state="visible") timed out). We force-click the input
            # dead-centre via frame_locator (which crosses the iframe boundary and
            # pierces the inner open shadow root). No coordinate math.
            _cf_token = (
                "() => (document.querySelector('input[name=\"cf-turnstile-response\"]')"
                "?.value?.length ?? 0) > 0"
            )
            _fa_turnstile_click(page, log_fn, _cf_token)

            # ── Submit ──────────────────────────────────────────────────────────
            time.sleep(random.uniform(0.5, 1.2))
            page.click('input[name="login"], button[type="submit"]')

            # Detect a logged-in page. FA no longer uses a logout <a> link — it is
            # now a POST <form action="/logout/">. We also accept the logged-in
            # avatar / username link. state="attached" because some of these live
            # inside hover dropdowns (display:none until opened) — we only need the
            # DOM to exist, not be visible. The check survives CF redirect chains.
            logged_in_sel = (
                'form[action="/logout/"], .loggedin_user_avatar, '
                '#my-username, a[href="/controls/settings/"]'
            )
            try:
                page.wait_for_selector(logged_in_sel, state="attached", timeout=60_000)
            except (PWTimeout, PWError):
                try:
                    if "/login" in page.url:
                        soup = BeautifulSoup(page.content(), "lxml")
                        err  = soup.find(class_=re.compile(r"notice|error|message", re.I))
                        msg  = err.get_text(strip=True)[:300] if err else "Invalid credentials."
                        raise ValueError(f"FurAffinity login failed: {msg}")
                except ValueError:
                    raise
                except Exception:
                    pass
                raise ValueError("FurAffinity login timed out after submission — check credentials.")

            all_cookies = page.context.cookies()
            cookies     = [c for c in all_cookies if "furaffinity.net" in c.get("domain", "")]
            user_agent  = page.evaluate("() => navigator.userAgent")

        except ValueError:
            raise
        except (PWTimeout, PWError) as exc:
            raise ValueError(f"FurAffinity login failed: {exc}") from exc

    session = requests.Session()
    session.headers.update({
        "User-Agent":                user_agent,
        "Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language":           "en-US,en;q=0.5",
        "Accept-Encoding":           "gzip, deflate, br",
        "DNT":                       "1",
        "Connection":                "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Referer":                   f"{FA_BASE}/",
    })
    for c in cookies:
        session.cookies.set(c["name"], c["value"], domain=c["domain"])

    fa_save_cookies(session)
    return session


def _fa_parse_page(session: "requests.Session", url: str) -> tuple[list[str], str | None]:
    """
    Scrape one FA gallery/favourites page.
    Returns (submission_ids, next_page_url | None).
    """
    r = session.get(url, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")

    # Primary: <figure id="sid-XXXXXXXX">
    ids: list[str] = [
        fig["id"][4:]
        for fig in soup.find_all("figure", id=re.compile(r"^sid-\d+$"))
    ]

    if not ids:
        # Fallback: parse /view/NNN/ hrefs
        seen: set[str] = set()
        for a in soup.find_all("a", href=re.compile(r"^/view/\d+/")):
            m = re.search(r"/view/(\d+)/", a["href"])
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                ids.append(m.group(1))

    return ids, _fa_next_page_url(soup, url)


def _fa_next_page_url(soup: "BeautifulSoup", current_url: str) -> str | None:
    """
    Find the "Next page" target on a gallery/favourites listing.

    FA renders gallery paging as <form action="/gallery/<user>/2/"><button>Next</button></form>
    — there is no <a href> to follow, so the old anchor-text scan always came up
    empty and every scan stopped after page 1. The anchor form is kept as a
    fallback for the classic layout.
    """
    for btn in soup.find_all("button"):
        # "Prev" sits in an identical form, so match the label exactly.
        if btn.get_text(strip=True).lower() not in ("next", "next »", "»"):
            continue
        form = btn.find_parent("form")
        href = form.get("action") if form else None
        if href:
            nxt = (FA_BASE + href) if href.startswith("/") else href
            return None if nxt == current_url else nxt

    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True).lower() in ("next", "»", ">"):
            href = a["href"]
            nxt  = (FA_BASE + href) if href.startswith("/") else href
            return None if nxt == current_url else nxt

    return None


def fa_fetch_submission_ids(
    session: "requests.Session",
    username: str,
    mode: str,          # "gallery" | "favourites"
    max_pages: int,
    log_fn=print,
    cancel_fn=None,
) -> list[str]:
    base_path = "favorites" if mode == "favourites" else "gallery"
    next_url: str | None = f"{FA_BASE}/{base_path}/{username}/"
    all_ids: list[str] = []
    seen: set[str] = set()

    for page_num in range(1, max_pages + 1):
        if (cancel_fn and cancel_fn()) or not next_url:
            break
        log_fn(f"Scanning {mode} page {page_num}…")
        ids, next_url = _fa_parse_page(session, next_url)
        # Dedupe across pages: if paging ever circles back, a repeated page
        # yields nothing new and ends the scan instead of looping to max_pages.
        ids = [i for i in ids if i not in seen]
        if not ids:
            log_fn(f"No new submissions found on page {page_num} — stopping.")
            next_url = None
            break
        seen.update(ids)
        all_ids.extend(ids)
        log_fn(f"  Page {page_num}: {len(ids)} submissions (total: {len(all_ids)})")
        time.sleep(random.uniform(1.0, 2.5))

    if next_url:
        log_fn(f"Stopped at the {max_pages}-page limit — raise 'Max pages' for more.")

    return all_ids


def fa_fetch_notification_ids(
    session: "requests.Session",
    max_pages: int,
    log_fn=print,
    cancel_fn=None,
) -> list[str]:
    """
    Scrape the FA 'Submission Notifications' inbox (/msg/submissions/) for new
    submission IDs, in inbox order. Paginates up to max_pages following the
    inbox's 'Next' link. Same <figure id="sid-NNNN"> markup as the gallery.
    """
    next_url: str | None = FA_SUBMISSIONS_URL
    all_ids: list[str] = []
    seen: set[str] = set()

    for page_num in range(1, max_pages + 1):
        if (cancel_fn and cancel_fn()) or not next_url:
            break
        log_fn(f"Scanning notifications page {page_num}…")
        r = session.get(next_url, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")

        ids = [
            fig["id"][4:]
            for fig in soup.find_all("figure", id=re.compile(r"^sid-\d+$"))
            if fig["id"][4:] not in seen
        ]
        if not ids:
            log_fn(f"No new submission notifications on page {page_num} — stopping.")
            next_url = None
            break
        seen.update(ids)
        all_ids.extend(ids)
        log_fn(f"  Page {page_num}: {len(ids)} notifications (total: {len(all_ids)})")

        # Paging buttons are <a class="button standard more…" href="/msg/submissions/old~ID@48/">,
        # but the class differs by page: page 1 has a lone "Next 48" (class 'more'),
        # while every page after it has BOTH buttons at class 'more-half' — so a
        # match on 'more' alone found nothing from page 2 on and every scan stopped
        # at 96 items, whatever 'Max pages' said. 'prev' must stay excluded: it is
        # first in document order, and following it walks the inbox backwards.
        next_url = None
        for a in soup.find_all("a", href=True):
            classes = a.get("class") or []
            if "prev" in classes:
                continue
            if "more" in classes or "more-half" in classes:
                href     = a["href"]
                next_url = (FA_BASE + href) if href.startswith("/") else href
                break
        time.sleep(random.uniform(1.0, 2.0))

    if next_url:
        log_fn(f"Stopped at the {max_pages}-page limit — raise 'Max pages' for more.")

    return all_ids


def fa_clear_notifications(
    session: "requests.Session",
    submission_ids: list[str],
    log_fn=print,
    cancel_fn=None,
    batch_size: int = 48,
) -> int:
    """
    Remove submission notifications from the FA inbox in page-sized batches
    (48 = FA's page size) so a failure never wipes the whole inbox. Mirrors the
    inbox's own "Remove Selected" button — POST repeated `submissions[]` plus
    `messagecenter-action=remove_checked` (NEVER `nuke_notifications`). The form
    carries no CSRF nonce; the session cookie alone authorises it. Returns the
    count submitted for removal; each batch's HTTP status is logged.
    """
    if not submission_ids:
        return 0

    cleared = 0
    for i in range(0, len(submission_ids), batch_size):
        if cancel_fn and cancel_fn():
            break
        batch = submission_ids[i : i + batch_size]
        data  = [("submissions[]", sid) for sid in batch]
        data.append(("messagecenter-action", "remove_checked"))
        try:
            resp = session.post(FA_SUBMISSIONS_URL, data=data, timeout=30)
            resp.raise_for_status()
            cleared += len(batch)
            log_fn(f"  Cleared notifications {i + 1}–{i + len(batch)} (HTTP {resp.status_code}).")
        except Exception as exc:
            log_fn(f"  Failed to clear notifications {i + 1}–{i + len(batch)}: {exc}")
        time.sleep(random.uniform(1.0, 2.0))

    return cleared


# FA's scaled preview lives on t.furaffinity.net and carries an @<width>- marker
# (e.g. //t.furaffinity.net/65446883@600-1782257473.jpg). Full files live on
# d*.furaffinity.net under /art/… and never contain "@".
_FA_PREVIEW_RE = re.compile(r"//t\d*\.furaffinity\.net/|@\d{2,4}-", re.I)


def _fa_file_url(soup: "BeautifulSoup", submission_id: str) -> str:
    """
    Resolve the URL of a submission's actual file.

    Ordered by how much each source can be trusted, because picking wrong is
    silent: a preview is a perfectly valid image that downloads without error —
    it just isn't the submission. Video and Flash pages are where this bites, as
    the player markup sits alongside a poster/preview image.

    Raises ValueError if only a scaled preview could be found, rather than
    quietly saving a thumbnail in place of the real file.
    """
    def usable(url: str) -> str:
        url = (url or "").strip()
        return "" if not url or _FA_PREVIEW_RE.search(url) else url

    saw_preview = False

    def note(url: str) -> str:
        nonlocal saw_preview
        if url and _FA_PREVIEW_RE.search(url):
            saw_preview = True
        return usable(url)

    # 1. FA's own Download button — authoritative for every submission type.
    #    Matched on the full label and on the /download/ path: a.string is None
    #    the moment FA wraps the label in a <span>, which is how the old
    #    string="download" match could miss the button entirely.
    for a in soup.find_all("a", href=True):
        label = a.get_text(" ", strip=True).lower()
        if "download" in label or "/download/" in a["href"].lower():
            if note(a["href"]):
                return a["href"]

    # 2. The embedded player: <video>/<source> for video, <object>/<embed> for
    #    Flash. These carry the real media when there is no download link.
    for tag in soup.find_all(["video", "source", "object", "embed"]):
        for attr in ("src", "data"):
            if note(tag.get(attr, "")):
                return tag[attr]

    # 3. Any other link to the full-file CDN.
    for a in soup.find_all("a", href=re.compile(r"//d\d*\.furaffinity\.net")):
        if note(a["href"]):
            return a["href"]

    # 4. The inline image, full view FIRST — FA puts the scaled preview in src on
    #    some layouts and keeps the real file in data-fullview-src.
    for img in (
        soup.find("img", id="submissionImg"),
        soup.find("img", class_=re.compile(r"submission-image")),
    ):
        if not img:
            continue
        for attr in ("data-fullview-src", "src"):
            if note(img.get(attr, "")):
                return img[attr]

    if saw_preview:
        raise ValueError(
            f"Only a scaled preview was found for submission {submission_id} — "
            f"refusing to save it in place of the real file."
        )
    raise ValueError(f"No download URL for submission {submission_id}")


def fa_get_download_info(
    session: "requests.Session",
    submission_id: str,
) -> tuple[str, str, str, str]:
    """
    Returns (download_url, title, artist, original_filename) for a FA submission.
    `artist` is the account name from /user/<name>/ (the URL slug, not the display
    name); `original_filename` is the basename the file has on FA's CDN.
    Raises ValueError if no download URL is found.
    """
    r = session.get(f"{FA_BASE}/view/{submission_id}/", timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")

    # The submission's own header block: avatar + title + "by <artist>". Everything
    # below is scoped to it — a page-wide search picks up the logged-in user's links
    # in the sidebar nav, which appear FIRST in document order.
    art_block = (
        soup.find("div", class_="submission-description-artist")
        or soup.find("div", class_="submission-id-sub-container")   # older layout
        or soup.find("div", class_="classic-submission-title")      # classic layout
    )

    # Title
    title = submission_id
    for sel in (
        lambda s: s.find("div",  class_="submission-title"),
        lambda s: s.find("h2",   class_="submission-title"),
        lambda s: s.find("h1"),
    ):
        el = sel(art_block) if art_block else None
        el = el or sel(soup)
        if el:
            t = el.get_text(strip=True)
            if t:
                title = t
                break

    # Artist — the account slug, e.g. /user/eclipsewolf/ → "eclipsewolf".
    # NOT the display name (FA shows those separately) and NOT the first /user/
    # link on the page: that one is the *downloader's* own nav link, which is how
    # every file used to end up named after the logged-in user.
    artist = ""
    if art_block:
        a_el = art_block.find("a", href=re.compile(r"^/user/"))
        if a_el:
            artist = a_el["href"].strip("/").split("/")[-1]

    dl_url = _fa_file_url(soup, submission_id)
    if dl_url.startswith("//"):
        dl_url = "https:" + dl_url

    # CDN paths are /art/<artist>/<epoch>/<epoch>.<artist>_<name>.<ext> — the last
    # segment is the original filename, and the /art/ segment is a reliable artist
    # fallback if the page markup ever changes again.
    path      = dl_url.split("?")[0]
    orig_name = path.rsplit("/", 1)[-1]
    if not artist:
        m = re.search(r"/art/([^/]+)/", path)
        artist = m.group(1) if m else "unknown"

    return dl_url, title, artist, orig_name


def download_fa_submissions(
    session: "requests.Session",
    submission_ids: list[str],
    output_dir: str,
    log_fn=print,
    error_fn=None,
    cancel_fn=None,
    progress_fn=None,
    file_progress_fn=None,
    preview_fn=None,
    delay_min: float = 1.0,
    delay_max: float = 3.0,
    max_workers: int = 2,
) -> dict:
    if error_fn is None:
        error_fn = log_fn
    os.makedirs(output_dir, exist_ok=True)

    total   = len(submission_ids)
    counter = {"done": 0, "ok": 0, "bytes": 0}
    ok_ids: list[str] = []   # submissions confirmed on disk — safe to clear later
    lock    = threading.Lock()

    if progress_fn:
        progress_fn(0, total)

    def _process(sub_id: str):
        if cancel_fn and cancel_fn():
            return
        ts = _clone_session(session)   # per-thread session copy
        try:
            dl_url, title, artist, orig = fa_get_download_info(ts, sub_id)

            # {submission_id}_{artist}_{original filename} — mirrors the Inkbunny
            # side, which already names files {sub_id}_{original}.
            stem, dot, ext = orig.rpartition(".")
            if not dot:
                stem = orig or title
                ext  = dl_url.split("?")[0].rsplit(".", 1)[-1][:10].lower() or "bin"
            ext = ext.lower()
            # Truncate the stem, never the extension — a blanket fname[:200] can
            # lop the suffix off and break the video/preview routing below.
            fname    = f"{sub_id}_{sanitize_filename(artist)[:40]}_{sanitize_filename(stem)}"[:190] + f".{ext}"
            dest_dir = os.path.join(output_dir, "video") if ext in VIDEO_EXTENSIONS else output_dir
            fpath    = os.path.join(dest_dir, fname)

            if os.path.exists(fpath):
                log_fn(f"Skipped (exists): {fname}")
                with lock:
                    ok_ids.append(sub_id)
            else:
                os.makedirs(dest_dir, exist_ok=True)
                nbytes = _stream_download(dl_url, fpath, ts, file_progress_fn, log_fn=log_fn)
                log_fn(f"Saved: {fname}")
                with lock:
                    counter["ok"]    += 1
                    counter["bytes"] += nbytes
                    ok_ids.append(sub_id)
                if preview_fn and ext in IMAGE_EXTENSIONS:
                    preview_fn(fpath)
        except Exception as exc:
            error_fn(f"[FA {sub_id}] {exc}")

        with lock:
            counter["done"] += 1
            done_now = counter["done"]
        if progress_fn:
            progress_fn(done_now, total)
        time.sleep(random.uniform(delay_min, delay_max))

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_process, sid) for sid in submission_ids]
        for fut in as_completed(futs):
            if cancel_fn and cancel_fn():
                for rem in futs:
                    rem.cancel()
                break
            fut.result()

    return {"images": counter["ok"], "bytes": counter["bytes"], "done_ids": list(ok_ids)}
