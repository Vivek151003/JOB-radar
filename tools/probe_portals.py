"""
One-off test: open Naukri, Indeed, Foundit, LinkedIn and Internshala in a real
Chrome window and print how their job listings are structured, so JobRadar
can read them. Read-only: it only views public search pages, it does not log in.

Run:  python3 -I tools/probe_portals.py
"""
import json
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome", headless=False, args=["--window-size=1280,900"])
    ctx = b.new_context(viewport={"width": 1280, "height": 900}, locale="en-IN")
    pg = ctx.new_page()
    got = {}

    def onresp(r):
        if "jobapi/v3/search" in r.url or "middleware/jobsearch" in r.url:
            try:
                got[r.url[:40]] = r.json()
            except Exception as e:
                print("json error", e)

    pg.on("response", onresp)
    pg.goto("https://www.naukri.com/python-developer-jobs?jobAge=1", wait_until="domcontentloaded")
    pg.wait_for_timeout(6000)
    pg.goto("https://www.foundit.in/srp/results?query=python%20developer&locations=India&sort=1",
            wait_until="domcontentloaded")
    pg.wait_for_timeout(7000)
    for k, v in got.items():
        print("==", k, list(v.keys()) if isinstance(v, dict) else type(v))
        lst = v.get("jobDetails") or v.get("data") or []
        if isinstance(lst, dict):
            print("   data keys", list(lst.keys())[:20])
            lst = lst.get("jobs") or lst.get("data") or []
        if lst:
            print(json.dumps({kk: str(vv)[:90] for kk, vv in lst[0].items()}, indent=0)[:2500])

    def first_card(url, sel, wait=6000):
        pg.goto(url, wait_until="domcontentloaded")
        pg.wait_for_timeout(wait)
        loc = pg.locator(sel)
        return f"{loc.count()} cards\n" + (loc.first.evaluate("e => e.outerHTML")[:2500] if loc.count() else "(none)")

    print("== indeed", first_card("https://in.indeed.com/jobs?q=python+developer&l=India&fromage=1", ".job_seen_beacon"))
    print("== linkedin", first_card("https://www.linkedin.com/jobs/search?keywords=python%20developer&location=India&f_TPR=r86400",
                                    "ul.jobs-search__results-list li", 5000))
    print("== internshala", first_card("https://internshala.com/jobs/python-django-jobs/", ".individual_internship", 4000))
    b.close()
