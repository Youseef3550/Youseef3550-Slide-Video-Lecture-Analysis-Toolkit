"""Quiz API routes.

Add these two lines to main.py, right after the line that creates `app = FastAPI(...)`
(the quiz router is already there from before; keep it):

    from quiz_routes import router as quiz_router
    app.include_router(quiz_router)
"""

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import lecture_db
from processors.quiz_generator import (
    BLOOM_GUIDE,
    QUESTION_TYPES,
    call_gemini,
    generate_quiz,
    save_quiz,
    student_view,
)
from processors.quiz_processor import parse_timestamp

BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_BASE_DIR = BASE_DIR
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
PASS_THRESHOLD = 0.7
WEAK_THRESHOLD = 0.6
PARTIAL_SCORES = (0.0, 0.5, 0.8, 1.0)

router = APIRouter(prefix="/api/quiz", tags=["quiz"])


def effective_role(request: Request, role: Optional[str] = None) -> str:
    """The caller's role comes from the LMS login. Not signed in means student.

    The ``role`` URL parameter can only lower access (an instructor previewing as a student);
    ``role=instructor`` from the URL grants nothing.
    """
    import instructor_lms
    try:
        actual = instructor_lms.current_user(request)["role"]
    except HTTPException:
        actual = "student"
    return "student" if role == "student" else actual


class GenerateRequest(BaseModel):
    video_id: str
    scope_type: str = "chapter"
    chapter_index: Optional[int] = None
    section_index: Optional[int] = None
    question_types: list[str] = Field(default_factory=lambda: list(QUESTION_TYPES))
    difficulty: str = "medium"
    bloom: str = "understand"
    count: int = Field(default=6, ge=1, le=20)


class SubmitRequest(BaseModel):
    answers: dict[str, str]
    student_name: str = "Student"
    idempotency_key: Optional[str] = None


class PublishToCourseRequest(BaseModel):
    video_id: str
    course_id: str
    publish_lms: bool = True
    checkpoint_seconds: Optional[float] = Field(default=None, ge=0.0, le=86400.0)


class GradeAttemptRequest(BaseModel):
    percentage: float = Field(ge=0.0, le=100.0)
    grade: Optional[str] = None
    overall_feedback: Optional[str] = None


def _check_video_id(video_id):
    if not VIDEO_ID_PATTERN.match(video_id):
        raise HTTPException(status_code=400, detail="Invalid video_id")


def _quiz_folder(video_id):
    return BASE_DIR / "static" / "quizzes" / video_id


def _load_full_quiz(video_id, quiz_id):
    _check_video_id(video_id)
    try:
        uuid.UUID(quiz_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid quiz_id")
    path = _quiz_folder(video_id) / f"{quiz_id}.json"
    if path.exists():
        quiz = json.loads(path.read_text(encoding="utf-8"))
    else:
        quiz = lecture_db.get_ai_quiz_record(video_id, quiz_id)
        if quiz is None:
            raise HTTPException(status_code=404, detail="Quiz not found")
    # Merge DB link fields if present
    try:
        db_rec = lecture_db.get_ai_quiz_record(video_id, quiz_id)
    except Exception:
        db_rec = None
    if db_rec:
        if db_rec.get("course_id") and not quiz.get("course_id"):
            quiz["course_id"] = db_rec["course_id"]
        if db_rec.get("lms_quiz_id") and not quiz.get("lms_quiz_id"):
            quiz["lms_quiz_id"] = db_rec["lms_quiz_id"]
        if db_rec.get("published") and not quiz.get("published"):
            quiz["published"] = db_rec["published"]
    return quiz


def _attempt_files(video_id, quiz_id):
    """Attempts for one quiz, oldest first, as (path, data) pairs."""
    folder = _quiz_folder(video_id) / "attempts"
    if not folder.exists():
        return []
    found = []
    for path in folder.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("quiz_id") == quiz_id:
            found.append((path, data))
    return sorted(found, key=lambda pair: pair[1]["submitted_at"])


def _load_chapters(video_id):
    path = BASE_DIR / "static" / "summaries" / f"{video_id}.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _chapter_for(seconds, chapters):
    index = None
    for i, chapter in enumerate(chapters):
        if parse_timestamp(chapter["timestamp"]) <= seconds:
            index = i
    return index


def _weak_chapters(attempt, chapters, threshold=WEAK_THRESHOLD):
    """Chapters whose average score in this attempt is below the threshold."""
    buckets = {}
    for result in attempt["results"]:
        if result["score"] is None:
            continue
        index = _chapter_for(parse_timestamp(result["source"]["timestamp"]), chapters)
        if index is not None:
            buckets.setdefault(index, []).append(result["score"])

    weak = []
    for index, scores in sorted(buckets.items()):
        average = sum(scores) / len(scores)
        if average < threshold:
            weak.append({
                "chapter_index": index,
                "title": chapters[index]["title"],
                "timestamp": chapters[index]["timestamp"],
                "average": round(average, 2),
                "questions": len(scores),
            })
    return weak


def _letter(percentage):
    if percentage >= 90:
        return "A"
    if percentage >= 80:
        return "B"
    if percentage >= 70:
        return "C"
    if percentage >= 60:
        return "D"
    return "F"


def _grade_short_answer(question, answer):
    if not answer:
        return {
            "score": 0.0,
            "feedback": "No answer was written.",
            "missing_points": question["key_points"],
        }
    prompt = (
        "Grade a student's short answer against the model answer and the key points.\n"
        f"Question: {question['question']}\n"
        f"Model answer: {question['model_answer']}\n"
        f"Key points: {'; '.join(question['key_points'])}\n"
        f"Student answer: {answer}\n\n"
        "Score from 0.0 to 1.0. 1.0 covers every key point, about 0.5 covers half, "
        "0.0 is wrong or off topic.\n"
        'Return only JSON like {"score": 0.5, "feedback": "2 to 3 sentences, specific and encouraging", '
        '"missing_points": ["..."]}'
    )
    try:
        text = call_gemini(prompt, temperature=0.2).strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        data = json.loads(text)
        score = min(1.0, max(0.0, float(data.get("score", 0))))
        return {
            "score": round(score, 2),
            "feedback": str(data.get("feedback", "")).strip(),
            "missing_points": [str(p) for p in data.get("missing_points", [])],
        }
    except Exception:
        return {
            "score": None,
            "feedback": "This answer could not be graded automatically. Try again later.",
            "missing_points": [],
        }


def _judge_fill(question, answer):
    """Partial credit for a fill-in answer that is not an accepted word. Returns (score or None, feedback)."""
    prompt = (
        "A student answered a fill-in-the-blank question. Decide how close the answer is to the correct term.\n"
        f"Question: {question['question']}\n"
        f"Correct answer: {question['correct_answer']}\n"
        f"Student answer: {answer}\n\n"
        "Score: 1.0 = same meaning as the correct answer, 0.8 = a correct synonym or a more specific correct term, "
        "0.5 = related but incomplete, 0.0 = wrong.\n"
        'Return only JSON like {"score": 0.8, "feedback": "one short sentence"}'
    )
    try:
        text = call_gemini(prompt, temperature=0.2).strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        data = json.loads(text)
        raw_score = min(1.0, max(0.0, float(data.get("score", 0))))
        snapped = min(PARTIAL_SCORES, key=lambda allowed: abs(allowed - raw_score))
        return snapped, str(data.get("feedback", "")).strip()
    except Exception:
        return None, "This answer could not be checked automatically. Try again later."


def _grade(question, answer):
    qtype = question["type"]
    result = {
        "question_id": question["id"],
        "type": qtype,
        "student_answer": answer,
        "source": question["source"],
        "score": None,
        "is_correct": None,
        "feedback": "",
    }

    if qtype in ("mcq", "true_false"):
        correct = question["correct_answer"]
        is_correct = answer.lower() == correct.lower()
        result["correct_answer"] = correct
        result["score"] = 1.0 if is_correct else 0.0
        result["is_correct"] = is_correct
        result["feedback"] = "Correct." if is_correct else f"Wrong. The answer is {correct}."
        return result

    if qtype == "fill_in_blank":
        result["correct_answer"] = question["correct_answer"]
        accepted = {a.lower() for a in question["acceptable_answers"]}
        if not answer:
            score, feedback = 0.0, f"No answer was written. The answer is {question['correct_answer']}."
        elif answer.lower() in accepted:
            score, feedback = 1.0, "Correct."
        else:
            score, feedback = _judge_fill(question, answer)
            if score is None:
                result["feedback"] = feedback
                return result
            feedback = (feedback or "").split(". ")[0][:160] or f"The answer is {question['correct_answer']}."
        result["score"] = score
        result["is_correct"] = score >= PASS_THRESHOLD
        result["feedback"] = feedback
        return result

    graded = _grade_short_answer(question, answer)
    result.update(
        score=graded["score"],
        feedback=graded["feedback"],
        missing_points=graded["missing_points"],
        model_answer=question["model_answer"],
    )
    if graded["score"] is not None:
        result["is_correct"] = graded["score"] >= PASS_THRESHOLD
    return result


def _fallback_feedback(percentage, grade, weak):
    if weak:
        overall = f"You scored {percentage}% (grade {grade}). Focus on: " + ", ".join(w["title"] for w in weak) + "."
    else:
        overall = f"You scored {percentage}% (grade {grade}). No chapter needs extra review."
    recommendations = [
        {"topic": w["title"], "timestamp": w["timestamp"], "reason": f"{round(w['average'] * 100)}% on this chapter"}
        for w in weak
    ]
    return overall, recommendations


def _overall_feedback(quiz, results, percentage, grade, weak):
    """One AI call for overall feedback and study recommendations. Falls back to a local summary."""
    questions = {q["id"]: q for q in quiz["questions"]}
    lines = []
    for r in results:
        q = questions.get(r["question_id"], {})
        score = "not graded" if r["score"] is None else r["score"]
        verdict = "correct" if r["is_correct"] else "wrong"
        lines.append(f"- {r['question_id']} [{r['type']}] {q.get('question', '')} | {verdict} (score {score}) | "
                     f"timestamp {r['source']['timestamp']}")
    correct = sum(1 for r in results if r["is_correct"])
    total = len(results)
    prompt = (
        "You are a strict but fair tutor reviewing a student's quiz result.\n"
        f"Quiz: {quiz['scope']['title']}. Result: {correct} of {total} questions correct, "
        f"score {percentage}% (grade {grade}).\n"
        "Questions:\n" + "\n".join(lines) + "\n\n"
        "Rules:\n"
        "- Start with the actual result. Do not praise more than the result justifies.\n"
        "- Praise only if the score is 80% or higher. Below 60%, be direct and say clearly what went wrong.\n"
        "- Keep the overall text to one or two short sentences. Put the detail of each wrong answer in the recommendations.\n"
        "- Then give up to 5 study recommendations, each with a topic, the lecture timestamp (MM:SS) to review, "
        "and a short reason.\n"
        "- Do not invent facts that are not in the questions above.\n"
        'Return only JSON like {"overall": "...", "recommendations": [{"topic": "...", "timestamp": "MM:SS", "reason": "..."}]}'
    )
    try:
        text = call_gemini(prompt, temperature=0.2).strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        data = json.loads(text)
        overall = str(data.get("overall", "")).strip()
        recommendations = []
        for item in data.get("recommendations", [])[:5]:
            if isinstance(item, dict):
                recommendations.append({
                    "topic": str(item.get("topic", "")).strip(),
                    "timestamp": str(item.get("timestamp", "")).strip(),
                    "reason": str(item.get("reason", "")).strip(),
                })
        if overall:
            return overall, recommendations
    except Exception:
        pass
    return _fallback_feedback(percentage, grade, weak)


def _map_lms_question_kind(qtype: str) -> str:
    if qtype == "mcq":
        return "multiple_choice"
    if qtype == "true_false":
        return "true_false"
    return "short_answer"


def _sync_lms_quiz(db, instructor_lms, quiz: dict, course_id: str, publish_lms: bool) -> str:
    now = instructor_lms._now()
    lms_quiz_id = quiz.get("lms_quiz_id") or instructor_lms._id()
    title = (quiz.get("scope", {}).get("title") or "Lecture quiz")[:200]
    status = "published" if publish_lms else "draft"

    existing = db.execute("SELECT id FROM quizzes WHERE id=?", (lms_quiz_id,)).fetchone()
    if existing is None:
        db.execute(
            """INSERT INTO quizzes(id,course_id,title,due_at,status,created_at,time_limit_minutes,attempt_limit)
               VALUES(?,?,?,?,?,?,?,?)""",
            (lms_quiz_id, course_id, title, None, status, now, None, 5),
        )
    else:
        db.execute(
            "UPDATE quizzes SET course_id=?,title=?,status=? WHERE id=?",
            (course_id, title, status, lms_quiz_id),
        )

    has_subs = db.execute("SELECT 1 FROM submissions WHERE quiz_id=? LIMIT 1", (lms_quiz_id,)).fetchone()
    if not has_subs:
        db.execute("DELETE FROM questions WHERE quiz_id=?", (lms_quiz_id,))
        questions = quiz.get("questions") or []
        n = max(1, len(questions))
        per_q = round(10.0 / n, 4)
        for idx, q in enumerate(questions):
            pts = round(10.0 - per_q * (n - 1), 4) if idx == n - 1 else per_q
            raw_opts = q.get("options") or []
            opts = [
                f"{o.get('key')}: {o.get('text')}" if isinstance(o, dict) else str(o)
                for o in raw_opts
            ]
            answer_key = str(q.get("correct_answer") or q.get("model_answer") or "")
            qid = f"{lms_quiz_id}:{q.get('id', idx)}"
            db.execute(
                """INSERT INTO questions(id,quiz_id,prompt,kind,options_json,answer_key,points,position)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    qid,
                    lms_quiz_id,
                    str(q.get("question") or "")[:2000],
                    _map_lms_question_kind(q.get("type", "short_answer")),
                    json.dumps(opts, ensure_ascii=False),
                    answer_key,
                    pts,
                    idx,
                ),
            )
    return lms_quiz_id


@router.post("/generate")
def generate(req: GenerateRequest, request: Request, role: str = Depends(effective_role)):
    """Create a quiz from a chapter or section. Returns the student view (no answers)."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Sign in as an instructor to generate quizzes")
    _check_video_id(req.video_id)
    unknown = [t for t in req.question_types if t not in QUESTION_TYPES]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown question types: {unknown}")
    if req.bloom not in BLOOM_GUIDE:
        raise HTTPException(status_code=400, detail=f"bloom must be one of {list(BLOOM_GUIDE)}")
    try:
        quiz = generate_quiz(
            BASE_DIR,
            req.video_id,
            req.scope_type,
            req.chapter_index,
            req.section_index,
            tuple(req.question_types),
            req.difficulty,
            req.count,
            req.bloom,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="This video has no transcript or chapters yet")
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"AI provider error: {error}")

    quiz["published"] = False
    save_quiz(BASE_DIR, req.video_id, quiz)
    import instructor_lms
    user = instructor_lms.optional_current_user(request)
    try:
        lecture_db.ensure_tables()
        lecture_db.save_ai_quiz_record(
            req.video_id,
            quiz,
            created_by=user["id"] if user else None,
        )
    except Exception:
        pass
    return student_view(quiz)


@router.get("/list")
def list_quizzes(video_id: str, role: str = Depends(effective_role)):
    """Saved quizzes for one video, newest first."""
    _check_video_id(video_id)
    folder = _quiz_folder(video_id)
    by_id: dict[str, dict] = {}
    if folder.exists():
        for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            quiz = json.loads(path.read_text(encoding="utf-8"))
            published = quiz.get("published", True)
            if role == "student" and not published:
                continue
            by_id[quiz["quiz_id"]] = {
                "quiz_id": quiz["quiz_id"],
                "published": published,
                "checkpoint_seconds": quiz.get("checkpoint_seconds"),
                "course_id": quiz.get("course_id"),
                "lms_quiz_id": quiz.get("lms_quiz_id"),
                "title": quiz["scope"]["title"],
                "difficulty": quiz["config"]["difficulty"],
                "bloom": quiz["config"].get("bloom"),
                "question_count": len(quiz["questions"]),
                "created_at": quiz["metadata"]["created_at"],
            }
    try:
        for quiz in lecture_db.list_ai_quiz_records(video_id, include_unpublished=(role != "student")):
            qid = quiz["quiz_id"]
            if qid not in by_id:
                by_id[qid] = {
                    "quiz_id": qid,
                    "published": quiz.get("published", False),
                    "checkpoint_seconds": quiz.get("checkpoint_seconds"),
                    "course_id": quiz.get("course_id"),
                    "lms_quiz_id": quiz.get("lms_quiz_id"),
                    "title": quiz["scope"]["title"],
                    "difficulty": quiz["config"]["difficulty"],
                    "bloom": quiz["config"].get("bloom"),
                    "question_count": len(quiz["questions"]),
                    "created_at": quiz["metadata"]["created_at"],
                }
            else:
                by_id[qid]["published"] = quiz.get("published", by_id[qid]["published"])
                by_id[qid]["course_id"] = quiz.get("course_id") or by_id[qid].get("course_id")
                by_id[qid]["lms_quiz_id"] = quiz.get("lms_quiz_id") or by_id[qid].get("lms_quiz_id")
    except Exception:
        pass
    items = list(by_id.values())
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return items


@router.get("/progress")
def student_progress(video_id: str):
    """Every attempt for this video across quizzes, oldest first, with the change since the first attempt."""
    _check_video_id(video_id)
    attempts = []
    folder = _quiz_folder(video_id)
    if folder.exists():
        for quiz_path in folder.glob("*.json"):
            quiz = json.loads(quiz_path.read_text(encoding="utf-8"))
            for _, data in _attempt_files(video_id, quiz["quiz_id"]):
                attempts.append({
                    "quiz_id": quiz["quiz_id"],
                    "title": quiz["scope"]["title"],
                    "attempt_id": data["attempt_id"],
                    "submitted_at": data["submitted_at"],
                    "percentage": data["score"]["percentage"],
                    "grade": data["score"].get("grade"),
                })
    attempts.sort(key=lambda a: a["submitted_at"])
    if not attempts:
        return {"attempts": [], "count": 0, "average": None, "change_since_first": None}
    average = round(sum(a["percentage"] for a in attempts) / len(attempts), 1)
    change = round(attempts[-1]["percentage"] - attempts[0]["percentage"], 1) if len(attempts) > 1 else None
    return {"attempts": attempts, "count": len(attempts), "average": average, "change_since_first": change}


@router.get("/checkpoints")
def list_quiz_checkpoints(video_id: str, role: str = Depends(effective_role)):
    """Published (or draft for instructors) quizzes that have an in-video checkpoint timestamp."""
    _check_video_id(video_id)
    items = list_quizzes(video_id=video_id, role=role)
    cps = [
        {
            "quiz_id": item["quiz_id"],
            "title": item["title"],
            "checkpoint_seconds": float(item["checkpoint_seconds"]),
            "course_id": item.get("course_id"),
            "published": item.get("published", True),
        }
        for item in items
        if item.get("checkpoint_seconds") is not None
    ]
    cps.sort(key=lambda c: c["checkpoint_seconds"])
    return cps



@router.get("/analytics")
def instructor_quiz_analytics(video_id: str, role: str = Depends(effective_role)):
    """Aggregate ai_quiz_attempts with chapters to highlight hardest chapters and questions."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can view quiz analytics")
    _check_video_id(video_id)
    chapters = _load_chapters(video_id)

    quizzes_by_id: dict[str, dict] = {}
    folder = _quiz_folder(video_id)
    if folder.exists():
        for path in folder.glob("*.json"):
            try:
                qdata = json.loads(path.read_text(encoding="utf-8"))
                quizzes_by_id[qdata["quiz_id"]] = qdata
            except Exception:
                continue
    try:
        for qdata in lecture_db.list_ai_quiz_records(video_id, include_unpublished=True):
            quizzes_by_id.setdefault(qdata["quiz_id"], qdata)
    except Exception:
        pass

    attempts_by_id: dict[str, dict] = {}
    attempts_dir = folder / "attempts"
    if attempts_dir.exists():
        for path in attempts_dir.glob("*.json"):
            try:
                adata = json.loads(path.read_text(encoding="utf-8"))
                attempts_by_id[adata["attempt_id"]] = adata
            except Exception:
                continue
    try:
        for adata in lecture_db.list_ai_quiz_attempt_records(video_id):
            attempts_by_id.setdefault(adata["attempt_id"], adata)
    except Exception:
        pass

    attempts = list(attempts_by_id.values())
    if not attempts:
        return {
            "overall": {"total_quizzes": len(quizzes_by_id), "total_attempts": 0, "average_percentage": None, "unique_students": 0},
            "chapters": [],
            "hardest_questions": [],
            "quizzes": [],
        }

    percentages = [float((a.get("score") or {}).get("percentage") or 0.0) for a in attempts]
    students = {str(a.get("student_name") or "Student").strip().lower() for a in attempts}

    chapter_buckets: dict[int, list[float]] = {}
    question_buckets: dict[tuple[str, str], dict] = {}
    quiz_buckets: dict[str, list[float]] = {}

    for att in attempts:
        qid_quiz = str(att.get("quiz_id") or "")
        pct = float((att.get("score") or {}).get("percentage") or 0.0)
        quiz_buckets.setdefault(qid_quiz, []).append(pct)
        quiz_obj = quizzes_by_id.get(qid_quiz) or {}
        q_lookup = {q.get("id"): q for q in (quiz_obj.get("questions") or [])}

        for r in att.get("results") or []:
            score = r.get("score")
            if score is None:
                continue
            score = float(score)
            ts = ((r.get("source") or {}).get("timestamp") or "00:00")
            ch_idx = _chapter_for(parse_timestamp(ts), chapters) if chapters else None
            if ch_idx is not None:
                chapter_buckets.setdefault(ch_idx, []).append(score)

            ques_id = str(r.get("question_id") or "")
            q_meta = q_lookup.get(ques_id) or {}
            key = (qid_quiz, ques_id)
            bucket = question_buckets.setdefault(
                key,
                {
                    "question_id": ques_id,
                    "quiz_id": qid_quiz,
                    "quiz_title": (quiz_obj.get("scope") or {}).get("title") or "Quiz",
                    "question": q_meta.get("question") or f"Question {ques_id}",
                    "timestamp": ts,
                    "chapter_title": chapters[ch_idx]["title"] if ch_idx is not None and ch_idx < len(chapters) else "",
                    "scores": [],
                    "wrong_count": 0,
                },
            )
            bucket["scores"].append(score)
            if r.get("is_correct") is False or score < PASS_THRESHOLD:
                bucket["wrong_count"] += 1

    chapter_stats = []
    for idx, scores in chapter_buckets.items():
        avg = round(100.0 * sum(scores) / len(scores), 1)
        label = "Hard" if avg < 60 else ("Moderate" if avg < 80 else "Strong")
        chapter_stats.append({
            "chapter_index": idx,
            "title": chapters[idx]["title"],
            "timestamp": chapters[idx]["timestamp"],
            "question_results_count": len(scores),
            "average_score": avg,
            "difficulty_label": label,
        })
    chapter_stats.sort(key=lambda item: (item["average_score"], -item["question_results_count"]))

    hardest_questions = []
    for item in question_buckets.values():
        scores = item.pop("scores")
        item["attempts"] = len(scores)
        item["average_score"] = round(100.0 * sum(scores) / len(scores), 1)
        hardest_questions.append(item)
    hardest_questions.sort(key=lambda item: (item["average_score"], -item["wrong_count"]))

    quiz_stats = []
    for qid_quiz, pcts in quiz_buckets.items():
        qobj = quizzes_by_id.get(qid_quiz) or {}
        quiz_stats.append({
            "quiz_id": qid_quiz,
            "title": (qobj.get("scope") or {}).get("title") or "Quiz",
            "attempts": len(pcts),
            "average_percentage": round(sum(pcts) / len(pcts), 1),
        })
    quiz_stats.sort(key=lambda item: item["average_percentage"])

    return {
        "overall": {
            "total_quizzes": len(quizzes_by_id),
            "total_attempts": len(attempts),
            "average_percentage": round(sum(percentages) / len(percentages), 1),
            "unique_students": len(students),
        },
        "chapters": chapter_stats,
        "hardest_questions": hardest_questions[:8],
        "quizzes": quiz_stats,
    }


@router.get("/{quiz_id}")
def get_quiz(quiz_id: str, video_id: str, role: str = Depends(effective_role)):
    """The quiz for a student to answer. Answers are not included."""
    quiz = _load_full_quiz(video_id, quiz_id)
    if role == "student" and not quiz.get("published", True):
        raise HTTPException(status_code=404, detail="This quiz is not published yet")
    return student_view(quiz)


@router.post("/{quiz_id}/publish-to-course")
def publish_quiz_to_course(
    quiz_id: str,
    body: PublishToCourseRequest,
    request: Request,
    role: str = Depends(effective_role),
):
    """Publish an AI quiz to an LMS course so student attempts sync into the LMS gradebook."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can publish quizzes to a course")
    import instructor_lms
    user = instructor_lms.current_user(request)
    quiz = _load_full_quiz(body.video_id, quiz_id)

    with instructor_lms._connect() as db:
        instructor_lms._course(db, body.course_id, user, instructor=True)
        lms_quiz_id = _sync_lms_quiz(db, instructor_lms, quiz, body.course_id, body.publish_lms)

    quiz["published"] = True
    quiz["course_id"] = body.course_id
    quiz["lms_quiz_id"] = lms_quiz_id
    if body.checkpoint_seconds is not None:
        quiz["checkpoint_seconds"] = round(float(body.checkpoint_seconds), 2)
    path = _quiz_folder(body.video_id) / f"{quiz_id}.json"
    if path.parent.exists():
        path.write_text(json.dumps(quiz, ensure_ascii=False, indent=2), encoding="utf-8")
    lecture_db.ensure_tables()
    lecture_db.save_ai_quiz_record(
        body.video_id,
        quiz,
        created_by=user["id"],
        course_id=body.course_id,
        lms_quiz_id=lms_quiz_id,
    )
    return {
        "quiz_id": quiz_id,
        "video_id": body.video_id,
        "course_id": body.course_id,
        "lms_quiz_id": lms_quiz_id,
        "checkpoint_seconds": quiz.get("checkpoint_seconds"),
        "published": True,
    }


@router.post("/{quiz_id}/submit")
def submit_quiz(
    quiz_id: str,
    video_id: str,
    body: SubmitRequest,
    request: Request,
    role: str = Depends(effective_role),
):
    """Grade the answers, save the attempt, and return feedback, weak chapters and recommendations."""
    quiz = _load_full_quiz(video_id, quiz_id)
    if role == "student" and not quiz.get("published", True):
        raise HTTPException(status_code=403, detail="This quiz is not published yet")
    idem_key = (body.idempotency_key or request.headers.get("X-Idempotency-Key") or "").strip()[:120] or None
    if idem_key:
        for _, existing in _attempt_files(video_id, quiz_id):
            if existing.get("idempotency_key") == idem_key:
                return existing
    results = [_grade(q, body.answers.get(q["id"], "").strip()) for q in quiz["questions"]]

    graded = [r["score"] for r in results if r["score"] is not None]
    percentage = round(100 * sum(graded) / len(graded), 1) if graded else 0.0
    grade = _letter(percentage) if graded else None
    chapters = _load_chapters(video_id)
    for result in results:
        index = _chapter_for(parse_timestamp(result["source"]["timestamp"]), chapters)
        if index is not None:
            result["review"] = {
                "chapter_index": index,
                "title": chapters[index]["title"],
                "timestamp": chapters[index]["timestamp"],
            }
    weak = _weak_chapters({"results": results}, chapters)
    overall, recommendations = _overall_feedback(quiz, results, percentage, grade, weak)

    import instructor_lms
    user = instructor_lms.optional_current_user(request)
    student_id = user["id"] if user else None
    name = (user["name"] if user else body.student_name or "").strip()[:60] or "Student"
    now = datetime.now(timezone.utc).isoformat()
    attempt = {
        "attempt_id": str(uuid.uuid4()),
        "quiz_id": quiz_id,
        "idempotency_key": idem_key,
        "student_name": name,
        "submitted_at": now,
        "score": {"percentage": percentage, "grade": grade, "graded": len(graded), "total": len(results)},
        "overall_feedback": overall,
        "recommendations": recommendations,
        "weak_chapters": weak,
        "results": results,
    }

    lms_submission_id = None
    lms_quiz_id = quiz.get("lms_quiz_id")
    if lms_quiz_id and student_id:
        with instructor_lms._connect() as db:
            max_row = db.execute("SELECT SUM(points) FROM questions WHERE quiz_id=?", (lms_quiz_id,)).fetchone()
            max_grade = float(max_row[0]) if max_row and max_row[0] is not None else 10.0
            scaled_grade = round((percentage / 100.0) * max_grade, 2) if graded else None
            attempt_num = (
                db.execute(
                    "SELECT COUNT(*) FROM submissions WHERE quiz_id=? AND student_id=?",
                    (lms_quiz_id, student_id),
                ).fetchone()[0]
                + 1
            )
            lms_submission_id = instructor_lms._id()
            mapped_answers = {
                f"{lms_quiz_id}:{qid}": ans
                for qid, ans in body.answers.items()
            }
            grading_status = "graded" if len(graded) == len(results) else "pending"
            db.execute(
                """INSERT INTO submissions
                   (id,quiz_id,student_id,answers_json,grade,feedback,submitted_at,started_at,attempt_number,status,grading_status)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    lms_submission_id,
                    lms_quiz_id,
                    student_id,
                    json.dumps(mapped_answers, ensure_ascii=False),
                    scaled_grade,
                    overall,
                    now,
                    now,
                    attempt_num,
                    "submitted",
                    grading_status,
                ),
            )
            if scaled_grade is not None:
                db.execute(
                    """INSERT INTO submission_grade_history
                       (id,submission_id,grade,feedback,grader_id,source,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (instructor_lms._id(), lms_submission_id, scaled_grade, overall, None, "automatic", now),
                )
        attempt["lms_submission_id"] = lms_submission_id

    attempts_dir = _quiz_folder(video_id) / "attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)
    (attempts_dir / f"{attempt['attempt_id']}.json").write_text(
        json.dumps(attempt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    try:
        lecture_db.ensure_tables()
        lecture_db.save_ai_quiz_attempt_record(
            video_id,
            attempt,
            student_id=student_id,
            lms_submission_id=lms_submission_id,
        )
    except Exception:
        pass
    return attempt


@router.put("/{quiz_id}/attempts/{attempt_id}/grade")
def override_attempt_grade(
    quiz_id: str,
    attempt_id: str,
    video_id: str,
    body: GradeAttemptRequest,
    request: Request,
    role: str = Depends(effective_role),
):
    """Instructor grade override for an AI quiz attempt; syncs back to LMS submissions."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can grade attempts")
    import instructor_lms
    user = instructor_lms.current_user(request)
    _load_full_quiz(video_id, quiz_id)

    percentage = round(float(body.percentage), 1)
    letter = (body.grade or "").strip() or _letter(percentage)

    existing_db = None
    for item in lecture_db.list_ai_quiz_attempt_records(video_id, quiz_id):
        if item["attempt_id"] == attempt_id:
            existing_db = item
            break

    file_pair = None
    for path, data in _attempt_files(video_id, quiz_id):
        if data["attempt_id"] == attempt_id:
            file_pair = (path, data)
            break

    if existing_db is None and file_pair is None:
        raise HTTPException(status_code=404, detail="Attempt not found")

    feedback = (
        body.overall_feedback
        if body.overall_feedback is not None
        else (existing_db or file_pair[1]).get("overall_feedback", "")
    )
    lms_submission_id = (existing_db or {}).get("lms_submission_id") or (
        file_pair[1].get("lms_submission_id") if file_pair else None
    )

    updated = lecture_db.update_ai_quiz_attempt_grade_record(
        video_id,
        quiz_id,
        attempt_id,
        percentage=percentage,
        grade=letter,
        overall_feedback=feedback,
    )

    if file_pair is not None:
        path, data = file_pair
        data["score"]["percentage"] = percentage
        data["score"]["grade"] = letter
        data["overall_feedback"] = feedback
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if updated is None:
            updated = data

    if lms_submission_id:
        with instructor_lms._connect() as db:
            sub = db.execute("SELECT quiz_id FROM submissions WHERE id=?", (lms_submission_id,)).fetchone()
            if sub is not None:
                max_row = db.execute("SELECT SUM(points) FROM questions WHERE quiz_id=?", (sub["quiz_id"],)).fetchone()
                max_grade = float(max_row[0]) if max_row and max_row[0] is not None else 10.0
                scaled_grade = round((percentage / 100.0) * max_grade, 2)
                db.execute(
                    "UPDATE submissions SET grade=?,feedback=?,grading_status='graded' WHERE id=?",
                    (scaled_grade, feedback, lms_submission_id),
                )
                db.execute(
                    """INSERT INTO submission_grade_history
                       (id,submission_id,grade,feedback,grader_id,source,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (instructor_lms._id(), lms_submission_id, scaled_grade, feedback, user["id"], "manual", instructor_lms._now()),
                )

    return updated


@router.get("/{quiz_id}/attempts")
def list_attempts(quiz_id: str, video_id: str, role: str = Depends(effective_role)):
    """Every attempt for this quiz, oldest first. Instructors only."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can see the attempts")
    _load_full_quiz(video_id, quiz_id)
    return [
        {
            "attempt_id": data["attempt_id"],
            "student_name": data.get("student_name", "Student"),
            "submitted_at": data["submitted_at"],
            "percentage": data["score"]["percentage"],
            "grade": data["score"].get("grade"),
            "graded": data["score"]["graded"],
            "total": data["score"]["total"],
        }
        for _, data in _attempt_files(video_id, quiz_id)
    ]


@router.get("/{quiz_id}/summary")
def quiz_summary(quiz_id: str, video_id: str):
    """Result of the latest attempt: grade, overall feedback, recommendations and weak chapters."""
    _load_full_quiz(video_id, quiz_id)
    attempts = _attempt_files(video_id, quiz_id)
    if not attempts:
        raise HTTPException(status_code=404, detail="No attempts yet for this quiz")
    latest = attempts[-1][1]
    weak = latest.get("weak_chapters")
    if weak is None:
        weak = _weak_chapters(latest, _load_chapters(video_id))
    if weak:
        suggestion = "Review these chapters: " + ", ".join(w["title"] for w in weak) + "."
    else:
        suggestion = "No chapter is below 60%. Keep going."
    return {
        "attempt_id": latest["attempt_id"],
        "submitted_at": latest["submitted_at"],
        "score": latest["score"],
        "overall_feedback": latest.get("overall_feedback", ""),
        "recommendations": latest.get("recommendations", []),
        "weak_chapters": weak,
        "suggestion": suggestion,
    }


@router.delete("/{quiz_id}")
def delete_quiz(quiz_id: str, video_id: str, role: str = Depends(effective_role)):
    """Delete a quiz and its attempts. Instructors only."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can delete quizzes")
    _load_full_quiz(video_id, quiz_id)
    path = _quiz_folder(video_id) / f"{quiz_id}.json"
    if path.exists():
        path.unlink()
    for att_path, _ in _attempt_files(video_id, quiz_id):
        att_path.unlink()
    try:
        lecture_db.delete_ai_quiz_record(video_id, quiz_id)
    except Exception:
        pass
    return {"deleted": quiz_id}


@router.post("/{quiz_id}/publish")
def publish_quiz(
    quiz_id: str,
    video_id: str,
    publish: bool = True,
    checkpoint_seconds: Optional[float] = None,
    role: str = Depends(effective_role),
):
    """Make a quiz visible to students, or hide it again as a draft. Instructors only."""
    if role != "instructor":
        raise HTTPException(status_code=403, detail="Only instructors can publish quizzes")
    quiz = _load_full_quiz(video_id, quiz_id)
    quiz["published"] = bool(publish)
    if checkpoint_seconds is not None:
        if checkpoint_seconds < 0:
            quiz.pop("checkpoint_seconds", None)
        else:
            quiz["checkpoint_seconds"] = round(float(checkpoint_seconds), 2)
    path = _quiz_folder(video_id) / f"{quiz_id}.json"
    if path.parent.exists():
        path.write_text(json.dumps(quiz, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        lecture_db.save_ai_quiz_record(video_id, quiz)
    except Exception:
        pass
    return {"quiz_id": quiz_id, "published": quiz["published"], "checkpoint_seconds": quiz.get("checkpoint_seconds")}
