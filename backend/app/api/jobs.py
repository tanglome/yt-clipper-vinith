import json
import math
import os
import shutil
import time
import uuid
from collections import deque
from pathlib import Path
from fastapi import APIRouter, HTTPException, Query
from app.config import CLIP_TTL_MINUTES, CLIPS_DIR, DOWNLOADS_DIR, STORAGE_DIR, TRANSCRIPTS_DIR
from app.db.sqlite import db_session
from app.pipeline import enqueue_job
from app.schemas import JobCreate
from app.services.cleanup import is_clip_rendering, is_job_protected
from app.services.downloader import VideoValidationError, check_video_duration
from app.utils.logger import get_logger

router = APIRouter()
logger = get_logger("jobs")


def _build_video_url(file_path: str) -> str:
    if not file_path:
        return ""
    fp = Path(file_path)
    if not fp.exists():
        return ""
    try:
        rel = fp.resolve().relative_to(STORAGE_DIR.resolve())
        base = "/storage/" + rel.as_posix()
        return f"{base}?v={int(fp.stat().st_mtime)}"
    except Exception:
        return ""


@router.get("/jobs")
def list_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, url, status, progress, status_detail, failed_stage, error, expires_at, expired, created_at
            FROM jobs
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()

    return {
        "jobs": [dict(r) for r in rows],
        "limit": limit,
        "offset": offset,
    }


@router.post("/jobs")
def create_job(payload: JobCreate):
    try:
        check_video_duration(payload.url)
    except VideoValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.warning(f"Pre-check metadata skipped due to transient error for {payload.url}: {exc}")

    job_id = str(uuid.uuid4())[:8]
    with db_session() as conn:
        conn.execute(
            "INSERT INTO jobs (id, url, status, progress, status_detail) VALUES (?, ?, 'pending', 0, 'Queued for processing...')",
            (job_id, payload.url),
        )

    enqueue_job(job_id)
    return {
        "id": job_id,
        "url": payload.url,
        "status": "pending",
        "progress": 0,
        "status_detail": "Queued for processing...",
        "failed_stage": None,
        "error": None,
        "expired": False,
        "expires_at": None,
        "remaining_minutes": None,
        "ttl_minutes": CLIP_TTL_MINUTES,
        "clips": [],
    }


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    with db_session() as conn:
        job_row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="Job not found")

        clip_rows = conn.execute("SELECT * FROM clips WHERE job_id=?", (job_id,)).fetchall()

    now = time.time()
    status = job_row["status"]
    expires_at = job_row["expires_at"] if "expires_at" in job_row.keys() else None
    db_expired = bool(job_row["expired"]) if "expired" in job_row.keys() else False
    protected = is_job_protected(job_id, status)

    time_expired = (
        status == "completed"
        and expires_at is not None
        and now >= float(expires_at)
        and not protected
    )
    job_expired = db_expired or time_expired

    clips = []
    any_missing_clip_file = False
    for cr in clip_rows:
        rendering_now = is_clip_rendering(cr["id"])
        file_exists = bool(cr["file_path"] and os.path.exists(cr["file_path"]))
        clip_expired = job_expired or (status == "completed" and not rendering_now and not file_exists)
        if clip_expired and not rendering_now:
            any_missing_clip_file = True

        clips.append({
            "id": cr["id"],
            "job_id": cr["job_id"],
            "title": cr["title"],
            "start_time": cr["start_time"],
            "end_time": cr["end_time"],
            "file_path": cr["file_path"],
            "video_url": "" if clip_expired else _build_video_url(cr["file_path"]),
            "score": cr["score"],
            "caption_style": cr["caption_style"],
            "expired": clip_expired,
            "subtitles": json.loads(cr["subtitles_json"]) if cr["subtitles_json"] else [],
        })

    if status == "completed" and clip_rows and any_missing_clip_file and not protected:
        job_expired = True

    remaining_minutes = None
    if status == "completed":
        if job_expired:
            remaining_minutes = 0
        elif expires_at is not None:
            remaining_minutes = max(0, math.ceil((float(expires_at) - now) / 60.0))
        else:
            remaining_minutes = CLIP_TTL_MINUTES

    return {
        "id": job_row["id"],
        "url": job_row["url"],
        "status": status,
        "progress": job_row["progress"],
        "status_detail": job_row["status_detail"] if "status_detail" in job_row.keys() else None,
        "failed_stage": job_row["failed_stage"],
        "error": job_row["error"],
        "expired": job_expired,
        "expires_at": expires_at,
        "remaining_minutes": remaining_minutes,
        "ttl_minutes": CLIP_TTL_MINUTES,
        "clips": clips,
    }


@router.delete("/jobs/{job_id}")
def delete_job(job_id: str):
    with db_session() as conn:
        job_row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="Job not found")
        if is_job_protected(job_id, job_row["status"]):
            raise HTTPException(status_code=409, detail="Cannot delete a job that is currently processing")

        conn.execute("DELETE FROM clips WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    for folder in (DOWNLOADS_DIR / job_id, CLIPS_DIR / job_id):
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
    transcript_file = TRANSCRIPTS_DIR / f"{job_id}.json"
    if transcript_file.exists():
        try:
            transcript_file.unlink()
        except OSError:
            pass

    return {"deleted": True, "id": job_id}


@router.get("/jobs/{job_id}/logs")
def get_job_logs(job_id: str):
    log_file = STORAGE_DIR / "logs" / "app.log"
    if not log_file.exists():
        return {"job_id": job_id, "logs": []}

    matching_logs = deque(maxlen=200)
    with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if f"job={job_id}" in line or "job=-" in line:
                matching_logs.append(line.strip())

    return {"job_id": job_id, "logs": list(matching_logs)}
