"""Instructor-only API over the database copy of lecture videos and their contents."""
import asyncio

from fastapi import APIRouter, Depends, HTTPException

import content_store
import instructor_lms

router = APIRouter(prefix="/api/db", tags=["database"])


def _lectures_by_video(video_ids):
    """{video_id: [{lecture_id, course_id, title, owner_id}]} for videos used in a course."""
    if not video_ids:
        return {}
    marks = ",".join("?" for _ in video_ids)
    with instructor_lms._connect() as db:
        rows = db.execute(
            f"""SELECT l.id AS lecture_id, l.course_id, l.title, l.video_id, c.owner_id
                FROM lectures l JOIN courses c ON c.id=l.course_id WHERE l.video_id IN ({marks})""",
            list(video_ids),
        ).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["video_id"], []).append(dict(row))
    return result


def _visible(video_id, user, lectures):
    """A video is visible if it is not used by any course, or the instructor owns a course that uses it."""
    uses = lectures.get(video_id, [])
    return not uses or any(item["owner_id"] == user["id"] for item in uses)


def _public(video, lectures):
    return {**video, "lectures": [{"lecture_id": item["lecture_id"], "course_id": item["course_id"],
                                   "title": item["title"]} for item in lectures.get(video["id"], [])]}


@router.get("/videos")
def list_videos(include_derived: bool = False, user=Depends(instructor_lms.current_user)):
    instructor_lms._instructor(user)
    videos = content_store.list_videos(instructor_lms.DB_PATH, include_derived=include_derived)
    lectures = _lectures_by_video([video["id"] for video in videos])
    return {"videos": [_public(video, lectures) for video in videos if _visible(video["id"], user, lectures)]}


@router.get("/videos/{video_id}")
def get_video(video_id: str, user=Depends(instructor_lms.current_user)):
    instructor_lms._instructor(user)
    video = content_store.get_video(video_id, instructor_lms.DB_PATH)
    lectures = _lectures_by_video([video_id])
    if video is None or not _visible(video_id, user, lectures):
        raise HTTPException(404, "Video not found.")
    return _public(video, lectures)


@router.get("/videos/{video_id}/content/{kind}")
def get_video_content(video_id: str, kind: str, language: str = "original", source: str | None = None,
                      user=Depends(instructor_lms.current_user)):
    instructor_lms._instructor(user)
    lectures = _lectures_by_video([video_id])
    if not _visible(video_id, user, lectures):
        raise HTTPException(404, "Video not found.")
    content = content_store.get_content(video_id, kind, language, source, instructor_lms.DB_PATH)
    if content is None:
        raise HTTPException(404, "No stored content of that kind for this video.")
    return content


@router.post("/sync")
async def sync_now(user=Depends(instructor_lms.current_user)):
    instructor_lms._instructor(user)
    stats = await asyncio.to_thread(content_store.sync_files_to_db, instructor_lms.DB_PATH)
    return {"success": True, **stats}
