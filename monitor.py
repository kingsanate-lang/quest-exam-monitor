import asyncio
import base64
import json
import os
import re
import smtplib
import sys
import traceback
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import requests

# ---------------------------------------------------------------------------
# Paths & Timezone
# ---------------------------------------------------------------------------
CONFIG_FILE = Path("portals.json")
SEEN_FILE = Path("seen_jobs.json")
ATTACH_DIR = Path("attachments")
ATTACH_DIR.mkdir(exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))
META_KEY = "_meta"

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
        resp = requests.get(
            url,
            timeout=30,
            verify=False,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/128.0.0.0 Safari/537.36"
                )
            },
        )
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


def get_smtp_credentials():
    """Read, sanitize, and validate Gmail SMTP environment variables without leaking secrets."""
    raw_sender = os.environ.get("SENDER_EMAIL", "")
    raw_password = os.environ.get("SENDER_APP_PASSWORD", "")
    raw_receiver = os.environ.get("RECEIVER_EMAIL", "")

    sender = raw_sender.strip()
    # Remove all spaces, tabs, CR/LF, and non-breaking spaces from Gmail App Password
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

    is_google_app_pwd_shape = len(password) == 16 and password.isascii() and password.isalpha() and password.islower()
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
            "16-lowercase-letter Google App Password format. Make sure it is a Google App Password, not a regular password."
        )

    return sender, password, receivers


def send_email(subject, body, attachments=None, max_total_bytes=18 * 1024 * 1024):
    sender, password, receivers = get_smtp_credentials()

    # Sanitize subject header against stray newlines
    clean_subject = re.sub(r"[\r\n]+", " ", subject).strip()

    # Pre-validate attachments BEFORE setting body/adding attachments
    # (EmailMessage.set_content MUST be called BEFORE add_attachment!)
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
        """Authenticate cleanly using AUTH PLAIN directly so Gmail's 535 error isn't masked by smtplib's AUTH LOGIN retry on a closed socket."""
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
    last_conn_err = None
    try:
        for idx, (label, use_starttls, init_ok) in enumerate(attempts):
            try:
                _deliver(use_starttls=use_starttls, initial_response_ok=init_ok)
                log(f"Email sent successfully via {label}: {clean_subject!r}")
                return
            except (OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as conn_err:
                last_conn_err = conn_err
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
            "and SENDER_APP_PASSWORD is a valid 16-character Google App Password (not your regular password)."
        ) from auth_err
    except smtplib.SMTPServerDisconnected as disc_err:
        raise EmailSendError(
            f"Gmail SMTP disconnected during authentication across all modes ({disc_err}). "
            "Common causes: (1) SENDER_APP_PASSWORD is not a valid 16-letter Google App Password or was revoked, "
            "(2) SENDER_EMAIL does not match the Google account that generated the App Password, or "
            "(3) 2-Step Verification is disabled on the sender Gmail account."
        ) from disc_err
    except smtplib.SMTPException as smtp_err:
        raise EmailSendError(f"Gmail SMTP error ({type(smtp_err).__name__}): {smtp_err}") from smtp_err
    except Exception as exc:
        raise EmailSendError(f"Unexpected email send error ({type(exc).__name__}): {exc}") from exc


# ---------------------------------------------------------------------------
# Apify Fallback (Runs ONLY when GitHub Direct Check Fails / Gets Blocked)
# ---------------------------------------------------------------------------
APIFY_PAGE_FUNCTION = """
async function pageFunction(context) {
    const { page, request } = context;
    await page.waitForTimeout(3500);

    const links = await page.$$eval('a[href]', (els) =>
        els.map((e) => ({
            text: (e.innerText || e.textContent || '').trim(),
            href: e.getAttribute('href') || '',
        }))
    );

    let screenshotBase64 = null;
    try {
        const buf = await page.screenshot({ type: 'jpeg', quality: 55, fullPage: false });
        screenshotBase64 = buf.toString('base64');
    } catch (e) {}

    return {
        url: request.loadedUrl || request.url,
        title: await page.title(),
        links,
        screenshotBase64,
    };
}
"""


def fetch_via_apify(url, portal_name):
    """Run Apify's Playwright Scraper inside Apify using an Indian Residential Proxy."""
    token = re.sub(r"\s+", "", os.environ.get("APIFY_API_TOKEN", ""))
    if not token:
        return None, None, "Apify fallback skipped (APIFY_API_TOKEN secret is empty)", True

    endpoint = (
        "https://api.apify.com/v2/acts/apify~playwright-scraper/"
        "run-sync-get-dataset-items?timeout=120"
    )
    payload = {
        "startUrls": [{"url": url}],
        "maxRequestsPerCrawl": 1,
        "maxConcurrency": 1,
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
        "pageFunction": APIFY_PAGE_FUNCTION,
    }

    try:
        resp = requests.post(
            endpoint,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=140,
        )
        if resp.status_code == 402:
            return None, None, "Apify monthly free credit ($5) exhausted (HTTP 402)", True
        if resp.status_code in (401, 403):
            return None, None, f"Apify authentication/permission error (HTTP {resp.status_code})", True
        if resp.status_code >= 400:
            snippet = resp.text[:200].replace("\n", " ")
            return None, None, f"Apify API error HTTP {resp.status_code}: {snippet}", False

        items = resp.json()
        if not items or not isinstance(items, list):
            return None, None, "Apify returned empty dataset", False

        first = items[0] if isinstance(items[0], dict) else {}
        raw_links = first.get("links") or []
        shot_path = None
        if first.get("screenshotBase64"):
            try:
                shot_path = ATTACH_DIR / safe_filename(f"{portal_name}_apify", "jpg")
                shot_path.write_bytes(base64.b64decode(first["screenshotBase64"]))
            except Exception:
                shot_path = None

        return raw_links, shot_path, None, False
    except Exception as exc:
        err_msg = str(exc).replace(token, "***") if token else str(exc)
        return None, None, f"Apify request failed: {type(exc).__name__} — {err_msg[:180]}", False


# ---------------------------------------------------------------------------
# Direct Playwright Fetch on GitHub Actions
# ---------------------------------------------------------------------------
async def check_single_url_direct(context, url, timeout_ms):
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
        await page.wait_for_timeout(3500)

        if response is None:
            return None, None, "No HTTP response"
        if response.status >= 400:
            return None, None, f"HTTP {response.status}"

        raw_links = await page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => ({text: (e.innerText || e.textContent || '').trim(), href: e.getAttribute('href') || ''}))",
        )
        filtered = filter_and_tag_links(url, raw_links)
        if not filtered:
            return None, None, f"Page loaded (HTTP {response.status}) but 0 matching exam notices found"

        # Capture viewport screenshot bytes (saved only if new notices appear)
        shot_bytes = None
        try:
            shot_bytes = await page.screenshot(
                type="jpeg", quality=65, full_page=False, timeout=15000
            )
        except Exception:
            pass

        return filtered, shot_bytes, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__} — {str(exc)[:180]}"
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass


async def _check_portal_inner(
    context,
    group_name,
    portal,
    seen_for_portal,
    first_run,
    settings,
    apify_budget,
):
    name = portal["name"]
    urls = portal.get("urls", [])
    timeout_ms = int(settings.get("direct_timeout_ms", 45000))
    max_pdf_bytes = int(settings.get("max_pdf_mb", 5) * 1024 * 1024)
    max_new_per_portal = int(settings.get("max_new_items_per_portal_per_run", 15))

    portal_seen = set(seen_for_portal)
    portal_new = []
    portal_attachments = []
    portal_failures = []
    used_apify = False
    any_url_succeeded = False

    for idx, url in enumerate(urls):
        filtered, shot_bytes, direct_err = await check_single_url_direct(
            context, url, timeout_ms
        )
        apify_shot_path = None

        if direct_err:
            if apify_budget.get("disabled_reason"):
                portal_failures.append(
                    f"{name} ({url}): Direct failed [{direct_err}] | Apify skipped [{apify_budget['disabled_reason']}]"
                )
                continue

            # Attempt Apify fallback only if budget remains
            if apify_budget["used"] < apify_budget["max"]:
                apify_budget["used"] += 1
                raw_links, apify_shot_path, apify_err, fatal_apify = await asyncio.to_thread(
                    fetch_via_apify, url, f"{name}_{idx + 1}"
                )
                if fatal_apify and apify_err:
                    apify_budget["disabled_reason"] = apify_err

                if not apify_err and raw_links is not None:
                    filtered = filter_and_tag_links(url, raw_links)
                    if filtered:
                        used_apify = True
                        direct_err = None
                    else:
                        apify_err = "Apify loaded page but found 0 matching exam notices"
                if direct_err:
                    portal_failures.append(
                        f"{name} ({url}): Direct failed [{direct_err}] | Apify failed [{apify_err}]"
                    )
                    continue
            else:
                portal_failures.append(
                    f"{name} ({url}): Direct failed [{direct_err}] | Apify skipped (per-run cap {apify_budget['max']} reached)"
                )
                continue

        any_url_succeeded = True
        url_new = []
        for entry in filtered:
            if entry["key"] not in portal_seen:
                portal_seen.add(entry["key"])
                url_new.append(entry)

        if not first_run and url_new:
            # Attach screenshot for this updated portal page
            try:
                if apify_shot_path and apify_shot_path.exists():
                    portal_attachments.append(apify_shot_path)
                elif shot_bytes:
                    shot_path = ATTACH_DIR / safe_filename(f"{name}_{idx + 1}_page", "jpg")
                    shot_path.write_bytes(shot_bytes)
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
                entry["via_apify"] = used_apify
                portal_new.append(entry)

    status = "APIFY OK" if (any_url_succeeded and used_apify) else ("DIRECT OK" if any_url_succeeded else "FAILED")
    log(
        f"  [{status}] {name}: total_seen={len(portal_seen)}, "
        f"new={len(portal_new)}, failures={len(portal_failures)}"
    )

    return {
        "group": group_name,
        "name": name,
        "seen": sorted(portal_seen),
        "new_items": portal_new,
        "attachments": portal_attachments,
        "failures": portal_failures,
        "used_apify": used_apify,
        "succeeded": any_url_succeeded,
    }


async def check_portal(
    semaphore,
    context,
    group_name,
    portal,
    seen_for_portal,
    first_run,
    settings,
    apify_budget,
):
    name = portal["name"]
    urls = portal.get("urls", [])
    portal_timeout_sec = float(settings.get("portal_timeout_sec", 210))

    async with semaphore:
        try:
            return await asyncio.wait_for(
                _check_portal_inner(
                    context,
                    group_name,
                    portal,
                    seen_for_portal,
                    first_run,
                    settings,
                    apify_budget,
                ),
                timeout=portal_timeout_sec,
            )
        except asyncio.TimeoutError:
            err = f"{name} ({', '.join(urls)}): Timed out after {portal_timeout_sec}s overall portal limit"
            log(f"  [TIMEOUT] {err}")
            return {
                "group": group_name,
                "name": name,
                "seen": sorted(set(seen_for_portal)),
                "new_items": [],
                "attachments": [],
                "failures": [err],
                "used_apify": False,
                "succeeded": False,
            }
        except Exception as exc:
            err = f"{name}: Unexpected portal error — {type(exc).__name__}: {str(exc)[:180]}"
            log(f"  [ERROR] {err}")
            return {
                "group": group_name,
                "name": name,
                "seen": sorted(set(seen_for_portal)),
                "new_items": [],
                "attachments": [],
                "failures": [err],
                "used_apify": False,
                "succeeded": False,
            }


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
    # Fast Test Mode (~30s): skip scraping, test Gmail SMTP + seen_jobs commit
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
    # Full Scan Mode
    # -----------------------------------------------------------------------
    from playwright.async_api import async_playwright

    total_portals = sum(len(plist) for plist in groups.values())
    log(
        f"Starting full scan of {total_portals} portals "
        f"(first_run={first_run}, force_test_email={force_test_email})."
    )

    apify_budget = {
        "used": 0,
        "max": int(settings.get("max_apify_calls_per_run", 10)),
        "disabled_reason": None,
    }
    semaphore = asyncio.Semaphore(int(settings.get("concurrency", 4)))
    max_total_attach_bytes = int(
        settings.get("max_total_email_attachments_mb", 18) * 1024 * 1024
    )

    all_results = []
    portal_specs = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/128.0.0.0 Safari/537.36"
                ),
            )

            tasks = []
            for group_name, portal_list in groups.items():
                for portal in portal_list:
                    portal_specs.append((group_name, portal))
                    existing_list = seen.get(portal["name"], [])
                    if not isinstance(existing_list, list):
                        existing_list = []
                    tasks.append(
                        check_portal(
                            semaphore,
                            context,
                            group_name,
                            portal,
                            existing_list,
                            first_run,
                            settings,
                            apify_budget,
                        )
                    )

            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
            for (group_name, portal), res in zip(portal_specs, raw_results):
                if isinstance(res, Exception):
                    name = portal["name"]
                    existing_list = seen.get(name, [])
                    err = f"{name}: Unhandled task exception — {type(res).__name__}: {str(res)[:180]}"
                    log(f"  [ERROR] {err}")
                    all_results.append(
                        {
                            "group": group_name,
                            "name": name,
                            "seen": sorted(set(existing_list)) if isinstance(existing_list, list) else [],
                            "new_items": [],
                            "attachments": [],
                            "failures": [err],
                            "used_apify": False,
                            "succeeded": False,
                        }
                    )
                else:
                    all_results.append(res)
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    # Always persist updated seen memory BEFORE attempting any email delivery
    for res in all_results:
        if res["seen"]:
            seen[res["name"]] = res["seen"]
    save_seen(seen)

    direct_ok = [r["name"] for r in all_results if r["succeeded"] and not r["used_apify"]]
    apify_ok = [r["name"] for r in all_results if r["succeeded"] and r["used_apify"]]
    all_failures = [f for r in all_results for f in r["failures"]]
    log(
        f"Scan complete & seen_jobs.json saved: "
        f"{len(direct_ok)} Direct OK, {len(apify_ok)} Apify OK, "
        f"{len(all_failures)} Failed URL(s), Apify calls={apify_budget['used']}/{apify_budget['max']}."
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
            f"Apify Calls Used This Run: {apify_budget['used']} / {apify_budget['max']}",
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

        if not group_new and not group_failures:
            continue

        lines = [
            f"Quest {session_label} Exam Digest — {group_name}",
            f"Checked: {timestamp_ist}",
            "=" * 55,
            "",
        ]

        if group_new:
            # Sort by category priority so Admit Cards, Results, and Recruitments stand out cleanly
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

        if apify_used_portals:
            lines.append("Portals accessed via Apify fallback: " + ", ".join(apify_used_portals))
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
            f"All portals responded with 0 failures and 0 new updates since the previous run.\n"
            f"Apify calls used: {apify_budget['used']} / {apify_budget['max']}.",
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
