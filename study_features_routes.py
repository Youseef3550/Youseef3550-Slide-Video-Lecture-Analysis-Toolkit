"""AI Flashcards (spaced repetition) and Export Study Pack PDF routes."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, HTTPException, Request
import tempfile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import inspect, select

from database import session_scope
from lms_models import AiQuizAttempt, LectureFlashcard, LectureNote, LectureVideo
from processors.quiz_generator import call_gemini
from processors.quiz_processor import parse_timestamp

BASE_DIR = Path(__file__).resolve().parent
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
ALLOWED_STATUSES = {"new", "review", "mastered"}
MAX_TRANSCRIPT_CHARS = 32000

router = APIRouter(tags=["study-features"])


class GenerateFlashcardsRequest(BaseModel):
    video_id: str
    source: str = "full"  # "weak_chapters" | "chapter" | "full"
    chapter_index: Optional[int] = None
    count: int = Field(default=8, ge=2, le=20)


class FlashcardStatusRequest(BaseModel):
    status: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_video_id(video_id: str) -> None:
    if not VIDEO_ID_PATTERN.match(video_id):
        raise HTTPException(status_code=400, detail="Invalid video_id")


def _owner_id(request: Request | None) -> str:
    if request is None:
        return "anonymous"
    import instructor_lms

    user = instructor_lms.optional_current_user(request)
    return user["id"] if user else "anonymous"


def _ensure_flashcards_table() -> None:
    with session_scope() as session:
        bind = session.get_bind()
        inspector = inspect(bind)
        if "lecture_flashcards" not in inspector.get_table_names():
            LectureFlashcard.__table__.create(bind, checkfirst=True)


def _card_to_dict(card: LectureFlashcard) -> dict:
    return {
        "id": card.id,
        "video_id": card.video_id,
        "user_id": card.user_id,
        "chapter_index": card.chapter_index,
        "chapter_title": card.chapter_title or "",
        "front": card.front,
        "back": card.back,
        "source_timestamp": card.source_timestamp or "00:00",
        "status": card.status or "new",
        "review_count": int(card.review_count or 0),
        "created_at": card.created_at,
        "updated_at": card.updated_at,
    }


def _deck_stats(cards: list[dict]) -> dict:
    total = len(cards)
    mastered = sum(1 for c in cards if c["status"] == "mastered")
    review = sum(1 for c in cards if c["status"] == "review")
    new = sum(1 for c in cards if c["status"] == "new")
    return {"total": total, "new": new, "review": review, "mastered": mastered}


def _load_chapters(video_id: str) -> list[dict]:
    path = BASE_DIR / "static" / "summaries" / f"{video_id}.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def _load_transcript_segments(video_id: str) -> list[dict]:
    path = BASE_DIR / "static" / "transcripts" / f"{video_id}_whisper.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def _format_clock(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _chapter_range(chapters: list[dict], idx: int) -> tuple[float, float | None]:
    start = parse_timestamp(chapters[idx].get("timestamp", "00:00"))
    end = parse_timestamp(chapters[idx + 1].get("timestamp", "00:00")) if idx + 1 < len(chapters) else None
    return start, end


def _latest_weak_chapters(video_id: str, owner_id: str) -> list[dict]:
    weak: list[dict] = []
    try:
        with session_scope() as session:
            stmt = select(AiQuizAttempt).where(AiQuizAttempt.video_id == video_id)
            if owner_id != "anonymous":
                stmt = stmt.where(AiQuizAttempt.student_id == owner_id)
            rows = session.scalars(stmt.order_by(AiQuizAttempt.submitted_at.desc())).all()
            for row in rows:
                parsed = json.loads(row.weak_chapters_json or "[]")
                if parsed:
                    return parsed
    except Exception:
        pass

    attempts_dir = BASE_DIR / "static" / "quizzes" / video_id / "attempts"
    if attempts_dir.exists():
        files = sorted(attempts_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("weak_chapters"):
                    return data["weak_chapters"]
            except Exception:
                continue
    return weak


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return text


def _list_cards_for_user(video_id: str, owner_id: str) -> list[dict]:
    _ensure_flashcards_table()
    status_rank = {"review": 0, "new": 1, "mastered": 2}
    with session_scope() as session:
        rows = session.scalars(
            select(LectureFlashcard)
            .where(LectureFlashcard.video_id == video_id, LectureFlashcard.user_id == owner_id)
            .order_by(LectureFlashcard.created_at.desc())
        ).all()
        cards = [_card_to_dict(r) for r in rows]
    cards.sort(key=lambda c: (status_rank.get(c["status"], 1), c["source_timestamp"]))
    return cards


@router.get("/api/flashcards/{video_id}")
def get_flashcards(video_id: str, request: Request):
    _check_video_id(video_id)
    owner_id = _owner_id(request)
    cards = _list_cards_for_user(video_id, owner_id)
    return {"cards": cards, "stats": _deck_stats(cards)}


@router.post("/api/flashcards/generate")
def generate_flashcards(body: GenerateFlashcardsRequest, request: Request):
    _check_video_id(body.video_id)
    owner_id = _owner_id(request)
    chapters = _load_chapters(body.video_id)
    segments = _load_transcript_segments(body.video_id)
    if not segments and not chapters:
        raise HTTPException(status_code=404, detail="This video has no transcript or chapters yet.")

    target_indices: list[int] = []
    if body.source == "weak_chapters":
        weak = _latest_weak_chapters(body.video_id, owner_id)
        target_indices = [
            int(w["chapter_index"])
            for w in weak
            if w.get("chapter_index") is not None and 0 <= int(w["chapter_index"]) < len(chapters)
        ]
        if not target_indices:
            raise HTTPException(
                status_code=400,
                detail="No weak chapters found in recent quiz attempts yet. Try generating from a chapter or the full lecture.",
            )
    elif body.source == "chapter":
        if body.chapter_index is None or not (0 <= body.chapter_index < len(chapters)):
            raise HTTPException(status_code=400, detail="Please choose a valid chapter.")
        target_indices = [body.chapter_index]

    context_parts: list[str] = []
    if target_indices and chapters:
        for idx in target_indices:
            ch = chapters[idx]
            start, end = _chapter_range(chapters, idx)
            snippet_lines = []
            for seg in segments:
                st = float(seg.get("start", 0))
                if st >= start and (end is None or st < end):
                    snippet_lines.append(f"[{_format_clock(st)}] {seg.get('text', '').strip()}")
            joined = " ".join(snippet_lines)[:10000]
            context_parts.append(
                f"Chapter {idx + 1} ({ch.get('timestamp', '00:00')}): {ch.get('title', '')}\n"
                f"Summary: {ch.get('summary', '')}\n"
                f"Transcript: {joined}"
            )
    else:
        for idx, ch in enumerate(chapters):
            if ch.get("skipped"):
                continue
            context_parts.append(f"[{ch.get('timestamp', '00:00')}] {ch.get('title', '')}: {ch.get('summary', '')}")
        if segments:
            step_lines = [
                f"[{_format_clock(float(seg.get('start', 0)))}] {seg.get('text', '').strip()}"
                for seg in segments
            ]
            context_parts.append("Transcript excerpts:\n" + " ".join(step_lines)[:MAX_TRANSCRIPT_CHARS])

    source_text = "\n\n".join(context_parts)[:MAX_TRANSCRIPT_CHARS]
    prompt = (
        f"Create {body.count} concise, high-yield study flashcards from the lecture material below.\n"
        "Each flashcard must test one clear concept, formula, definition, or cause-and-effect relationship.\n"
        "Include the exact lecture timestamp (MM:SS) where the answer is explained.\n"
        "Return ONLY valid JSON in this exact shape:\n"
        '{"cards": [{"front": "Question or concept prompt", "back": "Clear concise answer (1-3 sentences)", '
        '"timestamp": "MM:SS", "chapter_title": "Chapter title"}]}\n\n'
        f"Lecture material:\n{source_text}"
    )

    try:
        raw = _strip_fences(call_gemini(prompt, temperature=0.3))
        parsed = json.loads(raw)
        raw_cards = parsed.get("cards") or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI provider error: {exc}")

    if not raw_cards:
        raise HTTPException(status_code=502, detail="The model returned no flashcards.")

    _ensure_flashcards_table()
    now = _now()
    created_count = 0
    with session_scope() as session:
        for item in raw_cards[: body.count]:
            if not isinstance(item, dict):
                continue
            front = str(item.get("front") or "").strip()
            back = str(item.get("back") or "").strip()
            if not front or not back:
                continue
            ts = str(item.get("timestamp") or "00:00").strip()[:16] or "00:00"
            sec = parse_timestamp(ts)
            ch_idx = None
            ch_title = str(item.get("chapter_title") or "").strip()[:255]
            if chapters:
                for i, ch in enumerate(chapters):
                    if parse_timestamp(ch.get("timestamp", "00:00")) <= sec:
                        ch_idx = i
                if ch_idx is not None and not ch_title:
                    ch_title = str(chapters[ch_idx].get("title") or "")[:255]
            session.add(
                LectureFlashcard(
                    id=str(uuid.uuid4()),
                    video_id=body.video_id,
                    user_id=owner_id,
                    chapter_index=ch_idx,
                    chapter_title=ch_title,
                    front=front,
                    back=back,
                    source_timestamp=ts,
                    status="new",
                    review_count=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            created_count += 1

    cards = _list_cards_for_user(body.video_id, owner_id)
    return {"created": created_count, "cards": cards, "stats": _deck_stats(cards)}


@router.put("/api/flashcards/{card_id}/status")
def update_flashcard_status(card_id: str, body: FlashcardStatusRequest, request: Request):
    status = body.status.strip().lower()
    if status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(ALLOWED_STATUSES)}")
    owner_id = _owner_id(request)
    _ensure_flashcards_table()
    with session_scope() as session:
        row = session.get(LectureFlashcard, card_id)
        if row is None or row.user_id != owner_id:
            raise HTTPException(status_code=404, detail="Flashcard not found")
        row.status = status
        row.review_count = int(row.review_count or 0) + 1
        row.updated_at = _now()
        updated = _card_to_dict(row)
        video_id = row.video_id
    cards = _list_cards_for_user(video_id, owner_id)
    return {"card": updated, "stats": _deck_stats(cards)}


@router.delete("/api/flashcards/{card_id}")
def delete_flashcard(card_id: str, request: Request):
    owner_id = _owner_id(request)
    _ensure_flashcards_table()
    with session_scope() as session:
        row = session.get(LectureFlashcard, card_id)
        if row is None or row.user_id != owner_id:
            raise HTTPException(status_code=404, detail="Flashcard not found")
        video_id = row.video_id
        session.delete(row)
    cards = _list_cards_for_user(video_id, owner_id)
    return {"deleted": card_id, "stats": _deck_stats(cards)}


@router.delete("/api/flashcards/video/{video_id}")
def clear_flashcard_deck(video_id: str, request: Request):
    _check_video_id(video_id)
    owner_id = _owner_id(request)
    _ensure_flashcards_table()
    with session_scope() as session:
        rows = session.scalars(
            select(LectureFlashcard).where(
                LectureFlashcard.video_id == video_id,
                LectureFlashcard.user_id == owner_id,
            )
        ).all()
        for r in rows:
            session.delete(r)
    return {"cleared": True, "cards": [], "stats": _deck_stats([])}


# ---------- Feature 3: Export Study Pack PDF ----------

def _register_unicode_font() -> str:
    for font_name, candidates in [
        ("LectureUnicode", [
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/tahoma.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]),
    ]:
        for candidate in candidates:
            if os.path.exists(candidate):
                try:
                    if font_name not in pdfmetrics.getRegisteredFontNames():
                        pdfmetrics.registerFont(TTFont(font_name, candidate))
                    return font_name
                except Exception:
                    continue
    return "Helvetica"


def _shape_text(text: str) -> str:
    if not text:
        return ""
    has_arabic = any("\u0600" <= ch <= "\u06FF" for ch in text)
    if has_arabic:
        try:
            import arabic_reshaper
            from bidi.algorithm import get_display

            lines = [get_display(arabic_reshaper.reshape(line)) for line in str(text).splitlines()]
            return "<br/>".join(xml_escape(l) for l in lines)
        except Exception:
            pass
    return "<br/>".join(xml_escape(line) for line in str(text).splitlines())


def _load_video_overview(video_id: str) -> str:
    overview_dir = BASE_DIR / "static" / "summaries" / "overviews" / video_id
    if overview_dir.exists():
        for p in sorted(overview_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                text = str(data.get("summary") or data.get("overview") or "").strip()
                if text:
                    return text
            except Exception:
                continue
    return ""


def _load_review_questions(video_id: str, limit: int = 10) -> list[dict]:
    folder = BASE_DIR / "static" / "quizzes" / video_id
    if not folder.exists():
        return []
    questions: list[dict] = []
    for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            quiz = json.loads(path.read_text(encoding="utf-8"))
            for q in quiz.get("questions") or []:
                questions.append(q)
                if len(questions) >= limit:
                    return questions
        except Exception:
            continue
    return questions


@router.get("/api/study-pack/{video_id}/pdf")
def export_study_pack_pdf(video_id: str, request: Request, format: str = "pdf"):
    _check_video_id(video_id)
    owner_id = _owner_id(request)

    video_title = video_id
    try:
        with session_scope() as session:
            v = session.get(LectureVideo, video_id)
            if v and v.title:
                video_title = v.title
    except Exception:
        pass

    chapters = _load_chapters(video_id)
    kept_chapters = [ch for ch in chapters if not ch.get("skipped")]
    skipped_chapters_count = len(chapters) - len(kept_chapters)

    notes_text = ""
    notes_summary = ""
    try:
        with session_scope() as session:
            note_row = session.get(LectureNote, f"{video_id}:{owner_id}")
            if note_row:
                notes_text = (note_row.notes or "").strip()
                notes_summary = (note_row.summary or "").strip()
    except Exception:
        pass

    overview = notes_summary or _load_video_overview(video_id)
    cards = _list_cards_for_user(video_id, owner_id)
    review_questions = _load_review_questions(video_id, limit=10)

    font_name = _register_unicode_font()
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "StudyTitle",
        parent=styles["Title"],
        fontName=font_name,
        fontSize=20,
        leading=25,
        textColor=colors.HexColor("#1e293b"),
        spaceAfter=6,
    )
    meta_style = ParagraphStyle(
        "StudyMeta",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#475569"),
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        "StudyH2",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=13.5,
        leading=18,
        textColor=colors.HexColor("#1d4ed8"),
        spaceBefore=12,
        spaceAfter=6,
    )
    h3_style = ParagraphStyle(
        "StudyH3",
        parent=styles["Heading3"],
        fontName=font_name,
        fontSize=11,
        leading=15,
        textColor=colors.HexColor("#0f172a"),
        spaceBefore=8,
        spaceAfter=3,
    )
    body_style = ParagraphStyle(
        "StudyBody",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#1e293b"),
        spaceAfter=5,
    )

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=0.65 * inch,
        rightMargin=0.65 * inch,
        topMargin=0.65 * inch,
        bottomMargin=0.65 * inch,
        title=f"Study Pack - {video_title}",
    )

    story = []
    story.append(Paragraph(_shape_text(f"LectureSeek Study Pack: {video_title}"), title_style))
    meta_line = (
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}  |  "
        f"Important Chapters: {len(kept_chapters)} kept"
        + (f" ({skipped_chapters_count} auto-skipped excluded)" if skipped_chapters_count else "")
        + f"  |  Flashcards: {len(cards)}"
    )
    story.append(Paragraph(_shape_text(meta_line), meta_style))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1"), spaceAfter=10))

    # 1. Summary
    story.append(Paragraph("1. Lecture Summary", h2_style))
    if overview:
        story.append(Paragraph(_shape_text(overview), body_style))
    else:
        story.append(Paragraph("No overall lecture summary has been generated yet.", body_style))

    # 2. Important Chapters (excluding skipped)
    story.append(Paragraph("2. Important Chapters & Key Sections", h2_style))
    if kept_chapters:
        for idx, ch in enumerate(kept_chapters, start=1):
            ts = ch.get("timestamp", "00:00")
            title = ch.get("title", f"Chapter {idx}")
            story.append(Paragraph(_shape_text(f"{idx}. [{ts}] {title}"), h3_style))
            if ch.get("summary"):
                story.append(Paragraph(_shape_text(ch["summary"]), body_style))
            kept_sections = [s for s in (ch.get("sections") or []) if not s.get("skipped")]
            for sec in kept_sections:
                s_ts = sec.get("timestamp", "")
                s_title = sec.get("title", "")
                s_sum = sec.get("summary", "")
                line = f"• [{s_ts}] {s_title}" + (f" — {s_sum}" if s_sum else "")
                story.append(Paragraph(_shape_text(line), body_style))
    else:
        story.append(Paragraph("No active chapters found (or all chapters were skipped).", body_style))

    # 3. Personal Notes
    story.append(Paragraph("3. Personal Study Notes", h2_style))
    if notes_text:
        story.append(Paragraph(_shape_text(notes_text), body_style))
    else:
        story.append(Paragraph("No personal notes saved for this lecture yet.", body_style))

    # 4. Flashcards & Review Questions
    story.append(Paragraph("4. Review Flashcards & Practice Questions", h2_style))
    if cards:
        table_rows = [["Time", "Prompt / Question", "Answer", "Status"]]
        for c in cards[:30]:
            table_rows.append([
                Paragraph(_shape_text(c["source_timestamp"]), body_style),
                Paragraph(_shape_text(c["front"]), body_style),
                Paragraph(_shape_text(c["back"]), body_style),
                Paragraph(_shape_text(c["status"].title()), body_style),
            ])
        tbl = Table(table_rows, colWidths=[0.65 * inch, 2.35 * inch, 3.15 * inch, 0.85 * inch], repeatRows=1)
        tbl.setStyle(
            TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1d4ed8")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), font_name),
                ("FONTSIZE", (0, 0), (-1, 0), 9.5),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ])
        )
        story.append(tbl)
        story.append(Spacer(1, 8))

    if review_questions:
        story.append(Paragraph("Practice Quiz Questions", h3_style))
        for i, q in enumerate(review_questions, start=1):
            ts = (q.get("source") or {}).get("timestamp", "00:00")
            ans = q.get("correct_answer") or q.get("model_answer") or ""
            q_line = f"Q{i} [{ts}]: {q.get('question', '')}"
            story.append(Paragraph(_shape_text(q_line), body_style))
            if ans:
                story.append(Paragraph(_shape_text(f"   Answer: {ans}"), meta_style))
    elif not cards:
        story.append(Paragraph("Generate flashcards or a quiz to include practice questions in this pack.", body_style))

    doc.build(story)
    pdf_bytes = buffer.getvalue()
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
        raise HTTPException(status_code=500, detail="Generated PDF was empty.")
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", video_id)
    if format == "base64":
        return {
            "filename": f"StudyPack_{safe_name}.pdf",
            "content_type": "application/pdf",
            "data_base64": base64.b64encode(pdf_bytes).decode("ascii"),
        }
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    try:
        tmp.write(pdf_bytes)
        tmp.flush()
    finally:
        tmp.close()

    def _cleanup(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    return FileResponse(
        tmp.name,
        media_type="application/pdf",
        filename=f"StudyPack_{safe_name}.pdf",
        background=BackgroundTask(_cleanup, tmp.name),
    )
