import json
import math
import os
import shutil
import time
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from app.config import (
    CLIP_TTL_MINUTES,
    DOWNLOADS_DIR,
    OUTPUT_HEIGHT,
    OUTPUT_WIDTH,
    STORAGE_DIR,
    TRANSCRIPTS_DIR,
)
from app.db.sqlite import db_session
from app.schemas import ClipUpdate
from app.services.cleanup import active_clip_render_guard, is_clip_rendering
from app.services.downloader import download_video_sections
from app.services.exporter import render_clip_one_pass
from app.services.subtitles import PRESETS, generate_ass_subtitles

router = APIRouter()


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


def _clip_expiry_info(cr, job_row) -> tuple[bool, float | None, int]:
    now = time.time()
    rendering_now = is_clip_rendering(cr["id"])
    file_exists = bool(cr["file_path"] and os.path.exists(cr["file_path"]))
    expires_at = job_row["expires_at"] if (job_row and "expires_at" in job_row.keys()) else None
    db_expired = bool(job_row["expired"]) if (job_row and "expired" in job_row.keys()) else False

    time_expired = expires_at is not None and now >= float(expires_at) and not rendering_now
    expired = db_expired or time_expired or (not rendering_now and not file_exists)

    if expired:
        remaining_minutes = 0
    elif expires_at is not None:
        remaining_minutes = max(0, math.ceil((float(expires_at) - now) / 60.0))
    else:
        remaining_minutes = CLIP_TTL_MINUTES

    return expired, expires_at, remaining_minutes


@router.get("/clips/{clip_id}")
def get_clip(clip_id: str):
    with db_session() as conn:
        cr = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if not cr:
            raise HTTPException(status_code=404, detail="Clip not found")
        job_row = conn.execute(
            "SELECT expires_at, expired FROM jobs WHERE id=?", (cr["job_id"],)
        ).fetchone()

    expired, expires_at, remaining_minutes = _clip_expiry_info(cr, job_row)

    return {
        "id": cr["id"],
        "job_id": cr["job_id"],
        "title": cr["title"],
        "start_time": cr["start_time"],
        "end_time": cr["end_time"],
        "file_path": cr["file_path"],
        "video_url": "" if expired else _build_video_url(cr["file_path"]),
        "score": cr["score"],
        "caption_style": cr["caption_style"],
        "expired": expired,
        "expires_at": expires_at,
        "remaining_minutes": remaining_minutes,
        "ttl_minutes": CLIP_TTL_MINUTES,
        "subtitles": json.loads(cr["subtitles_json"]) if cr["subtitles_json"] else [],
    }


@router.get("/clips/{clip_id}/download")
def download_clip(clip_id: str):
    with db_session() as conn:
        cr = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if not cr:
            raise HTTPException(status_code=404, detail="Clip not found")
        job_row = conn.execute(
            "SELECT expires_at, expired FROM jobs WHERE id=?", (cr["job_id"],)
        ).fetchone()

    expired, _, _ = _clip_expiry_info(cr, job_row)
    if expired or not cr["file_path"] or not os.path.exists(cr["file_path"]):
        raise HTTPException(status_code=410, detail="Clip expired")

    return FileResponse(
        cr["file_path"],
        media_type="video/mp4",
        filename=f"{clip_id}.mp4",
        content_disposition_type="attachment",
    )


@router.patch("/clips/{clip_id}")
def update_clip(clip_id: str, payload: ClipUpdate):
    with db_session() as conn:
        cr = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if not cr:
            raise HTTPException(status_code=404, detail="Clip not found")

        job_id = cr["job_id"]
        job_row = conn.execute(
            "SELECT url, expires_at, expired FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="Parent job not found")

        expired, _, _ = _clip_expiry_info(cr, job_row)
        if expired:
            raise HTTPException(status_code=410, detail="Clip expired")

        job_url = job_row["url"]
        title = payload.title if payload.title is not None else cr["title"]
        caption_style = payload.caption_style if payload.caption_style is not None else cr["caption_style"]
        start_time = float(payload.start_time) if payload.start_time is not None else float(cr["start_time"])
        end_time = float(payload.end_time) if payload.end_time is not None else float(cr["end_time"])
        subtitles_json = cr["subtitles_json"]

        if caption_style not in PRESETS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported caption_style. Choose from: {', '.join(PRESETS.keys())}",
            )
        if end_time <= start_time:
            raise HTTPException(status_code=400, detail="end_time must be greater than start_time")
        if (end_time - start_time) > 180:
            raise HTTPException(status_code=400, detail="Clip duration cannot exceed 180 seconds")

        trim_changed = (
            (payload.start_time is not None and float(payload.start_time) != float(cr["start_time"]))
            or (payload.end_time is not None and float(payload.end_time) != float(cr["end_time"]))
        )
        re_render = trim_changed
        if payload.caption_style is not None and payload.caption_style != cr["caption_style"]:
            re_render = True
        if payload.subtitles is not None:
            subtitles_json = json.dumps([s.model_dump() for s in payload.subtitles])
            re_render = True
        elif trim_changed:
            # Re-slice word timestamps from full transcript (timestamps are relative to full video)
            transcript_path = TRANSCRIPTS_DIR / f"{job_id}.json"
            if transcript_path.exists():
                full_words = json.loads(transcript_path.read_text(encoding="utf-8")).get("words", [])
            else:
                full_words = json.loads(subtitles_json) if subtitles_json else []
            sliced_words = [w for w in full_words if w["end"] > start_time and w["start"] < end_time]
            subtitles_json = json.dumps(sliced_words)

    if not re_render:
        with db_session() as conn:
            conn.execute("UPDATE clips SET title=? WHERE id=?", (title, clip_id))
        return get_clip(clip_id)

    # Protect clip and job from background cleanup while re-downloading & re-rendering
    with active_clip_render_guard(clip_id, job_id):
        job_dir = Path(cr["file_path"]).parent
        job_dir.mkdir(parents=True, exist_ok=True)
        ass_path = str(job_dir / f"subs_{clip_id}.ass")
        final_path = cr["file_path"]
        temp_section_path = None

        try:
            downloaded = download_video_sections(
                job_url,
                job_id,
                [(start_time, end_time)],
                prefix=f"edit_{clip_id}",
            )
            temp_section_path = downloaded[0]

            words = json.loads(subtitles_json) if subtitles_json else []
            clipped_words = [w for w in words if w["end"] > start_time and w["start"] < end_time]
            generate_ass_subtitles(
                clipped_words,
                start_time,
                ass_path,
                caption_style,
                width=OUTPUT_WIDTH,
                height=OUTPUT_HEIGHT,
            )

            render_clip_one_pass(
                video_path=temp_section_path,
                ass_path=ass_path,
                output_path=final_path,
                width=OUTPUT_WIDTH,
                height=OUTPUT_HEIGHT,
            )

            with db_session() as conn:
                conn.execute(
                    """
                    UPDATE clips SET title=?, caption_style=?, start_time=?, end_time=?, subtitles_json=? WHERE id=?
                    """,
                    (title, caption_style, start_time, end_time, subtitles_json, clip_id),
                )
        finally:
            for temp_path in (ass_path, temp_section_path):
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
            dl_dir = DOWNLOADS_DIR / job_id
            if dl_dir.exists() and not any(dl_dir.iterdir()):
                shutil.rmtree(dl_dir, ignore_errors=True)

    return get_clip(clip_id)
