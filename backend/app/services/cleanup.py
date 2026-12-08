import datetime
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from app.config import (
    CLEANUP_INTERVAL_SECONDS,
    CLIP_TTL_MINUTES,
    CLIPS_DIR,
    DOWNLOADS_DIR,
    TRANSCRIPTS_DIR,
)
from app.db.sqlite import db_session
from app.utils.logger import get_logger

logger = get_logger("cleanup")

_lock = threading.Lock()
_active_job_counts: dict[str, int] = {}
_active_clips: set[str] = set()
_stop_event = threading.Event()
_scheduler_thread: threading.Thread | None = None


def mark_job_active(job_id: str):
    with _lock:
        _active_job_counts[job_id] = _active_job_counts.get(job_id, 0) + 1


def unmark_job_active(job_id: str):
    with _lock:
        count = _active_job_counts.get(job_id, 0) - 1
        if count <= 0:
            _active_job_counts.pop(job_id, None)
        else:
            _active_job_counts[job_id] = count


@contextmanager
def active_job_guard(job_id: str):
    """Prevent cleanup from touching any files for a job while it runs or re-renders."""
    mark_job_active(job_id)
    try:
        yield
    finally:
        unmark_job_active(job_id)


@contextmanager
def active_clip_render_guard(clip_id: str, job_id: str):
    """Protect a clip and its parent job from cleanup during re-rendering."""
    with _lock:
        _active_clips.add(clip_id)
        _active_job_counts[job_id] = _active_job_counts.get(job_id, 0) + 1
    try:
        yield
    finally:
        with _lock:
            _active_clips.discard(clip_id)
        unmark_job_active(job_id)


def is_job_protected(job_id: str, db_status: str | None = None) -> bool:
    with _lock:
        if job_id in _active_job_counts:
            return True
    if db_status is not None and db_status not in ("completed", "failed"):
        return True
    return False


def is_clip_rendering(clip_id: str) -> bool:
    with _lock:
        return clip_id in _active_clips


def _parse_created_at_ts(created_at_val) -> float | None:
    if not created_at_val:
        return None
    if isinstance(created_at_val, (int, float)):
        return float(created_at_val)
    try:
        dt = datetime.datetime.strptime(str(created_at_val), "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    except Exception:
        try:
            return datetime.datetime.fromisoformat(str(created_at_val)).timestamp()
        except Exception:
            return None


def cleanup_job_downloads(job_id: str):
    """Delete source audio and temporary downloaded sections for a job."""
    if is_job_protected(job_id):
        return
    dl_dir = DOWNLOADS_DIR / job_id
    if dl_dir.exists():
        shutil.rmtree(dl_dir, ignore_errors=True)


def run_cleanup(ttl_minutes: float | None = None) -> dict:
    """Clean up expired clips/transcripts and stale download temp folders safely."""
    ttl_mins = float(ttl_minutes if ttl_minutes is not None else CLIP_TTL_MINUTES)
    ttl_secs = ttl_mins * 60.0
    now = time.time()

    removed_clips = 0
    removed_downloads = 0
    expired_jobs = 0

    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, status, expires_at, expired, created_at FROM jobs"
        ).fetchall()

    known_job_ids = set()

    for row in rows:
        job_id = row["id"]
        status = row["status"]
        known_job_ids.add(job_id)

        # Never delete files of an active job or a clip being re-rendered
        if is_job_protected(job_id, status):
            continue

        # Source audio & sections are not needed once processing finishes or fails
        dl_dir = DOWNLOADS_DIR / job_id
        if dl_dir.exists():
            shutil.rmtree(dl_dir, ignore_errors=True)
            removed_downloads += 1

        if status == "completed":
            expires_at = row["expires_at"]
            if expires_at is None:
                created_ts = _parse_created_at_ts(row["created_at"])
                expires_at = (created_ts + ttl_secs) if created_ts is not None else (now + ttl_secs)

            already_expired = bool(row["expired"])
            if not already_expired and now >= float(expires_at):
                clip_dir = CLIPS_DIR / job_id
                if clip_dir.exists():
                    shutil.rmtree(clip_dir, ignore_errors=True)
                    removed_clips += 1

                transcript_file = TRANSCRIPTS_DIR / f"{job_id}.json"
                if transcript_file.exists():
                    try:
                        transcript_file.unlink()
                    except OSError:
                        pass

                with db_session() as conn:
                    # Re-check protection before marking expired
                    if not is_job_protected(job_id):
                        conn.execute(
                            """
                            UPDATE jobs
                            SET expired=1, status_detail='Clips expired after retention period'
                            WHERE id=?
                            """,
                            (job_id,),
                        )
                        expired_jobs += 1

        elif status == "failed":
            created_ts = _parse_created_at_ts(row["created_at"])
            if created_ts is not None and (now - created_ts) >= ttl_secs:
                clip_dir = CLIPS_DIR / job_id
                if clip_dir.exists():
                    shutil.rmtree(clip_dir, ignore_errors=True)
                    removed_clips += 1
                transcript_file = TRANSCRIPTS_DIR / f"{job_id}.json"
                if transcript_file.exists():
                    try:
                        transcript_file.unlink()
                    except OSError:
                        pass

    # Sweep any orphaned folders/files without a DB record if older than TTL
    for base_dir in (DOWNLOADS_DIR, CLIPS_DIR):
        if not base_dir.exists():
            continue
        for entry in base_dir.iterdir():
            if not entry.is_dir():
                continue
            jid = entry.name
            if jid in known_job_ids or is_job_protected(jid):
                continue
            try:
                if (now - entry.stat().st_mtime) >= ttl_secs:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    if TRANSCRIPTS_DIR.exists():
        for entry in TRANSCRIPTS_DIR.glob("*.json"):
            jid = entry.stem
            if jid in known_job_ids or is_job_protected(jid):
                continue
            try:
                if (now - entry.stat().st_mtime) >= ttl_secs:
                    entry.unlink()
            except OSError:
                pass

    if removed_clips or removed_downloads or expired_jobs:
        logger.info(
            f"Cleanup finished: expired_jobs={expired_jobs}, "
            f"removed_clip_dirs={removed_clips}, removed_download_dirs={removed_downloads}"
        )

    return {
        "expired_jobs": expired_jobs,
        "removed_clip_dirs": removed_clips,
        "removed_download_dirs": removed_downloads,
    }


def _cleanup_loop():
    while not _stop_event.wait(CLEANUP_INTERVAL_SECONDS):
        try:
            run_cleanup()
        except Exception as exc:
            logger.exception(f"Periodic storage cleanup failed: {exc}")


def start_cleanup_scheduler():
    """Run startup cleanup and launch periodic background cleanup every 10 minutes."""
    global _scheduler_thread
    try:
        run_cleanup()
    except Exception as exc:
        logger.exception(f"Initial startup cleanup failed: {exc}")

    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return

    _stop_event.clear()
    _scheduler_thread = threading.Thread(
        target=_cleanup_loop,
        name="ytc-cleanup",
        daemon=True,
    )
    _scheduler_thread.start()
    logger.info(
        f"Storage cleanup scheduler started (interval={CLEANUP_INTERVAL_SECONDS}s, ttl={CLIP_TTL_MINUTES}m)"
    )


def stop_cleanup_scheduler():
    _stop_event.set()
