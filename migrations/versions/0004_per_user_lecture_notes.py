"""Migrate lecture_notes to per-user rows (id = video_id:user_id).

Revision ID: 0004_per_user_lecture_notes
Revises: 0003_lecture_notes
Create Date: 2026-12-07
"""

from alembic import op
from sqlalchemy import inspect, text

from lms_models import LectureNote


revision = "0004_per_user_lecture_notes"
down_revision = "0003_lecture_notes"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = inspect(bind)
    if "lecture_notes" not in inspector.get_table_names():
        LectureNote.__table__.create(bind, checkfirst=True)
        return

    cols = {c["name"] for c in inspector.get_columns("lecture_notes")}
    if "user_id" in cols and "id" in cols:
        return

    old_rows = bind.execute(
        text("SELECT video_id, notes, summary, updated_at, summary_updated_at FROM lecture_notes")
    ).fetchall()
    bind.execute(text("DROP TABLE lecture_notes"))
    LectureNote.__table__.create(bind, checkfirst=True)
    for row in old_rows:
        vid = row[0]
        bind.execute(
            text(
                "INSERT INTO lecture_notes (id, video_id, user_id, notes, summary, updated_at, summary_updated_at) "
                "VALUES (:id, :video_id, :user_id, :notes, :summary, :updated_at, :summary_updated_at)"
            ),
            {
                "id": f"{vid}:anonymous",
                "video_id": vid,
                "user_id": "anonymous",
                "notes": row[1] or "",
                "summary": row[2] or "",
                "updated_at": row[3],
                "summary_updated_at": row[4],
            },
        )


def downgrade():
    pass
