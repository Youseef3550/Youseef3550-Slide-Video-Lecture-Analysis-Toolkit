"""Tests for DB persistence, Smart Highlight auto-skip, secure quiz/LMS unification, and batch uploads."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import batch_uploads
import database
import instructor_lms
import lecture_db
import quiz_routes
from processors.summary_processor import SummaryProcessor


class DoctorFeaturesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "test_lms.sqlite3"

        self.patches = [
            mock.patch.dict(
                os.environ,
                {
                    "SLIDEDEC_LMS_DB": str(self.db_path),
                    "LECTURESEEK_JWT_SECRET": "test-secret-with-at-least-32-characters-1234",
                },
            ),
            mock.patch.object(instructor_lms, "DB_PATH", self.db_path),
            mock.patch.object(instructor_lms, "TRANSCRIPTS_DIR", self.root / "transcripts"),
            mock.patch.object(instructor_lms, "SUMMARIES_DIR", self.root / "summaries"),
            mock.patch.object(instructor_lms, "VIDEO_DIR", self.root / "videos"),
            mock.patch.object(quiz_routes, "BASE_DIR", self.root),
            mock.patch.object(quiz_routes, "_DEFAULT_BASE_DIR", self.root),
            mock.patch.object(batch_uploads, "VIDEO_DIR", self.root / "videos"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(database.dispose_database, self.db_path)

        (self.root / "videos").mkdir(parents=True, exist_ok=True)
        (self.root / "transcripts").mkdir(parents=True, exist_ok=True)
        (self.root / "summaries").mkdir(parents=True, exist_ok=True)
        (self.root / "static" / "summaries").mkdir(parents=True, exist_ok=True)
        (self.root / "static" / "transcripts").mkdir(parents=True, exist_ok=True)
        (self.root / "static" / "videos").mkdir(parents=True, exist_ok=True)
        (self.root / "static" / "quizzes").mkdir(parents=True, exist_ok=True)

        instructor_lms.init_db()

    def test_alembic_tables_and_backfill(self):
        (self.root / "static" / "videos" / "metadata.json").write_text(
            json.dumps({"vid12345": {"filename": "lecture1.mp4", "title": "Intro Lecture"}}),
            encoding="utf-8",
        )
        (self.root / "static" / "transcripts" / "vid12345_whisper.json").write_text(
            json.dumps([{"start": 0.0, "duration": 4.0, "text": "Hello world"}]),
            encoding="utf-8",
        )
        (self.root / "static" / "summaries" / "vid12345.json").write_text(
            json.dumps([{"timestamp": "00:00", "title": "Intro", "summary": "S", "sections": []}]),
            encoding="utf-8",
        )
        imported = lecture_db.backfill_from_disk(base_dir=self.root, db_path=self.db_path)
        self.assertEqual(imported["videos"], 1)
        self.assertEqual(imported["transcripts"], 1)
        self.assertEqual(imported["outlines"], 1)
        overview = lecture_db.db_overview(db_path=self.db_path)
        self.assertEqual(overview["videos"], 1)
        self.assertEqual(overview["transcripts"], 1)
        self.assertEqual(overview["outlines"], 1)

    def test_auto_highlight_and_clear_skips(self):
        processor = SummaryProcessor()
        transcript = [
            {"start": 0.0, "duration": 5.0, "text": "Welcome everyone, can you hear my mic?"},
            {"start": 16.0, "duration": 10.0, "text": "A binary search tree maintains sorted order."},
            {"start": 26.0, "duration": 10.0, "text": "Wait, let me check the projector cable quickly."},
        ]
        chapters = [
            {
                "timestamp": "00:00",
                "title": "Lesson",
                "summary": "Overview",
                "sections": [{"timestamp": "00:00", "title": "Start", "point": "Intro"}],
            }
        ]

        def fake_complete(provider, model, prompt, *args, **kwargs):
            return json.dumps({
                "flags": [
                    {
                        "start_id": 2,
                        "last_id": 2,
                        "opening_quote": "Wait, let me check",
                        "reason": "Technical setup interruption",
                        "confidence": 9,
                    }
                ]
            })

        with mock.patch.object(processor, "_complete", side_effect=fake_complete):
            highlighted = asyncio.run(
                processor.auto_highlight_chapters(
                    chapters, transcript, "groq", "test-model", mode="moderate", min_gap_seconds=8.0
                )
            )
        sections = highlighted[0]["sections"]
        skipped = [s for s in sections if s.get("skipped")]
        self.assertGreaterEqual(len(skipped), 2)
        stats = processor.highlight_stats(highlighted, transcript)
        self.assertGreater(stats["skipped_seconds"], 10.0)

        cleared = processor.clear_highlight_skips(highlighted)
        self.assertEqual(processor.highlight_stats(cleared, transcript)["skipped_sections"], 0)

    def test_quiz_auth_security_grading_and_lms_publish(self):
        app = FastAPI()
        app.include_router(instructor_lms.router)
        app.include_router(quiz_routes.router)

        inst_client = TestClient(app)
        stud_client = TestClient(app)
        anon_client = TestClient(app)
        self.addCleanup(inst_client.close)
        self.addCleanup(stud_client.close)
        self.addCleanup(anon_client.close)

        setup = inst_client.post(
            "/api/lms/auth/setup",
            json={"name": "Prof Salma", "email": "prof@example.com", "password": "instructor-password-123"},
        )
        self.assertEqual(setup.status_code, 200, setup.text)

        course = inst_client.post(
            "/api/lms/courses",
            json={"title": "Algorithms 101", "description": "Core DS", "visibility": "public"},
        ).json()
        inst_client.put(f"/api/lms/courses/{course['id']}", json={"status": "published"})

        reg = stud_client.post(
            "/api/lms/auth/register",
            json={"name": "Youssef Student", "email": "stud@example.com", "password": "student-password-123", "role": "student"},
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        enroll = stud_client.post(f"/api/lms/public-courses/{course['id']}/enroll")
        self.assertEqual(enroll.status_code, 200, enroll.text)

        video_id = "vid12345"
        (self.root / "static" / "summaries" / f"{video_id}.json").write_text(
            json.dumps([{"timestamp": "00:00", "title": "Intro", "summary": "S", "sections": []}]),
            encoding="utf-8",
        )
        quiz_id = "11111111-2222-3333-4444-555555555555"
        quiz_payload = {
            "quiz_id": quiz_id,
            "scope": {"title": "Intro Quiz", "type": "full"},
            "config": {"difficulty": "medium", "bloom": "understand"},
            "questions": [
                {
                    "id": "q1",
                    "type": "mcq",
                    "question": "What is O(log n)?",
                    "options": [{"key": "A", "text": "Logarithmic"}, {"key": "B", "text": "Quadratic"}],
                    "correct_answer": "A",
                    "explanation": "Binary search.",
                    "source": {"timestamp": "00:00"},
                }
            ],
            "metadata": {"created_at": "2026-12-06T10:00:00+00:00"},
            "published": False,
        }
        (self.root / "static" / "quizzes" / video_id).mkdir(parents=True, exist_ok=True)
        (self.root / "static" / "quizzes" / video_id / f"{quiz_id}.json").write_text(
            json.dumps(quiz_payload), encoding="utf-8"
        )
        lecture_db.save_ai_quiz_record(video_id, quiz_payload)

        # Security check: ?role=instructor spoofing must NOT work for student or anonymous requests!
        self.assertEqual(stud_client.get(f"/api/quiz/list?video_id={video_id}&role=instructor").json(), [])
        self.assertEqual(anon_client.get(f"/api/quiz/list?video_id={video_id}&role=instructor").json(), [])
        self.assertEqual(
            stud_client.post(f"/api/quiz/{quiz_id}/publish?video_id={video_id}&role=instructor").status_code,
            403,
        )

        # Instructor publishes to LMS course
        pub = inst_client.post(
            f"/api/quiz/{quiz_id}/publish-to-course",
            json={"video_id": video_id, "course_id": course["id"], "publish_lms": True},
        )
        self.assertEqual(pub.status_code, 200, pub.text)
        self.assertEqual(pub.json()["course_id"], course["id"])

        # Student submits and it syncs to LMS submissions & gradebook
        with mock.patch("quiz_routes.call_gemini", side_effect=RuntimeError("offline")):
            sub = stud_client.post(
                f"/api/quiz/{quiz_id}/submit?video_id={video_id}",
                json={"answers": {"q1": "A"}},
            )
        self.assertEqual(sub.status_code, 200, sub.text)
        attempt = sub.json()
        self.assertEqual(attempt["student_name"], "Youssef Student")
        self.assertEqual(attempt["score"]["percentage"], 100.0)

        lms_subs = inst_client.get(f"/api/lms/courses/{course['id']}/submissions").json()["submissions"]
        self.assertEqual(len(lms_subs), 1)
        self.assertEqual(lms_subs[0]["grade"], 10.0)
        self.assertEqual(lms_subs[0]["max_grade"], 10.0)

        # Instructor overrides grade
        override = inst_client.put(
            f"/api/quiz/{quiz_id}/attempts/{attempt['attempt_id']}/grade?video_id={video_id}",
            json={"percentage": 85.0, "overall_feedback": "Good effort, minor review needed."},
        )
        self.assertEqual(override.status_code, 200, override.text)
        self.assertEqual(override.json()["score"]["grade"], "B")

        lms_subs_after = inst_client.get(f"/api/lms/courses/{course['id']}/submissions").json()["submissions"]
        self.assertEqual(lms_subs_after[0]["grade"], 8.5)

    def test_batch_upload_creates_queue_in_db(self):
        app = FastAPI()
        app.include_router(batch_uploads.router)
        client = TestClient(app)
        self.addCleanup(client.close)

        async def noop_batch(batch_id, db_path=None):
            return None

        with mock.patch.object(batch_uploads, "run_batch_job", side_effect=noop_batch):
            resp = client.post(
                "/api/batch/upload",
                files=[
                    ("files", ("part1.mp4", b"fake-mp4-data-one", "video/mp4")),
                    ("files", ("part2.mp4", b"fake-mp4-data-two", "video/mp4")),
                ],
                data={"title": "Week 1 Lectures", "auto_chapters": "true", "auto_highlight": "moderate"},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        batch = resp.json()
        self.assertEqual(batch["title"], "Week 1 Lectures")
        self.assertEqual(batch["total_items"], 2)
        self.assertEqual(len(batch["items"]), 2)
        self.assertEqual(batch["items"][0]["filename"], "part1.mp4")

        fetched = client.get(f"/api/batch/jobs/{batch['id']}")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(len(fetched.json()["items"]), 2)


if __name__ == "__main__":
    unittest.main()
