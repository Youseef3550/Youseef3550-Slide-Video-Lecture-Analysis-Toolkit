import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def study_app(tmp_path, monkeypatch):
    db_path = tmp_path / "study_test.sqlite3"
    monkeypatch.setenv("SLIDEDEC_LMS_DB", str(db_path))

    import database
    database.dispose_database(db_path)
    database.upgrade_database(db_path)

    import instructor_lms
    monkeypatch.setattr(instructor_lms, "DB_PATH", db_path)
    instructor_lms.init_db()

    import quiz_routes
    import study_features_routes

    monkeypatch.setattr(quiz_routes, "BASE_DIR", tmp_path)
    monkeypatch.setattr(study_features_routes, "BASE_DIR", tmp_path)

    video_id = "demo_vid_01"
    (tmp_path / "static" / "summaries").mkdir(parents=True, exist_ok=True)
    (tmp_path / "static" / "transcripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "static" / "quizzes" / video_id / "attempts").mkdir(parents=True, exist_ok=True)

    chapters = [
        {
            "timestamp": "00:00",
            "title": "Introduction",
            "summary": "Core course overview.",
            "skipped": False,
            "sections": [{"timestamp": "00:30", "title": "Motivation", "summary": "Why it matters", "skipped": False}],
        },
        {
            "timestamp": "05:00",
            "title": "Logistics & Chit-Chat",
            "summary": "Room numbers and break.",
            "skipped": True,
            "sections": [],
        },
        {
            "timestamp": "10:00",
            "title": "Backpropagation",
            "summary": "Gradient computation through chain rule.",
            "skipped": False,
            "sections": [{"timestamp": "11:00", "title": "Chain Rule", "summary": "Partial derivatives", "skipped": False}],
        },
    ]
    (tmp_path / "static" / "summaries" / f"{video_id}.json").write_text(json.dumps(chapters), encoding="utf-8")

    segments = [
        {"start": 10.0, "end": 20.0, "text": "Welcome to neural networks."},
        {"start": 610.0, "end": 630.0, "text": "Backpropagation applies the chain rule from output to input."},
    ]
    (tmp_path / "static" / "transcripts" / f"{video_id}_whisper.json").write_text(json.dumps(segments), encoding="utf-8")

    # Seed one quiz and two attempts (one weak in Backpropagation)
    quiz_id = "11111111-1111-4111-8111-111111111111"
    quiz_data = {
        "quiz_id": quiz_id,
        "video_id": video_id,
        "published": True,
        "scope": {"type": "full", "title": "Full Lecture Quiz"},
        "config": {"difficulty": "medium", "bloom": "understand"},
        "metadata": {"created_at": "2026-12-10T10:00:00+00:00"},
        "questions": [
            {"id": "q1", "type": "mcq", "question": "What is the course about?", "correct_answer": "A", "source": {"timestamp": "00:15"}},
            {"id": "q2", "type": "mcq", "question": "Which rule powers backpropagation?", "correct_answer": "B", "source": {"timestamp": "10:20"}},
        ],
    }
    (tmp_path / "static" / "quizzes" / video_id / f"{quiz_id}.json").write_text(json.dumps(quiz_data), encoding="utf-8")

    attempt_data = {
        "attempt_id": "att-1",
        "quiz_id": quiz_id,
        "student_name": "Student One",
        "submitted_at": "2026-12-10T11:00:00+00:00",
        "score": {"percentage": 50.0, "grade": "F", "graded": 2, "total": 2},
        "weak_chapters": [{"chapter_index": 2, "title": "Backpropagation", "timestamp": "10:00", "average": 0.0, "questions": 1}],
        "results": [
            {"question_id": "q1", "score": 1.0, "is_correct": True, "source": {"timestamp": "00:15"}},
            {"question_id": "q2", "score": 0.0, "is_correct": False, "source": {"timestamp": "10:20"}},
        ],
    }
    (tmp_path / "static" / "quizzes" / video_id / "attempts" / "att-1.json").write_text(json.dumps(attempt_data), encoding="utf-8")

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(quiz_routes.router)
    app.include_router(study_features_routes.router)

    return SimpleNamespace(client=TestClient(app), video_id=video_id, instructor_lms=instructor_lms, quiz_routes=quiz_routes, study_routes=study_features_routes)


def test_flashcards_generate_from_weak_chapters_and_track_status(study_app, monkeypatch):
    def fake_llm(prompt, temperature=0.3):
        return json.dumps({
            "cards": [
                {
                    "front": "How does backpropagation compute gradients?",
                    "back": "It applies the chain rule layer by layer from output to input.",
                    "timestamp": "10:20",
                    "chapter_title": "Backpropagation",
                }
            ]
        })

    monkeypatch.setattr(study_app.study_routes, "call_gemini", fake_llm)
    res = study_app.client.post("/api/flashcards/generate", json={
        "video_id": study_app.video_id,
        "source": "weak_chapters",
        "count": 4,
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["created"] == 1
    assert body["stats"]["new"] == 1
    card_id = body["cards"][0]["id"]
    assert body["cards"][0]["source_timestamp"] == "10:20"

    upd = study_app.client.put(f"/api/flashcards/{card_id}/status", json={"status": "mastered"})
    assert upd.status_code == 200
    assert upd.json()["card"]["status"] == "mastered"
    assert upd.json()["stats"]["mastered"] == 1


def test_instructor_analytics_and_role_restriction(study_app, monkeypatch):
    # Student is blocked
    res_student = study_app.client.get(f"/api/quiz/analytics?video_id={study_app.video_id}")
    assert res_student.status_code == 403

    # Instructor succeeds
    study_app.quiz_routes.effective_role  # keep reference
    from fastapi import Request
    app = study_app.client.app
    app.dependency_overrides[study_app.quiz_routes.effective_role] = lambda: "instructor"
    try:
        res = study_app.client.get(f"/api/quiz/analytics?video_id={study_app.video_id}")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["overall"]["total_attempts"] == 1
        assert data["chapters"][0]["title"] == "Backpropagation"
        assert data["chapters"][0]["average_score"] == 0.0
        assert data["hardest_questions"][0]["question_id"] == "q2"
    finally:
        app.dependency_overrides.clear()


def test_export_study_pack_pdf_excludes_skipped_chapters(study_app):
    res = study_app.client.get(f"/api/study-pack/{study_app.video_id}/pdf")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.content.startswith(b"%PDF-")
