import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from flask import Flask, jsonify

from config_loader import load_config
from drive_helper import (
    download_drive_file,
    get_drive_service,
    list_srt_files_in_folder,
    move_file_to_folder,
    upload_file_to_drive,
)


app = Flask(__name__)
CONFIG = load_config()
DRIVE_CONFIG = CONFIG["google_drive"]
TRANSCRIPTION_CONFIG = CONFIG["transcription_app"]
ORCHESTRATOR_CONFIG = CONFIG["orchestrator"]
APP_BASE_URL = TRANSCRIPTION_CONFIG["transcription_url"].rstrip("/") + "/"


def processed_ids_path():
    configured_path = os.path.expanduser(ORCHESTRATOR_CONFIG["processed_ids_file"])
    path = Path(configured_path)
    return path if path.is_absolute() else Path(__file__).resolve().parent / path


def load_processed_ids():
    tracking_file = processed_ids_path()
    if tracking_file.exists():
        with tracking_file.open("r", encoding="utf-8") as file_handle:
            return json.load(file_handle)
    return []


def save_processed_ids(id_list):
    tracking_file = processed_ids_path()
    tracking_file.parent.mkdir(parents=True, exist_ok=True)
    with tracking_file.open("w", encoding="utf-8") as file_handle:
        json.dump(id_list, file_handle)


def build_output_file_name(input_file_name):
    input_path = Path(input_file_name)
    return f"{input_path.stem}_output.srt"


def get_input_language_from_filename(srt_file_name, default_language=None):
    """
    Read the input language from the final underscore-delimited part of an SRT
    filename, before its .srt extension.

    Examples:
        episode1_Hindi.srt -> Hindi
        clip_Telugu.srt -> Telugu

    If the filename does not follow the convention, use the configured default.
    """
    fallback_language = (
        default_language
        if default_language is not None
        else TRANSCRIPTION_CONFIG["input_language"]
    )

    try:
        input_path = Path(srt_file_name)
        if input_path.suffix.lower() != ".srt":
            raise ValueError("expected an .srt file")

        name_prefix, separator, language = input_path.stem.rpartition("_")
        language = language.strip()

        if not separator or not name_prefix.strip() or not language:
            raise ValueError("expected '<file_name>_<language>.srt'")

        return language
    except (TypeError, ValueError, OSError) as exc:
        print(
            f"Could not determine input language from {srt_file_name!r}: "
            f"{exc}. Using default: {fallback_language}"
        )
        return fallback_language


def call_transcription_app(file_path, input_language, batch_size, output_file_name):
    """
    Submit one SRT file to the SRT processing app.

    The local SRT website source shows this exact contract:
    - POST /process
    - multipart file field: srt_file_1
    - form fields: input_language, batch_size, output_file_name_1

    The output name is sent for compatibility with the currently deployed app;
    newer app versions also derive the same standardized name automatically.
    """

    form_data = {
        "input_language": input_language,
        "batch_size": str(batch_size),
        "output_file_name_1": output_file_name,
    }

    with open(file_path, "rb") as file_handle:
        files = {
            "srt_file_1": (Path(file_path).name, file_handle, "application/x-subrip"),
        }

        try:
            response = requests.post(
                urljoin(APP_BASE_URL, "process"),
                data=form_data,
                files=files,
                timeout=120,
            )
        except Exception as exc:
            print(f"Error submitting to SRT app: {exc}")
            return None

    if response.status_code != 200:
        print(f"Submission failed with status {response.status_code}: {response.text}")
        return None

    job_id_match = re.search(r'data-job-id="([a-f0-9]+)"', response.text)
    if not job_id_match:
        print("Submission succeeded but no job id was found in the HTML response.")
        return None

    job_id = job_id_match.group(1)
    print(f"Successfully submitted to SRT app: {output_file_name} (job {job_id})")
    return job_id


def wait_for_transcription(job_id, timeout_minutes=None):
    """
    Poll the SRT app until the job completes, then download the output SRT.
    """

    if timeout_minutes is None:
        timeout_minutes = 30

    poll_interval_seconds = 15
    max_attempts = (timeout_minutes * 60) // poll_interval_seconds
    attempt = 0

    print(f"Waiting for SRT job {job_id} to finish...")

    while attempt < max_attempts:
        try:
            response = requests.get(
                urljoin(APP_BASE_URL, f"status/{job_id}"),
                timeout=30,
            )

            if response.status_code != 200:
                print(f"Status check failed with {response.status_code}: {response.text}")
                time.sleep(poll_interval_seconds)
                attempt += 1
                continue

            job = response.json()
            status = job.get("status")
            message = job.get("message", "")
            current_file = job.get("current_file_name", "")
            print(f"  Status: {status} — {current_file} — {message}")

            if status == "completed":
                files = job.get("files", [])
                if not files:
                    print("Job completed but returned no file entries.")
                    return None, None

                first_file = files[0]
                download_url = first_file.get("download_url")
                output_file_name = first_file.get("output_file_name") or first_file.get("requested_output_file_name")

                if not download_url:
                    print("Job completed but no download URL was returned.")
                    return None, None

                download_response = requests.get(
                    urljoin(APP_BASE_URL, download_url.lstrip("/")),
                    timeout=60,
                )

                if download_response.status_code != 200:
                    print(f"Could not download output file: {download_response.text}")
                    return None, None

                print(f"Output downloaded successfully: {output_file_name}")
                return download_response.content, output_file_name

            if status == "failed":
                error = job.get("error", "unknown error")
                print(f"SRT processing failed: {error}")
                return None, None

            time.sleep(poll_interval_seconds)
            attempt += 1

        except Exception as exc:
            print(f"Error checking status: {exc}")
            time.sleep(poll_interval_seconds)
            attempt += 1

    print(f"Timed out waiting for SRT processing after {timeout_minutes} minutes")
    return None, None


@app.route("/run", methods=["POST", "GET"])
def run_orchestrator():
    print("SRT orchestrator started...")

    service = get_drive_service()
    srt_files = list_srt_files_in_folder(service, DRIVE_CONFIG["input_gfolder_id"])
    print(f"Found {len(srt_files)} SRT file(s) in the input folder")

    processed_ids = load_processed_ids()
    processed_this_run = []
    failed_this_run = []

    for srt_file in srt_files:
        file_id = srt_file["id"]
        file_name = srt_file["name"]

        if file_id in processed_ids:
            print(f"Skipping (already processed): {file_name}")
            continue

        print(f"Processing new SRT file: {file_name}")

        try:
            file_bytes = download_drive_file(service, file_id)
        except Exception as exc:
            print(f"Could not download {file_name} from Drive: {exc}")
            failed_this_run.append(file_name)
            continue

        output_file_name = build_output_file_name(file_name)
        input_language = get_input_language_from_filename(file_name)

        with tempfile.TemporaryDirectory() as temp_dir:
            local_file_path = Path(temp_dir) / file_name
            local_file_path.write_bytes(file_bytes)

            job_id = call_transcription_app(
                file_path=local_file_path,
                input_language=input_language,
                batch_size=TRANSCRIPTION_CONFIG["batch_size"],
                output_file_name=output_file_name,
            )

            if job_id:
                processed_file_bytes, processed_file_name = wait_for_transcription(job_id)
            else:
                processed_file_bytes, processed_file_name = None, None

        if processed_file_bytes and processed_file_name:
            upload_file_to_drive(
                service,
                DRIVE_CONFIG["output_gfolder_id"],
                processed_file_name,
                processed_file_bytes,
            )

            move_file_to_folder(
                service,
                file_id=file_id,
                new_folder_id=DRIVE_CONFIG["processed_gfolder_id"],
                old_folder_id=DRIVE_CONFIG["input_gfolder_id"],
            )

            processed_ids.append(file_id)
            save_processed_ids(processed_ids)
            processed_this_run.append(file_name)

            print(f"Done: {file_name} -> {processed_file_name}")
        else:
            failed_this_run.append(file_name)
            print(f"SRT processing failed for: {file_name}. Will retry next run.")

    return jsonify(
        {
            "status": "ok",
            "message": "SRT orchestrator run complete",
            "processed_count": len(processed_this_run),
            "failed_count": len(failed_this_run),
            "processed_files": processed_this_run,
            "failed_files": failed_this_run,
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
