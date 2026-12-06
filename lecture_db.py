"""SQLite persistence and JSON backfill helpers for LectureSeek content and quizzes."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

import project_paths
from database import session_scope, upgrade_database
from lms_models import (
    AiQuiz,
    AiQuizAttempt,
    BatchUploadItem,
    BatchUploadJob,
    LectureNote,
    LectureOutline,
    LectureSummary,
    LectureTranscript,
    LectureVideo,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/db", tags=["database"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _outline_revision(chapters: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(chapters or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _should_auto_sync(target_dir: Path | None = None) -> bool:
    if os.getenv("LECTURESEEK_DISABLE_AUTO_DB_SYNC") == "1":
        return False
    if os.getenv("SLIDEDEC_LMS_DB", "").strip() or os.getenv("LECTURESEEK_DATABASE_URL", "").strip():
        return True
    if target_dir is None:
        return True
    try:
        return target_dir.resolve().is_relative_to(project_paths.BASE_DIR.resolve())
    except OSError:
        return False


def ensure_tables(db_path: Path | str | None = None) -> None:
    upgrade_database(db_path)


def upsert_video(
    video_id: str,
    *,
    title: str | None = None,
    filename: str | None = None,
    source_type: str = "upload",
    youtube_url: str | None = None,
    duration_seconds: float | None = None,
    file_path: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    now = _now()
    with session_scope(db_path) as session:
        row = session.get(LectureVideo, video_id)
        if row is None:
            row = LectureVideo(
                video_id=video_id,
                title=(title or filename or video_id)[:255],
                filename=filename[:255] if filename else None,
                source_type=source_type[:32],
                youtube_url=youtube_url,
                duration_seconds=duration_seconds,
                file_path=file_path,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            if title:
                row.title = title[:255]
            if filename:
                row.filename = filename[:255]
            if source_type:
                row.source_type = source_type[:32]
            if youtube_url is not None:
                row.youtube_url = youtube_url
            if duration_seconds is not None:
                row.duration_seconds = duration_seconds
            if file_path is not None:
                row.file_path = file_path
            row.updated_at = now


def upsert_transcript(
    video_id: str,
    version_id: str,
    segments: list[dict[str, Any]],
    *,
    kind: str = "transcript",
    source: str = "whisper",
    language: str = "",
    model_name: str | None = None,
    is_active: bool = True,
    created_at: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    row_id = f"{video_id}:{version_id}"
    payload = json.dumps(segments or [], ensure_ascii=False)
    with session_scope(db_path) as session:
        if is_active:
            existing = session.scalars(
                select(LectureTranscript).where(
                    LectureTranscript.video_id == video_id,
                    LectureTranscript.kind == kind,
                    LectureTranscript.language == (language or ""),
                )
            ).all()
            for item in existing:
                item.is_active = False
        row = session.get(LectureTranscript, row_id)
        if row is None:
            row = LectureTranscript(
                id=row_id,
                video_id=video_id,
                version_id=version_id,
                kind=kind[:32],
                source=(source or "whisper")[:32],
                language=(language or "")[:16],
                model_name=model_name[:120] if model_name else None,
                is_active=is_active,
                segments_json=payload,
                created_at=created_at or _now(),
            )
            session.add(row)
        else:
            row.kind = kind[:32]
            row.source = (source or "whisper")[:32]
            row.language = (language or "")[:16]
            row.model_name = model_name[:120] if model_name else row.model_name
            row.is_active = is_active
            row.segments_json = payload


def upsert_outline(
    video_id: str,
    chapters: list[dict[str, Any]],
    *,
    language: str = "",
    db_path: Path | str | None = None,
) -> None:
    lang = (language or "")[:16]
    row_id = f"{video_id}:{lang or 'default'}"
    payload = json.dumps(chapters or [], ensure_ascii=False)
    revision = _outline_revision(chapters)
    now = _now()
    with session_scope(db_path) as session:
        row = session.get(LectureOutline, row_id)
        if row is None:
            session.add(
                LectureOutline(
                    id=row_id,
                    video_id=video_id,
                    language=lang,
                    chapters_json=payload,
                    revision=revision,
                    updated_at=now,
                )
            )
        else:
            row.chapters_json = payload
            row.revision = revision
            row.updated_at = now


def upsert_summary(
    video_id: str,
    summary_text: str,
    *,
    language: str = "",
    content_hash: str = "",
    model_name: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    lang = (language or "")[:16]
    digest = content_hash or hashlib.sha256(summary_text.encode("utf-8")).hexdigest()[:32]
    row_id = f"{video_id}:{lang or 'default'}:{digest[:16]}"
    with session_scope(db_path) as session:
        row = session.get(LectureSummary, row_id)
        if row is None:
            session.add(
                LectureSummary(
                    id=row_id,
                    video_id=video_id,
                    language=lang,
                    content_hash=digest[:64],
                    summary_text=summary_text,
                    model_name=model_name[:120] if model_name else None,
                    created_at=_now(),
                )
            )
        else:
            row.summary_text = summary_text
            if model_name:
                row.model_name = model_name[:120]


def try_sync_video(video_id: str, entry: dict[str, Any], target_dir: Path | None = None) -> None:
    if not _should_auto_sync(target_dir):
        return
    try:
        upsert_video(
            video_id,
            title=entry.get("title") or entry.get("filename"),
            filename=entry.get("filename"),
            source_type=entry.get("source") or ("youtube" if entry.get("youtube_url") else "upload"),
            youtube_url=entry.get("youtube_url"),
            duration_seconds=entry.get("duration"),
            file_path=entry.get("path"),
        )
    except Exception as exc:
        logger.debug("Skipping video DB sync for %s: %s", video_id, exc)


def try_sync_transcript(
    video_id: str,
    version_id: str,
    segments: list[dict[str, Any]],
    *,
    kind: str = "transcript",
    source: str = "whisper",
    language: str = "",
    model_name: str | None = None,
    created_at: str | None = None,
    target_dir: Path | None = None,
) -> None:
    if not _should_auto_sync(target_dir):
        return
    try:
        upsert_transcript(
            video_id,
            version_id,
            segments,
            kind=kind,
            source=source or "whisper",
            language=language or "",
            model_name=model_name,
            is_active=True,
            created_at=created_at,
        )
    except Exception as exc:
        logger.debug("Skipping transcript DB sync for %s: %s", video_id, exc)


def try_sync_outline(
    video_id: str,
    chapters: list[dict[str, Any]],
    *,
    language: str = "",
    target_dir: Path | None = None,
) -> None:
    if not _should_auto_sync(target_dir):
        return
    try:
        upsert_outline(video_id, chapters, language=language)
    except Exception as exc:
        logger.debug("Skipping outline DB sync for %s: %s", video_id, exc)


def try_sync_summary(
    video_id: str,
    result: dict[str, Any],
    *,
    language: str = "",
    content_hash: str = "",
    target_dir: Path | None = None,
) -> None:
    if not _should_auto_sync(target_dir):
        return
    summary_text = str(result.get("summary", "")).strip()
    if not summary_text:
        return
    try:
        upsert_summary(
            video_id,
            summary_text,
            language=language,
            content_hash=content_hash,
            model_name=result.get("model"),
        )
    except Exception as exc:
        logger.debug("Skipping summary DB sync for %s: %s", video_id, exc)


def _quiz_row_to_dict(row: AiQuiz) -> dict[str, Any]:
    return {
        "quiz_id": row.id,
        "video_id": row.video_id,
        "course_id": row.course_id,
        "lms_quiz_id": row.lms_quiz_id,
        "scope": json.loads(row.scope_json),
        "config": json.loads(row.config_json),
        "questions": json.loads(row.questions_json),
        "metadata": json.loads(row.metadata_json),
        "published": bool(row.published),
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def save_ai_quiz_record(
    video_id: str,
    quiz: dict[str, Any],
    *,
    created_by: str | None = None,
    course_id: str | None = None,
    lms_quiz_id: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    quiz_id = quiz["quiz_id"]
    now = _now()
    created_at = quiz.get("metadata", {}).get("created_at") or now
    title = (quiz.get("scope", {}).get("title") or "Lecture quiz")[:255]
    with session_scope(db_path) as session:
        row = session.get(AiQuiz, quiz_id)
        if row is None:
            session.add(
                AiQuiz(
                    id=quiz_id,
                    video_id=video_id,
                    course_id=course_id,
                    lms_quiz_id=lms_quiz_id,
                    title=title,
                    scope_json=json.dumps(quiz.get("scope", {}), ensure_ascii=False),
                    config_json=json.dumps(quiz.get("config", {}), ensure_ascii=False),
                    questions_json=json.dumps(quiz.get("questions", []), ensure_ascii=False),
                    metadata_json=json.dumps(quiz.get("metadata", {}), ensure_ascii=False),
                    published=bool(quiz.get("published", False)),
                    created_by=created_by,
                    created_at=created_at,
                    updated_at=now,
                )
            )
        else:
            row.title = title
            row.scope_json = json.dumps(quiz.get("scope", {}), ensure_ascii=False)
            row.config_json = json.dumps(quiz.get("config", {}), ensure_ascii=False)
            row.questions_json = json.dumps(quiz.get("questions", []), ensure_ascii=False)
            row.metadata_json = json.dumps(quiz.get("metadata", {}), ensure_ascii=False)
            row.published = bool(quiz.get("published", row.published))
            if course_id is not None:
                row.course_id = course_id
            if lms_quiz_id is not None:
                row.lms_quiz_id = lms_quiz_id
            row.updated_at = now


def get_ai_quiz_record(
    video_id: str, quiz_id: str, db_path: Path | str | None = None
) -> dict[str, Any] | None:
    with session_scope(db_path) as session:
        row = session.get(AiQuiz, quiz_id)
        if row is None or row.video_id != video_id:
            return None
        return _quiz_row_to_dict(row)


def list_ai_quiz_records(
    video_id: str, *, include_unpublished: bool = True, db_path: Path | str | None = None
) -> list[dict[str, Any]]:
    with session_scope(db_path) as session:
        stmt = select(AiQuiz).where(AiQuiz.video_id == video_id)
        if not include_unpublished:
            stmt = stmt.where(AiQuiz.published.is_(True))
        stmt = stmt.order_by(AiQuiz.created_at.desc())
        rows = session.scalars(stmt).all()
        return [_quiz_row_to_dict(row) for row in rows]


def delete_ai_quiz_record(
    video_id: str, quiz_id: str, db_path: Path | str | None = None
) -> bool:
    with session_scope(db_path) as session:
        row = session.get(AiQuiz, quiz_id)
        if row is None or row.video_id != video_id:
            return False
        session.delete(row)
        return True


def _attempt_row_to_dict(row: AiQuizAttempt) -> dict[str, Any]:
    return {
        "attempt_id": row.id,
        "quiz_id": row.quiz_id,
        "video_id": row.video_id,
        "student_id": row.student_id,
        "student_name": row.student_name,
        "submitted_at": row.submitted_at,
        "updated_at": row.updated_at,
        "score": {
            "percentage": row.percentage,
            "grade": row.grade,
            "graded": row.graded_count,
            "total": row.total_count,
        },
        "overall_feedback": row.overall_feedback,
        "recommendations": json.loads(row.recommendations_json),
        "weak_chapters": json.loads(row.weak_chapters_json),
        "results": json.loads(row.results_json),
        "lms_submission_id": row.lms_submission_id,
    }


def save_ai_quiz_attempt_record(
    video_id: str,
    attempt: dict[str, Any],
    *,
    student_id: str | None = None,
    lms_submission_id: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    now = _now()
    score = attempt.get("score", {})
    with session_scope(db_path) as session:
        row = session.get(AiQuizAttempt, attempt["attempt_id"])
        if row is None:
            session.add(
                AiQuizAttempt(
                    id=attempt["attempt_id"],
                    quiz_id=attempt["quiz_id"],
                    video_id=video_id,
                    student_id=student_id,
                    student_name=(attempt.get("student_name") or "Student")[:120],
                    percentage=float(score.get("percentage", 0.0)),
                    grade=score.get("grade"),
                    graded_count=int(score.get("graded", 0)),
                    total_count=int(score.get("total", 0)),
                    overall_feedback=attempt.get("overall_feedback", ""),
                    recommendations_json=json.dumps(attempt.get("recommendations", []), ensure_ascii=False),
                    weak_chapters_json=json.dumps(attempt.get("weak_chapters", []), ensure_ascii=False),
                    results_json=json.dumps(attempt.get("results", []), ensure_ascii=False),
                    lms_submission_id=lms_submission_id,
                    submitted_at=attempt.get("submitted_at") or now,
                    updated_at=now,
                )
            )
        else:
            row.percentage = float(score.get("percentage", row.percentage))
            row.grade = score.get("grade")
            row.graded_count = int(score.get("graded", row.graded_count))
            row.total_count = int(score.get("total", row.total_count))
            row.overall_feedback = attempt.get("overall_feedback", row.overall_feedback)
            row.recommendations_json = json.dumps(attempt.get("recommendations", []), ensure_ascii=False)
            row.weak_chapters_json = json.dumps(attempt.get("weak_chapters", []), ensure_ascii=False)
            row.results_json = json.dumps(attempt.get("results", []), ensure_ascii=False)
            if lms_submission_id is not None:
                row.lms_submission_id = lms_submission_id
            row.updated_at = now


def list_ai_quiz_attempt_records(
    video_id: str,
    quiz_id: str | None = None,
    *,
    student_id: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with session_scope(db_path) as session:
        stmt = select(AiQuizAttempt).where(AiQuizAttempt.video_id == video_id)
        if quiz_id is not None:
            stmt = stmt.where(AiQuizAttempt.quiz_id == quiz_id)
        if student_id is not None:
            stmt = stmt.where(AiQuizAttempt.student_id == student_id)
        stmt = stmt.order_by(AiQuizAttempt.submitted_at.asc())
        return [_attempt_row_to_dict(row) for row in session.scalars(stmt).all()]


def update_ai_quiz_attempt_grade_record(
    video_id: str,
    quiz_id: str,
    attempt_id: str,
    *,
    percentage: float,
    grade: str | None,
    overall_feedback: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    with session_scope(db_path) as session:
        row = session.get(AiQuizAttempt, attempt_id)
        if row is None or row.video_id != video_id or row.quiz_id != quiz_id:
            return None
        row.percentage = round(float(percentage), 1)
        row.grade = grade
        row.overall_feedback = overall_feedback
        row.updated_at = _now()
        return _attempt_row_to_dict(row)


def backfill_from_disk(
    base_dir: Path | None = None, db_path: Path | str | None = None
) -> dict[str, int]:
    """Import existing JSON metadata, transcripts, outlines, summaries, and AI quizzes into SQLite."""
    ensure_tables(db_path)
    root = Path(base_dir) if base_dir else project_paths.BASE_DIR
    static_dir = root / "static"
    counts = {"videos": 0, "transcripts": 0, "outlines": 0, "summaries": 0, "notes": 0, "quizzes": 0, "attempts": 0}

    metadata_file = static_dir / "videos" / "metadata.json"
    if metadata_file.is_file():
        try:
            meta = json.loads(metadata_file.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                for vid, entry in meta.items():
                    if isinstance(entry, dict):
                        upsert_video(
                            vid,
                            title=entry.get("title") or entry.get("filename"),
                            filename=entry.get("filename"),
                            source_type=entry.get("source") or ("youtube" if entry.get("youtube_url") else "upload"),
                            youtube_url=entry.get("youtube_url"),
                            duration_seconds=entry.get("duration"),
                            file_path=entry.get("path"),
                            db_path=db_path,
                        )
                        counts["videos"] += 1
        except (OSError, ValueError):
            pass

    transcripts_dir = static_dir / "transcripts"
    if transcripts_dir.is_dir():
        for path in transcripts_dir.glob("*_whisper.json"):
            vid = path.stem[:-len("_whisper")]
            try:
                segs = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(segs, list):
                    upsert_transcript(vid, "legacy-whisper", segs, source="whisper", db_path=db_path)
                    counts["transcripts"] += 1
            except (OSError, ValueError):
                pass
        for path in transcripts_dir.glob("*_uploaded.json"):
            vid = path.stem[:-len("_uploaded")]
            try:
                segs = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(segs, list):
                    upsert_transcript(vid, "legacy-uploaded", segs, source="uploaded", db_path=db_path)
                    counts["transcripts"] += 1
            except (OSError, ValueError):
                pass

    summaries_dir = static_dir / "summaries"
    if summaries_dir.is_dir():
        for path in summaries_dir.glob("*.json"):
            try:
                chapters = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(chapters, list):
                    continue
                if "_summary_" in path.stem:
                    vid, lang = path.stem.rsplit("_summary_", 1)
                else:
                    vid, lang = path.stem, ""
                upsert_outline(vid, chapters, language=lang, db_path=db_path)
                counts["outlines"] += 1
            except (OSError, ValueError):
                pass
        overviews_dir = summaries_dir / "overviews"
        if overviews_dir.is_dir():
            for vid_dir in overviews_dir.iterdir():
                if not vid_dir.is_dir():
                    continue
                for path in vid_dir.glob("*.json"):
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and data.get("summary"):
                            upsert_summary(
                                vid_dir.name,
                                str(data["summary"]),
                                language=str(data.get("language") or ""),
                                content_hash=path.stem,
                                model_name=data.get("model"),
                                db_path=db_path,
                            )
                            counts["summaries"] += 1
                    except (OSError, ValueError):
                        pass

    notes_dir = static_dir / "notes"
    if notes_dir.is_dir():
        for path in notes_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    vid_key = path.stem
                    owner_key = "anonymous"
                    if "_" in path.stem and len(path.stem.rsplit("_", 1)[0]) >= 6:
                        maybe_vid, maybe_owner = path.stem.rsplit("_", 1)
                        if len(maybe_owner) >= 16:
                            vid_key, owner_key = maybe_vid, maybe_owner
                    pk = f"{vid_key}:{owner_key}"
                    with session_scope(db_path) as session:
                        row = session.get(LectureNote, pk)
                        if row is None:
                            session.add(
                                LectureNote(
                                    id=pk,
                                    video_id=vid_key,
                                    user_id=owner_key,
                                    notes=str(data.get("notes") or ""),
                                    summary=str(data.get("summary") or ""),
                                    updated_at=data.get("updated_at"),
                                    summary_updated_at=data.get("summary_updated_at"),
                                )
                            )
                        else:
                            row.notes = str(data.get("notes") or "")
                            row.summary = str(data.get("summary") or "")
                            row.updated_at = data.get("updated_at")
                            row.summary_updated_at = data.get("summary_updated_at")
                    counts["notes"] += 1
            except (OSError, ValueError):
                pass

    quizzes_dir = static_dir / "quizzes"
    if quizzes_dir.is_dir():
        for vid_dir in quizzes_dir.iterdir():
            if not vid_dir.is_dir():
                continue
            vid = vid_dir.name
            for path in vid_dir.glob("*.json"):
                try:
                    quiz = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(quiz, dict) and quiz.get("quiz_id"):
                        save_ai_quiz_record(vid, quiz, db_path=db_path)
                        counts["quizzes"] += 1
                except (OSError, ValueError):
                    pass
            attempts_dir = vid_dir / "attempts"
            if attempts_dir.is_dir():
                for path in attempts_dir.glob("*.json"):
                    try:
                        attempt = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(attempt, dict) and attempt.get("attempt_id") and attempt.get("quiz_id"):
                            if get_ai_quiz_record(vid, attempt["quiz_id"], db_path=db_path) is not None:
                                save_ai_quiz_attempt_record(vid, attempt, db_path=db_path)
                                counts["attempts"] += 1
                    except (OSError, ValueError):
                        pass
    return counts


def db_overview(db_path: Path | str | None = None) -> dict[str, int]:
    ensure_tables(db_path)
    with session_scope(db_path) as session:
        return {
            "videos": session.scalar(select(func.count()).select_from(LectureVideo)) or 0,
            "transcripts": session.scalar(select(func.count()).select_from(LectureTranscript)) or 0,
            "outlines": session.scalar(select(func.count()).select_from(LectureOutline)) or 0,
            "summaries": session.scalar(select(func.count()).select_from(LectureSummary)) or 0,
            "notes": session.scalar(select(func.count()).select_from(LectureNote)) or 0,
            "ai_quizzes": session.scalar(select(func.count()).select_from(AiQuiz)) or 0,
            "ai_quiz_attempts": session.scalar(select(func.count()).select_from(AiQuizAttempt)) or 0,
            "batch_jobs": session.scalar(select(func.count()).select_from(BatchUploadJob)) or 0,
            "batch_items": session.scalar(select(func.count()).select_from(BatchUploadItem)) or 0,
        }


@router.get("/overview")
def get_database_overview(request: Request):
    import instructor_lms

    user = instructor_lms.optional_current_user(request)
    if user is not None and user["role"] != "instructor":
        raise HTTPException(403, "Instructor access is required.")
    return {"tables": db_overview()}


@router.post("/backfill")
def trigger_database_backfill(request: Request):
    import instructor_lms

    user = instructor_lms.optional_current_user(request)
    if user is not None and user["role"] != "instructor":
        raise HTTPException(403, "Instructor access is required.")
    imported = backfill_from_disk()
    return {"imported": imported, "tables": db_overview()}
