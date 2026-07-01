from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import threading
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import requests


ROOT = Path(__file__).resolve().parent
OUTPUTS = ROOT / "outputs" / "observer"
CURL_FILE = OUTPUTS / "observer_feather_request.curl.txt"
EVENTS_FILE = OUTPUTS / "events.jsonl"
REPORT_JSON = OUTPUTS / "half_hour_report.json"
REPORT_MD = OUTPUTS / "half_hour_report.md"
REPORTS_DIR = OUTPUTS / "reports"
SERVER_PID_FILE = OUTPUTS / "observer_server.pid"

BASE_URL = "https://feather.openai.com"
SEARCH_URL = f"{BASE_URL}/api/v2/tasks/search"
CLIENT_GIT_HASH = "befa13b162c"
REQUEST_TIMEOUT_SECONDS = 45
TRANSIENT_REQUEST_ERRORS = (requests.Timeout, requests.ConnectionError)

AESTHETIC_CAMPAIGN_ID = "929712fc-fa2a-45bc-94df-2ae6d445b2ca"
CONTENT_GRADING_CAMPAIGN_ID = "c2978c67-7bc5-4fde-b4f5-330d0e001a35"
MODES = [
    {
        "id": "aesthetic_ranking",
        "name": "Aesthetic Ranking",
        "campaign_id": AESTHETIC_CAMPAIGN_ID,
        "batch_regex": "Aesthetic",
        "tag_count_min": "",
        "tag_count_max": "4",
        "interval_min": 15,
        "interval_max": 30,
    },
    {
        "id": "content_grading",
        "name": "Content Grading",
        "campaign_id": CONTENT_GRADING_CAMPAIGN_ID,
        "batch_regex": "",
        "tag_count_min": "",
        "tag_count_max": "",
        "interval_min": 15,
        "interval_max": 30,
    },
]
CAMPAIGNS = [
    {"id": AESTHETIC_CAMPAIGN_ID, "name": "Aesthetic Ranking campaign"},
    {"id": CONTENT_GRADING_CAMPAIGN_ID, "name": "Content Grading campaign"},
]


class AuthError(RuntimeError):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().astimezone().isoformat(timespec="seconds")


def floor_time(dt: datetime, minutes: int) -> datetime:
    if minutes <= 0:
        minutes = 30
    dt = dt.astimezone(timezone.utc)
    bucket_minute = (dt.minute // minutes) * minutes
    return dt.replace(minute=bucket_minute, second=0, microsecond=0)


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def write_json(handler: SimpleHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def read_json_body(handler: SimpleHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    return json.loads(raw.decode("utf-8"))


def optional_int(value: Any, label: str) -> int | None:
    if value in (None, ""):
        return None
    parsed = int(value)
    if parsed < 0:
        raise ValueError(f"{label} must be >= 0.")
    return parsed


def positive_float(value: Any, label: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise ValueError(f"{label} must be > 0.")
    return parsed


def option_value(text: str, flag: str) -> str | None:
    patterns = [
        re.escape(flag) + r"\s+\$?'((?:[^'\\]|\\.)*)'",
        re.escape(flag) + r'\s+"((?:[^"\\]|\\.)*)"',
        re.escape(flag) + r"\s+\^\"((?:.|\n)*?)\^\"",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.S)
        if match:
            return match.group(1).replace('^"', '"').replace("^&", "&").replace("^$", "$")
    return None


def quote_single(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def replace_curl_cookie(curl_text: str, cookie: str) -> str:
    replacement = "-b " + quote_single(cookie)
    patterns = [
        r"-b\s+\$?'(?:[^'\\]|\\.)*'",
        r'-b\s+"(?:[^"\\]|\\.)*"',
        r"-b\s+\^\"(?:.|\n)*?\^\"",
    ]
    for pattern in patterns:
        updated, count = re.subn(pattern, replacement, curl_text, count=1, flags=re.S)
        if count:
            return updated
    base = curl_text.strip() or f"curl {quote_single(SEARCH_URL)}"
    return base + " " + replacement + "\n"


def firefox_cookie_profiles() -> list[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    profiles = Path(appdata) / "Mozilla" / "Firefox" / "Profiles"
    if not profiles.exists():
        return []
    dbs = [path for path in profiles.glob("*/cookies.sqlite") if path.exists()]
    return sorted(dbs, key=lambda path: path.stat().st_mtime, reverse=True)


def cookie_expired(expiry: Any) -> bool:
    try:
        expires = float(expiry)
    except (TypeError, ValueError):
        return False
    if expires > 10**11:
        expires = expires / 1000
    return expires <= time.time()


def load_firefox_feather_cookie() -> str:
    last_error = ""
    for db in firefox_cookie_profiles():
        tmp = OUTPUTS / f"cookies-{db.parent.name}.sqlite.tmp"
        try:
            OUTPUTS.mkdir(parents=True, exist_ok=True)
            shutil.copy2(db, tmp)
            con = sqlite3.connect(tmp)
            rows = con.execute(
                """
                select host, path, name, value, expiry
                from moz_cookies
                where host in ('feather.openai.com', '.feather.openai.com')
                order by host, path, name
                """
            ).fetchall()
            con.close()
            parts = []
            seen = set()
            for _host, _path, name, value, expiry in rows:
                if not name or name in seen or cookie_expired(expiry):
                    continue
                seen.add(name)
                parts.append(f"{name}={value}")
            if parts:
                return "; ".join(parts)
        except Exception as exc:
            last_error = f"{db}: {type(exc).__name__}: {exc}"
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    raise ValueError(last_error or "No active Firefox feather.openai.com cookies found.")


def refresh_curl_cookie_from_firefox() -> tuple[bool, str]:
    try:
        cookie = load_firefox_feather_cookie()
        current = read_text(CURL_FILE)
        updated = replace_curl_cookie(current, cookie)
        OUTPUTS.mkdir(parents=True, exist_ok=True)
        CURL_FILE.write_text(updated, encoding="utf-8")
        return True, "refreshed from Firefox cookies"
    except Exception as exc:
        return False, str(exc)


def default_search_payload(campaign_id: str, page_size: int) -> dict[str, Any]:
    return {
        "page": 0,
        "page_size": page_size,
        "order_by": [],
        "campaign_id": campaign_id,
        "workflow_statuses": ["unclaimed"],
        "exclude_declined": True,
        "include_task_background_operations_summary": False,
        "include_form_content": False,
        "split": "",
        "tags": [],
        "exclude_tags": [],
        "tags_search_type": "all",
        "query": "",
        "include_tags": True,
    }


def request_parts_from_curl(curl_text: str, campaign_id: str, page_size: int) -> tuple[str, dict[str, Any]]:
    cookie = option_value(curl_text, "-b") or os.environ.get("FEATHER_COOKIE")
    if not cookie:
        raise ValueError("No Feather cookie found. Save a Copy-as-cURL request first.")
    raw_body = option_value(curl_text, "--data-raw")
    if not raw_body:
        return cookie, default_search_payload(campaign_id, page_size)
    try:
        copied_payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return cookie, default_search_payload(campaign_id, page_size)
    if isinstance(copied_payload, dict):
        copied_payload["campaign_id"] = campaign_id
        copied_payload["page_size"] = page_size
        copied_payload["workflow_statuses"] = ["unclaimed"]
        copied_payload["include_tags"] = True
        return cookie, copied_payload
    return cookie, default_search_payload(campaign_id, page_size)


def build_headers(cookie: str, campaign_id: str) -> dict[str, str]:
    return {
        "accept": "*/*",
        "content-type": "application/json",
        "origin": BASE_URL,
        "referer": f"{BASE_URL}/campaigns/{campaign_id}?tab=tasks&tasks-tab=unclaimed",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/149.0.0.0 Safari/537.36"
        ),
        "x-feather-client-campaign-id": campaign_id,
        "x-feather-client-git-hash": CLIENT_GIT_HASH,
        "cookie": cookie,
    }


def task_batch_refs_url(campaign_id: str) -> str:
    return f"{BASE_URL}/api/v2/task-batches/campaign/{campaign_id}/refs?include_archived=false"


def fetch_batch_refs(headers: dict[str, str], campaign_id: str) -> list[dict[str, Any]]:
    response = requests.get(task_batch_refs_url(campaign_id), headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
    if response.status_code in (401, 403):
        raise AuthError(f"auth failed: HTTP {response.status_code} {response.text[:160]}")
    response.raise_for_status()
    data = response.json()
    return data.get("task_batch_refs", []) if isinstance(data, dict) else []


def active_batch_ref(ref: dict[str, Any]) -> bool:
    return ref.get("status") == "active" and not ref.get("is_archived")


def compile_regex(pattern: str | None) -> re.Pattern[str] | None:
    pattern = (pattern or "").strip()
    if not pattern:
        return None
    return re.compile(pattern, re.I)


def matching_batch_refs(headers: dict[str, str], campaign_id: str, batch_regex: str | None) -> list[dict[str, Any]]:
    pattern = compile_regex(batch_regex)
    refs = [ref for ref in fetch_batch_refs(headers, campaign_id) if active_batch_ref(ref)]
    if not pattern:
        return refs
    return [ref for ref in refs if pattern.search(str(ref.get("name") or ""))]


def search_payloads_for_refs(base_payload: dict[str, Any], refs: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any]]]:
    if not refs:
        return [(None, dict(base_payload))]
    payloads = []
    for ref in refs:
        payload = dict(base_payload)
        payload["task_batch_id"] = ref.get("id")
        payloads.append((str(ref.get("id") or ""), payload))
    return payloads


def poll_once(headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        SEARCH_URL,
        headers=headers,
        data=json.dumps(payload, separators=(",", ":")),
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if response.status_code in (401, 403):
        raise AuthError(f"auth failed: HTTP {response.status_code} {response.text[:160]}")
    response.raise_for_status()
    return response.json()


def task_tag_count(task: dict[str, Any]) -> int | None:
    tags = task.get("tags")
    if tags is None:
        return None
    if isinstance(tags, list):
        return len(tags)
    if isinstance(tags, dict):
        return len(tags)
    return 1


def task_batch_name(task: dict[str, Any]) -> str:
    for key in ("task_batch_name", "batch_name", "batchName"):
        if task.get(key):
            return str(task[key])
    for value in task.values():
        if isinstance(value, dict):
            nested = task_batch_name(value)
            if nested:
                return nested
    return ""


def task_batch_id(task: dict[str, Any]) -> str:
    for key in ("task_batch_id", "batch_id", "batchId"):
        if task.get(key):
            return str(task[key])
    for value in task.values():
        if isinstance(value, dict):
            nested = task_batch_id(value)
            if nested:
                return nested
    return ""


def task_title(task: dict[str, Any]) -> str:
    return str(task.get("title") or task.get("description") or "(untitled)")


def filter_task(task: dict[str, Any], tag_min: int | None, tag_max: int | None) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    count = task_tag_count(task)
    if tag_min is not None and (count is None or count < tag_min):
        reasons.append("tag_below_min")
    if tag_max is not None and (count is None or count > tag_max):
        reasons.append("tag_above_max")
    return not reasons, reasons


def tag_count_in_range(count: Any, tag_min: int | None, tag_max: int | None) -> bool:
    if count is None:
        return False
    try:
        parsed = int(count)
    except (TypeError, ValueError):
        return False
    if tag_min is not None and parsed < tag_min:
        return False
    if tag_max is not None and parsed > tag_max:
        return False
    return True


@dataclass
class ObserverConfig:
    mode: str
    campaign_id: str
    batch_regex: str
    tag_count_min: int | None
    tag_count_max: int | None
    interval_min: float
    interval_max: float
    report_minutes: int
    report_campaign_id: str
    report_tag_count_min: int | None
    report_tag_count_max: int | None
    page_size: int
    curl_file: str


class ObserverController:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._status: dict[str, Any] = {}
        self._last_error = ""
        self._last_report: dict[str, Any] = {}

    def running_unlocked(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def append_event(self, event: dict[str, Any]) -> None:
        OUTPUTS.mkdir(parents=True, exist_ok=True)
        event = {"time": iso_now(), **event}
        with EVENTS_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")

    def update_status(self, **status: Any) -> None:
        with self._lock:
            self._status = {
                **self._status,
                **status,
                "updated_at": iso_now(),
            }

    def start(self, raw_config: dict[str, Any]) -> dict[str, Any]:
        OUTPUTS.mkdir(parents=True, exist_ok=True)
        curl_text = str(raw_config.get("curlText") or "").strip()
        if curl_text:
            CURL_FILE.write_text(curl_text, encoding="utf-8")
        if not CURL_FILE.exists():
            raise ValueError("Save a Feather task-search cURL before starting observer.")

        tag_min = optional_int(raw_config.get("tagCountMin"), "Tag min")
        tag_max = optional_int(raw_config.get("tagCountMax"), "Tag max")
        if tag_min is not None and tag_max is not None and tag_max < tag_min:
            raise ValueError("Tag max must be >= tag min.")
        interval_min = positive_float(raw_config.get("intervalMin") or 15, "Interval min")
        interval_max = positive_float(raw_config.get("intervalMax") or 30, "Interval max")
        if interval_max < interval_min:
            raise ValueError("Interval max must be >= interval min.")
        report_minutes = int(raw_config.get("reportMinutes") or 30)
        if report_minutes < 1:
            raise ValueError("Report minutes must be >= 1.")
        report_campaign_id = str(raw_config.get("reportCampaignId") or "").strip()
        report_tag_min = optional_int(raw_config.get("reportTagCountMin"), "Report tag min")
        report_tag_max = optional_int(raw_config.get("reportTagCountMax"), "Report tag max")
        if report_tag_min is not None and report_tag_max is not None and report_tag_max < report_tag_min:
            raise ValueError("Report tag max must be >= report tag min.")
        page_size = int(raw_config.get("pageSize") or 20)
        if page_size < 1:
            raise ValueError("Page size must be >= 1.")
        batch_regex = str(raw_config.get("batchRegex") or "").strip()
        compile_regex(batch_regex)

        config = ObserverConfig(
            mode=str(raw_config.get("mode") or "custom").strip() or "custom",
            campaign_id=str(raw_config.get("campaignId") or AESTHETIC_CAMPAIGN_ID).strip(),
            batch_regex=batch_regex,
            tag_count_min=tag_min,
            tag_count_max=tag_max,
            interval_min=interval_min,
            interval_max=interval_max,
            report_minutes=report_minutes,
            report_campaign_id=report_campaign_id,
            report_tag_count_min=report_tag_min,
            report_tag_count_max=report_tag_max,
            page_size=page_size,
            curl_file=str(CURL_FILE),
        )

        with self._lock:
            existing = self._thread if self.running_unlocked() else None
            if existing:
                self._stop_event.set()
                self._status = {**self._status, "state": "stopping"}
        if existing:
            existing.join(timeout=5)
            if existing.is_alive():
                raise RuntimeError("Existing observer is still stopping.")

        self._stop_event = threading.Event()
        self._last_error = ""
        self._status = {
            "state": "starting",
            "config": config.__dict__,
        }
        thread = threading.Thread(target=self._run, args=(config, self._stop_event), name="FeatherObserver", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        return {"started": True, "worker_id": thread.ident}

    def stop(self) -> bool:
        with self._lock:
            if not self.running_unlocked():
                return False
            self._stop_event.set()
            self._status = {**self._status, "state": "stopping", "updated_at": iso_now()}
            return True

    def _run(self, config: ObserverConfig, stop_event: threading.Event) -> None:
        next_report_at = floor_time(now_utc(), config.report_minutes) + timedelta(minutes=config.report_minutes)
        batch_refs: list[dict[str, Any]] = []
        search_payloads: list[tuple[str | None, dict[str, Any]]] = []
        batch_refresh_at = 0.0
        poll_count = 0
        network_retry_count = 0
        error_count = 0
        auth_retry_count = 0
        report_count = 0
        base_payload: dict[str, Any] = {}
        headers: dict[str, str] = {}
        curl_mtime = -1.0

        def load_context(refresh_from_firefox: bool = False) -> None:
            nonlocal base_payload, headers, curl_mtime, batch_refresh_at
            if refresh_from_firefox:
                refreshed, message = refresh_curl_cookie_from_firefox()
                self.append_event(
                    {
                        "type": "curl_refresh",
                        "config": config.__dict__,
                        "success": refreshed,
                        "message": message,
                    }
                )
            curl_path = Path(config.curl_file)
            curl_text = read_text(curl_path)
            cookie, base_payload = request_parts_from_curl(curl_text, config.campaign_id, config.page_size)
            headers = build_headers(cookie, config.campaign_id)
            curl_mtime = curl_path.stat().st_mtime if curl_path.exists() else 0.0
            batch_refresh_at = 0.0

        try:
            load_context(refresh_from_firefox=True)
            self.append_event({"type": "observer_started", "config": config.__dict__})

            while not stop_event.is_set():
                poll_started = time.monotonic()
                started_iso = iso_now()
                try:
                    current_mtime = Path(config.curl_file).stat().st_mtime if Path(config.curl_file).exists() else 0.0
                    if current_mtime != curl_mtime:
                        load_context()
                    if poll_started >= batch_refresh_at:
                        batch_refs = matching_batch_refs(headers, config.campaign_id, config.batch_regex)
                        search_payloads = search_payloads_for_refs(base_payload, batch_refs)
                        batch_refresh_at = poll_started + 600
                        self.append_event(
                            {
                                "type": "batch_refresh",
                                "mode": config.mode,
                                "campaign_id": config.campaign_id,
                                "batch_regex": config.batch_regex,
                                "active_matches": len(batch_refs),
                                "batches": [
                                    {"id": ref.get("id"), "name": ref.get("name")}
                                    for ref in batch_refs
                                ],
                            }
                        )

                    tasks_by_id: dict[str, dict[str, Any]] = {}
                    raw_seen = 0
                    for batch_id, payload in search_payloads:
                        data = poll_once(headers, payload)
                        for task in data.get("tasks", []):
                            raw_seen += 1
                            task_id = str(task.get("id") or "").strip()
                            if task_id and task_id in tasks_by_id:
                                continue
                            matches, reasons = filter_task(task, config.tag_count_min, config.tag_count_max)
                            row = {
                                "campaign_id": config.campaign_id,
                                "task_id": task_id,
                                "title": task_title(task),
                                "kind": str(task.get("kind") or task.get("type") or ""),
                                "tag_count": task_tag_count(task),
                                "batch_id": task_batch_id(task) or batch_id or "",
                                "batch_name": task_batch_name(task),
                                "matches": matches,
                                "reject_reasons": reasons,
                            }
                            tasks_by_id[task_id or f"missing-{raw_seen}"] = row

                    duration_ms = round((time.monotonic() - poll_started) * 1000)
                    tasks = list(tasks_by_id.values())
                    matching_count = sum(1 for task in tasks if task.get("matches"))
                    poll_count += 1
                    event = {
                        "type": "poll",
                        "mode": config.mode,
                        "campaign_id": config.campaign_id,
                        "batch_regex": config.batch_regex,
                        "tag_count_min": config.tag_count_min,
                        "tag_count_max": config.tag_count_max,
                        "interval_min": config.interval_min,
                        "interval_max": config.interval_max,
                        "page_size": config.page_size,
                        "batch_searches": len(search_payloads),
                        "active_batch_matches": len(batch_refs),
                        "duration_ms": duration_ms,
                        "raw_seen_count": raw_seen,
                        "task_count": len(tasks),
                        "matching_count": matching_count,
                        "tasks": tasks,
                    }
                    self.append_event(event)
                    self.update_status(
                        state="observing",
                        phase="sleeping",
                        config=config.__dict__,
                        poll_count=poll_count,
                        network_retry_count=network_retry_count,
                        error_count=error_count,
                        auth_retry_count=auth_retry_count,
                        report_count=report_count,
                        last_poll_at=started_iso,
                        active_batch_matches=len(batch_refs),
                        batch_searches=len(search_payloads),
                        task_count=len(tasks),
                        matching_count=matching_count,
                        duration_ms=duration_ms,
                        error="",
                    )
                except AuthError as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    auth_retry_count += 1
                    refreshed, message = refresh_curl_cookie_from_firefox()
                    if refreshed:
                        try:
                            load_context()
                        except Exception as reload_exc:
                            message = f"{message}; reload failed: {type(reload_exc).__name__}: {reload_exc}"
                    self.append_event(
                        {
                            "type": "auth_retry",
                            "config": config.__dict__,
                            "error": error,
                            "refreshed_curl": refreshed,
                            "refresh_message": message,
                        }
                    )
                    self.update_status(
                        state="observing",
                        phase="auth_retry",
                        config=config.__dict__,
                        poll_count=poll_count,
                        network_retry_count=network_retry_count,
                        error_count=error_count,
                        auth_retry_count=auth_retry_count,
                        report_count=report_count,
                        error=error,
                        auth_message=message,
                    )
                except requests.RequestException as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    network_retry_count += 1
                    self.append_event({"type": "network_retry", "config": config.__dict__, "error": error})
                    self.update_status(
                        state="observing",
                        phase="network_retry",
                        config=config.__dict__,
                        poll_count=poll_count,
                        network_retry_count=network_retry_count,
                        error_count=error_count,
                        auth_retry_count=auth_retry_count,
                        report_count=report_count,
                        error=error,
                    )
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    error_count += 1
                    self.append_event({"type": "error_retry", "config": config.__dict__, "error": error})
                    self.update_status(
                        state="observing",
                        phase="error_retry",
                        config=config.__dict__,
                        poll_count=poll_count,
                        network_retry_count=network_retry_count,
                        error_count=error_count,
                        auth_retry_count=auth_retry_count,
                        report_count=report_count,
                        error=error,
                    )

                if now_utc() >= next_report_at:
                    self._last_report = generate_report(
                        config.report_minutes,
                        config.report_campaign_id,
                        config.report_tag_count_min,
                        config.report_tag_count_max,
                        window_end=next_report_at,
                    )
                    report_count += 1
                    self.update_status(report_count=report_count, last_report_at=self._last_report.get("generated_at"))
                    next_report_at = next_report_at + timedelta(minutes=config.report_minutes)

                delay = random.uniform(config.interval_min, config.interval_max)
                self.update_status(next_sleep_seconds=round(delay, 2))
                if stop_event.wait(delay):
                    break

            self.append_event({"type": "observer_stopped", "config": config.__dict__})
            self.update_status(
                state="stopped",
                phase="stopped",
                config=config.__dict__,
                poll_count=poll_count,
                network_retry_count=network_retry_count,
                error_count=error_count,
                auth_retry_count=auth_retry_count,
                report_count=report_count,
            )
        except Exception as exc:
            self._last_error = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            self.append_event({"type": "error", "config": config.__dict__, "error": self._last_error})
            self.update_status(
                state="error",
                phase="stopped",
                config=config.__dict__,
                poll_count=poll_count,
                network_retry_count=network_retry_count,
                error_count=error_count + 1,
                auth_retry_count=auth_retry_count,
                report_count=report_count,
                error=self._last_error,
            )

    def state(self) -> dict[str, Any]:
        with self._lock:
            running = self.running_unlocked()
            status = dict(self._status)
            worker_id = self._thread.ident if self._thread else None
        if not running and status.get("state") in {"starting", "observing", "stopping"}:
            status = {**status, "state": "stopped"}
        report = read_report()
        return {
            "running": running,
            "worker_id": worker_id if running else None,
            "server_pid": os.getpid(),
            "curl_saved": CURL_FILE.exists(),
            "curl_size": CURL_FILE.stat().st_size if CURL_FILE.exists() else 0,
            "curl_text": read_text(CURL_FILE) if CURL_FILE.exists() else "",
            "modes": MODES,
            "campaigns": CAMPAIGNS,
            "status": status,
            "last_error": self._last_error,
            "report": report,
            "reports": list_saved_reports(),
            "paths": {
                "curl": str(CURL_FILE),
                "events": str(EVENTS_FILE),
                "report_json": str(REPORT_JSON),
                "report_md": str(REPORT_MD),
                "reports_dir": str(REPORTS_DIR),
            },
            "log_tail": tail_events(),
        }


def iter_events() -> list[dict[str, Any]]:
    if not EVENTS_FILE.exists():
        return []
    events = []
    for line in EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def tail_events(max_lines: int = 80) -> str:
    events = iter_events()
    lines = []
    for event in events[-max_lines:]:
        kind = event.get("type")
        at = str(event.get("time") or "")[11:19]
        if kind == "poll":
            lines.append(
                f"[{at}] poll tasks={event.get('task_count', 0)} matching={event.get('matching_count', 0)} "
                f"raw={event.get('raw_seen_count', 0)} batch_searches={event.get('batch_searches', 0)} "
                f"{event.get('duration_ms', 0)}ms"
            )
            for task in event.get("tasks", [])[:10]:
                mark = "MATCH" if task.get("matches") else "SKIP"
                lines.append(
                    f"  {mark} {task.get('task_id')} tag={task.get('tag_count')} "
                    f"kind={task.get('kind') or '-'} batch={task.get('batch_name') or task.get('batch_id') or '-'} "
                    f"title={task.get('title')}"
                )
        elif kind == "batch_refresh":
            lines.append(f"[{at}] batch_refresh active_matches={event.get('active_matches')} regex={event.get('batch_regex')}")
            for batch in event.get("batches", [])[:12]:
                lines.append(f"  BATCH {batch.get('id')} {batch.get('name')}")
        else:
            lines.append(f"[{at}] {kind} {event.get('error') or ''}")
    return "\n".join(lines)


def clear_event_log() -> None:
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    EVENTS_FILE.write_text("", encoding="utf-8")


def clear_saved_reports() -> int:
    deleted = 0
    targets = [REPORT_JSON, REPORT_MD]
    if REPORTS_DIR.exists():
        targets.extend(REPORTS_DIR.glob("*.json"))
        targets.extend(REPORTS_DIR.glob("*.md"))
    for path in targets:
        try:
            if path.exists() and path.is_file():
                path.unlink()
                deleted += 1
        except OSError:
            continue
    return deleted


def read_report() -> dict[str, Any]:
    try:
        return json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def report_id_from_window(report: dict[str, Any]) -> str:
    start = (parse_time(report.get("window_start")) or now_utc()).astimezone()
    end = (parse_time(report.get("window_end")) or now_utc()).astimezone()
    if start.date() == end.date():
        range_part = f"{start.strftime('%m%d_%H%M')}-{end.strftime('%H%M')}"
    else:
        range_part = f"{start.strftime('%m%d_%H%M')}-{end.strftime('%m%d_%H%M')}"
    tasks = int(report.get("unique_task_count") or 0)
    searches = int(report.get("total_batch_searches") or 0)
    return f"{range_part}_tasks{tasks}_searches{searches}"


def report_label(report: dict[str, Any]) -> str:
    start = (parse_time(report.get("window_start")) or now_utc()).astimezone()
    end = (parse_time(report.get("window_end")) or now_utc()).astimezone()
    time_format = "%H:%M:%S" if start.second or end.second else "%H:%M"
    if start.date() == end.date():
        range_part = f"{start.strftime('%m-%d ' + time_format)}-{end.strftime(time_format)}"
    else:
        range_part = f"{start.strftime('%m-%d ' + time_format)}-{end.strftime('%m-%d ' + time_format)}"
    tasks = int(report.get("unique_task_count") or 0)
    searches = int(report.get("total_batch_searches") or 0)
    tag_filter = report_tag_filter_label(report.get("report_tag_count_min"), report.get("report_tag_count_max"))
    tag_filtered_value = report.get("report_tag_filtered_unique_task_count")
    if tag_filtered_value is None and tag_filter == "any":
        tag_filtered = tasks
    else:
        tag_filtered = int(tag_filtered_value or 0)
    return f"{range_part} | tasks={tasks} tagMatched={tag_filtered} ({tag_filter}) searches={searches}"


def report_tag_filter_label(tag_min: Any, tag_max: Any) -> str:
    if tag_min in (None, "") and tag_max in (None, ""):
        return "any"
    if tag_min in (None, ""):
        return f"<= {tag_max}"
    if tag_max in (None, ""):
        return f">= {tag_min}"
    return f"{tag_min}-{tag_max}"


def save_report_snapshot(report: dict[str, Any]) -> dict[str, Any]:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_id = report_id_from_window(report)
    report = {**report, "report_id": report_id}
    json_path = REPORTS_DIR / f"{report_id}.json"
    md_path = REPORTS_DIR / f"{report_id}.md"
    write_json_file(json_path, report)
    md_path.write_text(render_report_markdown(report), encoding="utf-8")
    write_json_file(REPORT_JSON, report)
    REPORT_MD.write_text(render_report_markdown(report), encoding="utf-8")
    return {
        **report,
        "report_json_path": str(json_path),
        "report_md_path": str(md_path),
    }


def read_report_by_id(report_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "", report_id)
    path = REPORTS_DIR / f"{safe_id}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def list_saved_reports() -> list[dict[str, Any]]:
    if not REPORTS_DIR.exists():
        return []
    reports = []
    for path in sorted(REPORTS_DIR.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        reports.append(
            {
                "report_id": report.get("report_id") or path.stem,
                "generated_at": report.get("generated_at"),
                "window_start": report.get("window_start"),
                "window_end": report.get("window_end"),
                "campaign_filter": report.get("campaign_filter") or "",
                "poll_count": report.get("poll_count") or 0,
                "total_batch_searches": report.get("total_batch_searches") or 0,
                "raw_seen_count": report.get("raw_seen_count") or 0,
                "unique_task_count": report.get("unique_task_count") or 0,
                "matching_unique_task_count": report.get("matching_unique_task_count") or 0,
                "error_count": report.get("error_count") or 0,
                "auth_retry_count": report.get("auth_retry_count") or 0,
                "report_tag_count_min": report.get("report_tag_count_min"),
                "report_tag_count_max": report.get("report_tag_count_max"),
                "report_tag_filtered_unique_task_count": report.get("report_tag_filtered_unique_task_count") or 0,
                "label": report_label(report),
                "json_path": str(path),
                "md_path": str(path.with_suffix(".md")),
            }
        )
    return reports


def generate_report(
    minutes: int = 30,
    campaign_id: str = "",
    report_tag_min: int | None = None,
    report_tag_max: int | None = None,
    save_snapshot: bool = True,
    window_end: datetime | None = None,
) -> dict[str, Any]:
    campaign_id = (campaign_id or "").strip()
    end_time = window_end.astimezone(timezone.utc) if window_end else now_utc()
    cutoff = end_time - timedelta(minutes=minutes)
    all_events = iter_events()
    events = [
        event
        for event in all_events
        if cutoff <= (parse_time(event.get("time")) or now_utc()) < end_time
    ]
    if campaign_id:
        events = [
            event
            for event in events
            if event.get("campaign_id") == campaign_id or (event.get("config") or {}).get("campaign_id") == campaign_id
        ]
    polls = [event for event in events if event.get("type") == "poll"]
    network_errors = [event for event in events if event.get("type") == "network_retry"]
    auth_errors = [event for event in events if event.get("type") == "auth_retry"]
    errors = [event for event in events if event.get("type") in {"error", "error_retry"}]

    unique_tasks: dict[str, dict[str, Any]] = {}
    raw_seen = 0
    matching_observations = 0
    report_tag_filtered_observations = 0
    for poll in polls:
        poll_raw_seen = 0
        for task in poll.get("tasks", []):
            if campaign_id and str(task.get("campaign_id") or poll.get("campaign_id") or "") != campaign_id:
                continue
            poll_raw_seen += 1
            task_id = str(task.get("task_id") or "")
            key = f"{task.get('campaign_id') or poll.get('campaign_id') or ''}:{task_id}" if task_id else f"missing-{len(unique_tasks)}"
            row = unique_tasks.setdefault(
                key,
                {
                    **task,
                    "campaign_id": task.get("campaign_id") or poll.get("campaign_id") or "",
                    "first_seen": poll.get("time"),
                    "last_seen": poll.get("time"),
                    "seen_count": 0,
                },
            )
            row["last_seen"] = poll.get("time")
            row["seen_count"] = int(row.get("seen_count") or 0) + 1
            if tag_count_in_range(task.get("tag_count"), report_tag_min, report_tag_max):
                report_tag_filtered_observations += 1
            if task.get("matches"):
                row["matches"] = True
                matching_observations += 1
        raw_seen += poll_raw_seen if campaign_id else int(poll.get("raw_seen_count") or poll_raw_seen)

    matching_tasks = [task for task in unique_tasks.values() if task.get("matches")]
    report_tag_filtered_tasks = [
        task for task in unique_tasks.values() if tag_count_in_range(task.get("tag_count"), report_tag_min, report_tag_max)
    ]
    tag_counts = Counter(str(task.get("tag_count")) for task in unique_tasks.values() if task.get("tag_count") is not None)
    matching_tag_counts = Counter(str(task.get("tag_count")) for task in matching_tasks if task.get("tag_count") is not None)
    kinds = Counter(str(task.get("kind") or "(unknown)") for task in unique_tasks.values())
    batches = Counter(str(task.get("batch_name") or task.get("batch_id") or "(unknown)") for task in unique_tasks.values())
    reject_reasons = Counter()
    for task in unique_tasks.values():
        for reason in task.get("reject_reasons") or []:
            reject_reasons[reason] += 1

    poll_times = [parse_time(event.get("time")) for event in polls]
    poll_times = [item for item in poll_times if item]
    gaps = []
    for before, after in zip(poll_times, poll_times[1:]):
        gaps.append((after - before).total_seconds())
    durations = [int(event.get("duration_ms") or 0) for event in polls if event.get("duration_ms") is not None]
    poll_summaries = [
        {
            "time": event.get("time"),
            "campaign_id": event.get("campaign_id") or "",
            "batch_searches": int(event.get("batch_searches") or 0),
            "active_batch_matches": int(event.get("active_batch_matches") or 0),
            "raw_seen_count": int(event.get("raw_seen_count") or 0),
            "task_count": int(event.get("task_count") or 0),
            "matching_count": int(event.get("matching_count") or 0),
            "duration_ms": int(event.get("duration_ms") or 0),
        }
        for event in polls
    ]
    total_batch_searches = sum(item["batch_searches"] for item in poll_summaries)

    report = {
        "generated_at": iso_now(),
        "window_minutes": minutes,
        "campaign_filter": campaign_id,
        "report_tag_count_min": report_tag_min,
        "report_tag_count_max": report_tag_max,
        "report_tag_filter_label": report_tag_filter_label(report_tag_min, report_tag_max),
        "window_start": cutoff.astimezone().isoformat(timespec="seconds"),
        "window_end": end_time.astimezone().isoformat(timespec="seconds"),
        "poll_count": len(polls),
        "total_batch_searches": total_batch_searches,
        "network_retry_count": len(network_errors),
        "auth_retry_count": len(auth_errors),
        "error_count": len(errors),
        "avg_interval_seconds": round(sum(gaps) / len(gaps), 2) if gaps else None,
        "max_gap_seconds": round(max(gaps), 2) if gaps else None,
        "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        "max_duration_ms": max(durations) if durations else None,
        "raw_seen_count": raw_seen,
        "unique_task_count": len(unique_tasks),
        "matching_observation_count": matching_observations,
        "matching_unique_task_count": len(matching_tasks),
        "report_tag_filtered_observation_count": report_tag_filtered_observations,
        "report_tag_filtered_unique_task_count": len(report_tag_filtered_tasks),
        "tag_count_distribution": dict(sorted(tag_counts.items())),
        "matching_tag_count_distribution": dict(sorted(matching_tag_counts.items())),
        "kind_distribution": dict(kinds.most_common()),
        "batch_distribution": dict(batches.most_common()),
        "reject_reason_distribution": dict(reject_reasons.most_common()),
        "tasks": sorted(unique_tasks.values(), key=lambda item: str(item.get("first_seen") or "")),
        "matching_tasks": sorted(matching_tasks, key=lambda item: str(item.get("first_seen") or "")),
        "poll_summaries": poll_summaries,
        "recent_errors": [event for event in network_errors[-5:] + auth_errors[-5:] + errors[-5:]],
    }
    if save_snapshot:
        return save_report_snapshot(report)
    write_json_file(REPORT_JSON, report)
    REPORT_MD.write_text(render_report_markdown(report), encoding="utf-8")
    return report


def render_report_markdown(report: dict[str, Any]) -> str:
    def metric(value: Any, suffix: str = "") -> str:
        if value is None:
            return "-"
        return f"{value}{suffix}"

    lines = [
        "# Feather Observer Report",
        "",
        f"- Generated: {report.get('generated_at')}",
        f"- Window: {report.get('window_start')} to {report.get('window_end')} ({report.get('window_minutes')} min)",
        f"- Campaign filter: {report.get('campaign_filter') or 'all observed'}",
        f"- Report tag filter: {report.get('report_tag_filter_label') or 'any'}",
        f"- Polls: {report.get('poll_count')}",
        f"- Total batch searches: {report.get('total_batch_searches')}",
        f"- Network retries: {report.get('network_retry_count')}",
        f"- Auth retries: {report.get('auth_retry_count')}",
        f"- Errors: {report.get('error_count')}",
        f"- Avg interval: {metric(report.get('avg_interval_seconds'), 's')}",
        f"- Max gap: {metric(report.get('max_gap_seconds'), 's')}",
        f"- Avg response: {metric(report.get('avg_duration_ms'), 'ms')}",
        f"- Max response: {metric(report.get('max_duration_ms'), 'ms')}",
        "",
        "## Tasks",
        "",
        f"- Raw observed task appearances: {report.get('raw_seen_count')}",
        f"- Unique tasks observed: {report.get('unique_task_count')}",
        f"- Matching observations: {report.get('matching_observation_count')}",
        f"- Matching unique tasks: {report.get('matching_unique_task_count')}",
        f"- Report tag-filtered observations: {report.get('report_tag_filtered_observation_count')}",
        f"- Report tag-filtered unique tasks: {report.get('report_tag_filtered_unique_task_count')}",
        "",
        "## Tag Counts",
        "",
        json.dumps(report.get("tag_count_distribution") or {}, ensure_ascii=False, indent=2),
        "",
        "## Matching Tag Counts",
        "",
        json.dumps(report.get("matching_tag_count_distribution") or {}, ensure_ascii=False, indent=2),
        "",
        "## Types",
        "",
        json.dumps(report.get("kind_distribution") or {}, ensure_ascii=False, indent=2),
        "",
        "## Batches",
        "",
        json.dumps(report.get("batch_distribution") or {}, ensure_ascii=False, indent=2),
        "",
        "## Matching Tasks",
        "",
    ]
    matching_tasks = report.get("matching_tasks") or []
    if not matching_tasks:
        lines.append("- None observed.")
    else:
        for task in matching_tasks:
            lines.append(
                f"- {task.get('first_seen')} / seen {task.get('seen_count')}x / tag {task.get('tag_count')} / "
                f"{task.get('kind') or '-'} / {task.get('batch_name') or task.get('batch_id') or '-'} / "
                f"{task.get('task_id')} / {task.get('title')}"
            )
    return "\n".join(lines) + "\n"


OBSERVER = ObserverController()


class ObserverHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        request_path = urlsplit(path).path
        if request_path == "/":
            request_path = "/observer.html"
        relative = Path(unquote(request_path.lstrip("/")))
        safe_parts = [part for part in relative.parts if part not in {"", ".", ".."}]
        return str(ROOT.joinpath(*safe_parts))

    def do_GET(self) -> None:
        if self.path.startswith("/api/state"):
            write_json(self, 200, OBSERVER.state())
            return
        if self.path.startswith("/api/reports"):
            write_json(self, 200, {"ok": True, "reports": list_saved_reports()})
            return
        if self.path.startswith("/api/report-detail"):
            query = parse_qs(urlsplit(self.path).query)
            report_id = (query.get("id") or [""])[0]
            report = read_report_by_id(report_id)
            if not report:
                write_json(self, 404, {"ok": False, "error": "Report not found."})
                return
            write_json(self, 200, {"ok": True, "report": report})
            return
        if self.path.startswith("/api/report"):
            query = parse_qs(urlsplit(self.path).query)
            minutes = int((query.get("minutes") or ["30"])[0])
            campaign_id = (query.get("campaign_id") or [""])[0]
            tag_min = optional_int((query.get("tag_min") or [""])[0], "Report tag min")
            tag_max = optional_int((query.get("tag_max") or [""])[0], "Report tag max")
            window_end = floor_time(now_utc(), minutes)
            if window_end <= now_utc() - timedelta(minutes=minutes):
                window_end = now_utc()
            write_json(self, 200, generate_report(minutes, campaign_id, tag_min, tag_max, window_end=window_end))
            return
        if self.path.startswith("/api/test-regex"):
            try:
                query = parse_qs(urlsplit(self.path).query)
                campaign_id = (query.get("campaign_id") or [AESTHETIC_CAMPAIGN_ID])[0]
                batch_regex = (query.get("batch_regex") or [""])[0]
                curl_text = read_text(CURL_FILE)
                cookie, _payload = request_parts_from_curl(curl_text, campaign_id, 20)
                try:
                    refs = matching_batch_refs(build_headers(cookie, campaign_id), campaign_id, batch_regex)
                except AuthError:
                    refreshed, message = refresh_curl_cookie_from_firefox()
                    if not refreshed:
                        raise AuthError(message)
                    curl_text = read_text(CURL_FILE)
                    cookie, _payload = request_parts_from_curl(curl_text, campaign_id, 20)
                    refs = matching_batch_refs(build_headers(cookie, campaign_id), campaign_id, batch_regex)
                write_json(self, 200, {"ok": True, "matches": refs})
            except Exception as exc:
                write_json(self, 500, {"ok": False, "error": str(exc)})
            return
        super().do_GET()

    def do_POST(self) -> None:
        try:
            if self.path == "/api/start":
                payload = read_json_body(self)
                result = OBSERVER.start(payload)
                write_json(self, 200, {"ok": True, **result, "state": OBSERVER.state()})
                return
            if self.path == "/api/stop":
                stopped = OBSERVER.stop()
                write_json(self, 200, {"ok": True, "stopped": stopped, "state": OBSERVER.state()})
                return
            if self.path == "/api/save-curl":
                payload = read_json_body(self)
                curl_text = str(payload.get("curlText") or "").strip()
                if not curl_text:
                    write_json(self, 400, {"ok": False, "error": "Empty cURL text."})
                    return
                OUTPUTS.mkdir(parents=True, exist_ok=True)
                CURL_FILE.write_text(curl_text, encoding="utf-8")
                write_json(self, 200, {"ok": True, "curl_saved": True})
                return
            if self.path == "/api/clear-events":
                clear_event_log()
                OBSERVER.append_event({"type": "event_log_cleared"})
                write_json(self, 200, {"ok": True, "log_tail": tail_events()})
                return
            if self.path == "/api/clear-reports":
                deleted = clear_saved_reports()
                OBSERVER.append_event({"type": "reports_cleared", "deleted_files": deleted})
                write_json(self, 200, {"ok": True, "deleted_files": deleted, "reports": list_saved_reports()})
                return
            if self.path == "/api/generate-report":
                payload = read_json_body(self)
                minutes = int(payload.get("minutes") or 30)
                campaign_id = str(payload.get("campaignId") or payload.get("campaign_id") or "").strip()
                tag_min = optional_int(payload.get("reportTagCountMin"), "Report tag min")
                tag_max = optional_int(payload.get("reportTagCountMax"), "Report tag max")
                if tag_min is not None and tag_max is not None and tag_max < tag_min:
                    raise ValueError("Report tag max must be >= report tag min.")
                window_end = floor_time(now_utc(), minutes)
                if window_end <= now_utc() - timedelta(minutes=minutes):
                    window_end = now_utc()
                write_json(
                    self,
                    200,
                    {"ok": True, "report": generate_report(minutes, campaign_id, tag_min, tag_max, window_end=window_end)},
                )
                return
            write_json(self, 404, {"ok": False, "error": "Unknown endpoint."})
        except Exception as exc:
            write_json(self, 500, {"ok": False, "error": str(exc)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Feather observer dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5173)
    args = parser.parse_args(argv)

    OUTPUTS.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), ObserverHandler)
    SERVER_PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    print(f"Observer: http://{args.host}:{args.port}/observer.html", flush=True)
    try:
        server.serve_forever()
    finally:
        try:
            if SERVER_PID_FILE.read_text(encoding="ascii").strip() == str(os.getpid()):
                SERVER_PID_FILE.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
