#!/usr/bin/env python3
"""
JobRadar — a background job hunter for macOS, Windows and Ubuntu.

  python3 jobradar.py install     # set up background scanning + dashboard (run once)
  python3 jobradar.py scan        # run one scan now (what the background agent runs)
  python3 jobradar.py status      # show background status + counts
  python3 jobradar.py list [status]   # list tracked jobs (new/applied/...)
  python3 jobradar.py mark <id> <status> [note]   # e.g. mark 12 applied
  python3 jobradar.py open        # open the dashboard in your browser
  python3 jobradar.py test-notify # send a test notification
  python3 jobradar.py uninstall   # stop the background agent (keeps your data)
  python3 jobradar.py run         # dashboard + scan every 10 min in one process (used on Windows/Ubuntu)

Only Python's standard library is used (plus Playwright for the job portals). Data lives in
~/Library/Application Support/JobRadar on macOS and %LOCALAPPDATA%\\JobRadar on Windows.
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
if IS_WIN:
    APP_HOME = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "JobRadar"
elif IS_MAC:
    APP_HOME = Path.home() / "Library" / "Application Support" / "JobRadar"
else:
    APP_HOME = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "JobRadar"
DB_PATH = APP_HOME / "jobradar.db"
CONFIG_PATH = APP_HOME / "config.json"
LOG_DIR = APP_HOME / "logs"
LOCK_PATH = APP_HOME / "scan.lock"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
SCAN_LABEL = "com.jobradar.scan"
DASH_LABEL = "com.jobradar.dashboard"
SCAN_INTERVAL_SECONDS = 600  # every 10 minutes

USER_AGENT = "JobRadar/1.0 (personal job alert script)"

# How often each source may actually be hit, regardless of scan frequency.
# Respects the sources' published guidance (Remotive asks for max 4x/day).
SOURCE_MIN_INTERVAL = {
    "remoteok": 60 * 60,
    "remotive": 6 * 60 * 60,
    "jobicy": 60 * 60,
    "himalayas": 60 * 60,
    "greenhouse": 30 * 60,
    "lever": 30 * 60,
    "ashby": 30 * 60,
    # job portals (opened in a real Chrome window, slow + polite)
    "naukri": 2 * 60 * 60,
    "indeed": 2 * 60 * 60,
    "foundit": 2 * 60 * 60,
    "linkedin": 2 * 60 * 60,
    "internshala": 2 * 60 * 60,
}
PORTAL_BLOCK_BACKOFF = 6 * 60 * 60  # pause a site this long if it shows a block/captcha page
SOURCE_LABEL = {
    "remoteok": "Remote OK", "remotive": "Remotive", "jobicy": "Jobicy",
    "himalayas": "Himalayas", "greenhouse": "Greenhouse", "lever": "Lever",
    "ashby": "Ashby", "naukri": "Naukri", "indeed": "Indeed", "foundit": "Foundit",
    "linkedin": "LinkedIn", "internshala": "Internshala", "manual": "Added by you",
}
STATUSES = ["new", "saved", "applied", "interview", "offer", "rejected", "hidden"]


# ───────────────────────────── utilities ─────────────────────────────

def log(msg: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    logf = LOG_DIR / "jobradar.log"
    try:
        if logf.exists() and logf.stat().st_size > 2_000_000:
            logf.replace(LOG_DIR / "jobradar.old.log")
        with open(logf, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config() -> dict:
    path = CONFIG_PATH if CONFIG_PATH.exists() else PROJECT_DIR / "config.default.json"
    with open(path) as f:
        return json.load(f)


def http_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


TAG_RE = re.compile(r"<[^>]+>")


def strip_html(s) -> str:
    if not s:
        return ""
    s = html.unescape(str(s))
    s = TAG_RE.sub(" ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def to_iso(value) -> str | None:
    """Normalise the many date formats sources use into UTC ISO-8601."""
    if value in (None, "", 0):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            v = float(value)
            if v > 1e12:  # milliseconds
                v /= 1000
            return datetime.fromtimestamp(v, tz=timezone.utc).isoformat(timespec="seconds")
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ───────────────────────────── database ─────────────────────────────

def db() -> sqlite3.Connection:
    APP_HOME.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            uid         TEXT UNIQUE NOT NULL,       -- source:external_id
            source      TEXT NOT NULL,
            title       TEXT NOT NULL,
            company     TEXT,
            location    TEXT,
            loc_tag     TEXT,                       -- India / Remote
            url         TEXT,
            job_type    TEXT,
            salary      TEXT,
            posted_at   TEXT,
            found_at    TEXT NOT NULL,
            score       INTEGER DEFAULT 0,
            matched     TEXT,                       -- comma list of matched keywords
            status      TEXT DEFAULT 'new',
            notes       TEXT DEFAULT '',
            applied_at  TEXT,
            updated_at  TEXT,
            notified    INTEGER DEFAULT 0,
            opened      INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
        CREATE TABLE IF NOT EXISTS source_state (
            source     TEXT PRIMARY KEY,
            last_run   REAL DEFAULT 0,
            last_ok    TEXT,
            last_error TEXT,
            last_count INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    return con


# ───────────────────────────── sources ─────────────────────────────
# Each fetcher returns a list of normalised dicts:
#   uid, source, title, company, location, remote(bool), url, job_type,
#   salary, posted_at, description

def fetch_remoteok(cfg):
    data = http_json("https://remoteok.com/api")
    out = []
    for j in data[1:]:
        smin, smax = j.get("salary_min") or 0, j.get("salary_max") or 0
        out.append(dict(
            uid=f"remoteok:{j.get('id')}", source="remoteok", title=j.get("position", ""),
            company=j.get("company", ""), location=j.get("location") or "", remote=True,
            url=j.get("url") or j.get("apply_url"), job_type="",
            salary=f"${smin:,}–${smax:,}" if smax else "",
            posted_at=to_iso(j.get("epoch") or j.get("date")),
            description=" ".join(j.get("tags") or []) + " " + strip_html(j.get("description"))[:6000],
        ))
    return out


def fetch_remotive(cfg):
    jobs, seen = [], set()
    for cat in ("software-dev", "data", "ai-ml"):
        for j in http_json(f"https://remotive.com/api/remote-jobs?category={cat}", timeout=60).get("jobs", []):
            if j.get("id") not in seen:
                seen.add(j.get("id")); jobs.append(j)
    out = []
    for j in jobs:
        out.append(dict(
            uid=f"remotive:{j.get('id')}", source="remotive", title=j.get("title", ""),
            company=j.get("company_name", ""), location=j.get("candidate_required_location") or "",
            remote=True, url=j.get("url"), job_type=(j.get("job_type") or "").replace("_", " "),
            salary=j.get("salary") or "", posted_at=to_iso(j.get("publication_date")),
            description=" ".join(j.get("tags") or []) + " " + (j.get("category") or "") + " "
                        + strip_html(j.get("description"))[:6000],
        ))
    return out


def fetch_jobicy(cfg):
    jobs, seen = [], set()
    for industry in ("dev", "data-science", "engineering"):
        url = f"https://jobicy.com/api/v2/remote-jobs?count=50&geo=apac&industry={industry}"
        for j in http_json(url).get("jobs", []):
            if j.get("id") not in seen:
                seen.add(j.get("id")); jobs.append(j)
    out = []
    for j in jobs:
        jt = j.get("jobType") or []
        sal = ""
        if j.get("salaryMin") and j.get("salaryMax"):
            sal = f"{j.get('salaryCurrency', '')} {j['salaryMin']:,}–{j['salaryMax']:,}".strip()
        out.append(dict(
            uid=f"jobicy:{j.get('id')}", source="jobicy", title=html.unescape(j.get("jobTitle", "")),
            company=j.get("companyName", ""), location=j.get("jobGeo") or "", remote=True,
            url=j.get("url"), job_type=", ".join(jt) if isinstance(jt, list) else str(jt),
            salary=sal, posted_at=to_iso(j.get("pubDate")),
            description=" ".join(j.get("jobIndustry") or []) + " " + strip_html(j.get("jobDescription"))[:6000],
        ))
    return out


def fetch_himalayas(cfg):
    out, seen = [], set()
    for q in cfg.get("himalayas_queries", []):
        url = "https://himalayas.app/jobs/api/search?" + urllib.parse.urlencode({"q": q, "country": "India"})
        try:
            data = http_json(url)
        except Exception as e:  # one bad query shouldn't kill the source
            log(f"  himalayas query '{q}' failed: {e}")
            continue
        for j in data.get("jobs", []):
            uid = f"himalayas:{j.get('guid') or j.get('applicationLink')}"
            if uid in seen:
                continue
            seen.add(uid)
            locs = j.get("locationRestrictions") or []
            sal = ""
            if j.get("minSalary") and j.get("maxSalary"):
                sal = f"{j.get('currency', '')} {j['minSalary']:,}–{j['maxSalary']:,}"
                if j.get("salaryPeriod") and j["salaryPeriod"] != "annual":
                    sal += f" / {j['salaryPeriod']}"
            out.append(dict(
                uid=uid, source="himalayas", title=j.get("title", ""), company=j.get("companyName", ""),
                location=", ".join(locs) if locs else "Worldwide", remote=True,
                url=j.get("applicationLink") or j.get("guid"), job_type=j.get("employmentType") or "",
                salary=sal, posted_at=to_iso(j.get("pubDate")),
                description=" ".join(j.get("categories") or []) + " " + strip_html(j.get("description"))[:6000],
            ))
        time.sleep(1)
    return out


def _many(fn, names):
    out = []
    with ThreadPoolExecutor(6) as ex:
        for name, res in zip(names, ex.map(lambda n: _safe(fn, n), names)):
            if isinstance(res, Exception):
                log(f"  {fn.__name__}({name}) failed: {res}")
            else:
                out.extend(res)
    return out


def _safe(fn, arg):
    try:
        return fn(arg)
    except Exception as e:
        return e


def _greenhouse_board(token):
    data = http_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    out = []
    for j in data.get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        out.append(dict(
            uid=f"greenhouse:{j.get('id')}", source="greenhouse", title=j.get("title", ""),
            company=j.get("company_name") or token, location=loc, remote="remote" in loc.lower(),
            url=j.get("absolute_url"), job_type="", salary="",
            posted_at=to_iso(j.get("first_published") or j.get("updated_at")), description="",
        ))
    return out


def _lever_board(company):
    data = http_json(f"https://api.lever.co/v0/postings/{company}?mode=json")
    out = []
    for j in data:
        cat = j.get("categories") or {}
        loc = ", ".join(cat.get("allLocations") or []) or cat.get("location") or ""
        if j.get("country") == "IN" and "india" not in loc.lower():
            loc = f"{loc}, India".strip(", ")
        out.append(dict(
            uid=f"lever:{j.get('id')}", source="lever", title=j.get("text", ""),
            company=company.capitalize(), location=loc,
            remote=(j.get("workplaceType") == "remote"), url=j.get("hostedUrl"),
            job_type=cat.get("commitment") or "", salary="", posted_at=to_iso(j.get("createdAt")),
            description=(j.get("descriptionPlain") or "")[:6000],
        ))
    return out


def _ashby_board(name):
    data = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{name}")
    out = []
    for j in data.get("jobs", []):
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        addr = ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""
        loc = ", ".join(x for x in locs + [addr] if x)
        out.append(dict(
            uid=f"ashby:{j.get('id') or j.get('jobUrl')}", source="ashby", title=j.get("title", ""),
            company=name.capitalize(), location=loc, remote=bool(j.get("isRemote")),
            url=j.get("jobUrl"), job_type=j.get("employmentType") or "", salary="",
            posted_at=to_iso(j.get("publishedAt")), description=(j.get("descriptionPlain") or "")[:6000],
        ))
    return out


def fetch_greenhouse(cfg):
    return _many(_greenhouse_board, cfg["companies"].get("greenhouse", []))


def fetch_lever(cfg):
    return _many(_lever_board, cfg["companies"].get("lever", []))


def fetch_ashby(cfg):
    return _many(_ashby_board, cfg["companies"].get("ashby", []))


FETCHERS = {
    "remoteok": fetch_remoteok, "remotive": fetch_remotive, "jobicy": fetch_jobicy,
    "himalayas": fetch_himalayas, "greenhouse": fetch_greenhouse, "lever": fetch_lever,
    "ashby": fetch_ashby,
}


# ───────────────────────────── matching ─────────────────────────────

def _kw_regex(words):
    parts = sorted({re.escape(w.lower().strip()) for w in words if w.strip()}, key=len, reverse=True)
    if not parts:
        return None
    return re.compile(r"(?<![a-z0-9])(" + "|".join(parts) + r")(?![a-z0-9])")


class Matcher:
    def __init__(self, cfg):
        self.cfg = cfg
        self.role = _kw_regex(cfg["role_keywords"])
        self.skill = _kw_regex(cfg["skills"])
        self.exclude = _kw_regex(cfg["exclude_title"])
        self.india = _kw_regex(cfg["india_terms"])
        self.world = _kw_regex(cfg["worldwide_terms"])
        self.max_age = timedelta(days=cfg.get("max_age_days", 21))
        # preferred_cities: {"Bengaluru": ["bengaluru", "bangalore"], ...}; empty = any Indian city
        self.cities = {name: _kw_regex(aliases) for name, aliases in (cfg.get("preferred_cities") or {}).items()}
        self.remote_words = re.compile(r"\b(remote|work from home|wfh|anywhere in india|pan india)\b")
        # Stacks the user does not want (title = always excluded; description = excluded when it's the only stack)
        self.bad_stack = _kw_regex(cfg.get("exclude_stacks") or [])
        self.good_stack = _kw_regex(cfg.get("wanted_stacks") or [])
        self.frontend = _kw_regex(cfg.get("frontend_terms") or []) if cfg.get("exclude_frontend_only", True) else None
        self.fullstack = _kw_regex(cfg.get("fullstack_terms") or [])

    def location(self, job) -> str | None:
        """Return the matching city, 'Remote', or None if the job is outside the user's locations."""
        loc = (job.get("location") or "").lower()
        if self.cities:
            hits = [name for name, rx in self.cities.items() if rx.search(loc)]
            if hits:
                return " / ".join(hits[:3])
        elif self.india.search(loc):
            return "India"
        if not self.cfg.get("include_remote", True):
            return None
        if self.remote_words.search(loc) and not re.search(r"\bhybrid\b", loc):
            if not re.search(r"\b(us|usa|united states|canada|uk|united kingdom|europe|eu|emea|latam|germany)\b", loc):
                return "Remote"
        if job.get("remote"):
            # Remote boards: accept India / empty / worldwide / APAC; reject country-locked roles.
            if not loc.strip() or self.world.search(loc) or self.india.search(loc):
                # "Remote - US", "Remote (USA only)" etc. are not worldwide.
                if re.search(r"\b(us|usa|united states|canada|uk|united kingdom|europe|eu|emea|latam|germany)\b", loc) \
                        and not re.search(r"\b(worldwide|anywhere|global|apac|asia|india)\b", loc):
                    return None
                return "Remote"
        return None

    def score(self, job):
        title = (job.get("title") or "").lower()
        if not title or (self.exclude and self.exclude.search(title)):
            return 0, []
        if self.cfg.get("exclude_senior_titles", True) and re.search(
                r"\b(senior|sr\.?|lead|architect|staff|principal|head|iii|iv|sde[- ]?3|sde[- ]?4|engineer 3|developer 3|l[45])\b", title):
            return 0, []
        if self.bad_stack and self.bad_stack.search(title):
            return 0, []
        if self.frontend and self.frontend.search(title) and not (self.fullstack and self.fullstack.search(title)):
            return 0, []
        desc_l = (job.get("description") or "").lower()
        if self.bad_stack and desc_l and len(set(self.bad_stack.findall(desc_l))) >= 1 \
                and not (self.good_stack and self.good_stack.search(title + " " + desc_l)):
            return 0, []
        role_hits = set(self.role.findall(title))
        if not role_hits:
            return 0, []
        loc_tag = self.location(job)
        if not loc_tag:
            return 0, []
        posted = job.get("posted_at")
        if posted:
            try:
                if datetime.now(timezone.utc) - datetime.fromisoformat(posted) > self.max_age:
                    return 0, []
            except ValueError:
                pass

        score = 45 + min(10, 5 * (len(role_hits) - 1))
        desc = (job.get("description") or "").lower()
        title_skills = set(self.skill.findall(title)) if self.skill else set()
        desc_skills = (set(self.skill.findall(desc)) if self.skill else set()) - title_skills
        score += min(20, 10 * len(title_skills)) + min(20, 3 * len(desc_skills))
        if loc_tag != "Remote":
            score += 10
        else:
            score += 5
        jt = (job.get("job_type") or "").lower()
        if any(w in jt for w in ("freelance", "contract")) or "freelance" in title:
            score += 5
        if re.search(r"\b(intern|internship)\b", title):
            score -= 10
        matched = sorted(role_hits | title_skills | set(list(desc_skills)[:8]))
        job["loc_tag"] = loc_tag
        return max(0, min(100, score)), matched


# ───────────────────────────── salary / experience ─────────────────────────────

FX_TO_INR = {"usd": 85, "$": 85, "eur": 92, "€": 92, "gbp": 108, "£": 108, "cad": 61, "aud": 56, "sgd": 65}
_NUM = r"(\d+(?:[.,]\d+)*)\s*(k|m|l|lac|lacs|lakh|lakhs|cr|crore)?"


def parse_salary_lpa(text: str):
    """Best-effort: turn a salary string into (min, max) in lakhs-per-annum INR, or None."""
    t = (text or "").lower().replace("–", "-").replace("—", "-")
    if not t or "not disclosed" in t or not re.search(r"\d", t):
        return None
    found = []
    for m in re.finditer(_NUM, t):
        try:
            found.append((float(m.group(1).replace(",", "")), m.group(2) or ""))
        except ValueError:
            continue
    found = [f for f in found if f[0] > 0][:2]
    shared = next((u for _, u in reversed(found) if u), "")   # "8-12 Lacs", "50-70k": unit applies to both
    nums = []
    for v, unit in found:
        unit = unit or (shared if v < 1000 else "")
        if unit == "k":
            v *= 1_000
        elif unit == "m":
            v *= 1_000_000
        elif unit in ("l", "lac", "lacs", "lakh", "lakhs"):
            v *= 100_000
        elif unit in ("cr", "crore"):
            v *= 10_000_000
        nums.append(v)
    if not nums:
        return None
    lakh_words = re.search(r"\b(lpa|lacs?|lakhs?|l\.?p\.?a)\b", t)
    if lakh_words and max(nums) < 1000:          # "8-12 Lacs PA" -> already in lakhs
        nums = [n * 100_000 for n in nums]
    rate = next((r for c, r in FX_TO_INR.items() if c in t), 1)
    nums = [n * rate for n in nums]
    if re.search(r"hour|/hr|hourly", t):
        nums = [n * 2080 for n in nums]
    elif re.search(r"month|/mo|monthly|p\.?m\b", t):
        nums = [n * 12 for n in nums]
    lpa = [round(n / 100_000, 1) for n in nums]
    if max(lpa) < 0.5:                           # junk like "5" with no unit
        return None
    return min(lpa), max(lpa)


_EXP_RE = re.compile(r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)")


def min_experience(job) -> int | None:
    """Minimum years a job asks for, from structured data or the description text."""
    v = job.get("min_exp")
    if v is not None and str(v).isdigit():
        return int(v)
    for field in (job.get("job_type") or "", job.get("title") or "", job.get("description") or ""):
        t = field.lower()
        found = []
        for m in _EXP_RE.finditer(t):
            ctx = t[max(0, m.start() - 70): m.end() + 40]
            if "experience" in ctx or "exp" in ctx or field is not job.get("description"):
                n = int(m.group(1))
                if n <= 25:
                    found.append(n)
        if found:
            return min(found)
    return None


# ───────────────────────────── notifications ─────────────────────────────

def _notify_windows(title, subtitle, message, open_url):
    """Native Windows 10/11 toast via the built-in Windows PowerShell; clicking it opens open_url."""
    import base64
    from xml.sax.saxutils import escape, quoteattr
    launch = f' activationType="protocol" launch={quoteattr(open_url)}' if open_url else ""
    xml = (f"<toast{launch}><visual><binding template='ToastGeneric'><text>{escape(title)}</text>"
           f"<text>{escape(subtitle)}</text><text>{escape(message)}</text></binding></visual>"
           f"<audio src='ms-winsoundevent:Notification.Default'/></toast>")
    ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
          "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;"
          "$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml('" + xml.replace("'", "''") + "');"
          "$t = [Windows.UI.Notifications.ToastNotification]::new($x);"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
          "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($t)")
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                   timeout=20, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def notify(title: str, subtitle: str, message: str, open_url: str | None = None, group: str | None = None):
    if IS_WIN:
        try:
            _notify_windows(title, subtitle, message, open_url)
        except Exception as e:
            log(f"Windows notification failed: {e}")
        return
    if not IS_MAC:
        if shutil.which("notify-send"):
            body = f"{subtitle}\n{message}"
            if open_url and shutil.which("xdg-open"):
                # Wait for a click in a detached helper so the scan isn't blocked.
                helper = ('r=$(notify-send -a JobRadar -A open=Open --wait "$1" "$2" 2>/dev/null) || '
                          '{ notify-send -a JobRadar "$1" "$2"; exit 0; }; [ "$r" = open ] && xdg-open "$3"')
                subprocess.Popen(["sh", "-c", helper, "jobradar", title, body, open_url],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            else:
                subprocess.run(["notify-send", "-a", "JobRadar", title, body], timeout=15, capture_output=True)
        else:
            log("Install notifications with:  sudo apt install libnotify-bin")
        return
    tn = shutil.which("terminal-notifier") or next(
        (p for p in ("/opt/homebrew/bin/terminal-notifier", "/usr/local/bin/terminal-notifier") if os.path.exists(p)),
        None,
    )
    if tn:
        cmd = [tn, "-title", title, "-subtitle", subtitle, "-message", message, "-sound", "Glass"]
        if open_url:
            cmd += ["-open", open_url]
        if group:
            cmd += ["-group", group]
        try:
            subprocess.run(cmd, timeout=15, capture_output=True)
            return
        except Exception as e:
            log(f"terminal-notifier failed, falling back to osascript: {e}")
    esc = lambda s: (s or "").replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{esc(message)}" with title "{esc(title)}" subtitle "{esc(subtitle)}" sound name "Glass"'
    subprocess.run(["osascript", "-e", script], timeout=15, capture_output=True)


def dashboard_url(cfg, path="") -> str:
    return f"http://127.0.0.1:{cfg.get('dashboard_port', 8765)}/{path}"


# ───────────────────────────── scanning ─────────────────────────────

_LOCK_HANDLE = None


def acquire_scan_lock() -> bool:
    """Only one scan at a time (works on macOS, Linux and Windows). The lock is released when the process exits."""
    global _LOCK_HANDLE
    APP_HOME.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+")
    try:
        if IS_WIN:
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    _LOCK_HANDLE = fh
    return True


def release_scan_lock():
    global _LOCK_HANDLE
    if _LOCK_HANDLE:
        try:
            if IS_WIN:
                import msvcrt
                _LOCK_HANDLE.seek(0)
                msvcrt.locking(_LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(_LOCK_HANDLE, fcntl.LOCK_UN)
        except OSError:
            pass
        _LOCK_HANDLE.close()
        _LOCK_HANDLE = None


def scan(force: bool = False) -> dict:
    if not acquire_scan_lock():
        log("Another scan is already running — skipping.")
        return {"skipped": True}
    try:
        return _scan(force)
    finally:
        release_scan_lock()


def _scan(force: bool = False) -> dict:

    cfg = load_config()
    matcher = Matcher(cfg)
    con = db()

    # Paused from the dashboard -> no background checks until resumed. ("Scan now" still works.)
    if not force and is_paused(con):
        log("Scan: background checks are paused from the dashboard.")
        return {"paused": True}

    # Daily goal reached -> background checks rest until local midnight. ("Scan now" still works.)
    goal = cfg.get("daily_application_goal") or 0
    if goal and not force:
        done = applied_today(con)
        if done >= goal:
            today_local = datetime.now().astimezone().date().isoformat()
            told = con.execute("SELECT v FROM meta WHERE k='goal_notified'").fetchone()
            if not told or told["v"] != today_local:
                con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('goal_notified',?)", (today_local,))
                con.commit()
                notify("🎉 Daily goal reached!", f"{done} applications today",
                       "Background job checks are paused until tomorrow. Great work!",
                       dashboard_url(cfg), group="jobradar-goal")
            log(f"Scan: paused — {done}/{goal} applications done today. Resuming tomorrow.")
            return {"paused": True, "applied_today": done}

    first_run = con.execute("SELECT v FROM meta WHERE k='seeded'").fetchone() is None
    state = {r["source"]: r for r in con.execute("SELECT * FROM source_state")}

    from portals import PORTALS, Blocked, run_portals

    due, due_portals = [], []
    for name, enabled in cfg.get("sources", {}).items():
        if not enabled or (name not in FETCHERS and name not in PORTALS):
            continue
        last = state[name]["last_run"] if name in state else 0
        if (force and time.time() >= (last or 0)) or time.time() - (last or 0) >= SOURCE_MIN_INTERVAL.get(name, 3600):
            (due_portals if name in PORTALS else due).append(name)
    never_ran = {n for n in due + due_portals if n not in state}
    due_all = due + due_portals
    if not due_all:
        log("Scan: no sources due yet.")
        return {"due": [], "new": 0}
    log(f"Scan: fetching {', '.join(due_all)}")

    def run(name):
        try:
            return name, FETCHERS[name](cfg), None
        except Exception as e:
            return name, [], e

    results = []
    if due:
        with ThreadPoolExecutor(len(due)) as ex:
            results = list(ex.map(run, due))
    if due_portals:
        row = con.execute("SELECT v FROM meta WHERE k='portal_rot'").fetchone()
        rot = int(row["v"]) if row else 0
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('portal_rot',?)", (str(rot + 1),))
        con.commit()
        try:
            known = {r[0] for r in con.execute(
                f"SELECT uid FROM jobs WHERE source IN ({','.join('?' * len(due_portals))})", due_portals)}
            for name, (jobs, err) in run_portals(cfg, due_portals, rot, log, known).items():
                results.append((name, jobs, err))
        except Exception as e:  # e.g. Chrome/Playwright missing
            results += [(n, [], RuntimeError(f"browser failed: {e}")) for n in due_portals]

    new_matches = []
    yrs = cfg.get("your_experience_years")
    max_exp = None if yrs is None else yrs + cfg.get("experience_stretch_years", 1)
    min_lpa = cfg.get("min_salary_lpa")
    for name, jobs, err in results:
        next_run = time.time() + (PORTAL_BLOCK_BACKOFF if isinstance(err, Blocked) else 0)
        con.execute(
            "INSERT INTO source_state(source,last_run,last_ok,last_error,last_count) VALUES(?,?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET last_run=excluded.last_run, "
            "last_ok=COALESCE(excluded.last_ok, source_state.last_ok), last_error=excluded.last_error, "
            "last_count=excluded.last_count",
            (name, next_run, None if err else now_iso(), str(err)[:300] if err else None, len(jobs)),
        )
        if err:
            log(f"  {name}: ERROR {err}" + (" — pausing this site for 6h" if isinstance(err, Blocked) else ""))
        kept = 0
        for job in jobs:
            if not job.get("uid") or not job.get("url"):
                continue
            need = min_experience(job)
            if max_exp is not None and need is not None and need > max_exp:
                continue
            sal = parse_salary_lpa(job.get("salary"))
            if min_lpa and not sal and not cfg.get("keep_undisclosed_salary", True):
                continue
            if min_lpa and sal and sal[1] < min_lpa:
                continue
            score, matched = matcher.score(job)
            if score and min_lpa and sal and sal[0] >= min_lpa:
                score = min(100, score + 8)
            if score and sal:
                matched = [f"₹{sal[0]:g}–{sal[1]:g} LPA" if sal[0] != sal[1] else f"₹{sal[0]:g} LPA"] + matched
            if score and need is not None:
                matched = [f"{need}+ yrs"] + matched
            elif score and name in PORTALS:
                matched = ["exp not stated"] + matched
            if score < cfg.get("min_score_to_save", 40):
                continue
            kept += 1
            row = con.execute("SELECT id FROM jobs WHERE uid=?", (job["uid"],)).fetchone()
            if row:
                con.execute("UPDATE jobs SET score=?, matched=? WHERE id=?", (score, ",".join(matched), row["id"]))
                continue
            cur = con.execute(
                "INSERT INTO jobs(uid,source,title,company,location,loc_tag,url,job_type,salary,posted_at,"
                "found_at,score,matched,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job["uid"], job["source"], job["title"].strip(), (job.get("company") or "").strip(),
                 job.get("location"), job.get("loc_tag"), job["url"], job.get("job_type"), job.get("salary"),
                 job.get("posted_at"), now_iso(), score, ",".join(matched), now_iso()),
            )
            new_matches.append(dict(job, id=cur.lastrowid, score=score, silent=name in never_ran))
        log(f"  {name}: {len(jobs)} jobs fetched, {kept} relevant")
    con.commit()

    # ── notifications ──
    # A source's very first fetch is recorded silently (no flood of old jobs).
    to_notify = sorted(
        [j for j in new_matches if j["score"] >= cfg.get("min_score_to_notify", 60) and not j["silent"]],
        key=lambda j: -j["score"],
    )
    if first_run:
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('seeded',?)", (now_iso(),))
        if new_matches:
            notify("🎯 JobRadar is running",
                   f"Found {len(new_matches)} relevant open jobs",
                   "From now on you'll get an alert for each new match. Click to open your dashboard.",
                   dashboard_url(cfg), group="jobradar-summary")
        ids = [j["id"] for j in new_matches]
    else:
        limit = cfg.get("max_notifications_per_scan", 4)
        for j in to_notify[:limit]:
            notify(f"🎯 New job match · {j['score']}%",
                   f"{j.get('company') or 'Unknown company'} · {j.get('loc_tag')}",
                   j["title"], dashboard_url(cfg, f"go/{j['id']}"), group=f"jobradar-{j['id']}")
            time.sleep(1)
        extra = len(to_notify) - limit
        if extra > 0:
            notify("🎯 JobRadar", f"+{extra} more new matches", "Click to see them all in your dashboard.",
                   dashboard_url(cfg), group="jobradar-summary")
        ids = [j["id"] for j in to_notify]
    if ids:
        con.executemany("UPDATE jobs SET notified=1 WHERE id=?", [(i,) for i in ids])
    con.commit()
    log(f"Scan done: {len(new_matches)} new relevant jobs, {len(to_notify)} above alert threshold"
        + (" (first run: seeded silently)" if first_run else ""))
    return {"due": due_all, "new": len(new_matches), "alerts": len(to_notify)}


# ───────────────────────────── tracker helpers ─────────────────────────────

def set_status(con, job_id: int, status: str | None = None, notes: str | None = None):
    if status and status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise KeyError(job_id)
    fields, vals = ["updated_at=?"], [now_iso()]
    if status:
        fields.append("status=?"); vals.append(status)
        if status == "applied" and not row["applied_at"]:
            fields.append("applied_at=?"); vals.append(now_iso())
    if notes is not None:
        fields.append("notes=?"); vals.append(notes)
    con.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id=?", (*vals, job_id))
    con.commit()


def add_manual(con, data: dict) -> int:
    title = (data.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    status = data.get("status") or "applied"
    cur = con.execute(
        "INSERT INTO jobs(uid,source,title,company,location,loc_tag,url,found_at,score,status,notes,"
        "applied_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"manual:{time.time_ns()}", "manual", title, (data.get("company") or "").strip(),
         (data.get("location") or "").strip(), "", (data.get("url") or "").strip(), now_iso(), 0, status,
         (data.get("notes") or "").strip(), now_iso() if status == "applied" else None, now_iso()),
    )
    con.commit()
    return cur.lastrowid


def local_midnight_utc() -> str:
    """Start of *today in your local time zone*, as a UTC ISO string (how applied_at is stored)."""
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds")


def applied_today(con) -> int:
    return con.execute("SELECT COUNT(*) FROM jobs WHERE applied_at>=?", (local_midnight_utc(),)).fetchone()[0]


# ───────────────────────────── settings (edited from the dashboard) ─────────────────────────────

def _clean_list(v, limit=40, maxlen=60):
    out = []
    for x in v if isinstance(v, list) else []:
        x = re.sub(r"\s+", " ", str(x)).strip()[:maxlen]
        if x and x.lower() not in (o.lower() for o in out):
            out.append(x)
    return out[:limit]


CITY_ALIASES = {"bengaluru": ["bangalore", "bengaluru urban"], "mumbai": ["navi mumbai", "bombay"],
                "chennai": ["madras"], "hyderabad": ["secunderabad"], "gurugram": ["gurgaon"], "gurgaon": ["gurugram"],
                "delhi": ["new delhi", "delhi ncr"], "kolkata": ["calcutta"], "thiruvananthapuram": ["trivandrum"],
                "kochi": ["cochin"], "vadodara": ["baroda"], "mysuru": ["mysore"]}


def settings_get() -> dict:
    cfg = load_config()
    return {
        "your_name": cfg.get("your_name") or "",
        "your_experience_years": cfg.get("your_experience_years"),
        "experience_stretch_years": cfg.get("experience_stretch_years", 1),
        "min_salary_lpa": cfg.get("min_salary_lpa") or 0,
        "keep_undisclosed_salary": cfg.get("keep_undisclosed_salary", True),
        "cities": list((cfg.get("preferred_cities") or {}).keys()),
        "include_remote": cfg.get("include_remote", True),
        "portal_queries": cfg.get("portal_queries") or [],
        "exclude_stacks": cfg.get("exclude_stacks") or [],
        "exclude_frontend_only": cfg.get("exclude_frontend_only", True),
        "exclude_senior_titles": cfg.get("exclude_senior_titles", True),
        "daily_application_goal": cfg.get("daily_application_goal") or 0,
        "min_score_to_notify": cfg.get("min_score_to_notify", 65),
    }


def settings_save(data: dict) -> dict:
    cfg = load_config()

    def num(key, lo, hi, cast=float):
        if key in data and data[key] not in (None, ""):
            try:
                v = cast(float(data[key]))
            except (TypeError, ValueError):
                raise ValueError(f"{key.replace('_', ' ')} must be a number")
            if not lo <= v <= hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            cfg[key] = int(v) if float(v).is_integer() else v

    num("your_experience_years", 0, 40)
    num("experience_stretch_years", 0, 10, int)
    num("min_salary_lpa", 0, 500)
    num("daily_application_goal", 0, 500, int)
    num("min_score_to_notify", 0, 100, int)
    if "your_name" in data:
        cfg["your_name"] = re.sub(r"\s+", " ", str(data["your_name"] or "")).strip()[:40]
    for key in ("keep_undisclosed_salary", "include_remote", "exclude_frontend_only", "exclude_senior_titles"):
        if key in data:
            cfg[key] = bool(data[key])
    if "cities" in data:
        cities = _clean_list(data["cities"], 30, 40)
        old = cfg.get("preferred_cities") or {}
        cfg["preferred_cities"] = {
            c.title(): old.get(c.title()) or old.get(c) or [c.lower()] + CITY_ALIASES.get(c.lower(), [])
            for c in cities}
    if "portal_queries" in data:
        q = _clean_list(data["portal_queries"], 20, 50)
        if not q:
            raise ValueError("add at least one role to search for")
        removed = {x.lower() for x in cfg.get("portal_queries") or []} - {x.lower() for x in q}
        cfg["portal_queries"] = q
        # each searched role counts as a relevant title; a removed role stops counting
        roles = [r for r in cfg.get("role_keywords") or [] if r.lower() not in removed]
        for phrase in q:
            if phrase.lower() not in (r.lower() for r in roles):
                roles.append(phrase.lower())
        cfg["role_keywords"] = roles
    if "exclude_stacks" in data:
        cfg["exclude_stacks"] = [x.lower() for x in _clean_list(data["exclude_stacks"], 40, 30)]
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    tmp.replace(CONFIG_PATH)
    con = db()
    try:
        return refilter(con, cfg)
    finally:
        con.close()


def refilter(con, cfg) -> dict:
    """Re-check jobs already in the list against the current settings.
    New/saved jobs that no longer fit are hidden; ones hidden earlier by a filter come back if they fit now."""
    m = Matcher(cfg)
    yrs = cfg.get("your_experience_years")
    max_exp = None if yrs is None else yrs + cfg.get("experience_stretch_years", 1)
    min_lpa = cfg.get("min_salary_lpa")
    hidden = restored = 0
    rows = con.execute("SELECT * FROM jobs WHERE source!='manual' AND (status IN ('new','saved') "
                       "OR (status='hidden' AND notes LIKE 'auto-hidden%'))").fetchall()
    for r in rows:
        job = {"title": r["title"], "location": r["location"], "remote": r["loc_tag"] == "Remote",
               "description": "", "salary": r["salary"], "posted_at": None}
        ok = m.score(job)[0] > 0
        exp = re.search(r"(\d+)\+ yrs", r["matched"] or "")
        if ok and max_exp is not None and exp and int(exp.group(1)) > max_exp:
            ok = False
        sal = parse_salary_lpa(r["salary"])
        if not sal:
            chip = re.search(r"₹([\d.]+)(?:–([\d.]+))? LPA", r["matched"] or "")
            if chip:
                sal = (float(chip.group(1)), float(chip.group(2) or chip.group(1)))
        if ok and min_lpa and sal and sal[1] < min_lpa:
            ok = False
        if ok and min_lpa and not sal and not cfg.get("keep_undisclosed_salary", True):
            ok = False
        if r["status"] == "hidden" and ok and "requires" not in (r["notes"] or ""):
            con.execute("UPDATE jobs SET status='new', notes='', loc_tag=? WHERE id=?", (job.get("loc_tag") or r["loc_tag"], r["id"]))
            restored += 1
        elif r["status"] != "hidden" and not ok:
            con.execute("UPDATE jobs SET status='hidden', notes='auto-hidden: outside your settings' WHERE id=?", (r["id"],))
            hidden += 1
        elif ok and job.get("loc_tag") and job["loc_tag"] != r["loc_tag"]:
            con.execute("UPDATE jobs SET loc_tag=? WHERE id=?", (job["loc_tag"], r["id"]))
    con.commit()
    return {"hidden": hidden, "restored": restored}


def is_paused(con) -> bool:
    row = con.execute("SELECT v FROM meta WHERE k='paused'").fetchone()
    return bool(row and row["v"])


def set_paused(con, paused: bool):
    if paused:
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('paused',?)", (now_iso(),))
    else:
        con.execute("DELETE FROM meta WHERE k='paused'")
    con.commit()
    log("Background checks " + ("paused" if paused else "resumed") + " from the dashboard.")


def stats(con) -> dict:
    counts = {s: 0 for s in STATUSES}
    for r in con.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status"):
        counts[r["status"]] = r["c"]
    today = datetime.now(timezone.utc).date().isoformat()
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    sources = [dict(r) for r in con.execute("SELECT * FROM source_state ORDER BY source")]
    for s in sources:
        s["label"] = SOURCE_LABEL.get(s["source"], s["source"])
    return dict(
        counts=counts,
        found_today=con.execute("SELECT COUNT(*) FROM jobs WHERE found_at>=? AND source!='manual'", (today,)).fetchone()[0],
        applied_week=con.execute("SELECT COUNT(*) FROM jobs WHERE applied_at>=?", (week,)).fetchone()[0],
        applied_today=applied_today(con),
        paused=is_paused(con),
        paused_since=(con.execute("SELECT v FROM meta WHERE k='paused'").fetchone() or [None])[0],
        daily_goal=load_config().get("daily_application_goal") or 0,
        profile={k: load_config().get(k) for k in ("your_name", "your_experience_years", "min_salary_lpa")}
                | {"cities": list((load_config().get("preferred_cities") or {}).keys())},
        total=con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
        sources=sources,
        last_scan=max((s["last_run"] or 0 for s in sources), default=0),
    )


# ───────────────────────────── dashboard server ─────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _local_host(self):
        # Only answer requests addressed to this machine (blocks DNS-rebinding tricks from websites).
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _same_origin(self):
        # Block other websites from changing your tracker via the browser.
        origin = self.headers.get("Origin")
        return origin is None or urllib.parse.urlparse(origin).hostname in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._local_host():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        con = db()
        try:
            if u.path == "/bg.jpg":
                img = APP_HOME / "bg.jpg"
                if not img.exists():
                    img = PROJECT_DIR / "assets" / "bg.jpg"
                if img.exists():
                    data = img.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "max-age=86400")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self._send(404, {"error": "no background"})
            if u.path in ("/", "/index.html"):
                page = APP_HOME / "dashboard.html"
                if not page.exists():
                    page = PROJECT_DIR / "dashboard.html"
                return self._send(200, page.read_bytes(), "text/html")
            if u.path == "/api/jobs":
                q = urllib.parse.parse_qs(u.query)
                status = (q.get("status") or ["active"])[0]
                sql, args = "SELECT * FROM jobs", []
                if status == "active":
                    sql += " WHERE status NOT IN ('hidden','rejected')"
                elif status != "all":
                    sql += " WHERE status=?"; args.append(status)
                sql += " ORDER BY (status='new') DESC, found_at DESC, score DESC LIMIT 1500"
                rows = [dict(r) for r in con.execute(sql, args)]
                for r in rows:
                    r["source_label"] = SOURCE_LABEL.get(r["source"], r["source"])
                return self._send(200, rows)
            if u.path == "/api/settings":
                return self._send(200, settings_get())
            if u.path == "/api/stats":
                return self._send(200, stats(con))
            m = re.fullmatch(r"/go/(\d+)", u.path)
            if m:
                row = con.execute("SELECT url FROM jobs WHERE id=?", (int(m.group(1)),)).fetchone()
                if not row or not row["url"]:
                    return self._send(404, {"error": "not found"})
                con.execute("UPDATE jobs SET opened=1 WHERE id=?", (int(m.group(1)),))
                con.commit()
                self.send_response(302)
                self.send_header("Location", row["url"])
                self.end_headers()
                return
            self._send(404, {"error": "not found"})
        finally:
            con.close()

    def do_POST(self):
        if not self._local_host() or not self._same_origin():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        con = db()
        try:
            m = re.fullmatch(r"/api/jobs/(\d+)", u.path)
            if m:
                b = self._body()
                set_status(con, int(m.group(1)), b.get("status"), b.get("notes"))
                return self._send(200, {"ok": True})
            if u.path == "/api/jobs":
                return self._send(200, {"id": add_manual(con, self._body())})
            if u.path == "/api/settings":
                return self._send(200, {"ok": True, **settings_save(self._body())})
            if u.path == "/api/pause":
                set_paused(con, bool(self._body().get("paused")))
                return self._send(200, {"ok": True, "paused": is_paused(con)})
            if u.path == "/api/scan":
                extra = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS} if IS_WIN
                         else {"start_new_session": True})
                subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "scan", "--force"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **extra)
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            self._send(400, {"error": str(e)})
        finally:
            con.close()


def serve():
    cfg = load_config()
    port = cfg.get("dashboard_port", 8765)
    db().close()
    log(f"Dashboard on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


# ───────────────────────────── install / launchd ─────────────────────────────

def _plist(label, args, extra):
    items = "".join(f"\n        <string>{html.escape(a)}</string>" for a in args)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{label}</string>
    <key>ProgramArguments</key>
    <array>{items}
    </array>
    <key>RunAtLoad</key><true/>
    <key>WorkingDirectory</key><string>{html.escape(str(APP_HOME))}</string>
    <key>EnvironmentVariables</key>
    <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
    <key>StandardOutPath</key><string>{html.escape(str(LOG_DIR / (label + '.out.log')))}</string>
    <key>StandardErrorPath</key><string>{html.escape(str(LOG_DIR / (label + '.err.log')))}</string>{extra}
</dict>
</plist>
"""


def _launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


# ───────────────────────────── Windows: run at login, no window ─────────────────────────────
WIN_STARTUP = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / \
    "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "JobRadar.vbs"
PID_PATH = APP_HOME / "run.pid"


def run_forever():
    """Windows/Linux background mode: dashboard + a scan every 10 minutes, in one hidden process."""
    import threading
    APP_HOME.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()))
    threading.Thread(target=serve, daemon=True).start()
    log("JobRadar background mode started")
    while True:
        try:
            scan()
        except Exception as e:
            log(f"Scan crashed: {type(e).__name__}: {e}")
        time.sleep(SCAN_INTERVAL_SECONDS)


def _pid_alive(pid: int) -> bool:
    if IS_WIN:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _running_pid():
    try:
        pid = int(PID_PATH.read_text().strip())
        return pid if _pid_alive(pid) else None
    except (OSError, ValueError):
        return None


def _copy_app_files():
    APP_HOME.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("jobradar.py", "dashboard.html", "portals.py"):
        shutil.copy2(PROJECT_DIR / name, APP_HOME / name)
    if (PROJECT_DIR / "assets" / "bg.jpg").exists():
        shutil.copy2(PROJECT_DIR / "assets" / "bg.jpg", APP_HOME / "bg.jpg")
    if not CONFIG_PATH.exists():
        shutil.copy2(PROJECT_DIR / "config.default.json", CONFIG_PATH)


def install_windows():
    _copy_app_files()
    pyw = Path(sys.executable).with_name("pythonw.exe")
    py = pyw if pyw.exists() else Path(sys.executable)
    script = APP_HOME / "jobradar.py"
    WIN_STARTUP.parent.mkdir(parents=True, exist_ok=True)
    WIN_STARTUP.write_text(
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'sh.CurrentDirectory = "{APP_HOME}"\r\n'
        f'sh.Run """{py}"" ""{script}"" run", 0, False\r\n', encoding="utf-8")
    old = _running_pid()
    if old:
        subprocess.run(["taskkill", "/PID", str(old), "/F"], capture_output=True)
        time.sleep(1)
    subprocess.Popen(["wscript", str(WIN_STARTUP)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    print("✓ JobRadar now runs in the background and starts automatically when you log in to Windows.")
    print(f"\nDashboard: {dashboard_url(load_config())}")
    print(f"Data + settings: {APP_HOME}")


def uninstall_windows():
    WIN_STARTUP.unlink(missing_ok=True)
    pid = _running_pid()
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
    PID_PATH.unlink(missing_ok=True)
    print("✓ JobRadar stopped and removed from startup.")
    print(f"Your tracked jobs are kept in {APP_HOME}")


LINUX_AUTOSTART = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "jobradar.desktop"


def install_linux():
    import shlex
    import signal
    _copy_app_files()
    if not shutil.which("notify-send"):
        print("Note: for notifications run:  sudo apt install libnotify-bin")
    # A tiny launcher script keeps paths with spaces (e.g. ".../Job agent/.venv") out of the .desktop file.
    launcher = APP_HOME / "start-jobradar.sh"
    launcher.write_text("#!/bin/sh\n"
                        f"cd {shlex.quote(str(APP_HOME))} || exit 1\n"
                        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(APP_HOME / 'jobradar.py'))} run "
                        f">> {shlex.quote(str(LOG_DIR / 'run.out.log'))} 2>&1\n")
    launcher.chmod(0o755)
    exec_path = str(launcher).replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    LINUX_AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
    LINUX_AUTOSTART.write_text(
        "[Desktop Entry]\nType=Application\nName=JobRadar\nComment=Background job alerts\n"
        f'Exec="{exec_path}"\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\nTerminal=false\n')
    old = _running_pid()
    if old:
        os.kill(old, signal.SIGTERM)
        time.sleep(1)
    with open(LOG_DIR / "run.out.log", "a") as out:
        subprocess.Popen([sys.executable, str(APP_HOME / "jobradar.py"), "run"], cwd=APP_HOME,
                         stdout=out, stderr=out, start_new_session=True)
    print("✓ JobRadar now runs in the background and starts automatically when you log in.")
    print(f"\nDashboard: {dashboard_url(load_config())}")
    print(f"Data + settings: {APP_HOME}")


def uninstall_linux():
    import signal
    LINUX_AUTOSTART.unlink(missing_ok=True)
    pid = _running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
    PID_PATH.unlink(missing_ok=True)
    print("✓ JobRadar stopped and removed from startup.")
    print(f"Your tracked jobs are kept in {APP_HOME}")


def install():
    if IS_WIN:
        return install_windows()
    if not IS_MAC:
        return install_linux()
    try:
        import playwright  # noqa: F401
    except ImportError:
        print("Note: Playwright is not installed, so Naukri/Indeed/Foundit/LinkedIn/Internshala will be skipped.\n"
              "      Install it with:  python3 -m pip install playwright")
    if not Path("/Applications/Google Chrome.app").exists():
        print("Note: Google Chrome is not installed; it is needed for the job-portal scanning.")
    if not (shutil.which("terminal-notifier") or Path("/opt/homebrew/bin/terminal-notifier").exists()):
        print("Note: for clickable notifications run:  brew install terminal-notifier  (plain notifications work without it)")
    APP_HOME.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROJECT_DIR / "jobradar.py", APP_HOME / "jobradar.py")
    shutil.copy2(PROJECT_DIR / "dashboard.html", APP_HOME / "dashboard.html")
    shutil.copy2(PROJECT_DIR / "portals.py", APP_HOME / "portals.py")
    if (PROJECT_DIR / "assets" / "bg.jpg").exists():
        shutil.copy2(PROJECT_DIR / "assets" / "bg.jpg", APP_HOME / "bg.jpg")
    if not CONFIG_PATH.exists():
        shutil.copy2(PROJECT_DIR / "config.default.json", CONFIG_PATH)
    # Convenience link in the project folder so you can edit settings / see data.
    # Convenience links in the project folder (re-created if they point to another computer's folders).
    for link, target in ((PROJECT_DIR / "config.json", CONFIG_PATH), (PROJECT_DIR / "data", APP_HOME)):
        if link.is_symlink() and Path(os.readlink(link)) != target:
            link.unlink()
        if not link.exists() and not link.is_symlink():
            try:
                link.symlink_to(target)
            except OSError:
                pass

    py, script = sys.executable, str(APP_HOME / "jobradar.py")
    plists = {
        SCAN_LABEL: _plist(SCAN_LABEL, [py, script, "scan"],
                           f"\n    <key>StartInterval</key><integer>{SCAN_INTERVAL_SECONDS}</integer>"
                           "\n    <key>ProcessType</key><string>Background</string>"),
        DASH_LABEL: _plist(DASH_LABEL, [py, script, "serve"], "\n    <key>KeepAlive</key><true/>"),
    }
    uid = os.getuid()
    for label, content in plists.items():
        path = LAUNCH_AGENTS / f"{label}.plist"
        _launchctl("bootout", f"gui/{uid}/{label}")
        path.write_text(content)
        r = _launchctl("bootstrap", f"gui/{uid}", str(path))
        if r.returncode != 0:
            print(f"launchctl bootstrap {label} failed: {r.stderr.strip()}")
        else:
            print(f"✓ started {label}")
    print(f"\nJobRadar installed. Dashboard: {dashboard_url(load_config())}")
    print(f"Data + settings: {APP_HOME}")


def uninstall():
    if IS_WIN:
        return uninstall_windows()
    if not IS_MAC:
        return uninstall_linux()
    uid = os.getuid()
    for label in (SCAN_LABEL, DASH_LABEL):
        _launchctl("bootout", f"gui/{uid}/{label}")
        (LAUNCH_AGENTS / f"{label}.plist").unlink(missing_ok=True)
        print(f"✓ stopped {label}")
    print(f"Your tracked jobs are kept in {APP_HOME}")


def status_cmd():
    if IS_MAC:
        uid = os.getuid()
        for label in (SCAN_LABEL, DASH_LABEL):
            r = _launchctl("print", f"gui/{uid}/{label}")
            state = re.search(r"state = ([\w ]+)", r.stdout)
            print(f"{label:24} {'loaded, ' + state.group(1) if r.returncode == 0 and state else 'NOT running'}")
    else:
        pid = _running_pid()
        print(f"JobRadar background process: {'running (pid ' + str(pid) + ')' if pid else 'NOT running'}")
        print(f"Starts at login: {'yes' if (WIN_STARTUP if IS_WIN else LINUX_AUTOSTART).exists() else 'no'}")
    con = db()
    if is_paused(con):
        print("Background checks: PAUSED from the dashboard (click Resume there to restart them)")
    s = stats(con)
    print("\nTracked jobs:", ", ".join(f"{k}={v}" for k, v in s["counts"].items()))
    print("Found today:", s["found_today"], "| Applied this week:", s["applied_week"])
    print("\nSources:")
    for src in s["sources"]:
        ago = f"{int((time.time() - src['last_run']) / 60)} min ago" if src["last_run"] else "never"
        err = f"  ERROR: {src['last_error']}" if src["last_error"] else ""
        print(f"  {src['label']:12} last fetched {ago:>14}, {src['last_count']:4} jobs{err}")


def list_cmd(status="active"):
    con = db()
    if status == "active":
        rows = con.execute("SELECT * FROM jobs WHERE status NOT IN ('hidden','rejected') ORDER BY found_at DESC LIMIT 60")
    else:
        rows = con.execute("SELECT * FROM jobs WHERE status=? ORDER BY updated_at DESC", (status,))
    for r in rows:
        print(f"#{r['id']:<5} {r['status']:<9} {r['score']:>3}%  {r['title'][:55]:<55}  {(r['company'] or '')[:22]:<22} {r['loc_tag'] or ''}")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "help"
    if cmd == "scan":
        scan(force="--force" in argv)
    elif cmd == "serve":
        serve()
    elif cmd == "run":
        run_forever()
    elif cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "status":
        status_cmd()
    elif cmd == "list":
        list_cmd(argv[2] if len(argv) > 2 else "active")
    elif cmd == "mark" and len(argv) >= 4:
        con = db()
        set_status(con, int(argv[2]), argv[3], " ".join(argv[4:]) if len(argv) > 4 else None)
        print(f"#{argv[2]} → {argv[3]}")
    elif cmd == "open":
        import webbrowser
        webbrowser.open(dashboard_url(load_config()))
    elif cmd == "test-notify":
        notify("🎯 New job match · 87%", "Example Corp · Remote", "Senior React Developer (test notification)",
               dashboard_url(load_config()), group="jobradar-test")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
