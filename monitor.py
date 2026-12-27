import asyncio
import base64
import html as html_lib
import json
import os
import re
import smtplib
import ssl
import sys
import traceback
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter

# ---------------------------------------------------------------------------
# Paths & Timezone
# ---------------------------------------------------------------------------
CONFIG_FILE = Path("portals.json")
SEEN_FILE = Path("seen_jobs.json")
ATTACH_DIR = Path("attachments")
ATTACH_DIR.mkdir(exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))
META_KEY = "_meta"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "no-cache",
}

# ---------------------------------------------------------------------------
# Keyword & Tag Classification (Covers EVERY Exam Update Type)
# ---------------------------------------------------------------------------
CATEGORY_RULES = [
    (
        "ADMIT CARD",
        [
            "admit card", "e-admit", "hall ticket", "call letter",
            "intimation slip", "city intimation", "exam city",
            "interview letter", "e-summon", "summon letter", "download admit",
        ],
    ),
    (
        "ANSWER KEY",
        [
            "answer key", "provisional key", "final key", "response sheet",
            "objection", "question paper", "omr", "tentative answer",
        ],
    ),
    (
        "RESULT",
        [
            "result", "merit list", "final selection", "selected candidates",
            "shortlisted", "cut off", "cutoff", "cut-off", "marks",
            "score card", "scorecard", "qualified", "recommendation list",
            "waiting list", "reserve list", "provisional list", "rejected list",
            "ineligible", "scrutiny", "document verification", "dv schedule",
        ],
    ),
    (
        "RECRUITMENT",
        [
            "recruitment", "advertisement", "advt", "vacancy", "vacancies",
            "notification", "apply online", "direct recruitment", "posts",
            "engagement", "combined competitive", "civil services",
            "cgl", "chsl", "mts", "stenographer", "je ", "cpo",
            "probationary officer", "clerk", "specialist officer", "grade b",
            "assistant", "sub-inspector", "lecturer", "assistant professor",
        ],
    ),
    (
        "NOTICE",
        [
            "notice", "corrigendum", "addendum", "syllabus", "schedule",
            "time table", "timetable", "calendar", "postpone", "reschedule",
            "revised", "cancellation", "cancelled", "important instruction",
            "press note", "press release", "circular", "announcement",
            "update", "exam", "examination", "interview", "viva", "skill test",
            "typing test", "physical test", "pet", "pst", "date sheet",
        ],
    ),
]

# Common boilerplate / navigation links to ignore so you never get noisy alerts
IGNORE_EXACT = {
    "home", "about us", "about", "contact us", "contact", "sitemap", "site map",
    "privacy policy", "terms and conditions", "terms of use", "disclaimer",
    "help", "faq", "faqs", "feedback", "rti", "right to information",
    "screen reader access", "skip to main content", "skip to navigation",
    "login", "sign in", "register", "candidate login", "admin login",
    "hindi", "english", "view all", "read more", "more", "click here",
    "archive", "archives", "tenders", "tender", "photo gallery", "gallery",
    "copyright policy", "hyperlinking policy", "website policies",
    "accessibility statement", "web information manager", "grievance",
    "vigilance", "downloads", "useful links", "related links", "acts & rules",
}

IGNORE_SUBSTRINGS = [
    "tender", "quotation", "e-procurement", "procurement", "auction",
    "screen reader", "accessibility", "copyright", "privacy policy",
    "facebook.com", "twitter.com", "x.com/", "instagram.com", "youtube.com",
    "linkedin.com", "play.google.com", "apps.apple.com", "nic.in/policy",
]


class EmailSendError(RuntimeError):
    """Raised when Gmail SMTP configuration or delivery fails."""


def _make_legacy_ssl_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


class LegacySSLAdapter(HTTPAdapter):
    """Allows legacy TLS renegotiation & older ciphers used by Indian .gov.in / .nic.in servers on OpenSSL 3 (both direct and via HTTP proxy)."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["ssl_context"] = _make_legacy_ssl_context()
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        proxy_kwargs["ssl_context"] = _make_legacy_ssl_context()
        return super().proxy_manager_for(proxy, **proxy_kwargs)

    def cert_verify(self, conn, url, verify, cert):
        # SSL verification is intentionally disabled on ctx for Indian govt self-signed/legacy certs
        return


def build_legacy_session(proxy_url=None):
    session = requests.Session()
    adapter = LegacySSLAdapter(pool_connections=16, pool_maxsize=16)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(BROWSER_HEADERS)
    if proxy_url:
        session.proxies.update({"http": proxy_url, "https": proxy_url})
    return session


def log(msg):
    now = datetime.now(IST).strftime("%H:%M:%S IST")
    print(f"[{now}] {msg}", flush=True)


def load_config():
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def load_seen():
    if SEEN_FILE.exists():
        try:
            data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            log("WARNING: seen_jobs.json root was not a JSON object; resetting to empty dict.")
        except json.JSONDecodeError as exc:
            log(f"WARNING: seen_jobs.json could not be parsed ({exc}); starting fresh.")
    return {}


def is_baseline_empty(seen):
    """Return True if no real portal entries exist yet (ignoring _meta)."""
    return not any(
        k != META_KEY and isinstance(v, list) and len(v) > 0
        for k, v in seen.items()
    )


def save_seen(data):
    """Atomically write seen_jobs.json so partial writes never corrupt state."""
    tmp_path = SEEN_FILE.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, SEEN_FILE)


def safe_filename(text, ext):
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:65]
    return f"{clean or 'notice'}.{ext}"


def classify_notice(title, url):
    """Classify a notice into ADMIT CARD / ANSWER KEY / RESULT / RECRUITMENT / NOTICE."""
    combined = f"{title} {url}".lower()
    for tag, keywords in CATEGORY_RULES:
        if any(k in combined for k in keywords):
            return tag
    if url.lower().split("?")[0].endswith(".pdf"):
        return "NOTICE"
    return None


def extract_links_from_html(html_text):
    """Extract <a href> text and URLs cleanly from raw HTML."""
    links = []
    for match in re.finditer(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        html_text or "",
        re.I | re.S,
    ):
        href = html_lib.unescape(match.group(1)).strip()
        raw_inner = re.sub(r"<[^>]+>", " ", match.group(2))
        text = re.sub(r"\s+", " ", html_lib.unescape(raw_inner)).strip()
        links.append({"text": text, "href": href})
    return links


def filter_and_tag_links(base_url, raw_links):
    """Extract genuine exam update links and discard navigation boilerplate."""
    results = []
    seen_local = set()

    for item in raw_links or []:
        if not isinstance(item, dict):
            continue
        text = re.sub(r"\s+", " ", (item.get("text") or "")).strip()
        href = (item.get("href") or "").strip()

        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue

        full_url = urljoin(base_url, href)
        lower_text = text.lower()
        lower_url = full_url.lower()

        if len(text) < 8 or lower_text in IGNORE_EXACT:
            continue
        if any(bad in lower_text or bad in lower_url for bad in IGNORE_SUBSTRINGS):
            continue

        tag = classify_notice(text, full_url)
        if not tag:
            continue

        dedup_key = f"{text}||{full_url}"
        if dedup_key in seen_local:
            continue
        seen_local.add(dedup_key)

        results.append(
            {
                "title": text[:240],
                "url": full_url,
                "tag": tag,
                "key": dedup_key,
            }
        )

    return results


def download_pdf(url, name_hint, max_pdf_bytes):
    """Download an official PDF if it is directly accessible and within size limits."""
    try:
        session = build_legacy_session()
        resp = session.get(url, timeout=25, verify=False)
        ctype = resp.headers.get("Content-Type", "").lower()
        is_pdf = "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf")
        if resp.status_code == 200 and is_pdf and len(resp.content) > 512:
            if len(resp.content) <= max_pdf_bytes:
                out_path = ATTACH_DIR / safe_filename(name_hint, "pdf")
                out_path.write_bytes(resp.content)
                return out_path, None
            size_mb = len(resp.content) / (1024 * 1024)
            return None, f"PDF too large to attach ({size_mb:.1f} MB) — use direct link"
    except Exception:
        pass
    return None, None


# ---------------------------------------------------------------------------
# Gmail SMTP Delivery
# ---------------------------------------------------------------------------
def get_smtp_credentials():
    """Read, sanitize, and validate Gmail SMTP environment variables without leaking secrets."""
    raw_sender = os.environ.get("SENDER_EMAIL", "")
    raw_password = os.environ.get("SENDER_APP_PASSWORD", "")
    raw_receiver = os.environ.get("RECEIVER_EMAIL", "")

    sender = raw_sender.strip()
    password = re.sub(r"\s+", "", raw_password)
    receivers = [addr.strip() for addr in raw_receiver.strip().split(",") if addr.strip()]

    missing = []
    if not sender:
        missing.append("SENDER_EMAIL")
    if not password:
        missing.append("SENDER_APP_PASSWORD")
    if not receivers:
        missing.append("RECEIVER_EMAIL")

    if missing:
        raise EmailSendError(
            f"Missing or empty required email secret(s): {', '.join(missing)}. "
            "Verify they are saved under Repository Secrets (not only an Environment) with exact names."
        )

    if "@" not in sender:
        raise EmailSendError(f"SENDER_EMAIL does not look like a valid email address (len={len(sender)}).")

    invalid_receivers = [i for i, r in enumerate(receivers, 1) if "@" not in r]
    if invalid_receivers:
        raise EmailSendError(f"RECEIVER_EMAIL contains invalid address(es) at position(s): {invalid_receivers}")

    is_google_app_pwd_shape = (
        len(password) == 16 and password.isascii() and password.isalpha() and password.islower()
    )
    log(
        "SMTP credential check: "
        f"sender_len={len(sender)} (trimmed={raw_sender != sender}), "
        f"receivers={len(receivers)}, "
        f"password_raw_len={len(raw_password)} -> cleaned_len={len(password)} "
        f"(stripped_ws={raw_password != password}, google_app_pwd_format={is_google_app_pwd_shape})"
    )
    if not is_google_app_pwd_shape:
        log(
            f"WARNING: Cleaned SENDER_APP_PASSWORD (len={len(password)}) does not match standard "
            "16-lowercase-letter Google App Password format."
        )

    return sender, password, receivers


def send_email(subject, body, attachments=None, max_total_bytes=18 * 1024 * 1024):
    sender, password, receivers = get_smtp_credentials()
    clean_subject = re.sub(r"[\r\n]+", " ", subject).strip()

    # Pre-validate attachments BEFORE set_content() (set_content MUST come before add_attachment!)
    valid_attachments = []
    skipped_notes = []
    total_size = 0

    for file_path in attachments or []:
        if not file_path:
            continue
        file_path = Path(file_path)
        if not file_path.exists():
            continue
        try:
            size = file_path.stat().st_size
            if size <= 0:
                continue
            if total_size + size > max_total_bytes:
                skipped_notes.append(
                    f"- {file_path.name} skipped (email attachment budget reached — use link above)"
                )
                continue
            data = file_path.read_bytes()
        except Exception as exc:
            skipped_notes.append(f"- {file_path.name} skipped (read error: {type(exc).__name__})")
            continue

        ext = file_path.suffix.lower()
        if ext == ".pdf":
            maintype, subtype = "application", "pdf"
        elif ext in (".jpg", ".jpeg"):
            maintype, subtype = "image", "jpeg"
        else:
            maintype, subtype = "image", "png"

        valid_attachments.append((data, maintype, subtype, file_path.name))
        total_size += size

    final_body = body
    if skipped_notes:
        final_body += "\n\nATTACHMENTS SKIPPED DUE TO GMAIL SIZE CAP:\n" + "\n".join(skipped_notes)

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    msg["Subject"] = clean_subject
    msg.set_content(final_body)

    for data, maintype, subtype, filename in valid_attachments:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    log(
        f"Sending email via Gmail SMTP: subject={clean_subject!r}, "
        f"from={sender}, to={len(receivers)} recipient(s), "
        f"attachments={len(valid_attachments)}, app_password_len={len(password)}"
    )

    def _smtp_auth(smtp, initial_response_ok=True):
        """Authenticate using AUTH PLAIN directly so Gmail's 535 error isn't masked by smtplib's AUTH LOGIN retry."""
        advertised = smtp.esmtp_features.get("auth", "").upper().split()
        if "PLAIN" in advertised:
            smtp.auth(
                "PLAIN",
                lambda challenge=None: f"\0{sender}\0{password}",
                initial_response_ok=initial_response_ok,
            )
        else:
            smtp.login(sender, password, initial_response_ok=initial_response_ok)

    def _deliver(use_starttls=False, initial_response_ok=True):
        if not use_starttls:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
                smtp.ehlo()
                _smtp_auth(smtp, initial_response_ok=initial_response_ok)
                smtp.send_message(msg, from_addr=sender, to_addrs=receivers)
        else:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
                smtp.ehlo()
                smtp.starttls()
                smtp.ehlo()
                _smtp_auth(smtp, initial_response_ok=initial_response_ok)
                smtp.send_message(msg, from_addr=sender, to_addrs=receivers)

    attempts = [
        ("SSL:465", False, True),
        ("STARTTLS:587", True, True),
        ("STARTTLS:587 (2-step AUTH)", True, False),
    ]
    try:
        for idx, (label, use_starttls, init_ok) in enumerate(attempts):
            try:
                _deliver(use_starttls=use_starttls, initial_response_ok=init_ok)
                log(f"Email sent successfully via {label}: {clean_subject!r}")
                return
            except smtplib.SMTPAuthenticationError:
                raise
            except (OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as conn_err:
                if idx + 1 < len(attempts):
                    next_label = attempts[idx + 1][0]
                    log(f"SMTP {label} failed ({type(conn_err).__name__}: {conn_err}); retrying via {next_label}...")
                else:
                    raise
    except smtplib.SMTPAuthenticationError as auth_err:
        server_msg = (
            auth_err.smtp_error.decode("utf-8", errors="replace")
            if isinstance(auth_err.smtp_error, bytes)
            else str(auth_err.smtp_error)
        )
        raise EmailSendError(
            f"Gmail SMTP authentication failed (code {auth_err.smtp_code}): {server_msg}. "
            "Verify SENDER_EMAIL matches the Gmail account with 2-Step Verification enabled, "
            "and SENDER_APP_PASSWORD is a valid 16-character Google App Password."
        ) from auth_err
    except smtplib.SMTPException as smtp_err:
        raise EmailSendError(f"Gmail SMTP error ({type(smtp_err).__name__}): {smtp_err}") from smtp_err
    except Exception as exc:
        raise EmailSendError(f"Unexpected email send error ({type(exc).__name__}): {exc}") from exc


# ---------------------------------------------------------------------------
# Tier 1 / Tier 3: Fast HTTP Fetch (Direct OR via Apify India Residential Proxy)
# ---------------------------------------------------------------------------
def fetch_single_url_http(url, timeout_sec=15, proxy_url=None):
    """Fast HTTP fetch supporting legacy TLS servers (HPPSC, MPPSC, WBPSC, Goa, Tripura, UKPSC, etc.)."""
    try:
        session = build_legacy_session(proxy_url=proxy_url)
        resp = session.get(url, timeout=timeout_sec, verify=False, allow_redirects=True)
        if resp.status_code >= 400:
            return None, f"HTTP {resp.status_code}"
        final_url = resp.url or url
        html_text = resp.text or ""
        raw_links = extract_links_from_html(html_text)
        filtered = filter_and_tag_links(final_url, raw_links)
        if filtered:
            return filtered, None

        # If main page has an iframe (e.g. CGPSC-style layout), check up to 2 child iframes
        iframe_srcs = re.findall(r'<iframe\b[^>]*src=["\']([^"\']+)["\']', html_text, re.I)
        for src in iframe_srcs[:2]:
            iframe_url = urljoin(final_url, src)
            try:
                ir = session.get(iframe_url, timeout=min(timeout_sec, 12), verify=False)
                if ir.status_code == 200:
                    sub_links = extract_links_from_html(ir.text or "")
                    sub_filtered = filter_and_tag_links(ir.url or iframe_url, sub_links)
                    if sub_filtered:
                        return sub_filtered, None
            except Exception:
                continue

        return None, f"HTTP {resp.status_code} but 0 matching exam notices in static HTML"
    except Exception as exc:
        err_txt = str(exc)
        if proxy_url:
            err_txt = re.sub(r"http://[^@\s]+@proxy\.apify\.com:\d+", "http://***@proxy.apify.com:8000", err_txt)
        return None, f"HTTP {type(exc).__name__} — {err_txt[:140]}"


def get_apify_proxy_password():
    """Fetch Apify Proxy password from /v2/users/me using APIFY_API_TOKEN (never logged)."""
    token = re.sub(r"\s+", "", os.environ.get("APIFY_API_TOKEN", ""))
    if not token:
        return None, "APIFY_API_TOKEN secret is empty"
    try:
        resp = requests.get(
            "https://api.apify.com/v2/users/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if resp.status_code == 402:
            return None, "Apify monthly free credit ($5) exhausted (HTTP 402)"
        if resp.status_code in (401, 403):
            return None, f"Apify auth error (HTTP {resp.status_code})"
        if resp.status_code >= 400:
            return None, f"Apify /users/me HTTP {resp.status_code}"
        data = resp.json().get("data") or {}
        proxy_info = data.get("proxy") or {}
        pwd = (proxy_info.get("password") or "").strip()
        if not pwd:
            return None, "Apify account proxy password not available"
        return pwd, None
    except Exception as exc:
        err_msg = str(exc).replace(token, "***")
        return None, f"Apify /users/me error: {type(exc).__name__} — {err_msg[:120]}"


def fetch_url_via_apify_http_proxy(url, proxy_password, session_seed, timeout_sec=25):
    """Fetch a geo-blocked or legacy-SSL Indian portal via Apify's Indian Residential Proxy (rotates IP on retry)."""
    last_err = None
    for attempt in range(1, 3):
        session_id = f"q{session_seed}a{attempt}"
        proxy_url = f"http://groups-RESIDENTIAL,country-IN,session-{session_id}:{proxy_password}@proxy.apify.com:8000"
        filtered, err = fetch_single_url_http(url, timeout_sec=timeout_sec, proxy_url=proxy_url)
        if filtered:
            return filtered, None
        last_err = err
        # If page returned 200 with 0 matching notices, it's likely a JS SPA — no point retrying static HTTP
        if err and "0 matching exam notices" in err:
            break
    return None, last_err


# ---------------------------------------------------------------------------
# Tier 2: Stealth Playwright Direct Fetch (for JS/SPA & WAF portals)
# ---------------------------------------------------------------------------
async def fetch_single_url_playwright(context, url, timeout_ms):
    page = None
    try:
        page = await context.new_page()

        async def _route_filter(route):
            try:
                if route.request.resource_type in ("media", "font"):
                    await route.abort()
                else:
                    await route.continue_()
            except Exception:
                pass

        await page.route("**/*", _route_filter)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_timeout(3000)

        if response is None:
            return None, None, "No HTTP response"
        if response.status >= 400:
            return None, None, f"HTTP {response.status}"

        # Extract links across main frame AND all child iframes
        raw_links = []
        for frame in page.frames:
            try:
                flinks = await frame.eval_on_selector_all(
                    "a[href]",
                    "els => els.map(e => ({text: (e.innerText || e.textContent || '').trim(), href: e.getAttribute('href') || ''}))",
                )
                raw_links.extend(flinks or [])
            except Exception:
                continue

        final_url = page.url or url
        filtered = filter_and_tag_links(final_url, raw_links)
        if not filtered:
            return None, None, f"Page loaded (HTTP {response.status}) but 0 matching exam notices found"

        shot_bytes = None
        try:
            shot_bytes = await page.screenshot(
                type="jpeg", quality=65, full_page=False, timeout=12000
            )
        except Exception:
            pass

        return filtered, shot_bytes, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__} — {str(exc)[:160]}"
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Tier 3: Batched Apify India Residential Proxy Fallback
# ---------------------------------------------------------------------------
APIFY_BATCH_PAGE_FUNCTION = """
async function pageFunction(context) {
    const { page, request } = context;
    await page.waitForTimeout(3500);

    let links = [];
    for (const frame of page.frames()) {
        try {
            const frameLinks = await frame.$$eval('a[href]', (els) =>
                els.map((e) => ({
                    text: (e.innerText || e.textContent || '').trim(),
                    href: e.getAttribute('href') || '',
                }))
            );
            links = links.concat(frameLinks);
        } catch (e) {}
    }

    let screenshotBase64 = null;
    try {
        const buf = await page.screenshot({ type: 'jpeg', quality: 55, fullPage: false, timeout: 12000 });
        screenshotBase64 = buf.toString('base64');
    } catch (e) {}

    return {
        origUrl: (request.userData && request.userData.origUrl) || request.url,
        portalName: (request.userData && request.userData.portalName) || '',
        url: request.loadedUrl || request.url,
        title: await page.title().catch(() => ''),
        links,
        screenshotBase64,
    };
}
"""


def fetch_batch_via_apify(url_entries):
    """
    Scrape a batch of blocked URLs in ONE Apify Playwright Scraper run using Indian Residential Proxy.
    url_entries: list of dicts {"orig_url": str, "portal_name": str, "tag_id": str}
    Returns: (results_by_orig_url, batch_error_or_None, is_fatal_account_error)
    """
    token = re.sub(r"\s+", "", os.environ.get("APIFY_API_TOKEN", ""))
    if not token:
        return {}, "Apify fallback skipped (APIFY_API_TOKEN secret is empty)", True

    endpoint = (
        "https://api.apify.com/v2/acts/apify~playwright-scraper/"
        "run-sync-get-dataset-items?timeout=180"
    )
    start_urls = [
        {
            "url": entry["orig_url"],
            "userData": {
                "origUrl": entry["orig_url"],
                "portalName": entry["portal_name"],
            },
        }
        for entry in url_entries
    ]
    payload = {
        "startUrls": start_urls,
        "maxRequestsPerCrawl": len(start_urls),
        "maxConcurrency": min(6, max(1, len(start_urls))),
        "maxRequestRetries": 0,
        "navigationTimeoutSecs": 25,
        "requestHandlerTimeoutSecs": 35,
        "ignoreSslErrors": True,
        "launcher": "chromium",
        "useChrome": False,
        "headless": True,
        "proxyConfiguration": {
            "useApifyProxy": True,
            "apifyProxyGroups": ["RESIDENTIAL"],
            "apifyProxyCountry": "IN",
        },
        "preNavigationHooks": (
            "[async ({ page }) => { "
            "await page.route('**/*', (route) => { "
            "const t = route.request().resourceType(); "
            "if (['media', 'font'].includes(t)) return route.abort(); "
            "return route.continue(); "
            "}); }]"
        ),
        "pageFunction": APIFY_BATCH_PAGE_FUNCTION,
    }

    try:
        resp = requests.post(
            endpoint,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=200,
        )
        if resp.status_code == 402:
            return {}, "Apify monthly free credit ($5) exhausted (HTTP 402)", True
        if resp.status_code in (401, 403):
            return {}, f"Apify authentication/permission error (HTTP {resp.status_code})", True

        items = None
        if resp.status_code >= 400:
            # If the batch timed out on 1 slow URL, recover all already-completed items from the run's dataset!
            run_id_match = re.search(r"run ID:\s*([A-Za-z0-9_-]+)", resp.text or "")
            if run_id_match:
                timed_out_run_id = run_id_match.group(1)
                log(f"  Apify batch timed out (run {timed_out_run_id}); fetching partial dataset items...")
                partial_resp = requests.get(
                    f"https://api.apify.com/v2/actor-runs/{timed_out_run_id}/dataset/items",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=30,
                )
                if partial_resp.status_code == 200 and isinstance(partial_resp.json(), list):
                    items = partial_resp.json()
            if items is None:
                snippet = resp.text[:200].replace("\n", " ")
                return {}, f"Apify API error HTTP {resp.status_code}: {snippet}", False
        else:
            items = resp.json()

        if not isinstance(items, list):
            return {}, "Apify returned non-list dataset", False

        by_url = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            orig_url = item.get("origUrl") or item.get("url")
            if not orig_url:
                continue
            raw_links = item.get("links") or []
            loaded_url = item.get("url") or orig_url
            shot_path = None
            if item.get("screenshotBase64"):
                try:
                    pname = item.get("portalName") or "portal"
                    shot_path = ATTACH_DIR / safe_filename(f"{pname}_apify", "jpg")
                    shot_path.write_bytes(base64.b64decode(item["screenshotBase64"]))
                except Exception:
                    shot_path = None
            by_url[orig_url] = {
                "loaded_url": loaded_url,
                "raw_links": raw_links,
                "shot_path": shot_path,
            }

        return by_url, None, False
    except Exception as exc:
        err_msg = str(exc).replace(token, "***") if token else str(exc)
        return {}, f"Apify batch request failed: {type(exc).__name__} — {err_msg[:180]}", False


# ---------------------------------------------------------------------------
# Direct Phase (Tier 1 HTTP -> Tier 2 Playwright) for a Single Portal URL
# ---------------------------------------------------------------------------
async def check_url_direct_phase(semaphore, context, group_name, portal_name, url, settings):
    http_timeout = float(settings.get("direct_http_timeout_sec", 15))
    pw_timeout_ms = int(settings.get("direct_timeout_ms", 25000))
    overall_timeout = float(settings.get("portal_timeout_sec", 90))

    async def _run():
        # Tier 1: Fast direct HTTP (handles legacy SSL like HPPSC/MPPSC/WBPSC & fast static portals)
        filtered, http_err = await asyncio.to_thread(fetch_single_url_http, url, http_timeout)
        if filtered:
            return {
                "group": group_name,
                "portal_name": portal_name,
                "url": url,
                "filtered": filtered,
                "shot_bytes": None,
                "shot_path": None,
                "method": "DIRECT_HTTP",
                "error": None,
            }

        # Tier 2: Stealth Playwright (handles JS-rendered portals & strict WAFs)
        filtered, shot_bytes, pw_err = await fetch_single_url_playwright(context, url, pw_timeout_ms)
        if filtered:
            return {
                "group": group_name,
                "portal_name": portal_name,
                "url": url,
                "filtered": filtered,
                "shot_bytes": shot_bytes,
                "shot_path": None,
                "method": "DIRECT_PW",
                "error": None,
            }

        combined_err = f"HTTP: {http_err} | PW: {pw_err}"
        return {
            "group": group_name,
            "portal_name": portal_name,
            "url": url,
            "filtered": None,
            "shot_bytes": None,
            "shot_path": None,
            "method": None,
            "error": combined_err,
        }

    async with semaphore:
        try:
            return await asyncio.wait_for(_run(), timeout=overall_timeout)
        except asyncio.TimeoutError:
            return {
                "group": group_name,
                "portal_name": portal_name,
                "url": url,
                "filtered": None,
                "shot_bytes": None,
                "shot_path": None,
                "method": None,
                "error": f"Timed out after {overall_timeout:.0f}s direct check limit",
            }
        except Exception as exc:
            return {
                "group": group_name,
                "portal_name": portal_name,
                "url": url,
                "filtered": None,
                "shot_bytes": None,
                "shot_path": None,
                "method": None,
                "error": f"Unexpected error — {type(exc).__name__}: {str(exc)[:140]}",
            }


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------
async def run_monitor():
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

    config = load_config()
    settings = config.get("settings", {})
    groups = config.get("groups", {})
    seen = load_seen()
    first_run = is_baseline_empty(seen)

    test_email_only = os.environ.get("TEST_EMAIL_ONLY", "false").strip().lower() == "true"
    force_test_email = os.environ.get("FORCE_TEST_EMAIL", "false").strip().lower() == "true"

    now_ist = datetime.now(IST)
    timestamp_ist = now_ist.strftime("%d %b %Y, %I:%M %p IST")
    session_label = "Morning" if now_ist.hour < 14 else "Evening"

    # -----------------------------------------------------------------------
    # Fast Test Mode (~15s): skip scraping, test Gmail SMTP + seen_jobs commit
    # -----------------------------------------------------------------------
    if test_email_only:
        log("Running in FAST TEST mode (test_email_only=true) — skipping portal scraping.")
        tracked_portals = sum(
            1 for k, v in seen.items() if k != META_KEY and isinstance(v, list) and len(v) > 0
        )
        total_notices = sum(
            len(v) for k, v in seen.items() if k != META_KEY and isinstance(v, list)
        )
        apify_configured = bool(re.sub(r"\s+", "", os.environ.get("APIFY_API_TOKEN", "")))

        meta = seen.get(META_KEY)
        if not isinstance(meta, dict):
            meta = {}
        meta["last_test_email_ist"] = timestamp_ist
        seen[META_KEY] = meta
        save_seen(seen)
        log("Updated seen_jobs.json _meta timestamp so the commit step can be verified.")

        send_email(
            f"[QUEST FAST TEST OK] Gmail & Commit Test Passed ({timestamp_ist})",
            "\n".join(
                [
                    f"Quest Exam Monitor — Fast Test Complete ({timestamp_ist})",
                    "=" * 55,
                    "Gmail SMTP delivery is working!",
                    "",
                    f"Currently tracked portals in seen_jobs.json: {tracked_portals}",
                    f"Total saved notice entries: {total_notices}",
                    f"APIFY_API_TOKEN configured: {'Yes' if apify_configured else 'No (empty)'}",
                    "",
                    "Next step: Check that the 'Save updated seen_jobs.json memory' step in GitHub Actions also turned green, then run a full scan with test_email_only unchecked.",
                ]
            ),
        )
        return

    # -----------------------------------------------------------------------
    # Full Scan Mode — Phase 1: Direct Checks (Tier 1 HTTP + Tier 2 Playwright)
    # -----------------------------------------------------------------------
    from playwright.async_api import async_playwright

    url_jobs = []
    for group_name, portal_list in groups.items():
        for portal in portal_list:
            for url in portal.get("urls", []):
                url_jobs.append((group_name, portal["name"], url))

    total_portals = sum(len(plist) for plist in groups.values())
    log(
        f"Starting full scan of {total_portals} portals ({len(url_jobs)} URLs) "
        f"(first_run={first_run}, force_test_email={force_test_email})."
    )

    semaphore = asyncio.Semaphore(int(settings.get("concurrency", 6)))
    url_results = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = await browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 1366, "height": 900},
                locale="en-IN",
                user_agent=BROWSER_UA,
                extra_http_headers={
                    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
                    "Upgrade-Insecure-Requests": "1",
                },
            )
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )

            tasks = [
                check_url_direct_phase(semaphore, context, g, pname, u, settings)
                for (g, pname, u) in url_jobs
            ]
            raw_res = await asyncio.gather(*tasks, return_exceptions=True)
            for (g, pname, u), res in zip(url_jobs, raw_res):
                if isinstance(res, Exception):
                    url_results.append(
                        {
                            "group": g,
                            "portal_name": pname,
                            "url": u,
                            "filtered": None,
                            "shot_bytes": None,
                            "shot_path": None,
                            "method": None,
                            "error": f"Unhandled direct task exception: {type(res).__name__}: {str(res)[:140]}",
                        }
                    )
                else:
                    url_results.append(res)
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    direct_ok_urls = [r for r in url_results if r["filtered"]]
    failed_direct = [r for r in url_results if not r["filtered"]]
    log(
        f"Phase 1 (Direct HTTP + Playwright) finished: "
        f"{len(direct_ok_urls)}/{len(url_results)} URLs OK, {len(failed_direct)} need Apify India proxy."
    )

    # -----------------------------------------------------------------------
    # Phase 2A: Direct Apify Indian Residential HTTP Proxy (Fast, Legacy-SSL, Zero Actor Compute!)
    # -----------------------------------------------------------------------
    max_apify_runs = int(settings.get("max_apify_calls_per_run", 5))
    apify_batch_size = int(settings.get("apify_batch_size", 6))
    max_apify_urls = int(settings.get("max_apify_urls_per_run", max_apify_runs * apify_batch_size))
    apify_runs_used = 0
    apify_urls_attempted = 0
    apify_disabled_reason = None

    remaining_for_apify_pw = []
    if failed_direct:
        proxy_password, proxy_err = await asyncio.to_thread(get_apify_proxy_password)
        if proxy_password:
            log(
                f"Phase 2A (Apify India HTTP Proxy + Legacy SSL): testing {len(failed_direct)} blocked URLs "
                "(no Docker compute cost)..."
            )
            proxy_sem = asyncio.Semaphore(6)

            async def _try_proxy_http(idx, r):
                async with proxy_sem:
                    try:
                        filtered, err = await asyncio.wait_for(
                            asyncio.to_thread(
                                fetch_url_via_apify_http_proxy,
                                r["url"],
                                proxy_password,
                                idx + 1,
                                25,
                            ),
                            timeout=60,
                        )
                        return filtered, err
                    except asyncio.TimeoutError:
                        return None, "Apify HTTP proxy timed out after 60s"
                    except Exception as exc:
                        return None, f"Apify HTTP proxy error: {type(exc).__name__}"

            proxy_results = await asyncio.gather(
                *[_try_proxy_http(i, r) for i, r in enumerate(failed_direct)]
            )
            http_proxy_ok = 0
            for r, (filtered, err) in zip(failed_direct, proxy_results):
                if filtered:
                    r["filtered"] = filtered
                    r["method"] = "APIFY"
                    r["error"] = None
                    http_proxy_ok += 1
                else:
                    r["apify_http_error"] = err
                    remaining_for_apify_pw.append(r)
            log(
                f"Phase 2A (Apify India HTTP Proxy) recovered {http_proxy_ok}/{len(failed_direct)} URLs; "
                f"{len(remaining_for_apify_pw)} need JS/Playwright over India proxy."
            )

            # Phase 2B: Local Stealth Playwright through Apify Indian Residential Proxy (handles JS SPAs like SSC!)
            if remaining_for_apify_pw:
                log(
                    f"Phase 2B (Playwright via Apify India Proxy): scraping {len(remaining_for_apify_pw)} "
                    f"remaining URLs ({', '.join(r['portal_name'] for r in remaining_for_apify_pw)})..."
                )
                still_failed = []
                pw_proxy_sem = asyncio.Semaphore(4)
                async with async_playwright() as p2:
                    browser2 = await p2.chromium.launch(
                        headless=True,
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    try:
                        context2 = await browser2.new_context(
                            ignore_https_errors=True,
                            viewport={"width": 1366, "height": 900},
                            locale="en-IN",
                            user_agent=BROWSER_UA,
                            proxy={
                                "server": "http://proxy.apify.com:8000",
                                "username": "groups-RESIDENTIAL,country-IN",
                                "password": proxy_password,
                            },
                            extra_http_headers={
                                "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
                                "Upgrade-Insecure-Requests": "1",
                            },
                        )
                        await context2.add_init_script(
                            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                        )

                        async def _try_proxy_pw(r):
                            async with pw_proxy_sem:
                                try:
                                    return await asyncio.wait_for(
                                        fetch_single_url_playwright(context2, r["url"], 35000),
                                        timeout=55,
                                    )
                                except asyncio.TimeoutError:
                                    return None, None, "Playwright via Apify India proxy timed out after 55s"
                                except Exception as exc:
                                    return None, None, f"Playwright proxy error: {type(exc).__name__}"

                        pw_proxy_res = await asyncio.gather(
                            *[_try_proxy_pw(r) for r in remaining_for_apify_pw]
                        )
                        pw_recovered = 0
                        for r, (filtered, shot_bytes, pw_err) in zip(remaining_for_apify_pw, pw_proxy_res):
                            if filtered:
                                r["filtered"] = filtered
                                r["shot_bytes"] = shot_bytes
                                r["method"] = "APIFY"
                                r["error"] = None
                                pw_recovered += 1
                            else:
                                r["apify_error"] = f"IN-HTTP: {r.get('apify_http_error')} | IN-PW: {pw_err}"
                                still_failed.append(r)
                        log(
                            f"Phase 2B (Playwright via Apify India Proxy) recovered "
                            f"{pw_recovered}/{len(remaining_for_apify_pw)} URLs."
                        )
                    finally:
                        try:
                            await browser2.close()
                        except Exception:
                            pass
                remaining_for_apify_pw = []  # Already handled via Apify India proxy directly!
        else:
            log(f"Direct Apify proxy password unavailable ({proxy_err}); falling back to batched Apify Actor...")
            remaining_for_apify_pw = failed_direct

    # -----------------------------------------------------------------------
    # Phase 2C (Backup): Batched Apify Playwright Actor (only if proxy password wasn't available)
    # -----------------------------------------------------------------------
    if remaining_for_apify_pw:
        eligible = remaining_for_apify_pw[:max_apify_urls]
        overflow = remaining_for_apify_pw[max_apify_urls:]
        for r in overflow:
            r["apify_error"] = f"Apify skipped (per-run URL cap {max_apify_urls} reached)"

        for batch_start in range(0, len(eligible), apify_batch_size):
            batch = eligible[batch_start : batch_start + apify_batch_size]
            if apify_disabled_reason:
                for r in batch:
                    r["apify_error"] = apify_disabled_reason
                continue
            if apify_runs_used >= max_apify_runs:
                for r in batch:
                    r["apify_error"] = f"Apify skipped (per-run batch cap {max_apify_runs} reached)"
                continue

            apify_runs_used += 1
            apify_urls_attempted += len(batch)
            log(
                f"Phase 2C (Apify Actor) batch {apify_runs_used}: "
                f"scraping {len(batch)} blocked URLs ({', '.join(r['portal_name'] for r in batch)})..."
            )
            batch_entries = [
                {"orig_url": r["url"], "portal_name": r["portal_name"]} for r in batch
            ]
            by_url, batch_err, is_fatal = await asyncio.to_thread(
                fetch_batch_via_apify, batch_entries
            )
            if is_fatal and batch_err:
                apify_disabled_reason = batch_err
            if batch_err:
                log(f"  Apify batch {apify_runs_used} error: {batch_err}")
                for r in batch:
                    r["apify_error"] = batch_err
                continue

            batch_recovered = 0
            for r in batch:
                item = by_url.get(r["url"])
                if not item:
                    r["apify_error"] = "Apify India proxy could not load page (timeout/blocked/down)"
                    continue
                filtered = filter_and_tag_links(item["loaded_url"], item["raw_links"])
                if filtered:
                    r["filtered"] = filtered
                    r["shot_path"] = item["shot_path"]
                    r["method"] = "APIFY"
                    r["error"] = None
                    batch_recovered += 1
                else:
                    r["apify_error"] = "Apify loaded page but found 0 matching exam notices"
            log(f"  Apify batch {apify_runs_used} recovered {batch_recovered}/{len(batch)} URLs.")

    # -----------------------------------------------------------------------
    # Phase 3: Aggregate per Portal, Baseline Newly Unlocked Portals, Download PDFs
    # -----------------------------------------------------------------------
    max_pdf_bytes = int(settings.get("max_pdf_mb", 5) * 1024 * 1024)
    max_new_per_portal = int(settings.get("max_new_items_per_portal_per_run", 15))
    max_total_attach_bytes = int(
        settings.get("max_total_email_attachments_mb", 18) * 1024 * 1024
    )

    by_portal = {}
    for r in url_results:
        by_portal.setdefault(r["portal_name"], []).append(r)

    all_results = []
    for group_name, portal_list in groups.items():
        for portal in portal_list:
            name = portal["name"]
            existing_list = seen.get(name, [])
            if not isinstance(existing_list, list):
                existing_list = []
            portal_was_unseen = len(existing_list) == 0

            portal_seen = set(existing_list)
            portal_new = []
            portal_attachments = []
            portal_failures = []
            used_apify = False
            any_url_succeeded = False

            for idx, r in enumerate(by_portal.get(name, [])):
                if not r["filtered"]:
                    apify_note = r.get("apify_error") or "Apify not attempted"
                    portal_failures.append(
                        f"{name} ({r['url']}): Direct failed [{r['error']}] | Apify [{apify_note}]"
                    )
                    continue

                any_url_succeeded = True
                if r["method"] == "APIFY":
                    used_apify = True

                url_new = []
                for entry in r["filtered"]:
                    if entry["key"] not in portal_seen:
                        portal_seen.add(entry["key"])
                        url_new.append(entry)

                # Only emit new-notice alerts if this portal was already baselined previously
                if not first_run and not portal_was_unseen and url_new:
                    try:
                        if r["shot_path"] and r["shot_path"].exists():
                            portal_attachments.append(r["shot_path"])
                        elif r["shot_bytes"]:
                            shot_path = ATTACH_DIR / safe_filename(f"{name}_{idx + 1}_page", "jpg")
                            shot_path.write_bytes(r["shot_bytes"])
                            portal_attachments.append(shot_path)
                    except Exception as exc:
                        log(f"WARNING: Could not save screenshot for {name}: {exc}")

                    for entry in url_new:
                        if len(portal_new) >= max_new_per_portal:
                            break
                        pdf_path, pdf_note = await asyncio.to_thread(
                            download_pdf,
                            entry["url"],
                            f"{name}_{entry['tag']}_{entry['title'][:35]}",
                            max_pdf_bytes,
                        )
                        if pdf_path:
                            portal_attachments.append(pdf_path)
                            entry["pdf_attached"] = pdf_path.name
                        elif pdf_note:
                            entry["pdf_note"] = pdf_note
                        entry["portal"] = name
                        entry["via_apify"] = r["method"] == "APIFY"
                        portal_new.append(entry)

            newly_baselined = any_url_succeeded and portal_was_unseen and not first_run
            status = (
                "APIFY OK"
                if (any_url_succeeded and used_apify)
                else ("DIRECT OK" if any_url_succeeded else "FAILED")
            )
            extra_tag = " (newly baselined)" if newly_baselined else ""
            log(
                f"  [{status}] {name}{extra_tag}: total_seen={len(portal_seen)}, "
                f"new={len(portal_new)}, failures={len(portal_failures)}"
            )
            for ferr in portal_failures:
                log(f"      -> {ferr}")

            all_results.append(
                {
                    "group": group_name,
                    "name": name,
                    "seen": sorted(portal_seen),
                    "new_items": portal_new,
                    "attachments": portal_attachments,
                    "failures": portal_failures,
                    "used_apify": used_apify,
                    "succeeded": any_url_succeeded,
                    "newly_baselined": newly_baselined,
                }
            )

    # Always persist updated seen memory BEFORE attempting any email delivery
    for res in all_results:
        if res["seen"]:
            seen[res["name"]] = res["seen"]
    save_seen(seen)

    direct_ok = [r["name"] for r in all_results if r["succeeded"] and not r["used_apify"]]
    apify_ok = [r["name"] for r in all_results if r["succeeded"] and r["used_apify"]]
    newly_baselined_all = [r["name"] for r in all_results if r["newly_baselined"]]
    all_failures = [f for r in all_results for f in r["failures"]]
    log(
        f"Scan complete & seen_jobs.json saved: "
        f"{len(direct_ok)} Direct OK, {len(apify_ok)} Apify OK, "
        f"{len(newly_baselined_all)} Newly Baselined, "
        f"{len(all_failures)} Failed URL(s), "
        f"Apify batches={apify_runs_used}/{max_apify_runs} ({apify_urls_attempted} URLs)."
    )

    # 1. First-Run Setup Confirmation Email
    if first_run:
        lines = [
            f"Quest Exam Monitor — Setup Complete ({timestamp_ist})",
            "=" * 55,
            "Your twice-daily monitor (8:00 AM & 6:00 PM IST) is now active.",
            "All existing notices have been saved into seen_jobs.json so you will NOT be flooded with old updates.",
            "Starting from the next scheduled run, you will receive grouped emails ONLY for brand-new exam updates (Recruitments, Admit Cards, Answer Keys, Results, Notices) or portal failures.",
            "",
            f"SUMMARY: {len(direct_ok)} Direct OK | {len(apify_ok)} Apify Fallback OK | {len(all_failures)} Failed URL(s)",
            f"Apify Batches Used This Run: {apify_runs_used} / {max_apify_runs} ({apify_urls_attempted} URLs)",
            "",
        ]
        if apify_ok:
            lines.append("Portals Requiring Apify India-Proxy Fallback:")
            lines.extend([f"- {n}" for n in apify_ok])
            lines.append("")
        if all_failures:
            lines.append("FAILED PORTALS (Check URL or Apify Token):")
            lines.extend([f"- {err}" for err in all_failures])
            lines.append("")

        send_email(
            f"Quest Exam Monitor — Setup Complete ({len(direct_ok) + len(apify_ok)}/{len(all_results)} Portals Live)",
            "\n".join(lines),
        )
        return

    # 2. Normal Twice-Daily Grouped Digest Emails (3 Clean Groups)
    emails_sent = 0
    email_errors = []
    for group_name in groups.keys():
        group_results = [r for r in all_results if r["group"] == group_name]
        group_new = [item for r in group_results for item in r["new_items"]]
        group_failures = [err for r in group_results for err in r["failures"]]
        group_attachments = [att for r in group_results for att in r["attachments"]]
        apify_used_portals = [r["name"] for r in group_results if r["used_apify"]]
        group_baselined = [r["name"] for r in group_results if r["newly_baselined"]]

        if not group_new and not group_failures and not group_baselined:
            continue

        lines = [
            f"Quest {session_label} Exam Digest — {group_name}",
            f"Checked: {timestamp_ist}",
            "=" * 55,
            "",
        ]

        if group_new:
            order = {"RECRUITMENT": 1, "ADMIT CARD": 2, "ANSWER KEY": 3, "RESULT": 4, "NOTICE": 5}
            group_new.sort(key=lambda x: (order.get(x["tag"], 9), x["portal"]))

            lines.append(f"NEW UPDATES FOUND ({len(group_new)}):")
            lines.append("-" * 55)
            for i, item in enumerate(group_new, 1):
                extra = ""
                if item.get("pdf_attached"):
                    extra = f" | PDF attached: {item['pdf_attached']}"
                elif item.get("pdf_note"):
                    extra = f" | {item['pdf_note']}"
                if item.get("via_apify"):
                    extra += " (via Apify)"
                lines.append(f"{i}. [{item['tag']}] [{item['portal']}] {item['title']}{extra}")
                lines.append(f"   Link: {item['url']}")
            lines.append("")

        if group_baselined:
            lines.append(
                f"NEWLY ACTIVATED & BASELINED PORTALS ({len(group_baselined)}) — "
                "Existing notices saved; future updates will trigger alerts:"
            )
            for pname in group_baselined:
                lines.append(f"- {pname}")
            lines.append("")

        if apify_used_portals:
            lines.append("Portals accessed via Apify India proxy: " + ", ".join(apify_used_portals))
            lines.append("")

        if group_failures:
            lines.append(f"FAILED PORTAL CHECKS ({len(group_failures)}) — ACTION NEEDED:")
            lines.append("-" * 55)
            for err in group_failures:
                lines.append(f"- {err}")
            lines.append("")

        if group_new and group_failures:
            subject = f"[QUEST {session_label}] {group_name}: {len(group_new)} Updates + {len(group_failures)} Failures"
        elif group_new:
            subject = f"[QUEST {session_label}] {group_name}: {len(group_new)} New Exam Updates"
        elif group_baselined and not group_failures:
            subject = f"[QUEST OK] {group_name}: {len(group_baselined)} Portal(s) Newly Activated (0 Failures)"
        elif group_baselined and group_failures:
            subject = f"[QUEST {session_label}] {group_name}: {len(group_baselined)} Activated, {len(group_failures)} Temporarily Unavailable"
        else:
            subject = f"[FAILED] {group_name}: {len(group_failures)} Portal(s) Failed"

        try:
            send_email(
                subject,
                "\n".join(lines),
                attachments=group_attachments,
                max_total_bytes=max_total_attach_bytes,
            )
            emails_sent += 1
        except Exception as exc:
            log(f"ERROR sending digest email for group {group_name!r}: {exc}")
            email_errors.append(f"{group_name}: {exc}")

    if email_errors:
        raise EmailSendError(
            "One or more digest emails failed to send:\n- " + "\n- ".join(email_errors)
        )

    # Optional manual test confirmation when user checks "force_test_email"
    if force_test_email and emails_sent == 0:
        send_email(
            f"[QUEST TEST OK] All {len(all_results)} Portals Checked — 0 New Updates",
            f"Manual test completed cleanly at {timestamp_ist}.\n"
            f"All {len(all_results)} portals responded with 0 failures and 0 new updates since the previous run.\n"
            f"Apify batches used: {apify_runs_used} / {max_apify_runs} ({apify_urls_attempted} URLs).",
        )


if __name__ == "__main__":
    try:
        asyncio.run(run_monitor())
    except EmailSendError as email_err:
        print(f"\nEMAIL DELIVERY ERROR: {email_err}\n", file=sys.stderr, flush=True)
        sys.exit(1)
    except Exception:
        err_trace = traceback.format_exc()
        print(f"\nUNHANDLED MONITOR CRASH:\n{err_trace}", file=sys.stderr, flush=True)
        try:
            send_email(
                "[CRASH] Quest Exam Monitor Script Crashed",
                f"The GitHub Actions Python monitor crashed with the following error:\n\n{err_trace}",
            )
        except Exception as notify_err:
            print(f"Could not send crash alert email: {notify_err}", file=sys.stderr, flush=True)
        sys.exit(1)
