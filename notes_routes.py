"""Notes and summary API (per-user SQLite lecture_notes + JSON fallback)."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import inspect, text

from database import session_scope
from lms_models import LectureNote
from processors.quiz_generator import call_gemini

BASE_DIR = Path(__file__).resolve().parent
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
MAX_TRANSCRIPT_CHARS = 60000

router = APIRouter(prefix="/api/notes", tags=["notes"])


class NotesBody(BaseModel):
    notes: str


def _check_video_id(video_id):
    if not VIDEO_ID_PATTERN.match(video_id):
        raise HTTPException(status_code=400, detail="Invalid video_id")


def _owner_id(request: Request | None) -> str:
    if request is None:
        return "anonymous"
    import instructor_lms

    user = instructor_lms.optional_current_user(request)
    return user["id"] if user else "anonymous"


def _note_pk(video_id: str, owner_id: str) -> str:
    return f"{video_id}:{owner_id}"


def _notes_path(video_id: str, owner_id: str = "anonymous") -> Path:
    if owner_id == "anonymous":
        return BASE_DIR / "static" / "notes" / f"{video_id}.json"
    safe_owner = re.sub(r"[^A-Za-z0-9_-]", "_", owner_id)
    return BASE_DIR / "static" / "notes" / f"{video_id}_{safe_owner}.json"


def _ensure_table():
    with session_scope() as session:
        bind = session.get_bind()
        inspector = inspect(bind)
        if "lecture_notes" not in inspector.get_table_names():
            LectureNote.__table__.create(bind, checkfirst=True)
            return
        cols = {c["name"] for c in inspector.get_columns("lecture_notes")}
        if "user_id" not in cols or "id" not in cols:
            old_rows = bind.execute(
                text("SELECT video_id, notes, summary, updated_at, summary_updated_at FROM lecture_notes")
            ).fetchall()
            bind.execute(text("DROP TABLE lecture_notes"))
            LectureNote.__table__.create(bind, checkfirst=True)
            for row in old_rows:
                vid = row[0]
                bind.execute(
                    text(
                        "INSERT INTO lecture_notes (id, video_id, user_id, notes, summary, updated_at, summary_updated_at) "
                        "VALUES (:id, :video_id, :user_id, :notes, :summary, :updated_at, :summary_updated_at)"
                    ),
                    {
                        "id": f"{vid}:anonymous",
                        "video_id": vid,
                        "user_id": "anonymous",
                        "notes": row[1] or "",
                        "summary": row[2] or "",
                        "updated_at": row[3],
                        "summary_updated_at": row[4],
                    },
                )


def _read(video_id: str, owner_id: str = "anonymous"):
    _ensure_table()
    pk = _note_pk(video_id, owner_id)
    with session_scope() as session:
        row = session.get(LectureNote, pk)
        if row is not None:
            return {
                "notes": row.notes,
                "summary": row.summary,
                "updated_at": row.updated_at,
                "summary_updated_at": row.summary_updated_at,
            }

    path = _notes_path(video_id, owner_id)
    if not path.exists():
        return {"notes": "", "summary": "", "updated_at": None, "summary_updated_at": None}
    data = json.loads(path.read_text(encoding="utf-8"))
    _save_db(video_id, owner_id, data)
    return data


def _save_db(video_id: str, owner_id: str, data: dict):
    _ensure_table()
    pk = _note_pk(video_id, owner_id)
    with session_scope() as session:
        row = session.get(LectureNote, pk)
        if row is None:
            session.add(
                LectureNote(
                    id=pk,
                    video_id=video_id,
                    user_id=owner_id,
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


def _write(video_id: str, owner_id: str, data: dict):
    _save_db(video_id, owner_id, data)
    path = _notes_path(video_id, owner_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _strip_fences(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return text


@router.get("/{video_id}")
def get_notes(video_id: str, request: Request):
    _check_video_id(video_id)
    owner_id = _owner_id(request)
    return _read(video_id, owner_id)


@router.put("/{video_id}")
def save_notes(video_id: str, body: NotesBody, request: Request):
    _check_video_id(video_id)
    owner_id = _owner_id(request)
    data = _read(video_id, owner_id)
    data["notes"] = body.notes
    data["updated_at"] = _now()
    _write(video_id, owner_id, data)
    return data


@router.post("/{video_id}/summary")
def create_summary(video_id: str, request: Request):
    _check_video_id(video_id)
    owner_id = _owner_id(request)

    transcript_path = BASE_DIR / "static" / "transcripts" / f"{video_id}_whisper.json"
    if not transcript_path.exists():
        raise HTTPException(status_code=404, detail="This video has no transcript yet")
    segments = json.loads(transcript_path.read_text(encoding="utf-8"))
    transcript = " ".join(s["text"].strip() for s in segments)[:MAX_TRANSCRIPT_CHARS]

    prompt = (
        "You are helping a student review a lecture. Summarize the transcript below.\n"
        "Write one short overview paragraph, then 5 to 8 bullet points of the key ideas, "
        "in the order they appear in the lecture. Start each bullet with '- '. "
        "Keep it clear and specific.\n"
        'Return only JSON like {"summary": "overview paragraph\\n- first point\\n- second point"}\n\n'
        f"Transcript:\n{transcript}"
    )
    try:
        data = json.loads(_strip_fences(call_gemini(prompt)))
        summary = str(data.get("summary", "")).strip()
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"AI provider error: {error}")
    if not summary:
        raise HTTPException(status_code=502, detail="The model returned an empty summary")

    stored = _read(video_id, owner_id)
    stored["summary"] = summary
    stored["summary_updated_at"] = _now()
    _write(video_id, owner_id, stored)
    return stored
