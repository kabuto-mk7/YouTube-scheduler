import csv
import json
import re
import shutil
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from tkinter import (
    Tk,
    Button,
    Entry,
    Frame,
    Label,
    LabelFrame,
    StringVar,
    filedialog,
    messagebox,
)
from tkinter import ttk
from typing import Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import config

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_TK_DND = True
except ImportError:
    DND_FILES = "DND_Files"
    TkinterDnD = None
    HAS_TK_DND = False


SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

LOG_FIELDS = [
    "filename",
    "title",
    "scheduled_time",
    "upload_status",
    "youtube_video_id",
    "error_message",
]

TITLE_MAX_LENGTH = 100
DESCRIPTION_MAX_LENGTH = 5000
SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".webm",
}

COLUMN_SYNONYMS = {
    "filename": ["video filename", "filename", "file"],
    "title": ["facebook title", "youtube title", "title"],
    "description": [
        "facebook caption",
        "youtube description",
        "description",
        "caption",
    ],
}


@dataclass
class VideoJob:
    filename: str
    title: str
    description: str
    source_row: int
    video_path: Path
    warning: str = ""
    seo_attached: bool = False
    tags: List[str] = field(default_factory=list)


def print_info(message: str) -> None:
    print(f"[INFO] {message}")


def print_warn(message: str) -> None:
    print(f"[WARN] {message}")


def print_error(message: str) -> None:
    print(f"[ERROR] {message}")


def normalize_column_name(name: str) -> str:
    name = name.strip().lower().replace("_", " ")
    return re.sub(r"\s+", " ", name)


def natural_sort_key(text: str) -> List[object]:
    parts = re.split(r"(\d+)", text.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def ensure_log_file(log_path: Path) -> None:
    if not log_path.exists():
        with log_path.open("w", newline="", encoding="utf-8") as file_obj:
            writer = csv.DictWriter(file_obj, fieldnames=LOG_FIELDS)
            writer.writeheader()


def append_log_row(log_path: Path, row: Dict[str, str]) -> None:
    with log_path.open("a", newline="", encoding="utf-8") as file_obj:
        writer = csv.DictWriter(file_obj, fieldnames=LOG_FIELDS)
        writer.writerow(row)


def load_already_uploaded_filenames(log_path: Path) -> set:
    uploaded = set()
    if not log_path.exists():
        return uploaded

    with log_path.open("r", newline="", encoding="utf-8") as file_obj:
        reader = csv.DictReader(file_obj)
        for row in reader:
            filename = (row.get("filename") or "").strip()
            status = (row.get("upload_status") or "").strip().upper()
            video_id = (row.get("youtube_video_id") or "").strip()
            if filename and status == "SUCCESS" and video_id:
                uploaded.add(filename)
    return uploaded


def load_metadata(metadata_path: Path) -> List[Dict[str, object]]:
    if not metadata_path.exists():
        raise FileNotFoundError(f"Metadata file not found: {metadata_path}")

    suffix = metadata_path.suffix.lower()
    if suffix == ".csv":
        data_frame = pd.read_csv(metadata_path, dtype=str)
    elif suffix in {".xlsx", ".xls"}:
        data_frame = pd.read_excel(metadata_path, dtype=str)
    else:
        raise ValueError("Metadata file must be CSV or XLSX.")

    if data_frame.empty:
        return []

    normalized_to_actual = {}
    for column in data_frame.columns:
        normalized = normalize_column_name(str(column))
        if normalized not in normalized_to_actual:
            normalized_to_actual[normalized] = str(column)

    selected_columns = {}
    for target_column, alternatives in COLUMN_SYNONYMS.items():
        actual_column = None
        for alias in alternatives:
            alias_normalized = normalize_column_name(alias)
            if alias_normalized in normalized_to_actual:
                actual_column = normalized_to_actual[alias_normalized]
                break
        if actual_column is None:
            raise ValueError(
                f"Missing required metadata column for '{target_column}'. "
                f"Accepted names: {', '.join(alternatives)}"
            )
        selected_columns[target_column] = actual_column

    standardized = data_frame[
        [
            selected_columns["filename"],
            selected_columns["title"],
            selected_columns["description"],
        ]
    ].rename(
        columns={
            selected_columns["filename"]: "filename",
            selected_columns["title"]: "title",
            selected_columns["description"]: "description",
        }
    )

    for column in ["filename", "title", "description"]:
        standardized[column] = standardized[column].fillna("").astype(str).str.strip()

    standardized = standardized[
        ~(
            (standardized["filename"] == "")
            & (standardized["title"] == "")
            & (standardized["description"] == "")
        )
    ]

    rows: List[Dict[str, object]] = []
    for row_number, row in enumerate(standardized.to_dict("records"), start=2):
        rows.append(
            {
                "filename": row["filename"],
                "title": row["title"],
                "description": row["description"],
                "source_row": row_number,
                "seo_attached": False,
                "seo_tags": [],
            }
        )

    rows.sort(key=lambda item: natural_sort_key(str(item["filename"])))
    return rows


def collect_videos(video_folder: Path) -> Dict[str, Path]:
    if not video_folder.exists():
        raise FileNotFoundError(f"Video folder not found: {video_folder}")
    if not video_folder.is_dir():
        raise NotADirectoryError(f"Video folder is not a directory: {video_folder}")

    video_map = {}
    for file_path in video_folder.iterdir():
        if file_path.is_file() and file_path.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS:
            video_map[file_path.name] = file_path
    return video_map


def normalize_tags(raw_tags: object) -> List[str]:
    if raw_tags is None:
        return []

    tags: List[str] = []
    if isinstance(raw_tags, str):
        parts = raw_tags.split(",")
        tags = [part.strip() for part in parts if part.strip()]
    elif isinstance(raw_tags, (list, tuple, set)):
        for item in raw_tags:
            tag = str(item).strip()
            if tag:
                tags.append(tag)

    limited_tags = []
    for tag in tags:
        if tag not in limited_tags:
            limited_tags.append(tag)

    return limited_tags[:30]


def load_seo_json_file(seo_path: Path) -> Dict[str, Dict[str, object]]:
    try:
        payload = json.loads(seo_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"SEO JSON is invalid: {exc}") from exc

    rows: List[dict] = []

    if isinstance(payload, list):
        rows = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        if isinstance(payload.get("videos"), list):
            rows = [item for item in payload["videos"] if isinstance(item, dict)]
        elif isinstance(payload.get("items"), list):
            rows = [item for item in payload["items"] if isinstance(item, dict)]
        elif "filename" in payload:
            rows = [payload]
        else:
            for key, value in payload.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("filename", key)
                    rows.append(item)

    if not rows:
        raise ValueError(
            "SEO JSON must be a list of objects or a map keyed by filename. "
            "Each object needs at least a filename."
        )

    seo_map: Dict[str, Dict[str, object]] = {}
    for row in rows:
        filename = Path(str(row.get("filename", "")).strip()).name
        if not filename:
            continue

        seo_map[filename] = {
            "title": str(row.get("title", "")).strip(),
            "description": str(row.get("description", "")).strip(),
            "tags": normalize_tags(row.get("tags") or row.get("keywords")),
        }

    if not seo_map:
        raise ValueError("No valid filename entries found in SEO JSON.")

    return seo_map


def apply_seo_overrides(
    metadata_rows: List[Dict[str, object]],
    seo_map: Dict[str, Dict[str, object]],
) -> List[Dict[str, object]]:
    updated_rows: List[Dict[str, object]] = []

    for row in metadata_rows:
        filename = Path(str(row.get("filename", "")).strip()).name
        seo_entry = seo_map.get(filename)

        merged = dict(row)
        merged["filename"] = filename
        merged["seo_attached"] = bool(seo_entry)
        merged["seo_tags"] = []

        if seo_entry:
            seo_title = str(seo_entry.get("title", "")).strip()
            seo_description = str(seo_entry.get("description", "")).strip()
            seo_tags = normalize_tags(seo_entry.get("tags"))

            if seo_title:
                merged["title"] = seo_title
            if seo_description:
                merged["description"] = seo_description
            merged["seo_tags"] = seo_tags

        updated_rows.append(merged)

    return updated_rows


def build_candidate_rows(
    metadata_rows: List[Dict[str, object]],
    selected_video_names: Sequence[str],
    seo_map: Dict[str, Dict[str, object]],
) -> List[Dict[str, object]]:
    metadata_by_filename = {
        Path(str(row.get("filename", "")).strip()).name: row for row in metadata_rows
    }

    if selected_video_names:
        unique_names = sorted({Path(name).name for name in selected_video_names}, key=natural_sort_key)
        rows: List[Dict[str, object]] = []
        for index, filename in enumerate(unique_names, start=1):
            metadata_row = metadata_by_filename.get(filename)
            if metadata_row is None:
                metadata_row = {
                    "filename": filename,
                    "title": "",
                    "description": "",
                    "source_row": -index,
                    "seo_attached": False,
                    "seo_tags": [],
                }
            rows.append(dict(metadata_row))
        return apply_seo_overrides(rows, seo_map)

    return apply_seo_overrides(metadata_rows, seo_map)


def prepare_jobs(
    metadata_rows: List[Dict[str, object]],
    video_map: Dict[str, Path],
    already_uploaded: set,
    log_path: Optional[Path],
    write_log_rows: bool = True,
) -> List[VideoJob]:
    jobs: List[VideoJob] = []

    def maybe_log(row: Dict[str, str]) -> None:
        if write_log_rows and log_path is not None:
            append_log_row(log_path, row)

    filename_counts = Counter(
        str(row.get("filename", ""))
        for row in metadata_rows
        if str(row.get("filename", "")).strip()
    )
    duplicate_filenames = {name for name, count in filename_counts.items() if count > 1}

    for row in metadata_rows:
        filename = Path(str(row.get("filename", "")).strip()).name
        title = str(row.get("title", "")).strip()
        description = str(row.get("description", "")).strip()
        source_row = int(row.get("source_row", 0) or 0)
        seo_attached = bool(row.get("seo_attached", False))
        seo_tags = normalize_tags(row.get("seo_tags"))

        source_label = f"Row {source_row}" if source_row > 0 else f"Selected file {filename}"

        if not filename:
            maybe_log(
                {
                    "filename": "",
                    "title": title,
                    "scheduled_time": "",
                    "upload_status": "FAILED_VALIDATION",
                    "youtube_video_id": "",
                    "error_message": f"{source_label}: missing filename.",
                },
            )
            print_warn(f"{source_label}: skipped due to missing filename.")
            continue

        if filename in already_uploaded:
            maybe_log(
                {
                    "filename": filename,
                    "title": title,
                    "scheduled_time": "",
                    "upload_status": "SKIPPED_ALREADY_UPLOADED",
                    "youtube_video_id": "",
                    "error_message": "Already uploaded according to log.",
                },
            )
            print_info(f"{filename}: skipped (already uploaded).")
            continue

        if filename in duplicate_filenames:
            maybe_log(
                {
                    "filename": filename,
                    "title": title,
                    "scheduled_time": "",
                    "upload_status": "FAILED_VALIDATION",
                    "youtube_video_id": "",
                    "error_message": (
                        f"{source_label}: duplicate filename in metadata. "
                        "Keep only one row for each filename."
                    ),
                },
            )
            print_warn(f"{filename}: skipped due to duplicate filename in metadata.")
            continue

        if filename not in video_map:
            maybe_log(
                {
                    "filename": filename,
                    "title": title,
                    "scheduled_time": "",
                    "upload_status": "FAILED_VALIDATION",
                    "youtube_video_id": "",
                    "error_message": f"{source_label}: file not found in videos folder.",
                },
            )
            print_warn(f"{filename}: file not found in videos folder.")
            continue

        if not title:
            maybe_log(
                {
                    "filename": filename,
                    "title": "",
                    "scheduled_time": "",
                    "upload_status": "FAILED_VALIDATION",
                    "youtube_video_id": "",
                    "error_message": f"{source_label}: missing title.",
                },
            )
            print_warn(f"{filename}: missing title.")
            continue

        warning_messages = []

        if len(title) > TITLE_MAX_LENGTH:
            title = title[:TITLE_MAX_LENGTH]
            warning_messages.append(
                f"Title exceeded {TITLE_MAX_LENGTH} characters and was truncated."
            )

        if len(description) > DESCRIPTION_MAX_LENGTH:
            description = description[:DESCRIPTION_MAX_LENGTH]
            warning_messages.append(
                f"Description exceeded {DESCRIPTION_MAX_LENGTH} characters and was truncated."
            )

        jobs.append(
            VideoJob(
                filename=filename,
                title=title,
                description=description,
                source_row=source_row,
                video_path=video_map[filename],
                warning=" ".join(warning_messages),
                seo_attached=seo_attached,
                tags=seo_tags,
            )
        )

    return jobs


def parse_post_times(post_times: List[str]) -> List[dt_time]:
    parsed_times = []
    for value in post_times:
        trimmed = value.strip()
        if not trimmed:
            continue
        try:
            parsed_times.append(datetime.strptime(trimmed, "%H:%M").time())
        except ValueError as exc:
            raise ValueError(
                f"Invalid post time '{value}'. Use 24-hour HH:MM format."
            ) from exc

    if not parsed_times:
        raise ValueError("At least one post time is required.")

    return sorted(parsed_times)


def build_schedule_slots(
    count: int,
    start_date_value: str,
    post_times: List[str],
    timezone_name: str,
) -> List[datetime]:
    timezone_obj = ZoneInfo(timezone_name)
    now_local = datetime.now(timezone_obj)

    try:
        schedule_start_date = datetime.strptime(start_date_value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(
            f"Invalid START_DATE '{start_date_value}'. Use YYYY-MM-DD format."
        ) from exc

    daily_times = parse_post_times(post_times)
    slots: List[datetime] = []
    day_cursor: date = schedule_start_date

    while len(slots) < count:
        for post_time in daily_times:
            slot = datetime.combine(day_cursor, post_time, tzinfo=timezone_obj)
            if slot <= now_local:
                continue
            slots.append(slot)
            if len(slots) >= count:
                break
        day_cursor += timedelta(days=1)

    return slots


def authenticate_youtube(base_dir: Path, oauth_prompt: str = "consent"):
    config_client_id = str(getattr(config, "GOOGLE_OAUTH_CLIENT_ID", "")).strip()
    config_client_secret = str(getattr(config, "GOOGLE_OAUTH_CLIENT_SECRET", "")).strip()
    has_config_credentials = bool(config_client_id or config_client_secret)

    if has_config_credentials:
        if not config_client_id or not config_client_secret:
            raise ValueError(
                "In config.py, set both GOOGLE_OAUTH_CLIENT_ID and "
                "GOOGLE_OAUTH_CLIENT_SECRET (or leave both empty)."
            )
        if "REPLACE_ME" in config_client_id or "REPLACE_ME" in config_client_secret:
            raise ValueError(
                "config.py OAuth values still contain placeholders. Paste your real "
                "Desktop app client ID and client secret from Google Cloud."
            )

        client_config = {
            "installed": {
                "client_id": config_client_id,
                "client_secret": config_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "redirect_uris": ["http://localhost"],
            }
        }
    else:
        client_secret_path = base_dir / "client_secret.json"

        if not client_secret_path.exists():
            raise ValueError(
                "Google sign-in still needs an OAuth app client. Either:\n"
                "1) set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET in config.py, or\n"
                "2) place a valid client_secret.json in the project folder."
            )

        try:
            raw = client_secret_path.read_text(encoding="utf-8-sig").strip()
            if not raw:
                raise ValueError("client_secret.json is empty.")
            client_config = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "client_secret.json is not valid JSON. Download it again from Google Cloud "
                "and replace this file."
            ) from exc

        oauth_block = client_config.get("installed") or client_config.get("web") or {}
        client_id = str(oauth_block.get("client_id", "")).strip()
        client_secret = str(oauth_block.get("client_secret", "")).strip()
        if (
            not client_id
            or not client_secret
            or "REPLACE_ME" in client_id
            or "REPLACE_ME" in client_secret
        ):
            raise ValueError(
                "client_secret.json still has placeholder values. Replace it with your real "
                "OAuth Desktop App JSON downloaded from Google Cloud Console."
            )

    flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
    creds = flow.run_local_server(port=0, prompt=oauth_prompt)

    return build("youtube", "v3", credentials=creds)


def fetch_authenticated_channel(youtube) -> Tuple[str, str]:
    response = youtube.channels().list(part="id,snippet", mine=True, maxResults=1).execute()
    items = response.get("items") or []

    if not items:
        raise RuntimeError(
            "Google sign-in succeeded, but no YouTube channel was found for this session. "
            "Sign in again and choose the channel you want to upload to."
        )

    channel = items[0]
    channel_id = str(channel.get("id", "")).strip()
    snippet = channel.get("snippet") or {}
    channel_title = str(snippet.get("title", "")).strip() or "Unknown Channel"

    if not channel_id:
        raise RuntimeError(
            "Could not determine the authenticated YouTube channel ID. "
            "Sign in again and pick the upload channel."
        )

    return channel_id, channel_title


def format_slot_for_log(slot: datetime) -> str:
    return slot.strftime("%Y-%m-%d %H:%M:%S %Z")


def to_rfc3339_utc(slot: datetime) -> str:
    return slot.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def extract_http_error_message(http_error: HttpError) -> str:
    try:
        reason = http_error.error_details
        if reason:
            return str(reason)
    except Exception:
        pass
    return str(http_error)


def upload_video(
    youtube,
    job: VideoJob,
    publish_at: datetime,
    category_id: str,
    made_for_kids: bool,
    privacy_status: str,
    notify_subscribers: bool,
) -> str:
    snippet = {
        "title": job.title,
        "description": job.description,
        "categoryId": str(category_id),
    }
    if job.tags:
        snippet["tags"] = job.tags

    body = {
        "snippet": snippet,
        "status": {
            "privacyStatus": privacy_status,
            "publishAt": to_rfc3339_utc(publish_at),
            "selfDeclaredMadeForKids": bool(made_for_kids),
        },
    }

    media_file = MediaFileUpload(str(job.video_path), resumable=True)

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media_file,
        notifySubscribers=notify_subscribers,
    )

    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        try:
            response = request.execute()
            video_id = response.get("id")
            if not video_id:
                raise RuntimeError("Upload succeeded but response did not include a video ID.")
            return video_id
        except HttpError as http_error:
            status_code = getattr(http_error.resp, "status", None)
            is_retryable = status_code in {500, 502, 503, 504}

            if is_retryable and attempt < max_attempts:
                sleep_seconds = 2 ** attempt
                print_warn(
                    f"{job.filename}: transient API error ({status_code}). "
                    f"Retrying in {sleep_seconds}s..."
                )
                time.sleep(sleep_seconds)
                continue

            raise


def validate_config() -> None:
    if config.PRIVACY_STATUS != "private":
        print_warn(
            "PRIVACY_STATUS is not 'private'. Scheduling with publishAt requires private uploads."
        )


def prepare_upload_plan(
    base_dir: Path,
    start_date_value: str,
    post_times: List[str],
    selected_video_filenames: Optional[Sequence[str]],
    seo_map: Optional[Dict[str, Dict[str, object]]],
    write_validation_logs: bool,
) -> Tuple[List[VideoJob], List[datetime], Path]:
    video_folder = base_dir / config.VIDEO_FOLDER
    metadata_file = base_dir / config.METADATA_FILE
    log_file = base_dir / config.LOG_FILE

    ensure_log_file(log_file)

    metadata_rows: List[Dict[str, object]] = []
    if metadata_file.exists():
        metadata_rows = load_metadata(metadata_file)

    selected = [Path(name).name for name in (selected_video_filenames or []) if str(name).strip()]
    seo = seo_map or {}

    if not metadata_rows and not selected:
        raise RuntimeError(
            f"Metadata file not found or empty: {metadata_file}. "
            "Add metadata or drag/select videos and provide SEO JSON with titles."
        )

    try:
        video_map = collect_videos(video_folder)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    already_uploaded = load_already_uploaded_filenames(log_file)

    rows_for_jobs = build_candidate_rows(
        metadata_rows=metadata_rows,
        selected_video_names=selected,
        seo_map=seo,
    )

    jobs = prepare_jobs(
        metadata_rows=rows_for_jobs,
        video_map=video_map,
        already_uploaded=already_uploaded,
        log_path=log_file,
        write_log_rows=write_validation_logs,
    )

    if not jobs:
        return [], [], log_file

    try:
        schedule_slots = build_schedule_slots(
            count=len(jobs),
            start_date_value=start_date_value,
            post_times=post_times,
            timezone_name=config.TIMEZONE,
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to build schedule: {exc}") from exc

    return jobs, schedule_slots, log_file


def run_upload_pipeline(
    youtube,
    base_dir: Path,
    start_date_value: str,
    post_times: List[str],
    selected_video_filenames: Optional[Sequence[str]] = None,
    seo_map: Optional[Dict[str, Dict[str, object]]] = None,
) -> Tuple[int, int, int]:
    jobs, schedule_slots, log_file = prepare_upload_plan(
        base_dir=base_dir,
        start_date_value=start_date_value,
        post_times=post_times,
        selected_video_filenames=selected_video_filenames,
        seo_map=seo_map,
        write_validation_logs=True,
    )

    if not jobs:
        print_warn("No valid jobs after validation. Check upload_log.csv for details.")
        return 0, 0, 0

    print_info(f"Valid jobs to upload: {len(jobs)}")
    print_info(
        "First scheduled slot: "
        f"{format_slot_for_log(schedule_slots[0]) if schedule_slots else 'N/A'}"
    )

    success_count = 0
    failed_count = 0

    for index, (job, slot) in enumerate(zip(jobs, schedule_slots), start=1):
        seo_label = "SEO" if job.seo_attached else "NO-SEO"
        print_info(
            f"[{index}/{len(jobs)}] Uploading {job.filename} ({seo_label}) -> "
            f"{format_slot_for_log(slot)}"
        )

        if job.warning:
            print_warn(f"{job.filename}: {job.warning}")

        try:
            video_id = upload_video(
                youtube=youtube,
                job=job,
                publish_at=slot,
                category_id=config.CATEGORY_ID,
                made_for_kids=config.MADE_FOR_KIDS,
                privacy_status=config.PRIVACY_STATUS,
                notify_subscribers=config.NOTIFY_SUBSCRIBERS,
            )

            append_log_row(
                log_file,
                {
                    "filename": job.filename,
                    "title": job.title,
                    "scheduled_time": format_slot_for_log(slot),
                    "upload_status": "SUCCESS",
                    "youtube_video_id": video_id,
                    "error_message": job.warning,
                },
            )

            success_count += 1
            print_info(f"{job.filename}: uploaded successfully (video ID: {video_id}).")

        except HttpError as http_error:
            error_message = extract_http_error_message(http_error)
            append_log_row(
                log_file,
                {
                    "filename": job.filename,
                    "title": job.title,
                    "scheduled_time": format_slot_for_log(slot),
                    "upload_status": "FAILED_API",
                    "youtube_video_id": "",
                    "error_message": error_message,
                },
            )
            failed_count += 1
            print_error(f"{job.filename}: API upload failed. {error_message}")

        except Exception as exc:
            append_log_row(
                log_file,
                {
                    "filename": job.filename,
                    "title": job.title,
                    "scheduled_time": format_slot_for_log(slot),
                    "upload_status": "FAILED_RUNTIME",
                    "youtube_video_id": "",
                    "error_message": str(exc),
                },
            )
            failed_count += 1
            print_error(f"{job.filename}: upload failed. {exc}")

    print_info(
        f"Finished. Success: {success_count}, Failed: {failed_count}, "
        f"Total attempted: {len(jobs)}"
    )
    print_info(f"Detailed results saved in: {log_file}")

    return success_count, failed_count, len(jobs)


def parse_drop_files(raw_data: str, root_widget) -> List[str]:
    try:
        parsed = root_widget.tk.splitlist(raw_data)
        return [str(Path(item)) for item in parsed]
    except Exception:
        cleaned = raw_data.strip().strip("{}")
        return [cleaned] if cleaned else []


def import_video_files(video_folder: Path, file_paths: Sequence[str]) -> Tuple[List[str], List[str], List[str]]:
    video_folder.mkdir(parents=True, exist_ok=True)

    added: List[str] = []
    skipped: List[str] = []
    failures: List[str] = []

    for path_text in file_paths:
        src_path = Path(path_text)
        if not src_path.exists() or not src_path.is_file():
            failures.append(f"Not a file: {src_path}")
            continue

        if src_path.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
            skipped.append(src_path.name)
            continue

        target_path = video_folder / src_path.name

        if src_path.resolve() == target_path.resolve():
            added.append(target_path.name)
            continue

        if target_path.exists():
            failures.append(f"Already exists in videos folder: {target_path.name}")
            continue

        try:
            shutil.copy2(src_path, target_path)
            added.append(target_path.name)
        except Exception as exc:
            failures.append(f"{src_path.name}: {exc}")

    return added, skipped, failures


def launch_sign_in_window() -> None:
    base_dir = Path(__file__).resolve().parent
    video_folder = base_dir / config.VIDEO_FOLDER

    print_info("YouTube bulk scheduler started.")
    validate_config()

    if HAS_TK_DND:
        root = TkinterDnD.Tk()  # type: ignore[union-attr]
    else:
        root = Tk()

    root.title("YouTube Bulk Scheduler")
    root.geometry("1120x760")
    root.resizable(True, True)

    status_text = StringVar(value="Step 1: Sign in and choose upload channel.")
    channel_text = StringVar(value="Active upload channel: not selected.")
    selected_videos_text = StringVar(value="Selected videos: all metadata rows")
    seo_text = StringVar(value="SEO JSON: none loaded")

    youtube_holder: Dict[str, Optional[object]] = {"service": None}
    channel_holder: Dict[str, str] = {"id": "", "title": ""}
    thread_holder: Dict[str, Optional[threading.Thread]] = {"upload_thread": None}
    selected_video_holder: Dict[str, List[str]] = {"filenames": []}
    seo_holder: Dict[str, Dict[str, Dict[str, object]]] = {"map": {}}

    default_posts_per_day = max(1, min(3, len(config.POST_TIMES)))
    posts_per_day_var = StringVar(value=str(default_posts_per_day))
    start_date_var = StringVar(value=str(config.START_DATE))
    time_vars = [
        StringVar(value=config.POST_TIMES[i] if i < len(config.POST_TIMES) else "")
        for i in range(3)
    ]

    root.columnconfigure(0, weight=1)
    root.rowconfigure(3, weight=1)

    header = Label(
        root,
        text="LBMM YouTube Bulk Scheduler",
        font=("Segoe UI", 16, "bold"),
        pady=10,
    )
    header.grid(row=0, column=0, sticky="w", padx=16)

    status_frame = Frame(root)
    status_frame.grid(row=1, column=0, sticky="ew", padx=16)
    status_frame.columnconfigure(0, weight=1)

    Label(status_frame, textvariable=status_text, fg="navy", font=("Segoe UI", 10)).grid(
        row=0, column=0, sticky="w"
    )
    Label(status_frame, textvariable=channel_text, fg="darkgreen", font=("Segoe UI", 10)).grid(
        row=1, column=0, sticky="w"
    )
    Label(status_frame, textvariable=selected_videos_text, fg="#333333", font=("Segoe UI", 9)).grid(
        row=2, column=0, sticky="w"
    )
    Label(status_frame, textvariable=seo_text, fg="#333333", font=("Segoe UI", 9)).grid(
        row=3, column=0, sticky="w"
    )

    controls_frame = Frame(root)
    controls_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=10)
    controls_frame.columnconfigure(0, weight=1)
    controls_frame.columnconfigure(1, weight=1)

    file_frame = LabelFrame(controls_frame, text="Video + SEO Inputs", padx=8, pady=8)
    file_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

    schedule_frame = LabelFrame(controls_frame, text="Schedule Controls", padx=8, pady=8)
    schedule_frame.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

    actions_frame = Frame(root)
    actions_frame.grid(row=4, column=0, sticky="ew", padx=16, pady=(6, 10))

    preview_frame = LabelFrame(root, text="Upload Preview", padx=8, pady=8)
    preview_frame.grid(row=3, column=0, sticky="nsew", padx=16, pady=6)
    preview_frame.rowconfigure(0, weight=1)
    preview_frame.columnconfigure(0, weight=1)

    preview_columns = ("filename", "title", "seo", "scheduled", "warnings")
    preview_table = ttk.Treeview(preview_frame, columns=preview_columns, show="headings", height=14)
    preview_table.heading("filename", text="Video File")
    preview_table.heading("title", text="Attached SEO Title")
    preview_table.heading("seo", text="SEO JSON")
    preview_table.heading("scheduled", text="Scheduled Date/Time")
    preview_table.heading("warnings", text="Warnings")
    preview_table.column("filename", width=220, anchor="w")
    preview_table.column("title", width=280, anchor="w")
    preview_table.column("seo", width=90, anchor="center")
    preview_table.column("scheduled", width=220, anchor="w")
    preview_table.column("warnings", width=260, anchor="w")

    y_scroll = ttk.Scrollbar(preview_frame, orient="vertical", command=preview_table.yview)
    preview_table.configure(yscrollcommand=y_scroll.set)
    preview_table.grid(row=0, column=0, sticky="nsew")
    y_scroll.grid(row=0, column=1, sticky="ns")

    drop_zone = Label(
        file_frame,
        text=(
            "Drag and drop video files here\n"
            "(or click Add Videos to browse)"
        ),
        width=36,
        height=5,
        relief="groove",
        bg="#f6f6f6",
        font=("Segoe UI", 10),
    )
    drop_zone.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))

    add_videos_button = Button(file_frame, text="Add Videos", width=16)
    clear_selection_button = Button(file_frame, text="Clear Video Selection", width=18)
    load_seo_button = Button(file_frame, text="Upload SEO JSON", width=16)

    add_videos_button.grid(row=1, column=0, padx=4, pady=4, sticky="w")
    clear_selection_button.grid(row=1, column=1, padx=4, pady=4, sticky="w")
    load_seo_button.grid(row=1, column=2, padx=4, pady=4, sticky="w")

    Label(schedule_frame, text="Start Date (YYYY-MM-DD):", font=("Segoe UI", 9)).grid(
        row=0, column=0, sticky="w", pady=2
    )
    start_date_entry = Entry(schedule_frame, textvariable=start_date_var, width=16)
    start_date_entry.grid(row=0, column=1, sticky="w", padx=6, pady=2)

    Label(schedule_frame, text="Videos per day:", font=("Segoe UI", 9)).grid(
        row=1, column=0, sticky="w", pady=2
    )
    per_day_combo = ttk.Combobox(
        schedule_frame,
        values=["1", "2", "3"],
        state="readonly",
        width=6,
        textvariable=posts_per_day_var,
    )
    per_day_combo.grid(row=1, column=1, sticky="w", padx=6, pady=2)

    time_entries: List[Entry] = []
    for idx in range(3):
        Label(schedule_frame, text=f"Time {idx + 1} (HH:MM):", font=("Segoe UI", 9)).grid(
            row=2 + idx, column=0, sticky="w", pady=2
        )
        entry = Entry(schedule_frame, textvariable=time_vars[idx], width=10)
        entry.grid(row=2 + idx, column=1, sticky="w", padx=6, pady=2)
        time_entries.append(entry)

    sign_in_button = Button(actions_frame, text="Sign in / Switch Channel", width=24)
    preview_button = Button(actions_frame, text="Preview Upload Plan", width=20)
    start_button = Button(actions_frame, text="Start Uploads", width=16, state="disabled")
    close_button = Button(actions_frame, text="Close", width=10)

    sign_in_button.grid(row=0, column=0, padx=6, pady=2, sticky="w")
    preview_button.grid(row=0, column=1, padx=6, pady=2, sticky="w")
    start_button.grid(row=0, column=2, padx=6, pady=2, sticky="w")
    close_button.grid(row=0, column=3, padx=6, pady=2, sticky="w")

    def refresh_selected_videos_text() -> None:
        names = selected_video_holder["filenames"]
        if not names:
            selected_videos_text.set("Selected videos: all metadata rows")
            return

        shown = ", ".join(sorted(names, key=natural_sort_key)[:5])
        suffix = "" if len(names) <= 5 else f" ... (+{len(names) - 5} more)"
        selected_videos_text.set(f"Selected videos ({len(names)}): {shown}{suffix}")

    def get_schedule_times_from_ui() -> List[str]:
        try:
            count = int(posts_per_day_var.get().strip())
        except ValueError as exc:
            raise ValueError("Videos per day must be 1, 2, or 3.") from exc

        if count not in {1, 2, 3}:
            raise ValueError("Videos per day must be 1, 2, or 3.")

        selected_times = [time_vars[i].get().strip() for i in range(count)]
        if any(not value for value in selected_times):
            raise ValueError("Please fill all enabled posting times.")

        parse_post_times(selected_times)
        return selected_times

    def update_time_entry_state(*_args) -> None:
        count = int(posts_per_day_var.get())
        for idx, entry in enumerate(time_entries):
            if idx < count:
                entry.config(state="normal")
            else:
                entry.config(state="disabled")

    def clear_preview() -> None:
        for row_id in preview_table.get_children():
            preview_table.delete(row_id)

    def refresh_preview() -> None:
        clear_preview()

        try:
            post_times = get_schedule_times_from_ui()
            jobs, slots, _ = prepare_upload_plan(
                base_dir=base_dir,
                start_date_value=start_date_var.get().strip(),
                post_times=post_times,
                selected_video_filenames=selected_video_holder["filenames"],
                seo_map=seo_holder["map"],
                write_validation_logs=False,
            )
        except Exception as exc:
            status_text.set("Preview failed. Check input settings.")
            messagebox.showerror("Preview failed", str(exc), parent=root)
            return

        if not jobs:
            status_text.set("Preview ready: 0 valid uploads after validation.")
            messagebox.showwarning(
                "No valid jobs",
                "No valid uploads after validation. Check metadata, selected videos, or SEO JSON.",
                parent=root,
            )
            return

        for job, slot in zip(jobs, slots):
            preview_table.insert(
                "",
                "end",
                values=(
                    job.filename,
                    job.title,
                    "Yes" if job.seo_attached else "No",
                    format_slot_for_log(slot),
                    job.warning,
                ),
            )

        status_text.set(f"Preview ready: {len(jobs)} videos scheduled.")

    def add_selected_files(file_paths: Sequence[str]) -> None:
        if not file_paths:
            return

        added, skipped, failures = import_video_files(video_folder, file_paths)
        if added:
            current = set(selected_video_holder["filenames"])
            current.update(added)
            selected_video_holder["filenames"] = sorted(current, key=natural_sort_key)

        refresh_selected_videos_text()

        messages = []
        if added:
            messages.append(f"Added: {len(added)}")
        if skipped:
            messages.append(f"Skipped non-video files: {len(skipped)}")
        if failures:
            messages.append(f"Failed: {len(failures)}")

        status_text.set("Video import result: " + ", ".join(messages) if messages else "No files imported.")

        if failures:
            messagebox.showwarning(
                "Some files were not imported",
                "\n".join(failures[:8]),
                parent=root,
            )

    def on_add_videos() -> None:
        selected = filedialog.askopenfilenames(
            parent=root,
            title="Select videos",
            filetypes=[("Video Files", "*.mp4 *.mov *.m4v *.avi *.mkv *.webm"), ("All files", "*.*")],
        )
        add_selected_files(selected)

    def on_drop(event) -> None:
        dropped_files = parse_drop_files(event.data, root)
        add_selected_files(dropped_files)

    def on_clear_video_selection() -> None:
        selected_video_holder["filenames"] = []
        refresh_selected_videos_text()
        status_text.set("Video selection cleared. Using all metadata rows again.")

    def on_load_seo_json() -> None:
        selected = filedialog.askopenfilename(
            parent=root,
            title="Select SEO JSON",
            filetypes=[("JSON Files", "*.json"), ("All files", "*.*")],
        )
        if not selected:
            return

        try:
            seo_map = load_seo_json_file(Path(selected))
        except Exception as exc:
            messagebox.showerror("SEO JSON error", str(exc), parent=root)
            return

        seo_holder["map"] = seo_map
        seo_text.set(f"SEO JSON: {Path(selected).name} ({len(seo_map)} entries loaded)")
        status_text.set("SEO JSON loaded. Click Preview Upload Plan to verify mapping.")

    def on_sign_in() -> None:
        sign_in_button.config(state="disabled")
        start_button.config(state="disabled")
        status_text.set("Opening browser for Google sign-in...")
        root.update_idletasks()

        try:
            youtube = authenticate_youtube(base_dir, oauth_prompt="select_account consent")
            channel_id, channel_title = fetch_authenticated_channel(youtube)
            youtube_holder["service"] = youtube
            channel_holder["id"] = channel_id
            channel_holder["title"] = channel_title
            channel_text.set(f"Active upload channel: {channel_title} ({channel_id})")
            status_text.set("Sign-in successful. Click Preview, then Start Uploads.")
            start_button.config(state="normal")
            print_info(f"Google sign-in successful. Active channel: {channel_title} ({channel_id})")
        except Exception as exc:
            youtube_holder["service"] = None
            channel_holder["id"] = ""
            channel_holder["title"] = ""
            channel_text.set("Active upload channel: not selected.")
            status_text.set("Sign-in failed. Please try again.")
            print_error(f"Authentication failed: {exc}")
            messagebox.showerror("Sign-in failed", str(exc), parent=root)
        finally:
            sign_in_button.config(state="normal")

    def on_start_uploads() -> None:
        youtube = youtube_holder.get("service")
        channel_id = channel_holder.get("id", "")
        channel_title = channel_holder.get("title", "")
        if youtube is None or not channel_id:
            messagebox.showwarning(
                "Sign-in required",
                "Please sign in and choose the upload channel first.",
                parent=root,
            )
            return

        try:
            post_times = get_schedule_times_from_ui()
        except Exception as exc:
            messagebox.showerror("Schedule settings error", str(exc), parent=root)
            return

        print_info(f"Uploads will be sent to channel: {channel_title} ({channel_id})")

        sign_in_button.config(state="disabled")
        preview_button.config(state="disabled")
        start_button.config(state="disabled")
        close_button.config(state="disabled")
        status_text.set("Uploading... watch terminal for live progress.")

        selected = list(selected_video_holder["filenames"])
        seo_map = dict(seo_holder["map"])
        start_date_value = start_date_var.get().strip()

        def worker() -> None:
            try:
                success_count, failed_count, attempted_count = run_upload_pipeline(
                    youtube=youtube,
                    base_dir=base_dir,
                    start_date_value=start_date_value,
                    post_times=post_times,
                    selected_video_filenames=selected,
                    seo_map=seo_map,
                )

                def on_success() -> None:
                    close_button.config(state="normal")
                    sign_in_button.config(state="normal")
                    preview_button.config(state="normal")
                    start_button.config(state="normal")
                    status_text.set("Upload run completed.")
                    messagebox.showinfo(
                        "Upload completed",
                        (
                            f"Done. Success: {success_count}, Failed: {failed_count}, "
                            f"Total attempted: {attempted_count}."
                        ),
                        parent=root,
                    )

                root.after(0, on_success)

            except Exception as exc:

                def on_failure() -> None:
                    close_button.config(state="normal")
                    sign_in_button.config(state="normal")
                    preview_button.config(state="normal")
                    start_button.config(state="normal")
                    status_text.set("Upload run failed. Check terminal and log file.")
                    print_error(f"Upload run failed: {exc}")
                    messagebox.showerror("Upload failed", str(exc), parent=root)

                root.after(0, on_failure)

        upload_thread = threading.Thread(target=worker, daemon=False)
        thread_holder["upload_thread"] = upload_thread
        upload_thread.start()

    def on_close() -> None:
        running_thread = thread_holder.get("upload_thread")
        if running_thread is not None and running_thread.is_alive():
            should_close = messagebox.askyesno(
                "Upload in progress",
                "Uploads are still running. Close anyway?",
                parent=root,
            )
            if not should_close:
                return
        root.destroy()

    if HAS_TK_DND:
        drop_zone.drop_target_register(DND_FILES)
        drop_zone.dnd_bind("<<Drop>>", on_drop)
    else:
        drop_zone.config(
            text=(
                "Drag and drop unavailable (install tkinterdnd2)\n"
                "Use Add Videos to browse files"
            )
        )

    posts_per_day_var.trace_add("write", update_time_entry_state)
    update_time_entry_state()
    refresh_selected_videos_text()

    add_videos_button.config(command=on_add_videos)
    clear_selection_button.config(command=on_clear_video_selection)
    load_seo_button.config(command=on_load_seo_json)
    sign_in_button.config(command=on_sign_in)
    preview_button.config(command=refresh_preview)
    start_button.config(command=on_start_uploads)
    close_button.config(command=on_close)
    root.protocol("WM_DELETE_WINDOW", on_close)

    root.mainloop()


if __name__ == "__main__":
    launch_sign_in_window()
