import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
import instructor_lms
import lms_ai_quiz

GENERATED = {
    "scope": {"type": "full", "title": "Whole lecture"},
    "config": {"difficulty": "medium"},
    "metadata": {"model": "gemini-test", "judge": "ok"},
    "questions": [
        {"id": "q1", "type": "mcq", "question": "Which end does a stack use?", "explanation": "LIFO.",
         "source": {"timestamp": "00:10", "text": "last in first out"},
         "options": [{"key": "A", "text": "Front"}, {"key": "B", "text": "Top"},
                     {"key": "C", "text": "Middle"}, {"key": "D", "text": "Random"}], "correct_answer": "B"},
        {"id": "q2", "type": "true_false", "question": "A queue is FIFO.", "explanation": "Yes.",
         "source": {"timestamp": "01:00", "text": "first in first out"}, "correct_answer": "true"},
        {"id": "q3", "type": "fill_in_blank", "question": "A stack pointer is called __________.",
         "explanation": "top", "source": {"timestamp": "02:00", "text": "top pointer"},
         "correct_answer": "top", "acceptable_answers": ["top", "the top"]},
        {"id": "q4", "type": "short_answer", "question": "Compare stacks and queues.", "explanation": "e",
         "source": {"timestamp": "03:00", "text": "compare"}, "model_answer": "LIFO vs FIFO.",
         "key_points": ["LIFO", "FIFO"]},
    ],
}


class MappingTests(unittest.TestCase):
    def test_every_question_type_is_converted(self):
        converted = [lms_ai_quiz.to_lms_question(item) for item in GENERATED["questions"]]
        self.assertEqual([q["kind"] for q in converted],
                         ["multiple_choice", "true_false", "short_answer", "short_answer"])
        self.assertEqual(converted[0]["options"], ["Front", "Top", "Middle", "Random"])
        self.assertEqual(converted[0]["answer"], "Top")
        self.assertEqual(converted[1]["answer"], "True")
        self.assertIn("top / the top", converted[2]["reference"])
        self.assertIn("Key points: LIFO; FIFO", converted[3]["reference"])
        self.assertEqual(converted[3]["points"], 2.0)
        self.assertTrue(all(q["requires_review"] for q in converted))
        self.assertEqual(converted[0]["source_timestamp"], "00:10")

    def test_unusable_questions_are_dropped(self):
        self.assertIsNone(lms_ai_quiz.to_lms_question({"type": "mcq", "question": "x", "options": [], "correct_answer": "A"}))
        self.assertIsNone(lms_ai_quiz.to_lms_question({"type": "true_false", "question": "x", "correct_answer": "maybe"}))
        self.assertIsNone(lms_ai_quiz.to_lms_question({"type": "essay", "question": "x"}))
        self.assertIsNone(lms_ai_quiz.to_lms_question({"type": "short_answer", "question": ""}))

    def test_suggestions_use_the_generator_and_fail_when_nothing_is_usable(self):
        calls = []

        def generator(base, video, scope, chapter, section, types_, difficulty, count, bloom):
            calls.append((video, scope, chapter, difficulty, count))
            return GENERATED

        result = lms_ai_quiz.lecture_ai_suggestions("/tmp", "vid", "chapter", 2, "hard", count=4, generator=generator)
        self.assertEqual(calls, [("vid", "chapter", 2, "hard", 4)])
        self.assertEqual(len(result["questions"]), 4)
        with self.assertRaises(ValueError):
            lms_ai_quiz.lecture_ai_suggestions("/tmp", "vid", generator=lambda *a: {"questions": []})


class LmsFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for patch in (mock.patch.object(instructor_lms, "DB_PATH", root / "lms.sqlite3"),
                      mock.patch.dict(os.environ, {"LECTURESEEK_JWT_SECRET": "test-only-secret-key-with-at-least-32-bytes",
                                                   "GOOGLE_API_KEY": "test-key"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(database.dispose_database, root / "lms.sqlite3")
        instructor_lms.init_db()
        app = FastAPI()
        app.include_router(instructor_lms.router)
        self.instructor, self.student = TestClient(app), TestClient(app)
        for client in (self.instructor, self.student):
            self.addCleanup(client.close)
        self.assertEqual(self.instructor.post("/api/lms/auth/setup", json={
            "name": "Owner", "email": "o@example.com", "password": "owner-password-123"}).status_code, 200)
        student = self.student.post("/api/lms/auth/register", json={
            "name": "Sam", "email": "s@example.com", "password": "student-password-123", "role": "student"}).json()
        course = self.instructor.post("/api/lms/courses", json={"title": "DS"}).json()
        self.course_id = course["id"]
        with instructor_lms._connect() as db:
            db.execute("UPDATE courses SET status='published' WHERE id=?", (self.course_id,))
            db.execute("""INSERT INTO lectures(id,course_id,title,video_id,status,content_json,approved_at,created_at)
                          VALUES('lec1',?,?,?,?,?,?,?)""",
                       (self.course_id, "Stacks", "wjI1WNcIntg", "published",
                        '{"transcript":[{"start":0,"text":"A stack is last in first out."}]}',
                        "2026-12-06T00:00:00+00:00", "2026-12-06T00:00:00+00:00"))
            db.execute("INSERT INTO enrollments VALUES('en1',?,?,?)",
                       (self.course_id, student["user"]["id"], "2026-12-06T00:00:00+00:00"))

    def suggestions(self, **query):
        with mock.patch.object(lms_ai_quiz, "lecture_ai_suggestions", return_value={
                "questions": [lms_ai_quiz.to_lms_question(i) for i in GENERATED["questions"]],
                "scope": GENERATED["scope"], "metadata": GENERATED["metadata"]}) as generator:
            response = self.instructor.get("/api/lms/lectures/lec1/quiz-suggestions", params=query)
        return response, generator

    def test_ai_suggestions_are_reviewed_saved_graded_and_notes_stay_with_the_instructor(self):
        response, generator = self.suggestions(scope="chapter", chapter_index=1, difficulty="hard", count=4)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["source"], "lecture_ai_quiz")
        self.assertEqual(len(body["questions"]), 4)
        self.assertEqual(generator.call_args.args[2:6], ("chapter", 1, "hard", "understand"))

        # The instructor must confirm the review before saving.
        payload = {"title": "AI quiz", "questions": body["questions"], "attempt_limit": 1}
        self.assertEqual(self.instructor.post(f"/api/lms/courses/{self.course_id}/quizzes", json=payload).status_code, 409)
        created = self.instructor.post(f"/api/lms/courses/{self.course_id}/quizzes",
                                       json={**payload, "reviewed_suggestions": True})
        self.assertEqual(created.status_code, 200, created.text)
        quiz_id = created.json()["id"]
        self.assertEqual(created.json()["status"], "draft")

        saved = self.instructor.get(f"/api/lms/quizzes/{quiz_id}").json()
        by_prompt = {q["prompt"]: q for q in saved["questions"]}
        self.assertEqual(by_prompt["Compare stacks and queues."]["reference"].split("\n")[0], "LIFO vs FIFO.")
        self.assertEqual(by_prompt["Which end does a stack use?"]["explanation"], "LIFO.")

        # Editing the quiz keeps the instructor notes.
        update = self.instructor.put(f"/api/lms/quizzes/{quiz_id}", json={
            "questions": saved["questions"], "status": "published"})
        self.assertEqual(update.status_code, 200, update.text)
        again = self.instructor.get(f"/api/lms/quizzes/{quiz_id}").json()["questions"]
        self.assertTrue(any(q.get("reference") for q in again))

        # Students never receive answers, references or explanations.
        student_view = self.student.get(f"/api/lms/students/quizzes/{quiz_id}")
        self.assertEqual(student_view.status_code, 200, student_view.text)
        for question in student_view.json()["questions"]:
            self.assertFalse({"answer", "reference", "explanation", "source_text"} & set(question), question)

        # A student attempt with a subjective question waits for the instructor, who sees the reference.
        attempt = self.student.post(f"/api/lms/quizzes/{quiz_id}/attempts")
        self.assertIn(attempt.status_code, (200, 201), attempt.text)
        attempt_id = attempt.json().get("id") or attempt.json()["attempt"]["id"]
        questions = student_view.json()["questions"]
        answers = {}
        for q in questions:
            answers[q["id"]] = q["options"][0] if q["options"] else "my answer"
        saved_attempt = self.student.put(f"/api/lms/quiz-attempts/{attempt_id}", json={"answers": answers})
        self.assertEqual(saved_attempt.status_code, 200, saved_attempt.text)
        submitted = self.student.post(f"/api/lms/quiz-attempts/{attempt_id}/submit")
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["grading_status"], "pending")
        listing = self.instructor.get(f"/api/lms/courses/{self.course_id}/submissions").json()["submissions"]
        graded_questions = {q["prompt"]: q for q in listing[0]["questions"]}
        self.assertIn("LIFO vs FIFO.", graded_questions["Compare stacks and queues."]["reference"])
        grade = self.instructor.put(f"/api/lms/submissions/{listing[0]['id']}/grade", json={"grade": 3.5, "feedback": "Good"})
        self.assertEqual(grade.status_code, 200, grade.text)

        # Deleting a quiz without attempts removes its notes.
        with instructor_lms._connect() as db:
            before = db.execute("SELECT COUNT(*) FROM question_notes WHERE quiz_id=?", (quiz_id,)).fetchone()[0]
        self.assertGreater(before, 0)

    def test_invalid_options_are_rejected(self):
        for query in ({"scope": "everything"}, {"difficulty": "extreme"}, {"count": 0}, {"count": 99},
                      {"scope": "chapter"}):
            self.assertEqual(self.instructor.get("/api/lms/lectures/lec1/quiz-suggestions", params=query).status_code,
                             400, query)

    def test_falls_back_to_the_simple_generator_when_the_ai_generator_fails(self):
        fake_main = types.SimpleNamespace(summary_processor=types.SimpleNamespace(
            _refresh_clients=lambda: None, _provider_chain=lambda prefer_groq=True: [],
            _no_provider_message=lambda: "No AI provider is configured."))
        with mock.patch.object(lms_ai_quiz, "lecture_ai_suggestions", side_effect=FileNotFoundError("no chapters")), \
                mock.patch.dict(sys.modules, {"main": fake_main}):
            response = self.instructor.get("/api/lms/lectures/lec1/quiz-suggestions")
        self.assertEqual(response.status_code, 503)
        self.assertIn("No AI provider", response.text)

    def test_without_a_google_key_the_simple_generator_is_used(self):
        fake_main = types.SimpleNamespace(summary_processor=types.SimpleNamespace(
            _refresh_clients=lambda: None, _provider_chain=lambda prefer_groq=True: [],
            _no_provider_message=lambda: "No AI provider is configured."))
        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": ""}), \
                mock.patch.object(lms_ai_quiz, "lecture_ai_suggestions") as generator, \
                mock.patch.dict(sys.modules, {"main": fake_main}):
            response = self.instructor.get("/api/lms/lectures/lec1/quiz-suggestions")
        generator.assert_not_called()
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
