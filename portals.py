"""
Job-portal scanner for JobRadar: Naukri, Indeed, Foundit, LinkedIn, Internshala.

These sites have no public API, so this opens a normal Chrome window (via
Playwright), loads their public search pages like a person would, and reads the
listings. It never logs in or applies. It is deliberately slow: a couple of
searches per site per run, with pauses between pages. If a site shows a block /
captcha page, that site is paused for several hours instead of retried.
"""
from __future__ import annotations

import html
import json
import random
import re
import urllib.parse
from datetime import datetime, timezone

PORTALS = ["naukri", "indeed", "foundit", "linkedin", "internshala"]
BLOCK_MARKERS = ("access denied", "blocked", "captcha", "are you a robot", "verify you are human",
                 "unusual traffic", "security check", "just a moment", "additional verification",
                 "verification required")


def _iso_ms(v):
    try:
        return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def _india(loc: str) -> str:
    loc = (loc or "").strip()
    return loc if "india" in loc.lower() else (f"{loc}, India" if loc else "India")


def _clean(s) -> str:
    s = html.unescape(str(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


_YRS = re.compile(r"(\d{1,2})(?:\.\d)?\s*(?:\+|-|to)?\s*(?:\d{1,2})?\s*(?:years?|yrs?)?", re.I)


def json_min_experience(obj, depth=0):
    """Find a 'minimum years of experience' value anywhere in a job's JSON (field names vary by site)."""
    if depth > 2 or not isinstance(obj, dict):
        return None
    found = []
    for k, v in obj.items():
        kl = k.lower()
        if "exp" in kl and not any(x in kl for x in ("expir", "export", "expect", "expand", "expos")):
            if "max" in kl:
                continue
            if isinstance(v, (int, float)) and 0 <= v <= 40:
                found.append(int(v))
            elif isinstance(v, dict):
                yrs = v.get("years", v.get("year", v.get("min")))
                if isinstance(yrs, (int, float)):
                    found.append(int(yrs))
                else:
                    r = json_min_experience(v, depth + 1)
                    if r is not None:
                        found.append(r)
            elif isinstance(v, str):
                m = _YRS.search(v)
                if m and (re.search(r"yr|year", v, re.I) or v.strip().isdigit() or "-" in v):
                    found.append(int(m.group(1)))
        elif isinstance(v, dict):
            r = json_min_experience(v, depth + 1)
            if r is not None:
                found.append(r)
    return min(found) if found else None


class Blocked(Exception):
    pass


def _check_block(page):
    # "Just a moment..." pages often finish loading by themselves after a few seconds; give them time first.
    for _ in range(8):
        t = (page.title() or "").lower()
        if "just a moment" not in t and "verif" not in t:
            break
        page.wait_for_timeout(2000)
    title = (page.title() or "").lower()
    head = ""
    try:
        head = page.inner_text("body", timeout=3000)[:400].lower()
    except Exception:
        pass
    if any(m in title for m in BLOCK_MARKERS) or any(m in head[:200] for m in ("access denied", "you have been blocked")):
        raise Blocked(f"blocked / captcha page ({page.title()[:60]})")


# ───────────── per-site readers (each returns list of normalised job dicts) ─────────────

def naukri(page, query, log):
    payloads = []

    def on_resp(r):
        if "jobapi/v3/search" in r.url:
            try:
                payloads.append(r.json())
            except Exception:
                pass

    page.on("response", on_resp)
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    page.goto(f"https://www.naukri.com/{slug}-jobs?jobAge=1", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(6000)
    page.remove_listener("response", on_resp)
    _check_block(page)
    out = []
    for data in payloads:
        for j in data.get("jobDetails") or []:
            ph = {p.get("type"): p.get("label") for p in j.get("placeholders") or [] if isinstance(p, dict)}
            sal = ph.get("salary") or ""
            jd = j.get("jdURL") or ""
            out.append(dict(
                uid=f"naukri:{j.get('jobId')}", source="naukri", title=j.get("title", ""),
                company=j.get("companyName", ""), location=_india(ph.get("location", "")), remote=False,
                url=urllib.parse.urljoin("https://www.naukri.com", jd),
                job_type=ph.get("experience") or j.get("experienceText") or "",
                salary="" if "not disclosed" in sal.lower() else sal,
                posted_at=_iso_ms(j.get("createdDate")),
                description=(j.get("tagsAndSkills") or "").replace(",", " ") + " " + _clean(j.get("jobDescription"))[:4000],
                min_exp=j.get("minimumExperience"),
            ))
    return out


def indeed(page, query, log):
    q = urllib.parse.urlencode({"q": query, "l": "India", "fromage": 1, "sort": "date"})
    page.goto(f"https://in.indeed.com/jobs?{q}", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(6000)
    _check_block(page)
    rows = page.eval_on_selector_all(".job_seen_beacon", """els => els.map(e => {
        const a = e.querySelector('a[data-jk]');
        const t = s => (e.querySelector(s)?.innerText || '').trim();
        return { jk: a?.getAttribute('data-jk'), title: a?.innerText?.trim() || t('h2.jobTitle'),
                 company: t('[data-testid="company-name"]'), location: t('[data-testid="text-location"]'),
                 salary: t('[data-testid="attribute_snippet_testid"]'), snippet: t('.job-snippet, [data-testid="jobsnippet_footer"]') };
    })""")
    return [dict(
        uid=f"indeed:{r['jk']}", source="indeed", title=r["title"], company=r["company"],
        location=_india(r["location"]), remote="remote" in (r["location"] or "").lower(),
        url=f"https://in.indeed.com/viewjob?jk={r['jk']}", job_type="",
        salary=r["salary"] if "₹" in (r["salary"] or "") else "", posted_at=None, description=r["snippet"],
    ) for r in rows if r.get("jk") and r.get("title")]


def foundit(page, query, log):
    payloads = []

    def on_resp(r):
        if "middleware/jobsearch" in r.url:
            try:
                payloads.append(r.json())
            except Exception:
                pass

    page.on("response", on_resp)
    q = urllib.parse.urlencode({"query": query, "locations": "India", "sort": 1})
    page.goto(f"https://www.foundit.in/srp/results?{q}", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(7000)
    page.remove_listener("response", on_resp)
    _check_block(page)
    out = []
    for data in payloads:
        resp = data.get("jobSearchResponse") or {}
        items = resp.get("data") if isinstance(resp, dict) else resp
        if isinstance(items, dict):
            items = items.get("jobs") or items.get("data") or []
        for i, j in enumerate(items or []):
            if not isinstance(j, dict):
                continue
            if i == 0:
                log(f"  foundit fields: {sorted(j.keys())[:60]}")
            g = lambda *keys: next((j[k] for k in keys if j.get(k)), "")
            locs = g("locations", "location", "jobLocations")
            if isinstance(locs, list):
                locs = ", ".join(x.get("city") or x.get("name") or "" if isinstance(x, dict) else str(x) for x in locs)
            skills = g("skills", "keySkills", "itSkills")
            if isinstance(skills, list):
                skills = " ".join(s.get("text") or s.get("name") or "" if isinstance(s, dict) else str(s) for s in skills)
            jid = g("jobId", "id")
            url = g("seoJdUrl", "jdUrl", "redirectUrl", "url")
            title = g("title", "designation", "jobTitle")
            if not (jid and title):
                continue
            company = g("companyName", "company")
            if isinstance(company, dict):
                company = company.get("name", "")
            out.append(dict(
                uid=f"foundit:{jid}", source="foundit", title=_clean(title), company=_clean(company),
                location=_india(str(locs)), remote=False,
                url=urllib.parse.urljoin("https://www.foundit.in/", url) if url else f"https://www.foundit.in/job/{jid}",
                job_type="", salary="", posted_at=_iso_ms(g("postedAt", "createdAt", "updatedAt")) if str(g("postedAt", "createdAt", "updatedAt")).isdigit() else None,
                description=f"{skills} {_clean(g('description', 'jobDescription'))[:3000]}",
                min_exp=json_min_experience(j),
            ))
    if payloads and not out:
        sample = (payloads[0].get("jobSearchResponse") or {})
        log(f"  foundit: response format not recognised (keys: {list(sample)[:10] if isinstance(sample, dict) else type(sample)})")
    return out


def linkedin(page, query, log):
    q = urllib.parse.urlencode({"keywords": query, "location": "India", "f_TPR": "r86400", "start": 0})
    page.goto(f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{q}",
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    _check_block(page)
    rows = page.eval_on_selector_all("li", """els => els.map(e => {
        const t = s => (e.querySelector(s)?.innerText || '').trim();
        const card = e.querySelector('[data-entity-urn]');
        return { urn: card?.getAttribute('data-entity-urn') || '', title: t('.base-search-card__title'),
                 company: t('.base-search-card__subtitle'), location: t('.job-search-card__location'),
                 url: e.querySelector('a.base-card__full-link')?.href || '', date: e.querySelector('time')?.getAttribute('datetime') || '',
                 salary: t('.job-search-card__salary-info') };
    })""")
    out = []
    for r in rows:
        jid = r["urn"].rsplit(":", 1)[-1]
        if not (jid and r["title"]):
            continue
        out.append(dict(
            uid=f"linkedin:{jid}", source="linkedin", title=r["title"], company=r["company"],
            location=_india(r["location"]), remote="remote" in r["location"].lower(),
            url=(r["url"].split("?")[0] or f"https://www.linkedin.com/jobs/view/{jid}"), job_type="",
            salary=r["salary"], posted_at=(r["date"] + "T00:00:00+00:00") if r["date"] else None, description="",
        ))
    return out


def internshala(page, query, log):
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    page.goto(f"https://internshala.com/jobs/{slug}-jobs/", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4000)
    _check_block(page)
    rows = page.eval_on_selector_all(".individual_internship[employment_type='job']", """els => els.map(e => {
        const t = s => (e.querySelector(s)?.innerText || '').trim();
        return { id: e.getAttribute('internshipid'), href: e.getAttribute('data-href') || e.querySelector('a.job-title-href')?.getAttribute('href') || '',
                 title: t('a.job-title-href') || t('.job-internship-name'), company: t('.company-name'),
                 location: t('.locations'), salary: t('.row-1-item span.desktop') };
    })""")
    return [dict(
        uid=f"internshala:{r['id']}", source="internshala", title=r["title"], company=r["company"],
        location=_india(r["location"]), remote="home" in r["location"].lower() or "remote" in r["location"].lower(),
        url=urllib.parse.urljoin("https://internshala.com", r["href"]), job_type="", salary=r["salary"],
        posted_at=None, description="",
    ) for r in rows if r.get("id") and r.get("title")]


_PAGE_EXP = re.compile(
    # "Experience: 5-8 Years", "Experience\n Software development: 2 years (Preferred)", "Min Exp 3 yrs"
    r"(?:experience|exp)\b[^.]{0,60}?(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|to|–)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)"
    # "5+ years of experience", "3 yrs of hands-on exp"
    r"|(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|to|–)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)[^.\n]{0,40}?(?:experience|exp\b)",
    re.I)

# Where each site puts the job's own description (so "similar jobs" on the page don't confuse us).
DESCRIPTION_SELECTORS = {
    "indeed": ["#jobDescriptionText", ".jobsearch-JobComponent"],
    "linkedin": [".show-more-less-html__markup", ".description__text", ".top-card-layout"],
    "internshala": [".detail_view", ".internship_details", "#details_container"],
    "foundit": [".jobDescInfo", ".job-description", "#jobDescription"],
}


def experience_from_page(page, url, site, log, debug):
    """Open a job's own page and read its experience requirement."""
    page.goto(url, wait_until="domcontentloaded", timeout=25000)
    page.wait_for_timeout(2500)
    _check_block(page)
    text = ""
    for sel in DESCRIPTION_SELECTORS.get(site, []):
        loc = page.locator(sel).first
        try:
            if loc.count():
                text = loc.inner_text(timeout=4000)
                if text.strip():
                    break
        except Exception:
            pass
    if not text.strip():
        text = page.inner_text("body", timeout=5000)
    m = _PAGE_EXP.search(text)
    if not m:
        if debug:
            log(f"    {site}: no experience on page '{page.title()[:60]}' ({len(text)} chars of text)")
        return None
    n = int(m.group(1) or m.group(2))
    return n if n <= 30 else None


READERS = {"naukri": naukri, "indeed": indeed, "foundit": foundit, "linkedin": linkedin, "internshala": internshala}


def run_portals(cfg: dict, sites: list[str], rotation: int, log, known_uids=frozenset()) -> dict:
    """Open one Chrome window, run a few searches per due site. Returns {site: (jobs, error)}."""
    from playwright.sync_api import sync_playwright

    queries = cfg.get("portal_queries") or ["python developer"]
    per_run = max(1, int(cfg.get("portal_queries_per_run", 2)))
    chosen = [queries[(rotation * per_run + i) % len(queries)] for i in range(min(per_run, len(queries)))]
    results = {s: ([], None) for s in sites}
    log(f"  portals: {', '.join(sites)} · searching {chosen}")
    import time as _t
    t0 = _t.time()
    budget = int(cfg.get("portal_time_budget_seconds", 480))   # keep the Chrome window short-lived
    with sync_playwright() as p:
        args = ["--window-size=1100,800", "--window-position=40,40"]
        try:
            browser = p.chromium.launch(channel="chrome", headless=False, args=args)
        except Exception:
            # No Google Chrome (e.g. Ubuntu with snap Chromium): use Playwright's own Chromium instead.
            browser = p.chromium.launch(headless=False, args=args)
        ctx = browser.new_context(viewport={"width": 1100, "height": 800}, locale="en-IN",
                                  timezone_id="Asia/Kolkata")
        page = ctx.new_page()
        try:
            for site in sites:
                jobs, err = [], None
                for q in chosen:
                    try:
                        jobs += READERS[site](page, q, log)
                    except Blocked as e:
                        err = e
                        break
                    except Exception as e:
                        err = RuntimeError(f"{type(e).__name__}: {str(e)[:150]}")
                    page.wait_for_timeout(random.randint(3000, 7000))
                seen, uniq = set(), []
                for j in jobs:
                    if j["uid"] not in seen:
                        seen.add(j["uid"]); uniq.append(j)
                # Search results on some sites don't show experience -> check each NEW job's own page once.
                cap = int(cfg.get("portal_detail_checks_per_site", 12))
                if _t.time() - t0 > budget:
                    log(f"  {site}: time budget used up — skipping job-page experience checks this run")
                    results[site] = (uniq, err)
                    continue
                todo = [j for j in uniq if j.get("min_exp") is None and j["uid"] not in known_uids
                        and not re.search(r"\b(senior|sr|lead|architect|staff|principal|head|manager|iii|iv|sde[- ]?3|l[45])\b", j["title"].lower())]
                checked, misses = 0, 0
                for j in todo[:cap]:
                    if _t.time() - t0 > budget:
                        break
                    try:
                        j["min_exp"] = experience_from_page(page, j["url"], site, log, debug=misses < 2)
                        misses += j["min_exp"] is None
                        j["exp_checked"] = True
                        checked += 1
                    except Blocked:
                        break
                    except Exception as e:
                        log(f"    {site}: job page failed ({type(e).__name__})")
                    page.wait_for_timeout(random.randint(1500, 3000))
                if todo:
                    found = sum(1 for j in todo[:cap] if j.get("min_exp") is not None)
                    log(f"  {site}: opened {checked} job pages to read experience ({found} stated it)")
                results[site] = (uniq, err)
        finally:
            log(f"  portals: finished in {int(_t.time() - t0)}s, closing Chrome")
            try:
                ctx.close()
            except Exception:
                pass
            browser.close()
    return results
