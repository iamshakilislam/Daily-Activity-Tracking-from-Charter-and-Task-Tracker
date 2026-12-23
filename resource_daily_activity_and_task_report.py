# ============================================================
# RESOURCE DAILY ACTIVITY AND TASK REPORT
# Boilerplate infrastructure code extracted from main pipeline
# ============================================================

import os
import re
import time
import sys
import json
import base64
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta


def log(msg):
    timestamp = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=6))
    ).strftime("%Y-%m-%d %H:%M:%S +06:00")
    print(f"[{timestamp}] {msg}", flush=True)


if __name__ == "__main__":
    log("START: Resource daily activity report; loading Python dependencies...")

import pytz
import requests
import pandas as pd
import numpy as np
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from tempfile import NamedTemporaryFile
from dotenv import load_dotenv
from tqdm import tqdm
from gspread.utils import rowcol_to_a1
from collections import defaultdict

if __name__ == "__main__":
    log("Python dependencies loaded. Loading .env configuration...")

READ_DELAY = 0.35  # Keep reads gentle while avoiding unnecessary latency
MAX_SHEETS_RETRIES = 5

# ============================================================
# ENV VARIABLES
# ============================================================

load_dotenv()

WORQCIRCLE_API_KEY = None
WORQCIRCLE_API_ENDPOINT = "https://dv3rilzwfskd8.cloudfront.net"
GOOGLE_SERVICE_ACCOUNT_JSON = None
AUDIT_SHEET_URL = None
LOCAL_RESOURCE_POOL_URL = None
PROJECT_NAME_FILTER = None
HIGHLIGHT_TRACKER_ERRORS = None
RESOURCE_LOOKUP_TAB = "Team List & Activity"
gs_client = None
audit_sheet = None
resource_type_map = {}
SERVICE_ACCOUNT_EMAIL = ""
AUDIT_LOG_TAB = "Run Errors"
AUDIT_HISTORY_TAB = "Error History"
AUDIT_LOG_HEADERS = [
    "Run ID",
    "Run Timestamp UTC",
    "Project",
    "Project Status",
    "Project URL",
    "Charter URL",
    "Task Tracker URL",
    "PDL",
    "Delivery Lead",
    "Reason Type",
    "QAI ID",
    "Charter Row",
    "Issue",
]
LOCAL_RESOURCE_POOL_REFERENCE_SHEET = "Assign"
DAILY_PROJECT_PROGRESS_SHEET = "Daily Project Progress"
LATEST_MEMBER_STATUS_SHEET = "Latest Member Status"
spreadsheet_cache = {}
worksheet_cache = {}
local_resource_pool_cache = {
    "spreadsheet": None,
    "worksheet": None,
    "headers": None,
    "df": None,
    "header_row_idx": None,
    "resolved_pool_columns": None,
    "qai_project_row_map": None,
    "qai_first_row_map": None,
    "qai_blank_project_row_map": None,
}
project_audit_context = {}

TRACKER_SUMMARY_SHEET = "Datewise Summary"
CHARTER_TEAM_MEMBER_DETAILS_SHEET = "Team Member Details"
CHARTER_PROJECT_DELIVERY_PLAN_SHEET = "Project Delivery Plan"
IGNORED_PDL_EMAILS = {
    "nayeem@quantigo.ai",
    "towfique@quantigo.ai",
    "imran@quantigo.ai",
}
CLEAR_IF_NOT_RUNNING_HEADERS = [
    "Task Tracker Activity (today)",
    "Today Task Tracker Activity (Annotation)",
    "Today Task Tracker Activity (QC)",
    "Annotation Accuracy (today)",
    "QC Accuracy (today)",
]
MANUAL_RESOURCE_POOL_REQUIRED_HEADERS = [
    "QAI ID",
    "Full Name",
    "Email",
    "Contact",
]
DAILY_PROJECT_PROGRESS_HEADERS = [
    "Snapshot Timestamp",
    "Snapshot Date",
    "Snapshot Time",
    "Project Name",
    "Start Date",
    "Completion Date",
    "Ticket Status",
    "QAI ID",
    "Full Name",
    "Email",
    "Contact",
    "Client Alias",
    "Task Tracker Link",
    "Engagement (today)",
    "Charter Team Status",
    "Task Tracker Activity (today)",
    "Today Task Tracker Activity (Annotation)",
    "Today Task Tracker Activity (QC)",
    "Annotation Accuracy (today)",
    "QC Accuracy (today)",
]
LEGACY_DAILY_PROJECT_PROGRESS_HEADERS = [
    header for header in DAILY_PROJECT_PROGRESS_HEADERS
    if header != "Completion Date"
]

def normalize_service_account_json(value):
    if not value:
        return value

    text = str(value).strip()

    # Allow the env var to point to a local JSON file path.
    if os.path.exists(text) and os.path.isfile(text):
        with open(text, encoding="utf-8") as service_account_file:
            text = service_account_file.read().strip()

    # Handle secrets that escape newlines.
    if "\\n" in text and "{\n" not in text:
        text = text.replace("\\n", "\n")

    try:
        json.loads(text)
        return text
    except Exception as e:
        log(f"⚠️ Failed to parse JSON: {e}")
        pass

    # Handle base64-encoded JSON.
    try:
        decoded = base64.b64decode(text).decode("utf-8")
        json.loads(decoded)
        return decoded
    except Exception as e:
        log(f"⚠️ Failed to decode base64: {e}")
        return text

def load_runtime_config():
    global WORQCIRCLE_API_KEY, WORQCIRCLE_API_ENDPOINT
    global GOOGLE_SERVICE_ACCOUNT_JSON
    global AUDIT_SHEET_URL
    global LOCAL_RESOURCE_POOL_URL
    global PROJECT_NAME_FILTER
    global HIGHLIGHT_TRACKER_ERRORS
    global RESOURCE_LOOKUP_TAB
    global SERVICE_ACCOUNT_EMAIL

    WORQCIRCLE_API_KEY = os.getenv("WORQCIRCLE_API_KEY")
    WORQCIRCLE_API_ENDPOINT = (os.getenv("WORQCIRCLE_API_ENDPOINT") or WORQCIRCLE_API_ENDPOINT).rstrip("/")
    GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    AUDIT_SHEET_URL = os.getenv("AUDIT_SHEET_URL")
    LOCAL_RESOURCE_POOL_URL = os.getenv("LOCAL_RESOURCE_POOL_URL")
    PROJECT_NAME_FILTER = (os.getenv("PROJECT_NAME_FILTER") or "").strip()
    HIGHLIGHT_TRACKER_ERRORS = (os.getenv("HIGHLIGHT_TRACKER_ERRORS", "true") or "true").strip().lower() in {
        "1", "true", "yes", "y"
    }
    RESOURCE_LOOKUP_TAB = os.getenv("RESOURCE_LOOKUP_TAB", "Team List & Activity")

    if not GOOGLE_SERVICE_ACCOUNT_JSON and os.path.exists("service_account.json"):
        with open("service_account.json", encoding="utf-8") as service_account_file:
            GOOGLE_SERVICE_ACCOUNT_JSON = service_account_file.read()

    GOOGLE_SERVICE_ACCOUNT_JSON = normalize_service_account_json(GOOGLE_SERVICE_ACCOUNT_JSON)

    try:
        service_account_payload = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
        SERVICE_ACCOUNT_EMAIL = str(service_account_payload.get("client_email", "")).strip()
    except Exception:
        SERVICE_ACCOUNT_EMAIL = ""

    required_env = {
        "WORQCIRCLE_API_KEY": WORQCIRCLE_API_KEY,
        "LOCAL_RESOURCE_POOL_URL": LOCAL_RESOURCE_POOL_URL,
        "GOOGLE_SERVICE_ACCOUNT_JSON or service_account.json": GOOGLE_SERVICE_ACCOUNT_JSON,
        "AUDIT_SHEET_URL": AUDIT_SHEET_URL,
    }

    missing_env = [k for k, v in required_env.items() if not v]
    if missing_env:
        log(f"❌ Missing required environment variables: {', '.join(missing_env)}")
        sys.exit(1)

def authenticate_google():
    global gs_client
    global audit_sheet

    try:
        with NamedTemporaryFile(mode="w+", suffix=".json", delete=False) as f:
            f.write(GOOGLE_SERVICE_ACCOUNT_JSON)
            sa_path = f.name

        scope = [
            "https://spreadsheets.google.com/feeds",
            "https://www.googleapis.com/auth/drive",
        ]

        log("Google: preparing service account credentials...")
        creds = ServiceAccountCredentials.from_json_keyfile_name(sa_path, scope)
        gs_client = gspread.authorize(creds)

        log("Google: opening audit spreadsheet; waiting for Google Sheets response...")
        audit_sheet = gs_client.open_by_url(AUDIT_SHEET_URL)

        log("✅ Google authenticated")
    except Exception as e:
        log(f"❌ Google authentication failed: {e}")
        sys.exit(1)


def format_sheet_access_error(sheet_kind, url):
    details = [f"{sheet_kind} is not accessible"]

    if SERVICE_ACCOUNT_EMAIL:
        details.append(
            f"share it with service account: {SERVICE_ACCOUNT_EMAIL}"
        )

    if url:
        details.append(f"url: {url}")

    return " | ".join(details)


def is_quota_error(exc):
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True
    return "429" in str(exc)


def get_retry_wait_seconds(attempt):
    return min(10 * (attempt + 1), 60)


def normalize_field_value(value):
    if value is None:
        return ""

    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(
                    str(
                        item.get("username")
                        or item.get("email")
                        or item.get("name")
                        or item.get("id")
                        or ""
                    ).strip()
                )
            else:
                parts.append(str(item).strip())
        return ", ".join([part for part in parts if part])

    if isinstance(value, dict):
        return str(
            value.get("username")
            or value.get("email")
            or value.get("name")
            or value.get("id")
            or ""
        ).strip()

    return str(value).strip()


def get_custom_field_value(task, field_name):
    for field in task.get("custom_fields", []):
        if field.get("name") == field_name:
            return normalize_field_value(field.get("value"))
    return ""


def extract_emails(text):
    return {
        match.strip().lower()
        for match in re.findall(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", str(text), flags=re.IGNORECASE)
    }


def should_ignore_project_by_pdl_email(pdl_value):
    return bool(extract_emails(pdl_value) & IGNORED_PDL_EMAILS)


def classify_issue_type(issue):
    text = str(issue).strip().lower()

    if "invalid qai id" in text:
        return "invalid_qai_id_format"
    if "qai id missing" in text:
        return "missing_qai_id"
    if "name missing" in text:
        return "missing_name"
    if "quota" in text or "429" in text:
        return "quota_limit"
    if "not accessible" in text or "permission" in text or "share it with service account" in text:
        return "permission_issue"
    if "worksheet not found" in text:
        return "worksheet_missing"
    if "column missing" in text:
        return "missing_column"
    if "local resource pool sheet column missing" in text:
        return "missing_column"
    if "missing at row" in text:
        return "missing_row_value"
    if "status missing for qai id" in text:
        return "missing_status"
    if "sheet is empty" in text:
        return "empty_sheet"
    if "missing in sheet for" in text:
        return "missing_activity"
    if "skipped charter parsing" in text or "skipped tracker processing" in text:
        return "skipped_step"
    if text.endswith(" missing") or "_url missing" in text or "client_alias missing" in text:
        return "missing_field"
    if "no activity rows were generated" in text:
        return "no_activity_rows"
    if "failed to open" in text:
        return "sheet_open_failed"

    return "unclassified_issue"


def safe_open_spreadsheet_by_url(url, project_name, all_errors, sheet_kind):
    if url in spreadsheet_cache:
        return spreadsheet_cache[url]

    message = None

    for attempt in range(MAX_SHEETS_RETRIES):
        try:
            time.sleep(READ_DELAY)
            spreadsheet = gs_client.open_by_url(url)
            spreadsheet_cache[url] = spreadsheet
            return spreadsheet
        except PermissionError:
            message = format_sheet_access_error(sheet_kind, url)
            break
        except gspread.exceptions.APIError as e:
            if is_quota_error(e) and attempt < MAX_SHEETS_RETRIES - 1:
                wait = get_retry_wait_seconds(attempt)
                log(f"⏳ {project_name}: quota hit opening {sheet_kind.lower()}, retrying in {wait}s")
                time.sleep(wait)
                continue
            if getattr(e, "response", None) is not None and e.response.status_code == 403:
                message = format_sheet_access_error(sheet_kind, url)
            else:
                message = f"Failed to open {sheet_kind.lower()}: {e}"
            break
        except Exception as e:
            message = f"Failed to open {sheet_kind.lower()}: {e}"
            break

    all_errors.append({
        "project": project_name,
        "issue": message,
    })
    log(f"⚠️ {project_name}: {message}")
    return None


def safe_get_worksheet(spreadsheet, title, project_name, all_errors, sheet_kind):
    cache_key = (spreadsheet.id, title)
    if cache_key in worksheet_cache:
        return worksheet_cache[cache_key]

    message = None

    for attempt in range(MAX_SHEETS_RETRIES):
        try:
            time.sleep(READ_DELAY)
            worksheet = spreadsheet.worksheet(title)
            worksheet_cache[cache_key] = worksheet
            return worksheet
        except gspread.exceptions.WorksheetNotFound:
            message = f"{sheet_kind} worksheet not found: '{title}'"
            break
        except PermissionError:
            message = f"{sheet_kind} worksheet is not accessible: '{title}'"
            break
        except gspread.exceptions.APIError as e:
            if is_quota_error(e) and attempt < MAX_SHEETS_RETRIES - 1:
                wait = get_retry_wait_seconds(attempt)
                log(f"⏳ {project_name}: quota hit opening worksheet '{title}', retrying in {wait}s")
                time.sleep(wait)
                continue
            if getattr(e, "response", None) is not None and e.response.status_code == 403:
                message = f"{sheet_kind} worksheet is not accessible: '{title}'"
            else:
                message = f"Failed to open {sheet_kind.lower()} worksheet '{title}': {e}"
            break
        except Exception as e:
            message = f"Failed to open {sheet_kind.lower()} worksheet '{title}': {e}"
            break

    all_errors.append({
        "project": project_name,
        "issue": message,
    })
    log(f"⚠️ {project_name}: {message}")
    return None


def write_audit_log(all_errors):
    if audit_sheet is None:
        log("⚠️ Audit sheet is unavailable, skipping audit log upload.")
        return

    rows = []
    run_time = datetime.now(timezone.utc).isoformat()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    seen_errors = set()

    for err in all_errors:
        project_name = str(err.get("project", "")).strip()
        context = project_audit_context.get(project_name, {})
        issue = str(err.get("issue", "")).strip()
        reason_type = str(err.get("reason_type", "")).strip() or classify_issue_type(issue)
        qai_id = clean_sheet_text(err.get("qai_id", ""))
        charter_row = clean_sheet_text(err.get("charter_row", ""))
        error_key = (project_name, reason_type, qai_id, charter_row, issue)
        if error_key in seen_errors:
            continue
        seen_errors.add(error_key)
        rows.append({
            "Run ID": run_id,
            "Run Timestamp UTC": run_time,
            "Project": project_name,
            "Project Status": str(context.get("project_status", "")).strip(),
            "Project URL": clean_sheet_text(context.get("project_url", "")),
            "Charter URL": clean_sheet_text(context.get("charter_url", "")),
            "Task Tracker URL": clean_sheet_text(context.get("tracker_url", "")),
            "PDL": str(context.get("pdl", "")).strip(),
            "Delivery Lead": str(context.get("delivery_lead", "")).strip(),
            "Reason Type": reason_type,
            "QAI ID": qai_id,
            "Charter Row": charter_row,
            "Issue": issue,
        })

    audit_df = pd.DataFrame(rows, columns=AUDIT_LOG_HEADERS)
    upload(audit_df, audit_sheet, AUDIT_LOG_TAB)
    if not audit_df.empty:
        history_ws = get_or_create_worksheet(
            audit_sheet,
            AUDIT_HISTORY_TAB,
            rows=1000,
            cols=len(AUDIT_LOG_HEADERS),
        )
        ensure_worksheet_has_cols(history_ws, len(AUDIT_LOG_HEADERS))
        history_values = read_worksheet_values(
            history_ws,
            project_name="Audit Sheet",
            sheet_name=AUDIT_HISTORY_TAB,
        )
        history_header = (
            [clean_sheet_text(value) for value in history_values[0]]
            if history_values
            else []
        )
        if not any(history_header):
            history_ws.update("A1", [AUDIT_LOG_HEADERS])
            existing_rows = 0
        else:
            existing_rows = len(history_values) - 1
            if history_header != AUDIT_LOG_HEADERS:
                # Preserve prior history while upgrading the log schema.
                history_df = pd.DataFrame(history_values[1:], columns=history_header)
                history_df = history_df.rename(columns={"ClickUp Status": "Project Status", "ClickUp Task URL": "Project URL"})
                for column in AUDIT_LOG_HEADERS:
                    if column not in history_df.columns:
                        history_df[column] = ""
                history_df = history_df[AUDIT_LOG_HEADERS]
                upload(history_df, audit_sheet, AUDIT_HISTORY_TAB)
                history_ws = audit_sheet.worksheet(AUDIT_HISTORY_TAB)
                existing_rows = len(history_df)
                log(f"ℹ️ Upgraded {AUDIT_HISTORY_TAB} to the current audit log columns.")

        ensure_worksheet_has_rows(history_ws, existing_rows + len(audit_df) + 1)
        history_ws.append_rows(
            clean_sheet_rows(audit_df.astype(str).values.tolist()),
            value_input_option="USER_ENTERED",
            table_range="A1",
        )
    log(
        f"📝 {AUDIT_LOG_TAB} updated with {len(audit_df)} unique error row(s); "
        f"{AUDIT_HISTORY_TAB} appended for run {run_id}."
    )


def get_local_resource_pool_context(all_errors=None, project_name=""):
    if local_resource_pool_cache["worksheet"] is not None and local_resource_pool_cache["df"] is not None:
        return (
            local_resource_pool_cache["worksheet"],
            local_resource_pool_cache["headers"],
            local_resource_pool_cache["df"],
            local_resource_pool_cache["header_row_idx"],
            local_resource_pool_cache["resolved_pool_columns"],
            local_resource_pool_cache["qai_project_row_map"],
            local_resource_pool_cache["qai_first_row_map"],
            local_resource_pool_cache["qai_blank_project_row_map"],
        )

    sh = safe_open_spreadsheet_by_url(
        url=LOCAL_RESOURCE_POOL_URL,
        project_name=project_name or "Local Resource Pool",
        all_errors=all_errors if all_errors is not None else [],
        sheet_kind="Local resource pool sheet",
    )
    if sh is None:
        return None, None, None

    ws = safe_get_worksheet(
        spreadsheet=sh,
        title=LOCAL_RESOURCE_POOL_REFERENCE_SHEET,
        project_name=project_name or "Local Resource Pool",
        all_errors=all_errors if all_errors is not None else [],
        sheet_kind="Local resource pool sheet",
    )
    if ws is None:
        return None, None, None, None

    data = read_worksheet_values(
        ws,
        project_name=project_name or "Local Resource Pool",
        sheet_name=LOCAL_RESOURCE_POOL_REFERENCE_SHEET,
    )
    if not data:
        headers = []
        df = pd.DataFrame()
        header_row_idx = None
        resolved_pool_columns = None
        qai_project_row_map = {}
        qai_first_row_map = {}
        qai_blank_project_row_map = {}
    else:
        header_row_idx = find_exact_header_row(
            data,
            MANUAL_RESOURCE_POOL_REQUIRED_HEADERS,
        )
        if header_row_idx is None:
            add_project_error(
                all_errors if all_errors is not None else [],
                project_name or "Local Resource Pool",
                "Manual resource pool header row does not match expected column order",
            )
            return ws, [], pd.DataFrame(), None, None, {}, {}

        headers = [str(col).strip() for col in data[header_row_idx]]
        df = pd.DataFrame(data[header_row_idx + 1 :], columns=headers)
        df = df.replace(r'^\s*$', np.nan, regex=True)
        df.columns = df.columns.str.strip()
        resolved_pool_columns, _ = resolve_dataframe_columns(
            df,
            MANUAL_RESOURCE_POOL_REQUIRED_HEADERS,
        )
        missing_pool_columns = [
            col for col in MANUAL_RESOURCE_POOL_REQUIRED_HEADERS
            if col not in resolved_pool_columns
        ]
        if missing_pool_columns:
            add_project_error(
                all_errors if all_errors is not None else [],
                project_name or "Local Resource Pool",
                "Manual resource pool sheet missing required columns: "
                + ", ".join(sorted(missing_pool_columns)),
            )
            return ws, [], pd.DataFrame(), None, None, {}, {}

        optional_project_columns, _ = resolve_dataframe_columns(df, ["Project Name"])
        if "Project Name" in optional_project_columns:
            resolved_pool_columns["Project Name"] = optional_project_columns["Project Name"]

        if "Project Name" in resolved_pool_columns:
            qai_project_row_map, qai_first_row_map, qai_blank_project_row_map = build_local_resource_pool_indexes(
                df,
                resolved_pool_columns,
            )
        else:
            qai_project_row_map = {}
            qai_first_row_map = {}
            qai_blank_project_row_map = {}

    local_resource_pool_cache["spreadsheet"] = sh
    local_resource_pool_cache["worksheet"] = ws
    local_resource_pool_cache["headers"] = headers
    local_resource_pool_cache["df"] = df
    local_resource_pool_cache["header_row_idx"] = header_row_idx
    local_resource_pool_cache["resolved_pool_columns"] = resolved_pool_columns
    local_resource_pool_cache["qai_project_row_map"] = qai_project_row_map
    local_resource_pool_cache["qai_first_row_map"] = qai_first_row_map
    local_resource_pool_cache["qai_blank_project_row_map"] = qai_blank_project_row_map

    return ws, headers, df, header_row_idx, resolved_pool_columns, qai_project_row_map, qai_first_row_map, qai_blank_project_row_map

# ============================================================
# WORQCIRCLE FETCH
# ============================================================

def normalize_project_status(value):
    return re.sub(r"[\s_-]+", " ", normalize_field_value(value)).strip().lower()


# Actual project_status values from Worqcircle analytics, not ClickUp labels.
TARGET_STATUS_NAMES = [
    "project-received",
    "in-Progress",
    "pending-schedule-approval",
]
TARGET_STATUS_NAME_SET = {normalize_project_status(status) for status in TARGET_STATUS_NAMES}
WORKED_CHARTER_STATUS_SET = {"active", "inactive", "offboarded"}


def _read_worqcircle_page_size():
    raw = os.getenv("WORQCIRCLE_PAGE_SIZE", "").strip()
    if not raw:
        return 10
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"WORQCIRCLE_PAGE_SIZE must be an integer, got {raw!r}")
    if not 10 <= value <= 100:
        # 250 is rejected by the server ("Exceeded memory limit for $group or $lookup").
        raise ValueError(f"WORQCIRCLE_PAGE_SIZE must be between 10 and 100, got {value}")
    return value


WORQCIRCLE_PAGE_SIZE = _read_worqcircle_page_size()  # default 10; set WORQCIRCLE_PAGE_SIZE to 10-100 to override
WORQCIRCLE_MIN_PAGE_SIZE = 10  # smallest request size before a failing request is retried as is
WORQCIRCLE_WORKERS = 2  # 8+ parallel requests cause 504 gateway timeouts
WORQCIRCLE_REQUEST_TIMEOUT = 90  # seconds, connect and read combined
WORQCIRCLE_RETRY_ROUNDS = 6  # at least 6 retry rounds
WORQCIRCLE_STATUS_FILTERS = list(TARGET_STATUS_NAMES)  # server-side project_status filter, one fetch per status


class WorqcircleFetchError(RuntimeError):
    """Worqcircle data could not be fetched completely. Raised before any sheet write."""


class WorqcircleKeyRejected(WorqcircleFetchError):
    """HTTP 401/403: the API key is rejected. Never retried."""


class WorqcircleRetryable(Exception):
    """A request failed in a way that should be retried (split and retried by the caller)."""


def worqcircle_retry_sleep(round_number):
    """Sleep before retry round N: 2s, 4s, then 6s (capped)."""
    return min(2 * round_number, 6)


def _worqcircle_request(skip, limit, project_status):
    """One GET request. Returns (batch, total). Raises WorqcircleKeyRejected or WorqcircleRetryable."""
    started = time.monotonic()
    try:
        response = requests.get(
            f"{WORQCIRCLE_API_ENDPOINT}/api/v1/project-drawer/external/analytics",
            headers={"x-api-key": WORQCIRCLE_API_KEY, "Accept": "application/json"},
            params={"limit": limit, "skip": skip, "project_status": project_status},
            timeout=WORQCIRCLE_REQUEST_TIMEOUT,
        )
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        raise WorqcircleRetryable(f"{type(exc).__name__}")

    status = response.status_code
    elapsed = time.monotonic() - started
    if status in (401, 403):
        raise WorqcircleKeyRejected(f"API key rejected (HTTP {status}); check WORQCIRCLE_API_KEY. Not retrying.")
    log(f"Worqcircle: status={project_status} skip={skip} limit={limit} -> HTTP {status} in {elapsed:.1f}s.")
    if status != 200:
        raise WorqcircleRetryable(f"HTTP {status}")
    try:
        payload = response.json()
    except ValueError:
        raise WorqcircleRetryable("HTTP 200 with invalid JSON")
    batch = payload.get("projectDrawers") if isinstance(payload, dict) else None
    if not isinstance(batch, list):
        raise WorqcircleRetryable("HTTP 200 without a projectDrawers list")
    total = payload.get("filteredTotalCount")
    if total is None:
        total = payload.get("count")
    return batch, total


def _split_worqcircle_range(cursor, end, reason):
    """Split a failed range into two smaller requests, or keep it as is at the minimum size."""
    remaining = end - cursor
    if remaining >= 2 * WORQCIRCLE_MIN_PAGE_SIZE:
        half = remaining // 2
        children = [(cursor, half), (cursor + half, remaining - half)]
        log(f"Worqcircle: skip={cursor} limit={remaining} failed ({reason}); split into "
            f"skip={cursor} limit={half} and skip={cursor + half} limit={remaining - half}.")
    else:
        children = [(cursor, remaining)]
        log(f"Worqcircle: skip={cursor} limit={remaining} failed ({reason}); at minimum size, retrying as is.")
    return children


class _WorqcircleRun:
    """Shared state for one fetch: results by absolute index, the total, and an abort flag."""

    def __init__(self, project_status):
        self.project_status = project_status
        self.lock = threading.Lock()
        self.abort = threading.Event()
        self.total = None
        self.by_index = {}

    def note_total(self, total):
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            raise WorqcircleFetchError(f"Invalid Worqcircle total: {total!r}")
        with self.lock:
            if self.total is None:
                self.total = total
                log(f"Worqcircle: total projects reported by API: {total}.")
            elif total != self.total:
                log(f"Worqcircle: API total changed from {self.total} to {total} during fetch; keeping {self.total}.")

    def fetched_count(self):
        with self.lock:
            if self.total is None:
                return 0
            return sum(1 for index in self.by_index if index < self.total)


def _run_worqcircle_item(run, skip, limit):
    """Fetch [skip, skip+limit). Returns failed sub-ranges to retry in the next round."""
    cursor = skip
    end = skip + limit
    while cursor < end:
        if run.abort.is_set():
            return []
        if run.total is not None and cursor >= run.total:
            break
        try:
            batch, total = _worqcircle_request(cursor, end - cursor, run.project_status)
        except WorqcircleKeyRejected:
            run.abort.set()
            raise
        except WorqcircleRetryable as exc:
            return _split_worqcircle_range(cursor, end, str(exc))
        run.note_total(total)
        if not batch:
            if run.total is not None and cursor < run.total:
                return _split_worqcircle_range(cursor, end, "empty page before the reported total")
            break
        for offset, project in enumerate(batch):
            run.by_index[cursor + offset] = project
        cursor += len(batch)  # the server may return fewer rows than requested
        log(f"Worqcircle: progress {run.fetched_count()}/{run.total if run.total is not None else 'unknown'} fetched.")
    return []


def _plan_worqcircle_ranges(indices, size):
    """Group sorted indices into contiguous (skip, limit) requests of at most `size`."""
    ranges = []
    indices = sorted(indices)
    start = None
    previous = None
    for index in indices:
        if start is None:
            start = previous = index
        elif index == previous + 1:
            previous = index
        else:
            ranges.append((start, previous + 1))
            start = previous = index
    if start is not None:
        ranges.append((start, previous + 1))
    planned = []
    for run_start, run_end in ranges:
        for skip in range(run_start, run_end, size):
            planned.append((skip, min(size, run_end - skip)))
    return planned


def _dedupe_worqcircle_projects(run):
    """Last record wins per _id; records without _id are dropped; only indices below total count."""
    unique = {}
    dropped = 0
    with run.lock:
        items = sorted((i, p) for i, p in run.by_index.items() if i < run.total)
    for _, project in items:
        if not isinstance(project, dict) or not project.get("_id"):
            dropped += 1
            continue
        unique[project["_id"]] = project
    return list(unique.values()), dropped


def _fetch_worqcircle_status(project_status):
    """Fetch every analytics page for one project_status. Raises WorqcircleFetchError before any sheet write if incomplete."""
    started = time.monotonic()
    page_size = WORQCIRCLE_PAGE_SIZE
    log(f"Worqcircle: fetch start for status={project_status}; page size={page_size}, workers={WORQCIRCLE_WORKERS}, "
        f"timeout={WORQCIRCLE_REQUEST_TIMEOUT}s, retry rounds={WORQCIRCLE_RETRY_ROUNDS}.")

    run = _WorqcircleRun(project_status)
    pending = [(0, page_size)]  # first request alone: it provides the total
    is_retry_pass = False
    retry_rounds = 0

    while True:
        if not pending:
            if run.total is None:
                raise WorqcircleFetchError("Worqcircle returned no total; cannot validate the fetch.")
            projects, dropped = _dedupe_worqcircle_projects(run)
            if len(projects) == run.total:
                break
            log(f"Worqcircle: validation mismatch; unique={len(projects)} total={run.total} "
                f"(dropped {dropped} record(s) without _id).")
            missing = [i for i in range(run.total) if i not in run.by_index]
            if missing:
                log(f"Worqcircle: re-fetching {len(missing)} missing project position(s).")
                pending = _plan_worqcircle_ranges(missing, page_size)
            else:
                log("Worqcircle: all positions present but records shifted; re-fetching the full range.")
                pending = _plan_worqcircle_ranges(range(run.total), page_size)
            is_retry_pass = True

        if is_retry_pass:
            retry_rounds += 1
            pending_text = ", ".join(f"skip={skip}/limit={limit}" for skip, limit in sorted(pending)[:20])
            if retry_rounds > WORQCIRCLE_RETRY_ROUNDS:
                raise WorqcircleFetchError(
                    f"Worqcircle fetch incomplete after {WORQCIRCLE_RETRY_ROUNDS} retry rounds "
                    f"({len(pending)} request(s) still pending: {pending_text}); no data was written."
                )
            delay = worqcircle_retry_sleep(retry_rounds)
            log(f"Worqcircle: retry round {retry_rounds}/{WORQCIRCLE_RETRY_ROUNDS}: "
                f"{len(pending)} request(s) pending ({pending_text}); sleeping {delay}s first.")
            time.sleep(delay)

        log(f"Worqcircle: running {len(pending)} request(s) with {WORQCIRCLE_WORKERS} worker(s).")
        followups = []
        executor = ThreadPoolExecutor(max_workers=WORQCIRCLE_WORKERS)
        try:
            futures = [executor.submit(_run_worqcircle_item, run, skip, limit) for skip, limit in pending]
            for future in as_completed(futures):
                followups.extend(future.result())  # re-raises WorqcircleKeyRejected
        except BaseException:
            run.abort.set()
            raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

        covered_by_followups = set()
        for skip, limit in followups:
            covered_by_followups.update(range(skip, skip + limit))
        if run.total is None:
            pending = followups
        else:
            with run.lock:
                have = set(run.by_index)
            missing = [i for i in range(run.total) if i not in have and i not in covered_by_followups]
            pending = followups + _plan_worqcircle_ranges(missing, page_size)
        is_retry_pass = bool(followups)

    elapsed = time.monotonic() - started
    projects, dropped = _dedupe_worqcircle_projects(run)
    log(f"Worqcircle summary: status={project_status} fetched={len(projects)} total={run.total} "
        f"dropped_without_id={dropped} duration={elapsed:.1f}s retry_rounds_used={retry_rounds}.")
    return projects


def fetch_worqcircle_projects():
    """Fetch projects for each target status (server-side filter), merged and deduped by _id."""
    merged = {}
    for project_status in WORQCIRCLE_STATUS_FILTERS:
        projects = _fetch_worqcircle_status(project_status)
        for project in projects:
            merged[project["_id"]] = project
    log(f"Worqcircle: {len(merged)} unique project(s) across {len(WORQCIRCLE_STATUS_FILTERS)} status filter(s).")
    return list(merged.values())


def build_charter_activity_report(status_map, name_map):
    """Tracker metrics are unknown while tracker fetching is disabled."""
    return pd.DataFrame([
        {
            "QAI ID": qai_id,
            "Full Name": name_map.get(qai_id, ""),
            "Engagement (today)": status,
            "Charter Team Status": status,
            **{column: "" for column in CLEAR_IF_NOT_RUNNING_HEADERS},
        }
        for qai_id, status in status_map.items()
    ], columns=["QAI ID", "Full Name", "Engagement (today)", "Charter Team Status", *CLEAR_IF_NOT_RUNNING_HEADERS])


def filter_tasks_for_test_run(tasks):
    if not PROJECT_NAME_FILTER:
        log("ℹ️ PROJECT_NAME_FILTER is empty. Processing all matching Worqcircle projects.")
        return tasks

    filtered_tasks = [
        task for task in tasks
        if str(task.get("project_drawer_name", "")).strip().lower() == PROJECT_NAME_FILTER.lower()
    ]

    log(
        f'🔎 PROJECT_NAME_FILTER enabled: "{PROJECT_NAME_FILTER}" '
        f"-> matched {len(filtered_tasks)} project(s)"
    )
    return filtered_tasks

# ============================================================
# GOOGLE SHEETS UTILITIES
# ============================================================

def read_worksheet_values(worksheet, range_name=None, project_name="", sheet_name=""):
    label = sheet_name or worksheet.title.strip()

    for attempt in range(5):
        try:
            time.sleep(READ_DELAY)
            if range_name:
                return worksheet.get(range_name)
            return worksheet.get_all_values()
        except gspread.exceptions.APIError as e:
            if "429" in str(e):
                wait = 10 * (attempt + 1)
                if project_name:
                    log(f"⏳ Quota hit: {project_name} - {label}, wait {wait}s")
                else:
                    log(f"⏳ Quota hit: {label}, wait {wait}s")
                time.sleep(wait)
            else:
                raise

    raise RuntimeError(f"Read quota exceeded for worksheet: {label}")


def worksheet_values_to_records(values):
    if not values:
        return []

    header = values[0]
    rows = values[1:]
    records = []

    for row in rows:
        record = {}
        for i, col in enumerate(header):
            key = str(col).strip()
            record[key] = row[i] if i < len(row) else ""
        records.append(record)

    return records

def clear_or_create_worksheet(spreadsheet, title, rows=1000, cols=20):
    try:
        ws = spreadsheet.worksheet(title)
        ws.clear()
        return ws
    except Exception as e:
        log(f"⚠️ Failed to clear worksheet '{title}': {e}, creating new one")
        return spreadsheet.add_worksheet(title=title, rows=str(rows), cols=str(cols))

def get_or_create_worksheet(spreadsheet, title, rows=1000, cols=20):
    try:
        return spreadsheet.worksheet(title)
    except gspread.exceptions.WorksheetNotFound:
        log(f"ℹ️ Worksheet '{title}' not found, creating it.")
        return spreadsheet.add_worksheet(title=title, rows=str(rows), cols=str(cols))

def delete_worksheet_if_exists(spreadsheet, title):
    try:
        ws = spreadsheet.worksheet(title)
        spreadsheet.del_worksheet(ws)
    except Exception as e:
        log(f"⚠️ Failed to delete worksheet '{title}': {e}")
        pass


def ensure_worksheet_has_rows(worksheet, required_row_count):
    current_rows = int(getattr(worksheet, "row_count", 0) or 0)
    if required_row_count <= current_rows:
        return

    worksheet.add_rows(required_row_count - current_rows)

def ensure_worksheet_has_cols(worksheet, required_col_count):
    current_cols = int(getattr(worksheet, "col_count", 0) or 0)
    if required_col_count <= current_cols:
        return

    worksheet.add_cols(required_col_count - current_cols)

def upload(df, sheet, tab):
    try:
        ws = sheet.worksheet(tab)
        ws.clear()
    except Exception as e:
        log(f"⚠️ Failed to clear worksheet '{tab}': {e}, creating new one")
        ws = sheet.add_worksheet(title=tab, rows="1000", cols="20")

    ws.update(range_name="A1", values=[df.columns.tolist()])

    if not df.empty:
        clean_df = df.copy()
        clean_df = clean_df.replace([float("inf"), float("-inf")], pd.NA)
        clean_df = clean_df.where(pd.notna(clean_df), "")
        values = clean_df.astype(str).values.tolist()
        ws.update(range_name="A2", values=values)

def format_header_row(worksheet, start_col, width):
    start_a1 = rowcol_to_a1(1, start_col)
    end_a1 = rowcol_to_a1(1, start_col + width - 1)
    worksheet.format(
        f"{start_a1}:{end_a1}",
        {
            "textFormat": {"bold": True},
            "backgroundColor": {"red": 0.95, "green": 0.95, "blue": 0.95},
        },
    )

def set_sheet_tab_red(spreadsheet, worksheet):
    spreadsheet.batch_update(
        {
            "requests": [
                {
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": worksheet.id,
                            "tabColor": {"red": 1, "green": 0, "blue": 0},
                        },
                        "fields": "tabColor",
                    }
                }
            ]
        }
    )

def highlight_error_cell(worksheet, cell_a1):
    worksheet.format(
        cell_a1,
        {"backgroundColor": {"red": 1, "green": 0.8, "blue": 0.8}},
    )

def batch_highlight_errors(spreadsheet, error_logs):
    # Group cells by worksheet
    sheet_cells = defaultdict(list)

    for err in error_logs:
        sheet_cells[err["sheet"]].append(err["cell"])

    # Apply formatting in batches
    for sheet_name, cells in sheet_cells.items():
        try:
            ws = spreadsheet.worksheet(sheet_name)

            requests = []

            for cell in cells:
                requests.append({
                    "range": cell,
                    "format": {
                        "backgroundColor": {
                            "red": 1,
                            "green": 0.8,
                            "blue": 0.8
                        }
                    }
                })

            ws.batch_format(requests)

        except Exception as e:
            log(f"⚠️ Failed formatting {sheet_name}: {e}")

# ============================================================
# QAI ID AND MEMBER PARSING
# ============================================================

QAI_ID_REGEX = re.compile(r"(QAI[\s_-]*[A-Z]{2,}\d+)", re.IGNORECASE)
CHARTER_QAI_ID_POLICY_REGEX = re.compile(r"^QAI_[A-Z]{2}\d+$")

def is_valid_charter_qai_id(value):
    """Validate the exact QAI ID format required in Charter rows."""
    return bool(CHARTER_QAI_ID_POLICY_REGEX.fullmatch(clean_sheet_text(value)))

def normalize_qai_id(value):
    if value is None:
        return None

    text = str(value).strip()
    if not text:
        return None

    m = QAI_ID_REGEX.search(text)
    if not m:
        return None

    raw = m.group(1).upper()
    compact = re.sub(r"[^A-Z0-9]", "", raw)
    if not compact.startswith("QAI"):
        return None

    return "QAI_" + compact[3:]

def split_member_id_and_name(value):
    if value is None:
        return None, None

    raw = str(value).strip()
    if not raw:
        return None, None

    qai_id = normalize_qai_id(raw)
    name = raw

    if qai_id:
        name = QAI_ID_REGEX.sub("", name)
        name = re.sub(r"[\(\)\[\]\-_,:|/]+", " ", name)
        name = re.sub(r"\s+", " ", name).strip()

    if not name:
        name = None

    return qai_id, name

def strip_qai_id_from_member_text(value):
    if value is None:
        return None

    raw = str(value).strip()
    if not raw:
        return None

    name = QAI_ID_REGEX.sub("", raw)
    name = re.sub(r"^[\s\(\)\[\]\-_,:|/]+|[\s\(\)\[\]\-_,:|/]+$", "", name)
    name = re.sub(r"\s+", " ", name).strip()

    return name or raw

def extract_dashboard_member_parts(raw):
    if not raw:
        return "", ""

    text = str(raw).strip()
    match = re.search(r"QAI_[A-Z]+\d+", text, re.IGNORECASE)
    if match:
        member_id = match.group(0).upper()
        member_name = text.replace(match.group(0), "")
        member_name = re.sub(r"[\(\)\-_]+", " ", member_name)
        member_name = re.sub(r"\bQAI\b", " ", member_name, flags=re.IGNORECASE)
        member_name = re.sub(r"\s+", " ", member_name).strip()
        return member_id, member_name

    return text, ""

# ============================================================
# RESOURCE LOOKUP
# ============================================================

def _resolve_lookup_columns(header):
    normalized = [
        re.sub(r"[^a-z0-9]+", " ", str(h).strip().lower()).strip()
        for h in header
    ]

    id_candidates = {"qai_id", "qai id", "resource id", "employee id", "id"}
    type_candidates = {"designation", "resource_type", "resource type", "type"}

    id_idx = None
    type_idx = None

    for i, col in enumerate(normalized):
        if col in id_candidates and id_idx is None:
            id_idx = i
        if col in type_candidates and type_idx is None:
            type_idx = i

    # Flexible fallback for custom headers such as "QAI ID And Name"
    if id_idx is None:
        for i, col in enumerate(normalized):
            if "qai" in col and "id" in col:
                id_idx = i
                break

    if type_idx is None:
        for i, col in enumerate(normalized):
            if any(k in col for k in ["designation", "resource type", "resource_type", "type"]):
                type_idx = i
                break

    return id_idx, type_idx

def load_resource_type_lookup():
    return {}

# ============================================================
# DASHBOARD PARSING UTILITIES
# ============================================================

def _normalize_cell(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value).strip().lower()).strip()


def clean_sheet_text(value):
    if value is None or pd.isna(value):
        return ""

    text = str(value).strip()
    if text.lower() in {"nan", "none"}:
        return ""

    return text


def clean_sheet_value(value):
    if value is None:
        return ""

    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass

    if isinstance(value, (float, np.floating)) and not np.isfinite(value):
        return ""

    if isinstance(value, (int, np.integer)):
        return int(value)

    if isinstance(value, (float, np.floating)):
        return float(value)

    text = str(value).strip()
    if text.lower() in {"nan", "none", "inf", "-inf", "infinity", "-infinity"}:
        return ""

    return text


def clean_sheet_rows(rows):
    return [
        [clean_sheet_value(cell) for cell in row]
        for row in rows
    ]


def resolve_dataframe_columns(df, required_columns):
    normalized_to_actual = {}
    for col in df.columns:
        normalized_to_actual[_normalize_cell(col)] = col

    resolved = {}
    missing = []

    for required in required_columns:
        actual = normalized_to_actual.get(_normalize_cell(required))
        if actual is None:
            missing.append(required)
        else:
            resolved[required] = actual

    return resolved, missing


def build_values_for_sheet_headers(headers, row_data, existing_values=None):
    normalized_row_data = {
        _normalize_cell(key): "" if value is None else str(value).replace("nan", "")
        for key, value in row_data.items()
    }

    values = []
    for i, header in enumerate(headers):
        normalized_header = _normalize_cell(header)
        if normalized_header in normalized_row_data:
            values.append(normalized_row_data[normalized_header])
        elif existing_values is not None and i < len(existing_values):
            values.append("" if existing_values[i] is None else str(existing_values[i]).replace("nan", ""))
        else:
            values.append("")

    return values


def resolve_header_positions(headers, required_headers):
    normalized_positions = {}
    for idx, header in enumerate(headers):
        normalized = _normalize_cell(header)
        if normalized not in normalized_positions:
            normalized_positions[normalized] = idx

    resolved = {}
    missing = []
    for header in required_headers:
        idx = normalized_positions.get(_normalize_cell(header))
        if idx is None:
            missing.append(header)
        else:
            resolved[header] = idx

    return resolved, missing


def build_row_values_by_positions(headers, header_positions, row_data, existing_values=None):
    if existing_values is not None:
        values = [
            "" if value is None else str(value).replace("nan", "")
            for value in existing_values[: len(headers)]
        ]
        if len(values) < len(headers):
            values.extend([""] * (len(headers) - len(values)))
    else:
        values = [""] * len(headers)

    normalized_row_data = {
        _normalize_cell(key): "" if value is None else str(value).replace("nan", "")
        for key, value in row_data.items()
    }

    for header, idx in header_positions.items():
        normalized_header = _normalize_cell(header)
        values[idx] = normalized_row_data.get(normalized_header, "")

    return values


def build_managed_cell_updates(sheet_row_number, header_positions, row_data):
    normalized_row_data = {
        _normalize_cell(key): "" if value is None else str(value).replace("nan", "")
        for key, value in row_data.items()
    }
    updates = []

    for header, idx in header_positions.items():
        updates.append(
            {
                "range": rowcol_to_a1(sheet_row_number, idx + 1),
                "values": [[normalized_row_data.get(_normalize_cell(header), "")]],
            }
        )

    return updates


def build_local_resource_pool_indexes(df, resolved_pool_columns):
    qai_id_col = resolved_pool_columns["QAI ID"]
    project_name_col = resolved_pool_columns.get("Project Name")

    qai_project_row_map = {}
    qai_first_row_map = {}
    qai_blank_project_row_map = {}

    for idx, row in df.iterrows():
        qai_id = clean_sheet_text(row.get(qai_id_col, ""))
        project_name = clean_sheet_text(row.get(project_name_col, "")) if project_name_col else ""

        if not qai_id:
            continue

        qai_project_row_map[(qai_id, project_name)] = idx
        if qai_id not in qai_first_row_map:
            qai_first_row_map[qai_id] = idx
        if not project_name and qai_id not in qai_blank_project_row_map:
            qai_blank_project_row_map[qai_id] = idx

    return qai_project_row_map, qai_first_row_map, qai_blank_project_row_map

def _find_header_row(values, required_phrases):
    for i, row in enumerate(values):
        normalized_cells = [_normalize_cell(c) for c in row if str(c).strip()]
        if not normalized_cells:
            continue
        if all(any(req in cell for cell in normalized_cells) for req in required_phrases):
            return i
    return None


def find_exact_header_row(values, expected_headers):
    normalized_expected = [_normalize_cell(header) for header in expected_headers]

    for i, row in enumerate(values):
        normalized_row = [_normalize_cell(cell) for cell in row]
        if len(normalized_row) < len(normalized_expected):
            continue
        if normalized_row[: len(normalized_expected)] == normalized_expected:
            return i

    return None

def _find_col_index(header_row, phrases):
    normalized = [_normalize_cell(c) for c in header_row]
    for phrase in phrases:
        for i, cell in enumerate(normalized):
            if phrase in cell:
                return i
    return None

def _find_col_index_near(header_row, phrases, anchor_idx, direction="right"):
    normalized = [_normalize_cell(c) for c in header_row]
    candidates = []
    for phrase in phrases:
        for i, cell in enumerate(normalized):
            if phrase in cell:
                candidates.append(i)

    if not candidates:
        return None

    if anchor_idx is None:
        return min(candidates)

    if direction == "right":
        right = [i for i in candidates if i >= anchor_idx]
        if right:
            return min(right)
    elif direction == "left":
        left = [i for i in candidates if i <= anchor_idx]
        if left:
            return max(left)

    # Fallback to nearest
    return min(candidates, key=lambda i: abs(i - anchor_idx))

def _parse_table(values, header_idx, col_map):
    if header_idx is None:
        return []

    header = values[header_idx]
    col_idx = {}
    for key, phrases in col_map.items():
        idx = _find_col_index(header, phrases)
        if idx is None:
            return []
        col_idx[key] = idx

    rows = []
    empty_streak = 0
    for r in values[header_idx + 1 :]:
        row_values = {k: (r[i] if i < len(r) else "") for k, i in col_idx.items()}
        normalized_first = _normalize_cell(row_values.get("id", ""))
        if normalized_first == "total":
            break

        if not any(str(v).strip() for v in row_values.values()):
            empty_streak += 1
            if empty_streak >= 2:
                break
            continue

        empty_streak = 0
        rows.append(row_values)

    return rows

def _parse_table_with_anchor(values, header_idx, anchor_phrases, col_map):
    if header_idx is None:
        return []

    header = values[header_idx]
    anchor_idx = _find_col_index(header, anchor_phrases)
    if anchor_idx is None:
        return []

    col_idx = {}
    for key, phrases in col_map.items():
        idx = _find_col_index_near(header, phrases, anchor_idx, direction="right")
        if idx is None:
            return []
        col_idx[key] = idx

    rows = []
    empty_streak = 0
    for r in values[header_idx + 1 :]:
        row_values = {k: (r[i] if i < len(r) else "") for k, i in col_idx.items()}
        normalized_first = _normalize_cell(row_values.get("id", ""))
        if normalized_first == "total":
            break

        if not any(str(v).strip() for v in row_values.values()):
            empty_streak += 1
            if empty_streak >= 2:
                break
            continue

        empty_streak = 0
        rows.append(row_values)

    return rows

# ============================================================
# DATE UTILITIES
# ============================================================

def normalize_date_columns(df):
    date_columns = ['Annotation Date', 'QC Date']

    for col in date_columns:
        # Clean whitespace/newlines
        cleaned = (
            df[col]
            .astype(str)
            .str.strip()
            .str.replace(r'[\r\n]+', '', regex=True)
        )

        # Parse mixed formats
        # dayfirst=False because 5/4/2026 means Month/Date/Year
        datetime_series = pd.to_datetime(
            cleaned,
            errors='coerce',
            format='mixed',
            dayfirst=False
        )

        # Convert to Day-MonthName-Year
        df[col] = datetime_series.apply(
            lambda x: f"{x.day}-{x.strftime('%B')}-{x.year}"
            if pd.notnull(x) else None
        )

    return df

def convert_to_number(value):
    if isinstance(value, str):
        value = value.strip()
        
        if value.startswith("="):
            return ""
    
    try:
        return float(value)
    
    except Exception as e:
        log(f"⚠️ Failed to convert '{value}' to number: {e}")
        return ""

def find_missing_fields(project_name, fields_to_check):
    errors = []


    for field_name, value in fields_to_check.items():
        if value is None or str(value).strip() == "":
            errors.append({
                "project": project_name,
                "issue": f"{field_name} missing",
            })

    return errors


def add_project_error(
    all_errors,
    project_name,
    issue,
    reason_type="",
    qai_id="",
    charter_row="",
):
    error = {
        "project": project_name,
        "issue": issue,
    }
    if reason_type:
        error["reason_type"] = reason_type
    if qai_id:
        error["qai_id"] = qai_id
    if charter_row:
        error["charter_row"] = charter_row
    all_errors.append(error)
    log(f"⚠️ {project_name}: {issue}")


def get_qai_id_and_status_pair(charter_url, project_name, all_errors):

    REQUIRED_COLUMNS = ["QAI ID", "Status", "Type"]

    sh = safe_open_spreadsheet_by_url(
        url=charter_url,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Charter sheet",
    )
    if sh is None:
        return None, {}, all_errors

    ws = safe_get_worksheet(
        spreadsheet=sh,
        title=CHARTER_TEAM_MEMBER_DETAILS_SHEET,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Charter sheet",
    )
    if ws is None:
        return None, {}, all_errors

    try:
        data = read_worksheet_values(
            ws,
            project_name=project_name,
            sheet_name=CHARTER_TEAM_MEMBER_DETAILS_SHEET,
        )
    except RuntimeError as e:
        add_project_error(all_errors, project_name, str(e))
        return None, {}, all_errors
    
    if not data or len(data) < 2:
        add_project_error(all_errors, project_name, "Charter sheet is empty")
        return None, {}, all_errors

    # Extract header and rows from list of lists
    header = [str(h).strip() for h in data[0]]
    rows = data[1:]
    
    # Check columns existence
    missing_cols = [col for col in REQUIRED_COLUMNS if col not in header]
    if missing_cols:
        for col in missing_cols:
            add_project_error(all_errors, project_name, f"Charter sheet column missing: {col}")
        return None, {}, all_errors

    # Find column indices
    qai_id_idx = header.index("QAI ID")
    status_idx = header.index("Status")
    type_idx = header.index("Type")
    name_idx = next(
        (index for index, column in enumerate(header) if column.lower() in {"name", "full name"}),
        None,
    )
    if name_idx is None:
        add_project_error(
            all_errors,
            project_name,
            "Charter sheet column missing: Name or Full Name. Project was not appended.",
        )
        return None, {}, all_errors
    
    qai_id_status_map = {}
    qai_id_name_map = {}

    for row_num, row in enumerate(rows, start=2):  # start=2 → sheet row number
        qai_id = str(row[qai_id_idx] if qai_id_idx < len(row) else "").strip()
        status = str(row[status_idx] if status_idx < len(row) else "").strip()
        resource_type = str(row[type_idx] if type_idx < len(row) else "").strip()
        full_name = clean_sheet_text(
            row[name_idx] if name_idx is not None and name_idx < len(row) else ""
        )

        if resource_type.lower() != "remote":
            continue

        # Invalid member rows must not reach the daily progress append.
        if not qai_id:
            add_project_error(
                all_errors,
                project_name,
                f"QAI ID missing at Charter row {row_num}; member skipped",
                reason_type="missing_qai_id",
                charter_row=row_num,
            )
            continue

        if not is_valid_charter_qai_id(qai_id):
            add_project_error(
                all_errors,
                project_name,
                f"Invalid QAI ID '{qai_id}' at Charter row {row_num}; expected QAI_XX123 format; member skipped",
                reason_type="invalid_qai_id_format",
                qai_id=qai_id,
                charter_row=row_num,
            )
            continue

        if not full_name:
            add_project_error(
                all_errors,
                project_name,
                f"Name missing for QAI ID {qai_id} at Charter row {row_num}; member skipped",
                reason_type="missing_name",
                qai_id=qai_id,
                charter_row=row_num,
            )
            continue

        # Status missing → log but still store mapping
        if not status:
            add_project_error(
                all_errors,
                project_name,
                f"Status missing for QAI ID {qai_id}",
                reason_type="missing_status",
                qai_id=qai_id,
                charter_row=row_num,
            )
            qai_id_status_map[qai_id] = ""
        else:
            qai_id_status_map[qai_id] = status

        qai_id_name_map[qai_id] = full_name

    return qai_id_status_map, qai_id_name_map, all_errors


def get_charter_project_dates(charter_url, project_name, all_errors):
    """Read the project start and final delivery dates from the charter."""
    sh = safe_open_spreadsheet_by_url(
        url=charter_url,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Charter sheet",
    )
    if sh is None:
        return "", ""

    ws = safe_get_worksheet(
        spreadsheet=sh,
        title=CHARTER_PROJECT_DELIVERY_PLAN_SHEET,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Charter sheet",
    )
    if ws is None:
        return "", ""

    try:
        data = read_worksheet_values(
            ws,
            range_name="A:B",
            project_name=project_name,
            sheet_name=CHARTER_PROJECT_DELIVERY_PLAN_SHEET,
        )
    except RuntimeError as e:
        add_project_error(all_errors, project_name, str(e))
        return "", ""

    values_by_label = {}
    for row in data:
        label = _normalize_cell(row[0] if row else "")
        value = clean_sheet_text(row[1] if len(row) > 1 else "")
        if label and value and label not in values_by_label:
            values_by_label[label] = value

    start_date = values_by_label.get(_normalize_cell("Start Date"), "")
    completion_date = values_by_label.get(_normalize_cell("Final Delivery Date"), "")

    if not start_date:
        add_project_error(
            all_errors,
            project_name,
            f"Start Date missing in Charter sheet worksheet '{CHARTER_PROJECT_DELIVERY_PLAN_SHEET}'",
        )
    if not completion_date:
        add_project_error(
            all_errors,
            project_name,
            f"Final Delivery Date missing in Charter sheet worksheet '{CHARTER_PROJECT_DELIVERY_PLAN_SHEET}'",
        )

    return start_date, completion_date

def get_bd_date():
    bd_tz = pytz.timezone("Asia/Dhaka")
    bd_now = datetime.now(bd_tz)

    today_bd_date = bd_now.date()

    return today_bd_date


def parse_tracker_date(value):
    if value is None or pd.isna(value):
        return None

    if isinstance(value, datetime):
        return value.date()

    try:
        parsed = pd.to_datetime(str(value).strip(), errors="coerce", dayfirst=True)
        if pd.isna(parsed):
            return None
        return parsed.date()
    except Exception:
        return None


def build_today_activity_report(
    data, qai_id_status_map, qai_id_name_map, today_bd_date, project_name, all_errors
):
    output_columns = [
        "QAI ID",
        "Full Name",
        "Engagement (today)",
        "Charter Team Status",
        "Task Tracker Activity (today)",
        "Today Task Tracker Activity (Annotation)",
        "Today Task Tracker Activity (QC)",
    ]

    # Build rows for every remote charter member so charter-side status changes
    # are captured even when someone is no longer Active.
    charter_qais = list(qai_id_status_map.keys())
    active_qais = {
        k for k, v in qai_id_status_map.items()
        if str(v).strip().lower() == "active"
    }

    # filter today's rows
    today_rows = [
        row for row in data
        if parse_tracker_date(row.get("Date", "")) == today_bd_date
    ]
    today_str = today_bd_date.strftime("%d-%b-%Y")


    annotation_map = defaultdict(int)
    qc_map = defaultdict(int)
    tracker_activity_map = defaultdict(bool)
    present_qais = set()

    # process rows
    for row in today_rows:
        annotator = str(row.get("Annotator", "")).strip()
        reviewer = str(row.get("Reviewer", "")).strip()
        explicit_tracker_activity = clean_sheet_text(
            row.get(
                "Task Tracker Activity (today)",
                row.get("Task Tracker Activity", row.get("Task Tracker Activity (Yes/No)", "")),
            )
        )

        annotation_count = int(row.get("Task Count") or 0)
        qc_count = int(row.get("Review Task Count") or 0)
        has_tracker_activity = (
            explicit_tracker_activity.lower() == "yes"
            or annotation_count > 0
            or qc_count > 0
            or bool(annotator)
            or bool(reviewer)
        )

        # Annotation side
        if annotator:
            annotation_map[annotator] += annotation_count
            present_qais.add(annotator)
            tracker_activity_map[annotator] = tracker_activity_map[annotator] or has_tracker_activity

        # QC side
        if reviewer:
            qc_map[reviewer] += qc_count
            present_qais.add(reviewer)
            tracker_activity_map[reviewer] = tracker_activity_map[reviewer] or has_tracker_activity

    # build output
    out_rows = []

    # breakpoint()

    for qai in charter_qais:
        charter_status = clean_sheet_text(qai_id_status_map.get(qai, ""))

        # Only flag missing rows for members that are currently Active.
        if qai in active_qais and qai not in present_qais:
            all_errors.append({
                "project": project_name,
                "issue": f"{qai} is Active but missing in sheet for {today_str}"
            })

        out_rows.append({
            "QAI ID": qai,
            "Full Name": clean_sheet_text(qai_id_name_map.get(qai, "")),
            "Engagement (today)": charter_status,
            "Charter Team Status": charter_status,
            "Task Tracker Activity (today)": "Yes" if tracker_activity_map.get(qai) else "",
            "Today Task Tracker Activity (Annotation)": annotation_map.get(qai, 0),
            "Today Task Tracker Activity (QC)": qc_map.get(qai, 0),
        })

    return pd.DataFrame(out_rows, columns=output_columns).reset_index(drop=True)

def get_accuracy_from_dashboard(sh, dashboard_name, project_name, all_errors):
    dashboard_ws = safe_get_worksheet(
        spreadsheet=sh,
        title=dashboard_name,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Tracker sheet",
    )
    if dashboard_ws is None:
        return {}, {}
    
    # Use ws.get() instead of get_all_records() to bypass duplicate header check
    try:
        data = read_worksheet_values(
            dashboard_ws,
            project_name=project_name,
            sheet_name=dashboard_name,
        )
    except RuntimeError as e:
        add_project_error(all_errors, project_name, str(e))
        return {}, {}
    
    if not data or len(data) < 2:
        return {}, {}
    
    # Extract header and rows
    header = [str(h).strip() for h in data[0]]
    rows = data[1:]
    
    annotator_accuracy = {}
    reviewer_accuracy = {}

    # Find column indices (handle duplicates by position)
    annotator_id_idx = None
    annotator_acc_idx = None
    reviewer_id_idx = None
    reviewer_acc_idx = None
    
    # Find first occurrences
    for i, col in enumerate(header):
        col_lower = str(col).strip().lower()
        if "annotator id" in col_lower and annotator_id_idx is None:
            annotator_id_idx = i
        elif "accuracy" in col_lower and annotator_acc_idx is None:
            annotator_acc_idx = i
        elif "reviewer id" in col_lower and reviewer_id_idx is None:
            reviewer_id_idx = i
        elif "accuracy" in col_lower and reviewer_acc_idx is None and annotator_acc_idx is not None:
            reviewer_acc_idx = i  # Second accuracy column
    
    # Process rows
    for row in rows:
        # Annotator accuracy
        if annotator_id_idx is not None and annotator_id_idx < len(row):
            annotator_id = str(row[annotator_id_idx]).strip()
            if annotator_id and annotator_acc_idx is not None and annotator_acc_idx < len(row):
                annotator_accuracy[annotator_id] = str(row[annotator_acc_idx]) + "%" if str(row[annotator_acc_idx]).strip() else ""
        
        # Reviewer accuracy
        if reviewer_id_idx is not None and reviewer_id_idx < len(row):
            reviewer_id = str(row[reviewer_id_idx]).strip()
            if reviewer_id and reviewer_acc_idx is not None and reviewer_acc_idx < len(row):
                reviewer_accuracy[reviewer_id] = str(row[reviewer_acc_idx]) + "%" if str(row[reviewer_acc_idx]).strip() else ""

    return annotator_accuracy, reviewer_accuracy

def get_tracker_data(qai_id_and_status_map, qai_id_name_map, all_errors, project_name,tracker_url):
    dashboard_name = "Dashboard"

    current_date = get_bd_date()

    sh = safe_open_spreadsheet_by_url(
        url=tracker_url,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Tracker sheet",
    )
    if sh is None:
        return None

    ws = safe_get_worksheet(
        spreadsheet=sh,
        title=TRACKER_SUMMARY_SHEET,
        project_name=project_name,
        all_errors=all_errors,
        sheet_kind="Tracker sheet",
    )
    if ws is None:
        return None

    try:
        raw_values = read_worksheet_values(
            ws,
            project_name=project_name,
            sheet_name=TRACKER_SUMMARY_SHEET,
        )
    except RuntimeError as e:
        add_project_error(all_errors, project_name, str(e))
        return None

    data = worksheet_values_to_records(raw_values)

    activity_report_df = build_today_activity_report(
        data, qai_id_and_status_map, qai_id_name_map, current_date, project_name, all_errors
    )
    if "QAI ID" not in activity_report_df.columns:
        add_project_error(
            all_errors,
            project_name,
            "Tracker activity output is missing required columns",
        )
        return None

    annotator_acc, reviewer_acc = get_accuracy_from_dashboard(
        sh,
        dashboard_name,
        project_name,
        all_errors,
    )

    activity_report_df["Annotation Accuracy (today)"] = (
        activity_report_df["QAI ID"]
        .map(annotator_acc)
        .fillna("")
    )

    activity_report_df["QC Accuracy (today)"] = (
        activity_report_df["QAI ID"]
        .map(reviewer_acc)
        .fillna("")
    )

    return activity_report_df



# def update_local_resource_pool_sheet(today_activity_df):
#     # -----------------------------
#     # Read Google Sheet
#     # -----------------------------
#     sh = gs_client.open_by_url(LOCAL_RESOURCE_POOL_URL)
#     ws = sh.worksheet("Assign")

#     data = ws.get_all_values()

#     df = pd.DataFrame(data[1:], columns=data[0])

#     # Clean dataframe
#     df = df.replace(r'^\s*$', np.nan, regex=True)
#     df = df.dropna(axis=1, how='all')

#     # Strip column names
#     df.columns = df.columns.str.strip()
#     today_activity_df.columns = today_activity_df.columns.str.strip()

#     # Remove accidental index column if present
#     today_activity_df = today_activity_df.loc[
#         :,
#         ~today_activity_df.columns.str.contains("^Unnamed")
#     ]

#     new_rows = []

#     for _, activity_row in today_activity_df.iterrows():

#         qai_id = str(activity_row["QAI ID"]).strip()

#         # Match QAI ID
#         matched_rows = df[
#             df["QAI ID"].astype(str).str.strip() == qai_id
#         ]

#         if not matched_rows.empty:

#             # Take ONLY first match
#             matched = matched_rows.iloc[0]

#             new_row = {
#                 "QAI ID": qai_id,
#                 "Full Name": matched.get("Full Name", ""),
#                 "Email": matched.get("Email", ""),
#                 "Contact": matched.get("Contact", ""),
#                 "Client Alias": activity_row.get("Client Alias",""),
#                 "Project Name": activity_row.get("Project Name",""),
#                 "Task Tracker Link": activity_row.get("Task Tracker Link",""),
#                 "Engagement (today)": activity_row.get("Engagement (today)", ""),
#                 "Task Tracker Activity (today)": (
#                     "Yes"
#                     if str(activity_row.get("Today Task Tracker Activity (Annotation)", "")).strip() not in ["", "0", "0.0", "nan", "None",0,0.0]
#                     or str(activity_row.get("Today Task Tracker Activity (QC)", "")).strip() not in ["", "0", "0.0", "nan", "None",0,0.0]
#                     else ""
#                 ),
#                 "Today Task Tracker Activity (Annotation)": activity_row.get(
#                     "Today Task Tracker Activity (Annotation)", ""
#                 ),
#                 "Today Task Tracker Activity (QC)": activity_row.get(
#                     "Today Task Tracker Activity (QC)", ""
#                 ),
#                 "Annotation Accuracy (today)": activity_row.get(
#                     "Annotation Accuracy (today)", ""
#                 ),
#                 "QC Accuracy (today)": activity_row.get(
#                     "QC Accuracy (today)", ""
#                 ),
#             }

#             new_rows.append(new_row)

#     # -----------------------------
#     # Append rows
#     # -----------------------------
#     if new_rows:

#         new_rows_df = pd.DataFrame(new_rows).fillna("")

#         headers = data[0]

#         append_values = []

#         for _, row in new_rows_df.iterrows():
#             append_values.append([
#                 row.get(col, "") for col in headers
#             ])

#         ws.append_rows(
#             append_values,
#             value_input_option="USER_ENTERED"
#         )

#         print(f"Appended {len(append_values)} rows.")

#     else:
#         print("No matching QAI IDs found.")

def get_member_reference_lookup(all_errors=None, project_name=""):
    _, _, df, _, resolved_pool_columns, _, _, _ = get_local_resource_pool_context(
        all_errors=all_errors,
        project_name=project_name,
    )
    if df is None or df.empty or not resolved_pool_columns:
        return {}

    missing_pool_columns = [col for col in ["QAI ID", "Full Name", "Email", "Contact"] if col not in resolved_pool_columns]
    if missing_pool_columns:
        add_project_error(
            all_errors if all_errors is not None else [],
            project_name or "Local Resource Pool",
            "Local resource pool sheet column missing: " + ", ".join(sorted(missing_pool_columns)),
        )
        return {}

    qai_id_col = resolved_pool_columns["QAI ID"]
    full_name_col = resolved_pool_columns["Full Name"]
    email_col = resolved_pool_columns["Email"]
    contact_col = resolved_pool_columns["Contact"]
    member_lookup = {}

    for _, row in df.iterrows():
        qai_id = clean_sheet_text(row.get(qai_id_col, ""))
        if not qai_id or qai_id in member_lookup:
            continue
        member_lookup[qai_id] = {
            "Full Name": clean_sheet_text(row.get(full_name_col, "")),
            "Email": clean_sheet_text(row.get(email_col, "")),
            "Contact": clean_sheet_text(row.get(contact_col, "")),
        }

    return member_lookup


def build_daily_project_progress_rows(today_activity_df, member_lookup):
    bd_now = datetime.now(pytz.timezone("Asia/Dhaka"))
    snapshot_timestamp = bd_now.strftime("%Y-%m-%d %H:%M:%S")
    snapshot_date = bd_now.strftime("%Y-%m-%d")
    snapshot_time = bd_now.strftime("%H:%M:%S")

    today_activity_df.columns = today_activity_df.columns.str.strip()
    today_activity_df = today_activity_df.loc[
        :,
        ~today_activity_df.columns.str.contains("^Unnamed")
    ]

    progress_rows = []
    for _, activity_row in today_activity_df.iterrows():
        qai_id = clean_sheet_text(activity_row["QAI ID"])
        member_info = member_lookup.get(qai_id, {})
        annotation_count = clean_sheet_value(activity_row.get("Today Task Tracker Activity (Annotation)", ""))
        qc_count = clean_sheet_value(activity_row.get("Today Task Tracker Activity (QC)", ""))
        tracker_activity = clean_sheet_text(activity_row.get("Task Tracker Activity (today)", ""))
        if not tracker_activity:
            tracker_activity = (
                "Yes"
                if str(annotation_count).strip() not in ["", "0", "0.0"]
                or str(qc_count).strip() not in ["", "0", "0.0"]
                else ""
            )
        progress_rows.append({
            "Snapshot Timestamp": snapshot_timestamp,
            "Snapshot Date": snapshot_date,
            "Snapshot Time": snapshot_time,
            "Project Name": clean_sheet_text(activity_row.get("Project Name", "")),
            "Start Date": clean_sheet_text(activity_row.get("Start Date", "")),
            "Completion Date": clean_sheet_text(activity_row.get("Completion Date", "")),
            "Ticket Status": clean_sheet_text(activity_row.get("Ticket Status", "")),
            "QAI ID": qai_id,
            "Full Name": clean_sheet_text(
                activity_row.get("Full Name", "") or member_info.get("Full Name", "")
            ),
            "Email": clean_sheet_text(member_info.get("Email", "")),
            "Contact": clean_sheet_text(member_info.get("Contact", "")),
            "Client Alias": clean_sheet_text(activity_row.get("Client Alias", "")),
            "Task Tracker Link": clean_sheet_text(activity_row.get("Task Tracker Link", "")),
            "Engagement (today)": clean_sheet_text(activity_row.get("Engagement (today)", "")),
            "Charter Team Status": clean_sheet_text(activity_row.get("Charter Team Status", "")),
            "Task Tracker Activity (today)": tracker_activity,
            "Today Task Tracker Activity (Annotation)": annotation_count,
            "Today Task Tracker Activity (QC)": qc_count,
            "Annotation Accuracy (today)": clean_sheet_text(activity_row.get("Annotation Accuracy (today)", "")),
            "QC Accuracy (today)": clean_sheet_text(activity_row.get("QC Accuracy (today)", "")),
        })

    return pd.DataFrame(progress_rows, columns=DAILY_PROJECT_PROGRESS_HEADERS)


def normalize_progress_row_for_compare(row):
    return {
        header: clean_sheet_text(row.get(header, ""))
        for header in DAILY_PROJECT_PROGRESS_HEADERS
        if header not in {"Snapshot Timestamp", "Snapshot Date", "Snapshot Time"}
    }


def get_daily_project_progress_context(all_errors=None, project_name=""):
    sh = safe_open_spreadsheet_by_url(
        url=LOCAL_RESOURCE_POOL_URL,
        project_name=project_name or "Local Resource Pool",
        all_errors=all_errors if all_errors is not None else [],
        sheet_kind="Local resource pool sheet",
    )
    if sh is None:
        return None, None, pd.DataFrame(columns=DAILY_PROJECT_PROGRESS_HEADERS)

    ws = get_or_create_worksheet(
        sh,
        DAILY_PROJECT_PROGRESS_SHEET,
        rows=1000,
        cols=max(20, len(DAILY_PROJECT_PROGRESS_HEADERS)),
    )
    ensure_worksheet_has_cols(ws, len(DAILY_PROJECT_PROGRESS_HEADERS))

    data = read_worksheet_values(
        ws,
        project_name=project_name or "Local Resource Pool",
        sheet_name=DAILY_PROJECT_PROGRESS_SHEET,
    )
    if not data:
        ws.update("A1", [DAILY_PROJECT_PROGRESS_HEADERS])
        return sh, ws, pd.DataFrame(columns=DAILY_PROJECT_PROGRESS_HEADERS)

    header = [clean_sheet_text(col) for col in data[0]]
    if header == LEGACY_DAILY_PROJECT_PROGRESS_HEADERS:
        completion_date_col = header.index("Start Date") + 2  # gspread uses 1-based columns
        ws.insert_cols(
            [["Completion Date"]],
            col=completion_date_col,
            value_input_option="USER_ENTERED",
        )
        data = read_worksheet_values(
            ws,
            project_name=project_name or "Local Resource Pool",
            sheet_name=DAILY_PROJECT_PROGRESS_SHEET,
        )
        header = [clean_sheet_text(col) for col in data[0]]
        log(
            f"✅ Inserted Completion Date after Start Date in "
            f"{DAILY_PROJECT_PROGRESS_SHEET}; existing rows were shifted intact."
        )

    if header != DAILY_PROJECT_PROGRESS_HEADERS:
        existing_records = worksheet_values_to_records(data)
        progress_df = pd.DataFrame(existing_records)
        for header_name in DAILY_PROJECT_PROGRESS_HEADERS:
            if header_name not in progress_df.columns:
                progress_df[header_name] = ""
        progress_df = progress_df[DAILY_PROJECT_PROGRESS_HEADERS]
        upload(progress_df, sh, DAILY_PROJECT_PROGRESS_SHEET)
        return sh, sh.worksheet(DAILY_PROJECT_PROGRESS_SHEET), progress_df

    progress_df = pd.DataFrame(data[1:], columns=header)
    return sh, ws, progress_df


def append_daily_project_progress(today_activity_df, all_errors=None, project_name=""):
    member_lookup = get_member_reference_lookup(
        all_errors=all_errors,
        project_name=project_name,
    )
    progress_df = build_daily_project_progress_rows(today_activity_df, member_lookup)
    if progress_df.empty:
        log("ℹ️ No project progress rows generated for upload.")
        return

    sh, ws, existing_df = get_daily_project_progress_context(
        all_errors=all_errors,
        project_name=project_name,
    )
    if sh is None or ws is None:
        return

    rows_to_append = [
        [clean_sheet_value(row.get(header, "")) for header in DAILY_PROJECT_PROGRESS_HEADERS]
        for _, row in progress_df.iterrows()
    ]

    ensure_worksheet_has_rows(ws, len(existing_df) + len(rows_to_append) + 1)
    ensure_worksheet_has_cols(ws, len(DAILY_PROJECT_PROGRESS_HEADERS))
    ws.append_rows(
        clean_sheet_rows(rows_to_append),
        value_input_option="USER_ENTERED",
        table_range="A1",
    )
    log(f"✅ Appended {len(rows_to_append)} row(s) to {DAILY_PROJECT_PROGRESS_SHEET}.")


def resolve_latest_member_ticket_status(row, project_status_by_name):
    project_name = clean_sheet_text(row.get("Project Name", ""))
    project_status = clean_sheet_text(project_status_by_name.get(project_name, ""))

    if project_status:
        return project_status

    return "Not Available"


def resolve_latest_member_engagement(row):
    current_engagement = clean_sheet_text(row.get("Engagement (today)", ""))
    charter_status = clean_sheet_text(row.get("Charter Team Status", "")).lower()
    ticket_status = normalize_project_status(row.get("Ticket Status", ""))

    if current_engagement.lower() == "removed":
        return current_engagement

    if (
        ticket_status not in TARGET_STATUS_NAME_SET
        and charter_status in WORKED_CHARTER_STATUS_SET
    ):
        return "Worked"

    return current_engagement


def refresh_latest_member_status_sheet(project_status_by_name=None, all_errors=None):
    sh, _, progress_df = get_daily_project_progress_context(
        all_errors=all_errors,
        project_name="Local Resource Pool",
    )
    if sh is None:
        return

    latest_df = pd.DataFrame(columns=DAILY_PROJECT_PROGRESS_HEADERS)
    if progress_df is not None and not progress_df.empty:
        latest_df = progress_df.copy()
        latest_df = latest_df.replace(r'^\s*$', np.nan, regex=True)
        latest_df = latest_df.dropna(subset=["QAI ID", "Project Name"], how="all")
        latest_df = latest_df.drop_duplicates(subset=["QAI ID", "Project Name"], keep="last")
        latest_df = latest_df[DAILY_PROJECT_PROGRESS_HEADERS].fillna("")
        project_status_by_name = project_status_by_name or {}
        if not latest_df.empty:
            latest_df["Ticket Status"] = latest_df.apply(
                lambda row: resolve_latest_member_ticket_status(row, project_status_by_name),
                axis=1,
            )
            latest_df["Engagement (today)"] = latest_df.apply(
                resolve_latest_member_engagement,
                axis=1,
            )

            # Keep the current-status view complete without rewriting history.
            member_lookup = get_member_reference_lookup(
                all_errors=all_errors,
                project_name="Local Resource Pool",
            )
            refreshed_contact_fields = 0
            for row_index, row in latest_df.iterrows():
                member_info = member_lookup.get(clean_sheet_text(row.get("QAI ID", "")), {})
                for field_name in ("Email", "Contact"):
                    if not clean_sheet_text(row.get(field_name, "")):
                        replacement_value = clean_sheet_text(member_info.get(field_name, ""))
                        if replacement_value:
                            latest_df.at[row_index, field_name] = replacement_value
                            refreshed_contact_fields += 1

            if refreshed_contact_fields:
                log(
                    f"✅ Filled {refreshed_contact_fields} missing Email/Contact field(s) "
                    f"in {LATEST_MEMBER_STATUS_SHEET} from {LOCAL_RESOURCE_POOL_REFERENCE_SHEET}."
                )

    upload(latest_df, sh, LATEST_MEMBER_STATUS_SHEET)
    log(f"✅ Refreshed {LATEST_MEMBER_STATUS_SHEET} with {len(latest_df)} latest unique row(s).")


def main():
    run_started = time.monotonic()
    log("Configuration: validating required settings...")
    load_runtime_config()
    log("Configuration validated. Task Tracker fetching is disabled.")
    # Complete the project fetch before authenticating or changing Google Sheets.
    all_projects = filter_tasks_for_test_run(fetch_worqcircle_projects())
    projects = [
        project for project in all_projects
        if normalize_project_status(project.get("project_status")) in TARGET_STATUS_NAME_SET
    ]
    log(f"Project selection: {len(projects)}/{len(all_projects)} projects match target statuses: {', '.join(TARGET_STATUS_NAMES)}.")
    status_counts = defaultdict(int)
    for project in all_projects:
        status_counts[clean_sheet_text(project.get("project_status")) or "(missing)"] += 1
    log("Worqcircle status counts: " + "; ".join(f"{status}={count}" for status, count in sorted(status_counts.items())))
    log("Google: authenticating and opening audit spreadsheet...")
    authenticate_google()
    all_errors = []
    project_status_by_name = {
        clean_sheet_text(project["project_drawer_name"]): clean_sheet_text(project.get("project_status"))
        for project in all_projects
    }
    try:
        for project in tqdm(projects, desc="Processing Projects"):
            project_name = clean_sheet_text(project["project_drawer_name"])
            status = clean_sheet_text(project.get("project_status"))
            # Use emails explicitly: normalize_field_value prefers names for user objects.
            pdl_users = project.get("pdl") or []
            pdl_email = ", ".join(user.get("email", "") for user in pdl_users if isinstance(user, dict))
            charter_url = clean_sheet_text(project.get("projectCharterLink", ""))
            client_alias = clean_sheet_text(project.get("client_alias", ""))
            project_audit_context[project_name] = {
                "project_status": status,
                "project_url": "",
                "pdl": pdl_email or normalize_field_value(pdl_users),
                "delivery_lead": normalize_field_value(project.get("deliveryLead")),
                "charter_url": charter_url,
                "tracker_url": "",
            }
            if should_ignore_project_by_pdl_email(pdl_email):
                log(f"⏭️ Skipping project: {project_name} (ignored PDL email)")
                continue
            log(f"▶️ Processing project: {project_name}")
            all_errors.extend(find_missing_fields(
                project_name=project_name,
                fields_to_check={"charter_url": charter_url, "client_alias": client_alias},
            ))
            if not charter_url:
                continue
            log(f"Charter: reading team membership for {project_name}...")
            status_map, name_map, all_errors = get_qai_id_and_status_pair(
                charter_url=charter_url, project_name=project_name, all_errors=all_errors,
            )
            if status_map is None:
                continue
            log(f"Charter: {len(status_map)} eligible members; reading project dates for {project_name}...")
            start_date, completion_date = get_charter_project_dates(
                charter_url=charter_url, project_name=project_name, all_errors=all_errors,
            )
            activity_df = build_charter_activity_report(status_map, name_map)
            if activity_df.empty:
                continue
            for column, value in {
                "Client Alias": client_alias, "Project Name": project_name,
                "Start Date": start_date, "Completion Date": completion_date,
                "Task Tracker Link": "", "Ticket Status": status,
            }.items():
                activity_df[column] = value
            log(f"Upload: preparing and appending {len(activity_df)} progress rows for {project_name}...")
            append_daily_project_progress(activity_df, all_errors=all_errors, project_name=project_name)
        log("Latest Member Status: rebuilding from progress history...")
        refresh_latest_member_status_sheet(project_status_by_name=project_status_by_name, all_errors=all_errors)
    finally:
        log(f"Audit: writing {len(all_errors)} collected issue(s)...")
        write_audit_log(all_errors)
    log(f"DONE: report completed in {time.monotonic() - run_started:.1f}s.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("STOPPED: interrupted by user.")
        sys.exit(130)
    except Exception as exc:
        log(f"FAILED: {type(exc).__name__}; see traceback below for details.")
        raise
