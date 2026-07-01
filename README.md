# Feather Observer

Language: [English](README.md) | [中文](README.zh-CN.md)

Feather Observer is a lightweight local dashboard for observing Feather unclaimed task availability over time. It is designed to run separately from a task-claiming monitor, write rolling event logs, and generate saved half-hour reports without claiming tasks or opening task pages.

## Features

- Local web dashboard on `127.0.0.1`
- Runs independently from any main monitor
- Polls unclaimed task search results by campaign and batch regex
- Does not claim tasks
- Does not open task pages
- Does not run OCR or Codex automation
- Saves event logs locally
- Automatically generates fixed half-hour reports
- Saved reports can be reopened and filtered by report-only tag min/max
- Can clear event logs and saved reports from the UI
- Can refresh Feather cookies from the local Firefox profile on Windows

## Safety Notes

Do not commit or share copied cURL files, cookies, event logs, or report files. This repository's `.gitignore` excludes `outputs/`, where runtime cookies and logs are stored.

This tool uses your own logged-in Feather browser session. It is not affiliated with Feather or OpenAI.

## Requirements

- Windows, macOS, or Linux
- Python 3.10+
- A logged-in Feather browser session
- Firefox is recommended if you want automatic cookie refresh on Windows

## Quick Start

```powershell
git clone <your-repo-url>
cd Feather-Observer
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python observer_server.py --port 8001
```

Open:

```text
http://127.0.0.1:8001/observer.html
```

On macOS/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python observer_server.py --port 8001
```

## First-Time Setup

1. Log in to Feather in your browser.
2. Open a Feather campaign task page.
3. In browser DevTools, open the Network tab.
4. Find a task search request to `/api/v2/tasks/search`.
5. Copy the request as cURL with cookies.
6. Paste it into the dashboard's `Request cURL` box.
7. Click `Save cURL`.
8. Configure observer filters.
9. Click `Start / Restart`.

If you use Firefox on Windows, the observer can usually refresh an expired Feather cookie from your local Firefox profile while it keeps running.

## Important Fields

- `Search Scope`: the campaign used for Feather task search requests.
- `Batch Regex`: batch-name regex used before task polling.
- `Tag Min / Tag Max`: observer runtime filter.
- `Interval Min / Interval Max`: randomized polling interval in seconds.
- `Page Size`: max unclaimed tasks fetched per matched batch per poll.
- `Report Campaign Filter`: filter used only when generating or viewing reports.
- `Report Tag Min / Report Tag Max`: report-only tag filter. It does not affect observer polling.

## Reports

Reports are saved under:

```text
outputs/observer/reports/
```

Report labels include:

- Time window
- Unique task count
- Report tag-filtered task count
- Total batch searches

Example:

```text
07-01 11:30-12:00 | tasks=16 tagMatched=3 (<= 7) searches=144
```

## Runtime Files

Runtime files are written under:

```text
outputs/observer/
```

These files may contain private cookies, task metadata, or logs. They are intentionally ignored by Git.

## Troubleshooting

### 401 or token expired

Your Feather cookie expired. Save a fresh Copy-as-cURL request, or keep Firefox logged in so the observer can refresh from Firefox cookies on Windows.

### ReadTimeout

Feather occasionally takes longer to respond. The observer treats this as a network retry and keeps running.

### No tasks observed

The matching batch may have no unclaimed tasks during that polling window, or the report filter may exclude them.
