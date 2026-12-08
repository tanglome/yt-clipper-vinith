import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from app.config import (
    CLIP_TTL_MINUTES,
    CLIPS_DIR,
    DOWNLOADS_DIR,
    MAX_CLIP_DURATION,
    MAX_CONCURRENT_JOBS,
    MIN_CLIP_DURATION,
    OUTPUT_HEIGHT,
    OUTPUT_WIDTH,
    TRANSCRIPTS_DIR,
)
from app.db.sqlite import db_session
from app.services.audio_energy import analyze_audio_energy
from app.services.cleanup import active_job_guard
from app.services.downloader import download_audio, download_video_sections
from app.services.exporter import render_clip_one_pass
from app.services.highlights import find_highlights
from app.services.scenes import detect_scenes
from app.services.subtitles import generate_ass_subtitles
from app.services.transcriber import transcribe_audio
from app.utils.logger import get_logger, job_id_var

logger = get_logger(__name__)
_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_JOBS, thread_name_prefix="ytc-worker")


def enqueue_job(job_id: str):
    """Submit a clipping job to the bounded background worker pool."""
    return _executor.submit(run_pipeline, job_id)


def mark_stale_jobs_failed():
    """Mark any unfinished jobs from a previous server run as failed on startup."""
    with db_session() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status='failed',
                failed_stage=COALESCE(failed_stage, status),
                status_detail='Interrupted by server restart',
                error='Server restarted while job was in progress. Please submit the URL again.'
            WHERE status NOT IN ('completed', 'failed')
            """
        )


def _cleanup_temp_files(*paths: str):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def _cleanup_job_downloads(job_id: str):
    dl_dir = DOWNLOADS_DIR / job_id
    if dl_dir.exists():
        shutil.rmtree(dl_dir, ignore_errors=True)


def run_pipeline(job_id: str):
    token = None
    try:
        token = job_id_var.set(job_id)
    except Exception:
        pass

    def update_status(
        status: str,
        progress: int,
        status_detail: str = None,
        failed_stage: str = None,
        error: str = None,
        expires_at: float = None,
        expired: int = None,
    ):
        with db_session() as c:
            c.execute(
                """
                UPDATE jobs
                SET status=?, progress=?, status_detail=?, failed_stage=?, error=?,
                    expires_at=COALESCE(?, expires_at),
                    expired=COALESCE(?, expired)
                WHERE id=?
                """,
                (status, progress, status_detail, failed_stage, error, expires_at, expired, job_id),
            )

    try:
        with active_job_guard(job_id):
            with db_session() as conn:
                row = conn.execute("SELECT url FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not row:
                    return
                url = row["url"]

            audio_res = None
            transcript = None
            audio_energy = None
            scenes = None
            highlights = None

            # 1. Audio-first download (5% -> 25%)
            stage_start = time.time()
            logger.info("Starting stage: download (audio-only)")
            update_status("download", 5, "Downloading audio for AI analysis...")
            try:
                def on_audio_progress(frac: float, detail: str):
                    pct = 5 + int(min(1.0, max(0.0, frac)) * 20)
                    update_status("download", pct, detail)

                audio_res = download_audio(url, job_id, progress_cb=on_audio_progress)
                logger.info(f"Finished stage: download (audio-only) in {time.time() - stage_start:.2f}s")
            except Exception as stage_err:
                logger.exception(f"Exception in stage download: {stage_err}")
                update_status("failed", 5, "Audio download failed", failed_stage="download", error=str(stage_err))
                return

            # 2. Transcribe audio (28% -> 55%)
            stage_start = time.time()
            logger.info("Starting stage: transcribe")
            update_status("transcribe", 28, "Starting AI speech transcription...")
            try:
                def on_transcribe_progress(frac: float, detail: str):
                    pct = 28 + int(min(1.0, max(0.0, frac)) * 27)
                    update_status("transcribe", pct, detail)

                transcript = transcribe_audio(audio_res["audio_path"], progress_cb=on_transcribe_progress)
                TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
                (TRANSCRIPTS_DIR / f"{job_id}.json").write_text(
                    json.dumps(transcript), encoding="utf-8"
                )
                logger.info(f"Finished stage: transcribe in {time.time() - stage_start:.2f}s")
            except Exception as stage_err:
                logger.exception(f"Exception in stage transcribe: {stage_err}")
                update_status("failed", 28, "Transcription failed", failed_stage="transcribe", error=str(stage_err))
                return

            # 3. Audio energy, scenes & highlight selection (57% -> 62%)
            for stage_name, target_progress, detail_msg in (
                ("audio_energy", 57, "Analyzing audio & pacing..."),
                ("scenes", 59, "Checking timing boundaries..."),
                ("highlights", 62, "Selecting top highlight moments..."),
            ):
                stage_start = time.time()
                logger.info(f"Starting stage: {stage_name}")
                update_status(stage_name, target_progress, detail_msg)
                try:
                    if stage_name == "audio_energy":
                        audio_energy = analyze_audio_energy(audio_res["audio_path"])
                    elif stage_name == "scenes":
                        scenes = detect_scenes(audio_res["audio_path"])
                    elif stage_name == "highlights":
                        highlights = find_highlights(
                            transcript,
                            audio_res["heatmap"],
                            audio_energy,
                            scenes,
                            max_duration=MAX_CLIP_DURATION,
                            min_duration=MIN_CLIP_DURATION,
                        )
                    logger.info(f"Finished stage: {stage_name} in {time.time() - stage_start:.2f}s")
                except Exception as stage_err:
                    logger.exception(f"Exception in stage {stage_name}: {stage_err}")
                    update_status(
                        "failed",
                        target_progress,
                        f"Failed at {stage_name}",
                        failed_stage=stage_name,
                        error=str(stage_err),
                    )
                    return

            # Source audio is no longer needed once transcription & analysis finish
            _cleanup_temp_files(audio_res["audio_path"])

            # 4. Section download at up to 1080p for chosen highlight ranges (64% -> 78%)
            ranges = [(float(h["start"]), float(h["end"])) for h in highlights]
            stage_start = time.time()
            logger.info(f"Starting stage: section_download for {len(ranges)} ranges")
            update_status("section_download", 64, f"Downloading {len(ranges)} HD clip section(s)...")
            try:
                def on_section_progress(frac: float, detail: str):
                    pct = 64 + int(min(1.0, max(0.0, frac)) * 14)
                    update_status("section_download", pct, detail)

                section_paths = download_video_sections(
                    url, job_id, ranges, progress_cb=on_section_progress, prefix="section"
                )
                logger.info(f"Finished stage: section_download in {time.time() - stage_start:.2f}s")
            except Exception as stage_err:
                logger.exception(f"Exception in stage section_download: {stage_err}")
                update_status(
                    "failed",
                    64,
                    "Failed downloading HD clip sections",
                    failed_stage="section_download",
                    error=str(stage_err),
                )
                return

            # 5. One-pass render per clip (crop 9:16 + lanczos scale + ASS burn) (80% -> 98%)
            job_clips_dir = CLIPS_DIR / job_id
            job_clips_dir.mkdir(parents=True, exist_ok=True)
            processed_clips_data = []
            total_clips = max(1, len(highlights))
            words = transcript.get("words", [])

            for idx, h in enumerate(highlights):
                clip_id = f"{job_id}_clip_{idx + 1}"
                start = float(h["start"])
                end = float(h["end"])
                title = h["title"]
                score = h["score"]
                section_path = section_paths[idx]

                final_path = str(job_clips_dir / f"clip_{idx + 1}.mp4")
                ass_path = str(job_clips_dir / f"subs_{idx + 1}.ass")

                base_pct = 80 + int((idx / total_clips) * 18)
                span = max(3, int(18 / total_clips))

                current_stage = "subtitles"
                try:
                    update_status(
                        "subtitles",
                        min(98, base_pct),
                        f"Creating captions for clip {idx + 1} of {total_clips}...",
                    )
                    clip_words = [w for w in words if w["end"] > start and w["start"] < end]
                    generate_ass_subtitles(
                        clip_words,
                        start,
                        ass_path,
                        width=OUTPUT_WIDTH,
                        height=OUTPUT_HEIGHT,
                    )

                    current_stage = "export"
                    update_status(
                        "export",
                        min(98, base_pct + span // 2),
                        f"Rendering clip {idx + 1} of {total_clips} ({OUTPUT_WIDTH}x{OUTPUT_HEIGHT})...",
                    )
                    render_clip_one_pass(
                        video_path=section_path,
                        ass_path=ass_path,
                        output_path=final_path,
                        width=OUTPUT_WIDTH,
                        height=OUTPUT_HEIGHT,
                    )

                    processed_clips_data.append({
                        "id": clip_id,
                        "job_id": job_id,
                        "title": title,
                        "start_time": start,
                        "end_time": end,
                        "file_path": final_path,
                        "score": score,
                        "subtitles_json": json.dumps(clip_words),
                        "caption_style": "default",
                    })
                except Exception as clip_err:
                    logger.exception(f"Exception in stage {current_stage} for clip {idx + 1}: {clip_err}")
                    update_status(
                        "failed",
                        min(98, base_pct),
                        f"Failed while rendering clip {idx + 1}",
                        failed_stage=current_stage,
                        error=str(clip_err),
                    )
                    return
                finally:
                    # Delete temporary ASS and downloaded section file once rendered
                    _cleanup_temp_files(ass_path, section_path)

            with db_session() as c_conn:
                for pclip in processed_clips_data:
                    c_conn.execute(
                        """
                        INSERT OR REPLACE INTO clips
                        (id, job_id, title, start_time, end_time, file_path, score, subtitles_json, caption_style)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pclip["id"],
                            pclip["job_id"],
                            pclip["title"],
                            pclip["start_time"],
                            pclip["end_time"],
                            pclip["file_path"],
                            pclip["score"],
                            pclip["subtitles_json"],
                            pclip["caption_style"],
                        ),
                    )

            clip_count = len(processed_clips_data)
            expires_at = time.time() + (CLIP_TTL_MINUTES * 60.0)
            update_status(
                "completed",
                100,
                f"Done! {clip_count} HD vertical clip{'s' if clip_count != 1 else ''} ready.",
                expires_at=expires_at,
                expired=0,
            )
            logger.info(
                f"Pipeline completed successfully for all clips (expires in {CLIP_TTL_MINUTES} minutes)."
            )

    except Exception as e:
        logger.exception(f"Critical pipeline failure: {e}")
        update_status("failed", 100, "Unexpected pipeline error", failed_stage="pipeline", error=str(e))
    finally:
        # Remove any remaining source audio or temporary section files for this job
        _cleanup_job_downloads(job_id)
        if token is not None:
            try:
                job_id_var.reset(token)
            except Exception:
                pass
