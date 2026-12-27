import argparse
import os
import re
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

# ==================== USER CONFIG ====================
YT_CLIENT_ID = os.getenv("YT_CLIENT_ID", "APNA_CLIENT_ID_YAHAN_DALEIN")
YT_CLIENT_SECRET = os.getenv("YT_CLIENT_SECRET", "APNA_CLIENT_SECRET_YAHAN_DALEIN")
YT_REFRESH_TOKEN = os.getenv("YT_REFRESH_TOKEN", "APNA_REFRESH_TOKEN_YAHAN_DALEIN")

DRIVE_QUEUE_FOLDER_ID = os.getenv("DRIVE_QUEUE_FOLDER_ID", "APNA_QUEUE_FOLDER_ID_YAHAN_DALEIN")
DRIVE_UPLOADED_FOLDER_ID = os.getenv("DRIVE_UPLOADED_FOLDER_ID", "APNA_UPLOADED_FOLDER_ID_YAHAN_DALEIN")

DEFAULT_PRIVACY = "public"
DEFAULT_CATEGORY_ID = "24"
DEFAULT_MADE_FOR_KIDS = False

CHECK_INTERVAL_SECONDS = 300
TEMP_DIR = Path("tmp_upload")
# =====================================================

TOKEN_URI = "https://oauth2.googleapis.com/token"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
CHUNK_SIZE = 10 * 1024 * 1024
MAX_RETRIES = 5


def authenticate():
    if any(v.startswith("APNA_") or not v for v in [YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN]):
        raise ValueError("YT_CLIENT_ID, YT_CLIENT_SECRET aur YT_REFRESH_TOKEN set nahi hain!")

    creds = Credentials(
        token=None,
        refresh_token=YT_REFRESH_TOKEN,
        token_uri=TOKEN_URI,
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
    )
    creds.refresh(Request())

    drive_service = build("drive", "v3", credentials=creds)
    youtube_service = build("youtube", "v3", credentials=creds)
    return drive_service, youtube_service


def list_subfolders(drive_service, parent_id: str) -> List[Dict]:
    query = (
        f"'{parent_id}' in parents "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    res = drive_service.files().list(
        q=query,
        fields="files(id, name, createdTime)",
        orderBy="createdTime asc",
        pageSize=50,
    ).execute()
    return res.get("files", [])


def list_folder_files(drive_service, folder_id: str) -> List[Dict]:
    query = f"'{folder_id}' in parents and trashed = false"
    res = drive_service.files().list(
        q=query,
        fields="files(id, name, mimeType, size)",
        pageSize=50,
    ).execute()
    return res.get("files", [])


def download_drive_file(drive_service, file_id: str, dest_path: Path):
    request = drive_service.files().get_media(fileId=file_id)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=CHUNK_SIZE)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                print(f"  Downloading {dest_path.name}: {int(status.progress() * 100)}%")


def parse_info_txt(path: Path, fallback_title: str) -> Dict:
    text = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    data = {
        "title": fallback_title[:100],
        "description": "",
        "tags": [],
        "privacy": DEFAULT_PRIVACY,
        "category_id": DEFAULT_CATEGORY_ID,
        "made_for_kids": DEFAULT_MADE_FOR_KIDS,
    }
    if not text:
        return data

    lines = text.splitlines()
    current_key: Optional[str] = None
    desc_lines: List[str] = []
    key_pattern = re.compile(
        r"^(TITLE|DESCRIPTION|TAGS|PRIVACY|CATEGORY_ID|MADE_FOR_KIDS)\s*:\s*(.*)$",
        re.IGNORECASE,
    )

    for line in lines:
        m = key_pattern.match(line)
        if m:
            key = m.group(1).upper()
            val = m.group(2).strip()
            current_key = key
            if key == "TITLE" and val:
                data["title"] = val[:100]
            elif key == "DESCRIPTION":
                if val:
                    desc_lines.append(val)
            elif key == "TAGS":
                data["tags"] = [t.strip() for t in val.split(",") if t.strip()]
            elif key == "PRIVACY" and val.lower() in {"public", "unlisted", "private"}:
                data["privacy"] = val.lower()
            elif key == "CATEGORY_ID" and val.isdigit():
                data["category_id"] = val
            elif key == "MADE_FOR_KIDS":
                data["made_for_kids"] = val.lower() in {"true", "yes", "1", "haan"}
        elif current_key == "DESCRIPTION":
            desc_lines.append(line)

    data["description"] = "\n".join(desc_lines).strip()
    return data


def upload_video_resumable(youtube_service, video_path: Path, meta: Dict) -> str:
    body = {
        "snippet": {
            "title": meta["title"][:100],
            "description": meta["description"][:5000],
            "tags": meta["tags"][:30],
            "categoryId": meta["category_id"],
        },
        "status": {
            "privacyStatus": meta["privacy"],
            "selfDeclaredMadeForKids": meta["made_for_kids"],
        },
    }
    media = MediaFileUpload(str(video_path), chunksize=CHUNK_SIZE, resumable=True)
    request = youtube_service.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                print(f"  Uploading to YouTube: {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in {500, 502, 503, 504} and retries < MAX_RETRIES:
                retries += 1
                time.sleep(2 ** retries)
            else:
                raise
        except Exception:
            if retries < MAX_RETRIES:
                retries += 1
                time.sleep(2 ** retries)
            else:
                raise

    video_id = response["id"]
    print(f"  Uploaded! Video ID: {video_id} | Privacy: {response.get('status', {}).get('privacyStatus')}")
    print(f"  URL: https://youtu.be/{video_id}")
    return video_id


def set_thumbnail(youtube_service, video_id: str, thumb_path: Path):
    if thumb_path.stat().st_size > 2 * 1024 * 1024:
        print(f"  WARNING: Thumbnail 2 MB se bada hai ({thumb_path.name}), skip.")
        return
    try:
        youtube_service.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(str(thumb_path)),
        ).execute()
        print(f"  Thumbnail set: {thumb_path.name}")
    except HttpError as e:
        print(f"  WARNING: Thumbnail set nahi hua ({e}).")


def move_folder(drive_service, folder_id: str, old_parent_id: str, new_parent_id: str):
    drive_service.files().update(
        fileId=folder_id,
        addParents=new_parent_id,
        removeParents=old_parent_id,
        fields="id, parents",
    ).execute()
    print("  Folder moved to 'YouTube_Uploaded'.")


def pick_files(files: List[Dict]) -> Tuple[Optional[Dict], Optional[Dict], Optional[Dict]]:
    video_file = None
    thumb_file = None
    info_file = None
    for f in files:
        name_lower = f["name"].lower()
        ext = Path(name_lower).suffix
        if ext in VIDEO_EXTS and video_file is None:
            video_file = f
        elif ext in IMAGE_EXTS and thumb_file is None:
            thumb_file = f
        elif ext == ".txt" and ("info" in name_lower or info_file is None):
            info_file = f
    return video_file, thumb_file, info_file


def process_queue(drive_service, youtube_service):
    subfolders = list_subfolders(drive_service, DRIVE_QUEUE_FOLDER_ID)
    if not subfolders:
        print("Queue khaali hai — koi naya folder nahi mila.")
        return

    print(f"{len(subfolders)} folder(s) mile hain queue mein.")
    for folder in subfolders:
        folder_id = folder["id"]
        folder_name = folder["name"]
        print(f"\n=== Processing: {folder_name} ===")

        files = list_folder_files(drive_service, folder_id)
        video_file, thumb_file, info_file = pick_files(files)
        if not video_file:
            print("  Video file nahi mili, skip.")
            continue

        job_dir = TEMP_DIR / folder_id
        try:
            video_path = job_dir / video_file["name"]
            download_drive_file(drive_service, video_file["id"], video_path)

            thumb_path = None
            if thumb_file:
                thumb_path = job_dir / thumb_file["name"]
                download_drive_file(drive_service, thumb_file["id"], thumb_path)

            info_path = job_dir / "info.txt"
            if info_file:
                download_drive_file(drive_service, info_file["id"], info_path)

            meta = parse_info_txt(info_path, fallback_title=folder_name)
            video_id = upload_video_resumable(youtube_service, video_path, meta)
            if thumb_path:
                set_thumbnail(youtube_service, video_id, thumb_path)
            move_folder(drive_service, folder_id, DRIVE_QUEUE_FOLDER_ID, DRIVE_UPLOADED_FOLDER_ID)
        except Exception as e:
            print(f"  ERROR processing '{folder_name}': {e}")
        finally:
            if job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()

    if "APNA_" in DRIVE_QUEUE_FOLDER_ID or "APNA_" in DRIVE_UPLOADED_FOLDER_ID:
        print("Pehle DRIVE_QUEUE_FOLDER_ID aur DRIVE_UPLOADED_FOLDER_ID set karein!")
        return

    drive_service, youtube_service = authenticate()
    print("Google Drive & YouTube connected (headless mode)!")

    if args.watch:
        while True:
            try:
                process_queue(drive_service, youtube_service)
            except Exception as e:
                print(f"Loop error: {e}")
            time.sleep(CHECK_INTERVAL_SECONDS)
    else:
        process_queue(drive_service, youtube_service)


if __name__ == "__main__":
    main()
