"""Bridge between the AI quiz generator and the LMS quiz editor.

The generator (``processors/quiz_generator.py``) checks every question against the lecture
transcript and slides. This module converts its output into the LMS question format so the
instructor reviews the questions in the normal quiz editor, edits them, and saves a draft quiz
that is stored in the database, published by the instructor, and graded in the gradebook.
"""
import json
from pathlib import Path

DEFAULT_TYPES = ("mcq", "true_false", "fill_in_blank", "short_answer")
POINTS = {"mcq": 1.0, "true_false": 1.0, "fill_in_blank": 1.0, "short_answer": 2.0}


def to_lms_question(item):
    """Convert one generated question to the LMS shape (or None if it cannot be represented)."""
    kind = item.get("type")
    prompt = str(item.get("question", "")).strip()
    if not prompt:
        return None
    source = item.get("source") or {}
    question = {
        "prompt": prompt,
        "points": POINTS.get(kind, 1.0),
        "explanation": str(item.get("explanation", "")).strip(),
        "source_timestamp": str(source.get("timestamp", "")).strip(),
        "source_text": str(source.get("text", "")).strip(),
        "requires_review": True,
    }
    if kind == "mcq":
        options = item.get("options") or []
        texts = [str(option.get("text", "")).strip() for option in options]
        by_key = {str(option.get("key", "")).upper(): str(option.get("text", "")).strip() for option in options}
        answer = by_key.get(str(item.get("correct_answer", "")).upper())
        if len(texts) < 2 or not answer or answer not in texts:
            return None
        question.update(kind="multiple_choice", options=texts, answer=answer)
    elif kind == "true_false":
        value = str(item.get("correct_answer", "")).strip().lower()
        if value not in ("true", "false"):
            return None
        question.update(kind="true_false", options=["True", "False"], answer="True" if value == "true" else "False")
    elif kind == "fill_in_blank":
        accepted = [str(a).strip() for a in item.get("acceptable_answers") or [] if str(a).strip()]
        correct = str(item.get("correct_answer", "")).strip()
        if not correct:
            return None
        question.update(kind="short_answer", options=[],
                        reference="Accepted answers: " + " / ".join(dict.fromkeys([correct] + accepted)))
    elif kind == "short_answer":
        model_answer = str(item.get("model_answer", "")).strip()
        points = [str(p).strip() for p in item.get("key_points") or [] if str(p).strip()]
        if not model_answer:
            return None
        reference = model_answer
        if points:
            reference += "\nKey points: " + "; ".join(points)
        question.update(kind="short_answer", options=[], reference=reference)
    else:
        return None
    return question


def lecture_ai_suggestions(base_dir, video_id, scope_type="full", chapter_index=None, difficulty="medium",
                           bloom="understand", count=6, question_types=None, generator=None):
    """Generate a quiz for one lecture video and return LMS-format questions plus scope details."""
    if generator is None:
        from processors.quiz_generator import generate_quiz as generator
    types = tuple(question_types or DEFAULT_TYPES)
    quiz = generator(Path(base_dir), video_id, scope_type, chapter_index, None, types, difficulty, count, bloom)
    questions = [q for q in (to_lms_question(item) for item in quiz.get("questions", [])) if q]
    if not questions:
        raise ValueError("The AI did not produce any usable questions for this lecture.")
    return {"questions": questions, "scope": quiz.get("scope", {}), "metadata": quiz.get("metadata", {}),
            "config": quiz.get("config", {})}


def save_question_notes(db, quiz_id, pairs):
    """Store the instructor-only details for questions. ``pairs`` is [(question_id, question dict)]."""
    db.execute("DELETE FROM question_notes WHERE quiz_id=?", (quiz_id,))
    rows = []
    for question_id, question in pairs:
        if not isinstance(question, dict):
            continue
        note = {key: str(question.get(key) or "").strip()[:4000]
                for key in ("explanation", "reference", "source_timestamp", "source_text")}
        if any(note.values()):
            rows.append((question_id, quiz_id, note["explanation"], note["reference"],
                         note["source_timestamp"][:16], note["source_text"]))
    if rows:
        db.executemany(
            """INSERT INTO question_notes(question_id,quiz_id,explanation,reference,source_timestamp,source_text)
               VALUES(?,?,?,?,?,?)""", rows)


def load_question_notes(db, quiz_id):
    """{question_id: {explanation, reference, source_timestamp, source_text}} for one quiz."""
    rows = db.execute(
        """SELECT question_id,explanation,reference,source_timestamp,source_text
           FROM question_notes WHERE quiz_id=?""", (quiz_id,)).fetchall()
    return {row["question_id"]: {key: row[key] for key in
                                 ("explanation", "reference", "source_timestamp", "source_text")}
            for row in rows}


def notes_json(notes):
    return json.dumps(notes, ensure_ascii=False)
