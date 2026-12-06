import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
import instructor_lms
import quiz_routes

VIDEO = "lecture00001"
QUIZ = "11111111-1111-1111-1111-111111111111"


class QuizRoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for patch in (mock.patch.object(instructor_lms, "DB_PATH", root / "lms.sqlite3"),
                      mock.patch.object(quiz_routes, "BASE_DIR", root),
                      mock.patch.dict(os.environ, {"LECTURESEEK_JWT_SECRET": "test-only-secret-key-with-at-least-32-bytes"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(database.dispose_database, root / "lms.sqlite3")
        instructor_lms.init_db()
        folder = root / "static" / "quizzes" / VIDEO
        folder.mkdir(parents=True)
        quiz = {"quiz_id": QUIZ, "video_id": VIDEO, "published": False, "scope": {"title": "All"},
                "config": {"difficulty": "medium", "bloom": "understand"},
                "metadata": {"created_at": "2026-12-06T00:00:00+00:00"},
                "questions": [{"id": "q1", "type": "true_false", "question": "Stacks are LIFO.",
                               "explanation": "yes", "correct_answer": "true",
                               "source": {"timestamp": "00:10", "text": "LIFO"}, "difficulty": "easy"}]}
        (folder / f"{QUIZ}.json").write_text(json.dumps(quiz), encoding="utf-8")
        app = FastAPI()
        app.include_router(instructor_lms.router)
        app.include_router(quiz_routes.router)
        self.instructor, self.student, self.anonymous = (TestClient(app) for _ in range(3))
        for client in (self.instructor, self.student, self.anonymous):
            self.addCleanup(client.close)
        self.assertEqual(self.instructor.post("/api/lms/auth/setup", json={
            "name": "Owner", "email": "o@example.com", "password": "owner-password-123"}).status_code, 200)
        self.assertEqual(self.student.post("/api/lms/auth/register", json={
            "name": "Sam", "email": "s@example.com", "password": "student-password-123", "role": "student"}).status_code, 200)

    def listed(self, client, suffix=""):
        response = client.get(f"/api/quiz/list?video_id={VIDEO}{suffix}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_draft_quiz_is_hidden_from_students_even_if_the_url_claims_instructor(self):
        self.assertEqual(len(self.listed(self.instructor)), 1)
        for client in (self.student, self.anonymous):
            self.assertEqual(self.listed(client), [])
            self.assertEqual(self.listed(client, "&role=instructor"), [])
            self.assertEqual(client.get(f"/api/quiz/{QUIZ}?video_id={VIDEO}&role=instructor").status_code, 404)
            self.assertEqual(client.post(f"/api/quiz/{QUIZ}/submit?video_id={VIDEO}&role=instructor",
                                         json={"answers": {"q1": "true"}}).status_code, 403)

    def test_instructor_only_actions_ignore_the_role_in_the_url(self):
        for client in (self.student, self.anonymous):
            base = f"video_id={VIDEO}&role=instructor"
            self.assertEqual(client.get(f"/api/quiz/{QUIZ}/attempts?{base}").status_code, 403)
            self.assertEqual(client.post(f"/api/quiz/{QUIZ}/publish?{base}").status_code, 403)
            self.assertEqual(client.delete(f"/api/quiz/{QUIZ}?{base}").status_code, 403)
            self.assertEqual(client.post("/api/quiz/generate?role=instructor",
                                         json={"video_id": VIDEO}).status_code, 403)
        self.assertEqual(self.instructor.get(f"/api/quiz/{QUIZ}/attempts?video_id={VIDEO}").status_code, 200)

    def test_instructor_can_publish_and_then_students_see_it(self):
        self.assertEqual(self.instructor.post(f"/api/quiz/{QUIZ}/publish?video_id={VIDEO}").status_code, 200)
        self.assertEqual(len(self.listed(self.student)), 1)
        self.assertEqual(len(self.listed(self.anonymous)), 1)

    def test_instructor_can_preview_as_a_student_but_not_the_other_way(self):
        self.assertEqual(self.listed(self.instructor, "&role=student"), [])
        self.assertEqual(len(self.listed(self.instructor, "&role=instructor")), 1)

    def test_instructor_generate_still_works(self):
        fake = {"quiz_id": "22222222-2222-2222-2222-222222222222", "video_id": VIDEO, "scope": {}, "config": {},
                "metadata": {}, "questions": [{"id": "q1", "type": "true_false", "question": "x",
                                               "explanation": "e", "correct_answer": "true",
                                               "source": {"timestamp": "00:01", "text": "t"}}]}
        with mock.patch.object(quiz_routes, "generate_quiz", return_value=fake):
            response = self.instructor.post("/api/quiz/generate", json={"video_id": VIDEO})
        self.assertEqual(response.status_code, 200, response.text)


if __name__ == "__main__":
    unittest.main()
