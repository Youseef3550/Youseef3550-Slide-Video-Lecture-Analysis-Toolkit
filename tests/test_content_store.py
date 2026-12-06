import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import content_store
import database
import db_routes
import instructor_lms


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class ContentStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "lms.sqlite3"
        database.upgrade_database(self.db)
        self.addCleanup(database.dispose_database, self.db)
        self.folders = dict(
            video_dir=self.root / "videos", transcripts_dir=self.root / "transcripts",
            summaries_dir=self.root / "summaries", ocr_dir=self.root / "ocr", static_dir=self.root,
        )

    def sync(self):
        return content_store.sync_files_to_db(self.db, **self.folders)

    def test_classifies_transcript_and_summary_files(self):
        known = {"abcdef123456"}
        f = content_store.classify_transcript_file
        self.assertEqual(f("abc_DEF-123_whisper.json"), ("abc_DEF-123", "transcript", "original", "whisper"))
        self.assertEqual(f("abcdef123456_youtube.json"), ("abcdef123456", "transcript", "original", "youtube"))
        self.assertEqual(f("abcdef123456_uploaded.json"), ("abcdef123456", "transcript", "original", "uploaded"))
        self.assertEqual(f("abcdef123456_translated_ar.json"), ("abcdef123456", "transcript", "ar", "translated"))
        self.assertEqual(f("abcdef123456_whisper_meta.json"), ("abcdef123456", "speaker_meta", "original", "whisper"))
        self.assertEqual(f("abcdef123456.json", known), ("abcdef123456", "transcript", "original", "legacy"))
        self.assertIsNone(f("abcdef123456.json"))              # not a known video
        self.assertIsNone(f("abcdef123456_embeddings.json"))   # derived data, not a transcript
        g = content_store.classify_summary_file
        self.assertEqual(g("abcdef123456.json"), ("abcdef123456", "chapters", "original", ""))
        self.assertEqual(g("abcdef123456_summary_ar.json"), ("abcdef123456", "chapters", "ar", "translated"))
        self.assertIsNone(g("abcdef123456_titles.json"))

    def test_sync_stores_videos_contents_and_is_idempotent(self):
        vid = "wjI1WNcIntg"
        (self.root / "videos").mkdir()
        (self.root / "videos" / f"{vid}.mp4").write_bytes(b"x" * 10)
        (self.root / "videos" / f"{vid}_clip1.mp4").write_bytes(b"y" * 5)
        write(self.root / "transcripts" / f"{vid}_whisper.json", [{"start": 0, "text": "hello"}])
        write(self.root / "summaries" / f"{vid}.json", [{"title": "Intro", "start": 0}])
        write(self.root / "quizzes" / vid / "11111111-1111-1111-1111-111111111111.json", {"questions": []})
        write(self.root / "transcripts" / "ytonlyvideo1_youtube.json", [{"start": 0, "text": "yt"}])
        write(self.root / "quizzes" / vid / "attempts" / "attempt-1.json", {"quiz_id": "x", "score": 1})

        first = self.sync()
        self.assertEqual(first["videos_added"], 3)
        self.assertEqual(first["contents_added"], 5)
        second = self.sync()
        self.assertEqual({k: v for k, v in second.items()}, {"videos_added": 0, "contents_added": 0,
                         "contents_updated": 0, "contents_missing": 0, "skipped": 0})

        videos = {v["id"]: v for v in content_store.list_videos(self.db, include_derived=True)}
        self.assertEqual(videos[vid]["size_bytes"], 10)
        self.assertEqual(videos[f"{vid}_clip1"]["parent_id"], vid)
        self.assertEqual(videos["ytonlyvideo1"]["source"], "youtube")
        self.assertNotIn(f"{vid}_clip1", {v["id"] for v in content_store.list_videos(self.db)})
        kinds = {c["kind"] for c in videos[vid]["contents"]}
        self.assertEqual(kinds, {"transcript", "chapters", "quiz", "quiz_attempt"})

        transcript = content_store.get_content(vid, "transcript", db_path=self.db)
        self.assertEqual(transcript["data"][0]["text"], "hello")
        self.assertEqual(content_store.get_content(vid, "chapters", db_path=self.db)["data"][0]["title"], "Intro")
        self.assertIsNone(content_store.get_content(vid, "ocr", db_path=self.db))

    def test_changed_file_is_updated_and_missing_file_is_flagged_but_kept(self):
        vid = "lecture00001"
        path = self.root / "transcripts" / f"{vid}_whisper.json"
        write(path, [{"text": "one"}])
        self.sync()
        write(path, [{"text": "two", "extra": True}])
        os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 5))
        self.assertEqual(self.sync()["contents_updated"], 1)
        self.assertEqual(content_store.get_content(vid, "transcript", db_path=self.db)["data"][0]["text"], "two")
        path.unlink()
        self.assertEqual(self.sync()["contents_missing"], 1)
        kept = content_store.get_content(vid, "transcript", db_path=self.db)
        self.assertFalse(kept["file_present"])
        self.assertEqual(kept["data"][0]["text"], "two")
        write(path, [{"text": "back"}])
        self.assertEqual(self.sync()["contents_updated"], 1)
        self.assertTrue(content_store.get_content(vid, "transcript", db_path=self.db)["file_present"])

    def test_invalid_json_is_skipped_and_retried(self):
        vid = "lecture00002"
        path = self.root / "transcripts" / f"{vid}_whisper.json"
        path.parent.mkdir(parents=True)
        path.write_text("{half written", encoding="utf-8")
        self.assertEqual(self.sync()["skipped"], 1)
        self.assertIsNone(content_store.get_content(vid, "transcript", db_path=self.db))
        write(path, [{"text": "complete"}])
        self.assertEqual(self.sync()["contents_added"], 1)

    def test_migration_upgrades_a_database_that_is_already_at_revision_one(self):
        old = self.root / "old.sqlite3"
        from alembic import command
        from alembic.config import Config
        root = Path(database.__file__).resolve().parent
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.attributes["db_path"] = str(old)
        command.upgrade(config, "0001_durable_job_table")
        self.addCleanup(database.dispose_database, old)
        connection = sqlite3.connect(old)
        self.assertNotIn("videos", {r[0] for r in connection.execute("select name from sqlite_master")})
        connection.close()
        database.upgrade_database(old)
        connection = sqlite3.connect(old)
        tables = {r[0] for r in connection.execute("select name from sqlite_master")}
        connection.close()
        self.assertTrue({"videos", "video_contents", "question_notes"} <= tables)


class DatabaseRoutesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.root = root
        for patch in (mock.patch.object(instructor_lms, "DB_PATH", root / "lms.sqlite3"),
                      mock.patch.dict(os.environ, {"LECTURESEEK_JWT_SECRET": "test-only-secret-key-with-at-least-32-bytes"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(database.dispose_database, root / "lms.sqlite3")
        instructor_lms.init_db()
        app = FastAPI()
        app.include_router(instructor_lms.router)
        app.include_router(db_routes.router)
        self.app = app
        self.owner = TestClient(app)
        self.addCleanup(self.owner.close)
        self.other = TestClient(app)
        self.addCleanup(self.other.close)
        self.student = TestClient(app)
        self.addCleanup(self.student.close)
        self.anonymous = TestClient(app)
        self.addCleanup(self.anonymous.close)
        self.assertEqual(self.owner.post("/api/lms/auth/setup", json={
            "name": "Owner", "email": "owner@example.com", "password": "owner-password-123"}).status_code, 200)
        self.assertEqual(self.owner.post("/api/lms/instructors", json={
            "name": "Other", "email": "other@example.com", "password": "other-password-123"}).status_code, 200)
        self.assertEqual(self.other.post("/api/lms/auth/login", json={
            "email": "other@example.com", "password": "other-password-123"}).status_code, 200)
        self.assertEqual(self.student.post("/api/lms/auth/register", json={
            "name": "Student", "email": "s@example.com", "password": "student-password-123", "role": "student"}).status_code, 200)
        with database.session_scope(root / "lms.sqlite3") as db:
            now = "2026-12-06T00:00:00+00:00"
            db.add_all([content_store.Video(id="freevideo001", source="upload", created_at=now, updated_at=now),
                        content_store.Video(id="coursevideo01", source="upload", created_at=now, updated_at=now)])
            db.flush()
            db.add(content_store.VideoContent(video_id="coursevideo01", kind="transcript", language="original",
                                              source="whisper", data_json='[{"text":"secret"}]', updated_at=now))
        course = self.owner.post("/api/lms/courses", json={"title": "Course"}).json()
        with instructor_lms._connect() as db:
            db.execute("INSERT INTO lectures(id,course_id,title,video_id,status,content_json,created_at) "
                       "VALUES('lec1',?,?,?,?,?,?)",
                       (course["id"], "Lecture 1", "coursevideo01", "draft", "{}", "2026-12-06T00:00:00+00:00"))

    def test_requires_an_instructor_session(self):
        self.assertEqual(self.anonymous.get("/api/db/videos").status_code, 401)
        self.assertEqual(self.student.get("/api/db/videos").status_code, 403)
        self.assertEqual(self.student.post("/api/db/sync").status_code, 403)

    def test_owner_sees_course_video_other_instructor_does_not(self):
        owner_ids = {v["id"] for v in self.owner.get("/api/db/videos").json()["videos"]}
        other_ids = {v["id"] for v in self.other.get("/api/db/videos").json()["videos"]}
        self.assertEqual(owner_ids, {"freevideo001", "coursevideo01"})
        self.assertEqual(other_ids, {"freevideo001"})
        listed = {v["id"]: v for v in self.owner.get("/api/db/videos").json()["videos"]}
        self.assertEqual(listed["coursevideo01"]["lectures"][0]["title"], "Lecture 1")
        self.assertEqual(self.other.get("/api/db/videos/coursevideo01").status_code, 404)
        self.assertEqual(self.other.get("/api/db/videos/coursevideo01/content/transcript").status_code, 404)
        content = self.owner.get("/api/db/videos/coursevideo01/content/transcript")
        self.assertEqual(content.json()["data"], [{"text": "secret"}])
        self.assertEqual(self.owner.get("/api/db/videos/coursevideo01/content/chapters").status_code, 404)

    def test_sync_endpoint_runs(self):
        with mock.patch.object(content_store, "sync_files_to_db", return_value={"videos_added": 0}) as sync:
            response = self.owner.post("/api/db/sync")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()
