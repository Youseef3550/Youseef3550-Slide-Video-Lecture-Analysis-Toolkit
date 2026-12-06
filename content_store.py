"""Database copy of every lecture artifact (videos, transcripts, chapters, OCR text, quizzes).

The heavy processing code still writes JSON files under ``static/``. This module scans those
folders, stores what it finds in the ``videos`` and ``video_contents`` tables, and keeps the two
in step (a change on disk is picked up on the next scan; a file that disappears is flagged, but
its row is kept as a backup). Reading a transcript or a quiz from the database therefore gives
the same data as the file.
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, update

from database import session_scope
from lms_models import Video, VideoContent
from project_paths import OCR_RESULTS_DIR, STATIC_DIR, SUMMARIES_DIR, TRANSCRIPTS_DIR, VIDEO_DIR

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}
MAX_CONTENT_BYTES = 50 * 1024 * 1024
ID_PATTERN = r"[A-Za-z0-9_-]{6,64}"

_TRANSCRIPT = re.compile(r"^(?P<vid>.+?)_(?P<src>whisper|youtube|uploaded)\.json$")
_TRANSCRIPT_TRANSLATED = re.compile(r"^(?P<vid>.+?)_translated_(?P<lang>[A-Za-z0-9-]{2,12})\.json$")
_SPEAKER_META = re.compile(r"^(?P<vid>.+?)_whisper_meta\.json$")
_CHAPTERS_TRANSLATED = re.compile(r"^(?P<vid>.+?)_summary_(?P<lang>[A-Za-z0-9-]{2,12})\.json$")
_SKIPPED = re.compile(r"_(embeddings|titles)\.json$")
_PLAIN_ID = re.compile(rf"^(?P<vid>{ID_PATTERN})\.json$")
_OCR = re.compile(r"^(?P<vid>.+?)(?:_ocr)?\.json$")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _signature(path: Path):
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _json_files(folder: Path):
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir() if path.is_file() and path.suffix == ".json")


def classify_transcript_file(name: str, known_videos=()):
    """Return (video_id, kind, language, source) for a file in the transcripts folder, or None."""
    if _SKIPPED.search(name):
        return None
    match = _TRANSCRIPT_TRANSLATED.match(name)
    if match:
        return match["vid"], "transcript", match["lang"], "translated"
    match = _SPEAKER_META.match(name)
    if match:
        return match["vid"], "speaker_meta", "original", "whisper"
    match = _TRANSCRIPT.match(name)
    if match:
        return match["vid"], "transcript", "original", match["src"]
    match = _PLAIN_ID.match(name)
    if match and match["vid"] in known_videos:
        return match["vid"], "transcript", "original", "legacy"
    return None


def classify_summary_file(name: str):
    """Return (video_id, kind, language, source) for a file in the summaries folder, or None."""
    if _SKIPPED.search(name):
        return None
    match = _CHAPTERS_TRANSLATED.match(name)
    if match:
        return match["vid"], "chapters", match["lang"], "translated"
    match = _PLAIN_ID.match(name)
    if match:
        return match["vid"], "chapters", "original", ""
    return None


def discover(video_dir=None, transcripts_dir=None, summaries_dir=None, ocr_dir=None, static_dir=None):
    """Scan the folders and return ({video_id: video info}, {content key: file info})."""
    video_dir = Path(video_dir or VIDEO_DIR)
    transcripts_dir = Path(transcripts_dir or TRANSCRIPTS_DIR)
    summaries_dir = Path(summaries_dir or SUMMARIES_DIR)
    ocr_dir = Path(ocr_dir or OCR_RESULTS_DIR)
    static_dir = Path(static_dir or STATIC_DIR)

    videos = {}
    if video_dir.is_dir():
        for path in sorted(video_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                videos[path.stem] = {"filename": path.name, "size_bytes": path.stat().st_size, "source": "upload"}

    contents = {}

    def add(video_id, kind, language, source, path):
        if not re.fullmatch(ID_PATTERN, video_id):
            return
        contents[(video_id, kind, language, source)] = {
            "path": path, "sig": _signature(path), "rel": "/".join(path.parts[-2:])}

    for path in _json_files(transcripts_dir):
        found = classify_transcript_file(path.name, videos)
        if found:
            add(*found, path)
    for path in _json_files(summaries_dir):
        found = classify_summary_file(path.name)
        if found:
            add(*found, path)
    for path in _json_files(ocr_dir):
        match = _OCR.match(path.name)
        if match:
            add(match["vid"], "ocr", "original", "", path)
    quizzes = static_dir / "quizzes"
    if quizzes.is_dir():
        for folder in sorted(quizzes.iterdir()):
            if folder.is_dir():
                for path in _json_files(folder):
                    add(folder.name, "quiz", "original", path.stem, path)
                for path in _json_files(folder / "attempts"):
                    add(folder.name, "quiz_attempt", "original", path.stem, path)

    for video_id, kind, *_ in contents:
        if video_id not in videos:
            # A YouTube video (or one whose file was removed): known only through its content.
            videos[video_id] = {"filename": None, "size_bytes": None,
                                "source": "youtube" if kind == "transcript" else "upload"}
    return videos, contents


def _parent_of(video_id, all_ids):
    """The video this one was cut from (its id starts with another video's id plus an underscore)."""
    best = None
    for other in all_ids:
        if other != video_id and video_id.startswith(other + "_") and (best is None or len(other) > len(best)):
            best = other
    return best


def sync_files_to_db(db_path=None, **folders):
    """Bring the database in line with the files on disk. Safe to run repeatedly."""
    videos, contents = discover(**folders)
    stats = {"videos_added": 0, "contents_added": 0, "contents_updated": 0, "contents_missing": 0, "skipped": 0}
    now = _now()
    ids = set(videos)
    with session_scope(db_path) as db:
        known_videos = {row.id: row for row in db.scalars(select(Video))}
        for video_id, info in videos.items():
            parent = _parent_of(video_id, ids)
            row = known_videos.get(video_id)
            if row is None:
                db.add(Video(id=video_id, title=None, source=info["source"], filename=info["filename"],
                             size_bytes=info["size_bytes"], parent_id=parent, created_at=now, updated_at=now))
                stats["videos_added"] += 1
            else:
                changed = False
                for field, value in (("filename", info["filename"]), ("size_bytes", info["size_bytes"]),
                                     ("parent_id", parent)):
                    if value is not None and getattr(row, field) != value:
                        setattr(row, field, value)
                        changed = True
                if info["filename"] and row.source != "upload":
                    row.source, changed = "upload", True
                if changed:
                    row.updated_at = now
        db.flush()

        existing = {
            (r.video_id, r.kind, r.language, r.source): r
            for r in db.execute(select(
                VideoContent.id, VideoContent.video_id, VideoContent.kind, VideoContent.language,
                VideoContent.source, VideoContent.file_sig, VideoContent.file_present))
        }
        for key, info in contents.items():
            row = existing.get(key)
            if row is not None and row.file_sig == info["sig"] and row.file_present:
                continue
            path = info["path"]
            try:
                if path.stat().st_size > MAX_CONTENT_BYTES:
                    stats["skipped"] += 1
                    continue
                text = path.read_text(encoding="utf-8")
                json.loads(text)
            except (OSError, ValueError, UnicodeDecodeError) as error:
                # A file that is half written (or not JSON) is retried on the next scan.
                logger.info("Skipping %s: %s", path.name, error)
                stats["skipped"] += 1
                continue
            video_id, kind, language, source = key
            if row is None:
                db.add(VideoContent(video_id=video_id, kind=kind, language=language, source=source,
                                    data_json=text, source_file=info["rel"],
                                    file_sig=info["sig"], file_present=1, updated_at=now))
                stats["contents_added"] += 1
            else:
                db.execute(update(VideoContent).where(VideoContent.id == row.id).values(
                    data_json=text, file_sig=info["sig"], file_present=1, updated_at=now))
                stats["contents_updated"] += 1

        for key, row in existing.items():
            if key not in contents and row.file_present:
                db.execute(update(VideoContent).where(VideoContent.id == row.id).values(file_present=0))
                stats["contents_missing"] += 1
    return stats


def list_videos(db_path=None, include_derived=False):
    with session_scope(db_path) as db:
        query = select(Video).order_by(Video.created_at.desc(), Video.id)
        if not include_derived:
            query = query.where(Video.parent_id.is_(None))
        videos = list(db.scalars(query))
        content_rows = db.execute(select(
            VideoContent.video_id, VideoContent.kind, VideoContent.language, VideoContent.source,
            VideoContent.updated_at, VideoContent.file_present)).all()
    by_video = {}
    for row in content_rows:
        by_video.setdefault(row.video_id, []).append({
            "kind": row.kind, "language": row.language, "source": row.source,
            "updated_at": row.updated_at, "file_present": bool(row.file_present)})
    return [_video_dict(video, by_video.get(video.id, [])) for video in videos]


def get_video(video_id, db_path=None):
    with session_scope(db_path) as db:
        video = db.get(Video, video_id)
        if video is None:
            return None
        rows = db.execute(select(
            VideoContent.kind, VideoContent.language, VideoContent.source,
            VideoContent.updated_at, VideoContent.file_present).where(VideoContent.video_id == video_id)).all()
    return _video_dict(video, [{"kind": r.kind, "language": r.language, "source": r.source,
                                "updated_at": r.updated_at, "file_present": bool(r.file_present)} for r in rows])


def get_content(video_id, kind, language="original", source=None, db_path=None):
    """Return the stored JSON (already parsed) for one artifact, or None."""
    with session_scope(db_path) as db:
        query = select(VideoContent).where(
            VideoContent.video_id == video_id, VideoContent.kind == kind, VideoContent.language == language)
        if source is not None:
            query = query.where(VideoContent.source == source)
        rows = list(db.scalars(query.order_by(VideoContent.source)))
        if not rows:
            return None
        if source is None and kind == "transcript":
            order = {"whisper": 0, "uploaded": 1, "youtube": 2}
            rows.sort(key=lambda row: order.get(row.source, 9))
        row = rows[0]
        return {"video_id": video_id, "kind": row.kind, "language": row.language, "source": row.source,
                "updated_at": row.updated_at, "file_present": bool(row.file_present),
                "data": json.loads(row.data_json)}


def _video_dict(video, contents):
    return {"id": video.id, "title": video.title, "source": video.source, "filename": video.filename,
            "size_bytes": video.size_bytes, "parent_id": video.parent_id,
            "created_at": video.created_at, "contents": contents}


async def sync_loop(interval_seconds, db_path=None):
    """Background task: scan once at start-up, then every ``interval_seconds`` (0 = only once)."""
    while True:
        try:
            stats = await asyncio.to_thread(sync_files_to_db, db_path)
            if any(stats[key] for key in ("videos_added", "contents_added", "contents_updated", "contents_missing")):
                logger.info("Database sync: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Database sync failed; it will be retried")
        if interval_seconds <= 0:
            return
        await asyncio.sleep(interval_seconds)


def sync_interval_seconds():
    try:
        return max(0, int(os.getenv("LECTURESEEK_DB_SYNC_SECONDS", "30")))
    except ValueError:
        return 30
