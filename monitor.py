import asyncio
import base64
import json
import os
import re
import smtplib
import traceback
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import requests
from playwright.async_api import async_playwright

# ---------------------------------------------------------------------------
# Paths & Timezone
# ---------------------------------------------------------------------------
CONFIG_FILE = Path("portals.json")
SEEN_FILE = Path("seen_jobs.json")
ATTACH_DIR = Path("attachments")
ATTACH_DIR.mkdir(exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))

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


def load_config():
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_seen(data):
    SEEN_FILE.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def safe_filename(text, ext):
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:65]
    return f"{clean or 'notice'}.{ext}"


def classify_notice(title, url):
    """Classify a notice into ADMIT CARD / ANSWER KEY / RESULT / RECRUITMENT / NOTICE."""
    combined = f"{title} {url}".lower()
    for tag, keywords in CATEGORY_RULES:
        if any(k in combined for k in keywords):
            return tag
    if url.lower().endswith(".pdf"):
        return "NOTICE"
    return None


def filter_and_tag_links(base_url, raw_links):
    """Extract genuine exam update links and discard navigation boilerplate."""
    results = []
    seen_local = set()

    for item in raw_links:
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


def send_email(subject, body, attachments=None, max_total_bytes=18 * 1024 * 1024):
    sender = os.environ["SENDER_EMAIL"]
    password = os.environ["SENDER_APP_PASSWORD"]
    receiver = os.environ["RECEIVER_EMAIL"]

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = receiver
    msg["Subject"] = subject

    attached_names = []
    skipped_notes = []
    total_size = 0

    for file_path in attachments or []:
        if not file_path or not file_path.exists():
            continue
        size = file_path.stat().st_size
        if total_size + size > max_total_bytes:
            skipped_notes.append(
                f"- {file_path.name} skipped (email attachment budget reached — use link above)"
            )
            continue
        ext = file_path.suffix.lower()
        if ext == ".pdf":
            maintype, subtype = "application", "pdf"
        elif ext in (".jpg", ".jpeg"):
            maintype, subtype = "image", "jpeg"
        else:
            maintype, subtype = "image", "png"
        msg.add_attachment(
            file_path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=file_path.name,
        )
        attached_names.append(file_path.name)
        total_size += size

    if skipped_notes:
        body += "\n\nATTACHMENTS SKIPPED DUE TO GMAIL SIZE CAP:\n" + "\n".join(skipped_notes)

    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)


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
    token = os.environ.get("APIFY_API_TOKEN", "").strip()
    if not token:
        return None, None, "Apify fallback skipped (APIFY_API_TOKEN secret is empty)"

    endpoint = (
        "https://api.apify.com/v2/acts/apify~playwright-scraper/"
        f"run-sync-get-dataset-items?token={token}&timeout=120"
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
        resp = requests.post(endpoint, json=payload, timeout=140)
        if resp.status_code == 402:
            return None, None, "Apify monthly free credit ($5) exhausted (HTTP 402)"
        if resp.status_code in (401, 403):
            return None, None, f"Apify authentication/permission error (HTTP {resp.status_code})"
        if resp.status_code >= 400:
            snippet = resp.text[:200].replace("\n", " ")
            return None, None, f"Apify API error HTTP {resp.status_code}: {snippet}"

        items = resp.json()
        if not items or not isinstance(items, list):
            return None, None, "Apify returned empty dataset"

        first = items[0]
        raw_links = first.get("links") or []
        shot_path = None
        if first.get("screenshotBase64"):
            shot_path = ATTACH_DIR / safe_filename(f"{portal_name}_apify", "jpg")
            shot_path.write_bytes(base64.b64decode(first["screenshotBase64"]))

        return raw_links, shot_path, None
    except Exception as exc:
        return None, None, f"Apify request failed: {type(exc).__name__} — {exc}"


# ---------------------------------------------------------------------------
# Direct Playwright Fetch on GitHub Actions
# ---------------------------------------------------------------------------
async def check_single_url_direct(context, url, timeout_ms):
    page = await context.new_page()
    try:
        # Block heavy video/audio/fonts to keep direct scans fast
        await page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("media", "font")
            else route.continue_(),
        )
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
            shot_bytes = await page.screenshot(type="jpeg", quality=65, full_page=False)
        except Exception:
            pass

        return filtered, shot_bytes, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__} — {str(exc)[:180]}"
    finally:
        await page.close()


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
    timeout_ms = settings.get("direct_timeout_ms", 45000)
    max_pdf_bytes = int(settings.get("max_pdf_mb", 5) * 1024 * 1024)
    max_new_per_portal = settings.get("max_new_items_per_portal_per_run", 15)

    portal_seen = set(seen_for_portal)
    portal_new = []
    portal_attachments = []
    portal_failures = []
    used_apify = False
    any_url_succeeded = False

    async with semaphore:
        for idx, url in enumerate(urls):
            filtered, shot_bytes, direct_err = await check_single_url_direct(
                context, url, timeout_ms
            )
            apify_shot_path = None

            if direct_err:
                # Attempt Apify fallback only if budget remains
                if apify_budget["used"] < apify_budget["max"]:
                    apify_budget["used"] += 1
                    raw_links, apify_shot_path, apify_err = await asyncio.to_thread(
                        fetch_via_apify, url, f"{name}_{idx + 1}"
                    )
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
                if apify_shot_path and apify_shot_path.exists():
                    portal_attachments.append(apify_shot_path)
                elif shot_bytes:
                    shot_path = ATTACH_DIR / safe_filename(f"{name}_{idx + 1}_page", "jpg")
                    shot_path.write_bytes(shot_bytes)
                    portal_attachments.append(shot_path)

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


async def run_monitor():
    requests.packages.urllib3.disable_warnings()
    config = load_config()
    settings = config.get("settings", {})
    groups = config.get("groups", {})
    seen = load_seen()
    first_run = len(seen) == 0
    force_test_email = os.environ.get("FORCE_TEST_EMAIL", "false").lower() == "true"

    now_ist = datetime.now(IST)
    timestamp_ist = now_ist.strftime("%d %b %Y, %I:%M %p IST")
    session_label = "Morning" if now_ist.hour < 14 else "Evening"

    apify_budget = {
        "used": 0,
        "max": int(settings.get("max_apify_calls_per_run", 10)),
    }
    semaphore = asyncio.Semaphore(int(settings.get("concurrency", 4)))
    max_total_attach_bytes = int(
        settings.get("max_total_email_attachments_mb", 18) * 1024 * 1024
    )

    all_results = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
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
                tasks.append(
                    check_portal(
                        semaphore,
                        context,
                        group_name,
                        portal,
                        seen.get(portal["name"], []),
                        first_run,
                        settings,
                        apify_budget,
                    )
                )

        all_results = await asyncio.gather(*tasks)
        await browser.close()

    # Persist updated seen memory
    for res in all_results:
        if res["seen"]:
            seen[res["name"]] = res["seen"]
    save_seen(seen)

    # 1. First-Run Setup Confirmation Email
    if first_run:
        direct_ok = [r["name"] for r in all_results if r["succeeded"] and not r["used_apify"]]
        apify_ok = [r["name"] for r in all_results if r["succeeded"] and r["used_apify"]]
        all_failures = [f for r in all_results for f in r["failures"]]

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

        send_email(
            subject,
            "\n".join(lines),
            attachments=group_attachments,
            max_total_bytes=max_total_attach_bytes,
        )
        emails_sent += 1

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
    except Exception:
        err_trace = traceback.format_exc()
        try:
            send_email(
                "[CRASH] Quest Exam Monitor Script Crashed",
                f"The GitHub Actions Python monitor crashed with the following error:\n\n{err_trace}",
            )
        finally:
            raise
