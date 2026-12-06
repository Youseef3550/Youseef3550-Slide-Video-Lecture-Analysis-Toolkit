"""Checks for the student quiz attempt and result flow (Trello YO-03 and YO-04)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
import instructor_lms


class QuizResultsFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for patch in (mock.patch.object(instructor_lms, "DB_PATH", root / "lms.sqlite3"),
                      mock.patch.dict(os.environ, {"LECTURESEEK_JWT_SECRET": "test-only-secret-key-with-at-least-32-bytes"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(database.dispose_database, root / "lms.sqlite3")
        instructor_lms.init_db()
        app = FastAPI()
        app.include_router(instructor_lms.router)
        self.instructor, self.alice, self.bob, self.outsider = (TestClient(app) for _ in range(4))
        for client in (self.instructor, self.alice, self.bob, self.outsider):
            self.addCleanup(client.close)
        self.instructor.post("/api/lms/auth/setup", json={
            "name": "Owner", "email": "o@example.com", "password": "owner-password-123"})
        users = {}
        for name, client in (("alice", self.alice), ("bob", self.bob), ("outsider", self.outsider)):
            users[name] = client.post("/api/lms/auth/register", json={
                "name": name.title(), "email": f"{name}@example.com",
                "password": "student-password-123", "role": "student"}).json()["user"]
        self.course_id = self.instructor.post("/api/lms/courses", json={"title": "Data structures"}).json()["id"]
        with instructor_lms._connect() as db:
            db.execute("UPDATE courses SET status='published' WHERE id=?", (self.course_id,))
            for index, name in enumerate(("alice", "bob")):
                db.execute("INSERT INTO enrollments VALUES(?,?,?,?)",
                           (f"en{index}", self.course_id, users[name]["id"], "2026-12-06T00:00:00+00:00"))
        questions = [{"prompt": f"Question {i}", "kind": "multiple_choice", "options": ["right", "wrong"],
                      "answer": "right", "points": 1} for i in range(4)]
        self.quiz_id = self.instructor.post(f"/api/lms/courses/{self.course_id}/quizzes", json={
            "title": "Checkpoint quiz", "questions": questions, "attempt_limit": 2}).json()["id"]
        self.instructor.put(f"/api/lms/quizzes/{self.quiz_id}", json={"status": "published"})
        self.question_ids = [q["id"] for q in self.alice.get(f"/api/lms/students/quizzes/{self.quiz_id}").json()["questions"]]

    def take(self, client, correct):
        started = client.post(f"/api/lms/quizzes/{self.quiz_id}/attempts")
        self.assertEqual(started.status_code, 200, started.text)
        attempt_id = started.json()["attempt"]["id"]
        answers = {qid: ("right" if index < correct else "wrong") for index, qid in enumerate(self.question_ids)}
        self.assertEqual(client.put(f"/api/lms/quiz-attempts/{attempt_id}", json={"answers": answers}).status_code, 200)
        return attempt_id, client.post(f"/api/lms/quiz-attempts/{attempt_id}/submit")

    def test_known_answers_give_the_expected_score_and_reload_keeps_it(self):
        attempt_id, submitted = self.take(self.alice, correct=3)
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["grade"], 3.0)
        again = self.alice.get(f"/api/lms/students/quizzes/{self.quiz_id}").json()
        self.assertEqual([(a["id"], a["grade"], a["status"]) for a in again["attempts"]],
                         [(attempt_id, 3.0, "submitted")])

    def test_retrying_the_same_submission_does_not_create_a_second_attempt(self):
        attempt_id, first = self.take(self.alice, correct=2)
        self.assertEqual(first.status_code, 200)
        retry = self.alice.post(f"/api/lms/quiz-attempts/{attempt_id}/submit")
        self.assertEqual(retry.status_code, 409)
        attempts = self.alice.get(f"/api/lms/students/quizzes/{self.quiz_id}").json()["attempts"]
        self.assertEqual(len(attempts), 1)

    def test_an_intentional_retake_is_a_separate_attempt_and_the_limit_is_enforced(self):
        first_id, _ = self.take(self.alice, correct=1)
        second_id, second = self.take(self.alice, correct=4)
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(second.json()["attempt_number"], 2)
        third = self.alice.post(f"/api/lms/quizzes/{self.quiz_id}/attempts")
        self.assertEqual(third.status_code, 409, third.text)
        attempts = self.alice.get(f"/api/lms/students/quizzes/{self.quiz_id}").json()["attempts"]
        self.assertEqual([a["grade"] for a in attempts], [1.0, 4.0])

    def test_student_and_instructor_see_the_same_score_and_only_their_own_course(self):
        self.take(self.alice, correct=3)
        student_view = self.alice.get(f"/api/lms/students/courses/{self.course_id}/gradebook").json()
        instructor_view = self.instructor.get(f"/api/lms/courses/{self.course_id}/gradebook").json()
        alice_row = next(row for row in instructor_view["grades"] if row["student_name"] == "Alice")
        self.assertEqual(student_view["grades"][0]["grade"], 3.0)
        self.assertEqual(alice_row["grade"], student_view["grades"][0]["grade"])
        self.assertEqual(alice_row["max_grade"], student_view["grades"][0]["max_grade"])
        self.assertEqual(student_view["totals"][0]["earned_points"], 3.0)
        self.assertEqual(student_view["totals"][0]["percentage"], 75.0)
        # Bob is enrolled but has not attempted the quiz: he sees no score, not Alice's.
        bob_view = self.bob.get(f"/api/lms/students/courses/{self.course_id}/gradebook").json()
        self.assertIsNone(bob_view["grades"][0]["grade"])
        self.assertTrue(all(row["student_name"] == "Bob" for row in bob_view["totals"]))
        # A student who is not enrolled cannot open the course results, and a student cannot open the instructor view.
        self.assertIn(self.outsider.get(f"/api/lms/students/courses/{self.course_id}/gradebook").status_code, (403, 404))
        self.assertEqual(self.alice.get(f"/api/lms/courses/{self.course_id}/gradebook").status_code, 403)
        listing = self.instructor.get(f"/api/lms/courses/{self.course_id}/submissions").json()["submissions"]
        self.assertEqual([(s["student_name"], s["grade"]) for s in listing], [("Alice", 3.0)])


if __name__ == "__main__":
    unittest.main()
