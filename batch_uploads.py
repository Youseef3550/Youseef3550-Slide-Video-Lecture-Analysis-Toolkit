"""Multi-video batch upload and sequential background processing queue."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select

import instructor_lms
import lecture_db
from chapter_projects import save_video_metadata
from cloud_transcribe import recommended_transcription_model
from database import session_scope
from lms_models import BatchUploadItem, BatchUploadJob
from project_paths import SUMMARIES_DIR, TRANSCRIPTS_DIR, VIDEO_DIR

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/batch", tags=["batch"])

MAX_BATCH_FILES = 20
_BATCH_LOCK = asyncio.Lock()
_ACTIVE_TASKS: dict[str, asyncio.Task] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_job(job: BatchUploadJob, items: list[BatchUploadItem]) -> dict[str, Any]:
    return {
        "id": job.id,
        "owner_id": job.owner_id,
        "course_id": job.course_id,
        "title": job.title,
        "options": json.loads(job.options_json or "{}"),
        "status": job.status,
        "total_items": job.total_items,
        "completed_items": job.completed_items,
        "failed_items": job.failed_items,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "items": [
            {
                "id": item.id,
                "position": item.position,
                "filename": item.filename,
                "video_id": item.video_id,
                "lecture_id": item.lecture_id,
                "status": item.status,
                "step_message": item.step_message,
                "error_text": item.error_text,
                "open_url": f"/workspace?video_id={item.video_id}" if item.video_id else None,
            }
            for item in sorted(items, key=lambda row: row.position)
        ],
    }


def _update_item(
    item_id: str,
    *,
    status: str | None = None,
    step_message: str | None = None,
    error_text: str | None = None,
    lecture_id: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    with session_scope(db_path) as session:
        item = session.get(BatchUploadItem, item_id)
        if item is None:
            return
        if status is not None:
            item.status = status
        if step_message is not None:
            item.step_message = step_message
        if error_text is not None:
            item.error_text = error_text
        if lecture_id is not None:
            item.lecture_id = lecture_id
        item.updated_at = _now()


def _refresh_job_counts(batch_id: str, *, force_status: str | None = None, db_path: Path | str | None = None) -> None:
    with session_scope(db_path) as session:
        job = session.get(BatchUploadJob, batch_id)
        if job is None:
            return
        items = session.scalars(select(BatchUploadItem).where(BatchUploadItem.batch_id == batch_id)).all()
        done = sum(1 for item in items if item.status == "completed")
        failed = sum(1 for item in items if item.status == "failed")
        job.completed_items = done
        job.failed_items = failed
        if force_status is not None:
            job.status = force_status
        elif done + failed >= len(items) and len(items) > 0:
            if failed == 0:
                job.status = "completed"
            elif done == 0:
                job.status = "failed"
            else:
                job.status = "partial"
        job.updated_at = _now()


async def _process_batch_item(
    item_id: str,
    video_id: str,
    filename: str,
    video_path: str,
    options: dict[str, Any],
    course_id: str | None,
) -> None:
    import main as slide_app

    transcript_path = TRANSCRIPTS_DIR / f"{video_id}_whisper.json"
    model = options.get("transcribe_model") or recommended_transcription_model()

    if not transcript_path.is_file():
        _update_item(item_id, status="transcribing", step_message=f"Transcribing audio ({model})...")
        await slide_app.transcript_processor.process_whisper_transcript(
            video_id, video_path, str(transcript_path), model=model
        )
        if not transcript_path.is_file():
            err_file = TRANSCRIPTS_DIR / f"{video_id}_whisper_error.txt"
            reason = err_file.read_text(encoding="utf-8").strip() if err_file.is_file() else "Transcription failed."
            raise RuntimeError(reason)
    else:
        _update_item(item_id, status="transcribing", step_message="Using existing transcript.")

    transcript = json.loads(transcript_path.read_text(encoding="utf-8"))

    if options.get("auto_chapters", True):
        _update_item(item_id, status="chapters", step_message="Generating chapters & sections...")
        res = await slide_app.summary_processor.generate_summary(
            transcript, video_id, language="transcript", structure="sections", detail="balanced"
        )
        payload = json.loads(res.body) if hasattr(res, "body") else res
        if not payload.get("success"):
            raise RuntimeError(payload.get("error") or "Chapter generation failed.")

        highlight_mode = options.get("auto_highlight", "none")
        if highlight_mode in ("moderate", "highlights"):
            _update_item(item_id, status="chapters", step_message="Running Smart Highlight & auto-skip...")
            chapters_path = SUMMARIES_DIR / f"{video_id}.json"
            if chapters_path.is_file():
                chapters = json.loads(chapters_path.read_text(encoding="utf-8"))
                slide_app.summary_processor._refresh_clients()
                chain = slide_app.summary_processor._provider_chain(None, prefer_groq=True)
                if chain:
                    provider, llm_model = chain[0]
                    updated = await slide_app.summary_processor.auto_highlight_chapters(
                        chapters, transcript, provider, llm_model, mode=highlight_mode
                    )
                    slide_app.summary_processor._write_chapters(video_id, updated, "", transcript)

    if options.get("auto_detect_slides", False):
        _update_item(item_id, status="slides", step_message="Detecting slides...")
        scene_opts = {
            "adaptive_detail": "balanced",
            "content_threshold": 27.0,
            "minimum_slide_duration": 10.0,
            "minimum_slide_duration_percent": None,
            "maximum_slides_per_hour": 60,
            "merge_similar_slides": True,
            "preserve_slide_replacements": True,
            "include_chapter_boundaries": True,
            "screenshot_height": 720,
        }
        await slide_app.scene_processor.run_scene_detection(video_id, video_path, "adaptive", scene_opts)

    lecture_id = None
    if course_id:
        with instructor_lms._connect() as db:
            existing = db.execute(
                "SELECT id FROM lectures WHERE course_id=? AND video_id=?", (course_id, video_id)
            ).fetchone()
            if existing is None:
                lecture_id = instructor_lms._id()
                title = Path(filename).stem[:180] or video_id
                db.execute(
                    "INSERT INTO lectures VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (lecture_id, course_id, None, title, video_id, None, "draft", "{}", None, _now()),
                )
            else:
                lecture_id = existing["id"]

    _update_item(
        item_id,
        status="completed",
        step_message="Ready to open in workspace",
        lecture_id=lecture_id,
    )


async def run_batch_job(batch_id: str, db_path: Path | str | None = None) -> None:
    async with _BATCH_LOCK:
        _refresh_job_counts(batch_id, force_status="running", db_path=db_path)
        with session_scope(db_path) as session:
            job = session.get(BatchUploadJob, batch_id)
            if job is None:
                return
            options = json.loads(job.options_json or "{}")
            course_id = job.course_id
            items = session.scalars(
                select(BatchUploadItem)
                .where(BatchUploadItem.batch_id == batch_id)
                .order_by(BatchUploadItem.position.asc())
            ).all()
            work_items = [(item.id, item.video_id, item.filename) for item in items]

        for item_id, video_id, filename in work_items:
            video_path = str(VIDEO_DIR / f"{video_id}.mp4")
            try:
                await _process_batch_item(item_id, video_id, filename, video_path, options, course_id)
            except Exception as exc:
                logger.exception("Batch item %s (%s) failed", item_id, filename)
                _update_item(
                    item_id,
                    status="failed",
                    step_message="Processing failed",
                    error_text=str(exc)[:1000],
                    db_path=db_path,
                )
            _refresh_job_counts(batch_id, db_path=db_path)
        _refresh_job_counts(batch_id, db_path=db_path)


@router.post("/upload")
async def create_batch_upload(
    request: Request,
    files: list[UploadFile] = File(...),
    title: str = Form("Lecture Playlist"),
    course_id: str = Form(""),
    transcribe_model: str = Form(""),
    auto_chapters: bool = Form(True),
    auto_detect_slides: bool = Form(False),
    auto_highlight: str = Form("none"),
):
    if not files or len(files) > MAX_BATCH_FILES:
        raise HTTPException(400, f"Select between 1 and {MAX_BATCH_FILES} video files.")
    if auto_highlight not in ("none", "moderate", "highlights"):
        raise HTTPException(400, "Invalid Smart Highlight mode.")
    user = instructor_lms.optional_current_user(request)
    clean_course_id = course_id.strip() or None
    if clean_course_id:
        if user is None or user["role"] != "instructor":
            raise HTTPException(403, "Sign in as an instructor to attach batch videos to a course.")
        with instructor_lms._connect() as db:
            instructor_lms._course(db, clean_course_id, user, instructor=True)

    lecture_db.ensure_tables()
    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    saved_items = []
    for pos, upload in enumerate(files):
        temporary_path = None
        try:
            hasher = hashlib.sha256()
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=str(VIDEO_DIR), prefix=".batch-", suffix=".tmp", delete=False
            ) as tmp:
                temporary_path = Path(tmp.name)
                total_bytes = 0
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    hasher.update(chunk)
                    tmp.write(chunk)
            if total_bytes == 0:
                raise HTTPException(400, f"Uploaded file '{upload.filename}' is empty.")
            video_hash = hasher.hexdigest()
            target_path = VIDEO_DIR / f"{video_hash}.mp4"
            if not target_path.exists():
                os.replace(str(temporary_path), str(target_path))
                temporary_path = None
            filename = upload.filename or f"{video_hash}.mp4"
            save_video_metadata(video_hash, {"filename": filename})
            saved_items.append((pos, filename, video_hash))
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink(missing_ok=True)

    batch_id = uuid.uuid4().hex
    now = _now()
    options = {
        "transcribe_model": transcribe_model.strip(),
        "auto_chapters": bool(auto_chapters),
        "auto_detect_slides": bool(auto_detect_slides),
        "auto_highlight": auto_highlight,
    }
    with session_scope() as session:
        job = BatchUploadJob(
            id=batch_id,
            owner_id=user["id"] if user else None,
            course_id=clean_course_id,
            title=(title.strip() or "Lecture Playlist")[:255],
            options_json=json.dumps(options, ensure_ascii=False),
            status="queued",
            total_items=len(saved_items),
            completed_items=0,
            failed_items=0,
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()
        items = []
        for pos, filename, video_hash in saved_items:
            item = BatchUploadItem(
                id=uuid.uuid4().hex,
                batch_id=batch_id,
                position=pos,
                filename=filename[:255],
                video_id=video_hash,
                lecture_id=None,
                status="queued",
                step_message="Waiting in queue...",
                error_text=None,
                created_at=now,
                updated_at=now,
            )
            session.add(item)
            items.append(item)
        result = _serialize_job(job, items)

    task = asyncio.create_task(run_batch_job(batch_id))
    _ACTIVE_TASKS[batch_id] = task
    task.add_done_callback(lambda _t, bid=batch_id: _ACTIVE_TASKS.pop(bid, None))
    return result


@router.get("/jobs")
def list_batch_jobs():
    lecture_db.ensure_tables()
    with session_scope() as session:
        jobs = session.scalars(select(BatchUploadJob).order_by(BatchUploadJob.created_at.desc())).all()
        output = []
        for job in jobs[:25]:
            items = session.scalars(select(BatchUploadItem).where(BatchUploadItem.batch_id == job.id)).all()
            output.append(_serialize_job(job, items))
        return output


@router.get("/jobs/{batch_id}")
def get_batch_job(batch_id: str):
    lecture_db.ensure_tables()
    with session_scope() as session:
        job = session.get(BatchUploadJob, batch_id)
        if job is None:
            raise HTTPException(404, "Batch job not found.")
        items = session.scalars(select(BatchUploadItem).where(BatchUploadItem.batch_id == batch_id)).all()
        return _serialize_job(job, items)
