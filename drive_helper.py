import os
from io import BytesIO

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaInMemoryUpload

from config_loader import load_config


CONFIG = load_config()
DRIVE_CONFIG = CONFIG["google_drive"]

# ── 1. Connect to Google Drive ──────────────────────────────────────────────

def get_drive_service():
    """
    Log in to Google Drive using the service account key.
    Works both locally (reads from a file on disk) and on Cloud Run
    (reads from the mounted secret at /secrets).
    """

    scopes = ["https://www.googleapis.com/auth/drive"]
    cloud_run_key_path = "/secrets/drive_automation_secret_key"
    local_key_file = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "hot-folder-transcription-c5a0d168400d.json",
    )

    if os.path.exists(cloud_run_key_path):
        key_path = cloud_run_key_path
        print(f"DEBUG: Using Cloud Run secret path: {key_path}")
    else:
        key_path = local_key_file
        print(f"DEBUG: Using local key file: {key_path}")

    # Load the credentials from whichever key_path was selected
    credentials = service_account.Credentials.from_service_account_file(
        key_path,
        scopes=scopes
    )

    # Build and return the Drive service object
    service = build("drive", "v3", credentials=credentials)
    return service


# ── 2. List SRT Files in a Folder ───────────────────────────────────────────

def list_srt_files_in_folder(service, folder_id):
    """
    Look inside a Drive folder and return SRT files only.
    """

    query = f"'{folder_id}' in parents and trashed = false"
    results = service.files().list(
        q=query,
        fields="files(id, name, mimeType)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True
    ).execute()

    files = results.get("files", [])
    return [
        file
        for file in files
        if file.get("name", "").lower().endswith(".srt")
    ]


# ── 3. Download a File from Drive ───────────────────────────────────────────

def download_drive_file(service, file_id):
    """
    Download a Drive file and return its bytes.
    """

    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buffer = BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)

    done = False
    while not done:
        _, done = downloader.next_chunk()

    return buffer.getvalue()


# ── 4. Upload a File to Drive ───────────────────────────────────────────────

def upload_file_to_drive(service, folder_id, file_name, file_bytes, mimetype="application/x-subrip"):
    """
    Upload file bytes directly to a Drive folder.
    """

    file_metadata = {
        "name": file_name,
        "parents": [folder_id]
    }

    media = MediaInMemoryUpload(
        file_bytes,
        mimetype=mimetype
    )

    uploaded_file = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id",
        supportsAllDrives=True
    ).execute()

    print(f"Uploaded: {file_name} (Drive ID: {uploaded_file.get('id')})")


# ── 5. Move a File to Another Folder ────────────────────────────────────────

def move_file_to_folder(service, file_id, new_folder_id, old_folder_id):
    """
    Move a file from one Drive folder to another.
    Google Drive doesn't have a true 'move' — instead we add the new
    parent folder and remove the old one.

    Parameters:
        service       : the Drive service object
        file_id       : the ID of the file to move
        new_folder_id : the folder to move it INTO
        old_folder_id : the folder to move it OUT OF
    """

    updated_file = service.files().update(
        fileId=file_id,
        addParents=new_folder_id,
        removeParents=old_folder_id,
        fields="id, parents",
        supportsAllDrives=True   # needed since processed_videos may live in a Shared Drive context
    ).execute()

    print(f"Moved file {file_id} to processed_videos folder.")
    return updated_file
