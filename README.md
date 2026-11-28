# JobRadar

A personal job hunter for macOS and Windows. It runs in the background, finds new jobs that match your
preferences, shows a notification in the top-right corner when a good one appears, and keeps
track of every job you apply to in a local dashboard.

- **Searches:** Naukri, Indeed, Foundit, LinkedIn, Internshala, Remote OK, Remotive, Jobicy,
  Himalayas, and company career pages (Greenhouse, Lever, Ashby).
- **Filters by:** experience, minimum salary (LPA), cities, remote, roles to search and roles to avoid.
- **Dashboard:** http://127.0.0.1:8765, with a daily goal, a 14-day chart, the pipeline and the job list.
- **Daily goal:** once you mark that many jobs as applied, background checks pause until midnight.

Everything stays on your own computer. Nothing is uploaded anywhere.

## Requirements

| Needed | Why | Install |
|---|---|---|
| macOS or Windows 10/11 | Background running and notifications | – |
| Python 3.9+ | Runs JobRadar | Usually already installed: `python3 --version` |
| Google Chrome | Reads Naukri, Indeed, Foundit, LinkedIn, Internshala | https://www.google.com/chrome |
| Playwright | Lets Python drive Chrome | `python3 -m pip install playwright` |
| terminal-notifier (optional) | Notifications that open the job when clicked | `brew install terminal-notifier` |

Without Chrome or Playwright, JobRadar still works but skips the five job portals.

## Set up on Windows 10/11

1. Install Python from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"** in the installer.
2. Install Google Chrome if it isn't already installed.
3. Double-click **`setup-windows.bat`** in this folder. It installs Playwright, runs the first scan
   (a Chrome window opens for a few minutes), starts JobRadar in the background and opens the dashboard.

On Windows, JobRadar runs as a hidden background process that starts automatically when you log in.
Notifications appear in the bottom-right corner, and clicking one opens the job. Data is stored in
`%LOCALAPPDATA%\JobRadar`. To stop it: `py jobradar.py uninstall`.

## Set up on macOS (once)

```bash
cd "path/to/Job agent"
python3 -m pip install playwright
brew install terminal-notifier          # optional
python3 jobradar.py scan --force        # first scan: a Chrome window opens for a few minutes
python3 jobradar.py install             # starts the background agent and the dashboard
```

Then open http://127.0.0.1:8765, click **Preferences**, and set your name, experience,
salary, cities and roles. The next scan uses them.

The first scan saves what it finds without sending notifications. After that you get an alert
for each new job that scores above your notification threshold.

## Everyday use

- **Mark applied** on a job when you apply. Use **Log application** for jobs you found elsewhere.
- Move applications to Interview, Offer or Rejected from the dropdown, and add notes.
- `python3 jobradar.py status` shows whether the background agent is running and the health of each source.
- `python3 jobradar.py uninstall` stops the background agent. Your data is kept.

## How it runs

- A macOS LaunchAgent runs a check every 10 minutes. Each source has its own minimum interval:
  the job portals every 2 hours, Remotive at most 4 times a day, and the others every 30 to 60 minutes.
- Your data and live settings are stored in `~/Library/Application Support/JobRadar`, outside
  Desktop, because macOS doesn't let background agents read the Desktop folder. `install`
  creates `config.json` and `data` shortcuts here that point to it.
- After editing the code in this folder, run `python3 jobradar.py install` again to update the running copy.

## A note on the job portals

Naukri, Indeed and Foundit don't offer a public API and don't allow automated access in their
terms. JobRadar reads only their public search pages, in a normal Chrome window, at a slow pace,
and never logs in or applies. If a site shows a captcha or block page, that site is paused for
6 hours. You can switch any site off in `config.json` under `"sources"`.

Background photo: Unsplash.
