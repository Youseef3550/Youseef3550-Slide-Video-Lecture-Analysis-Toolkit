"""Add lecture content, AI quiz, and batch upload tables.

Revision ID: 0002_lecture_content_and_batch_tables
Revises: 0001_durable_job_table
Create Date: 2026-12-06
"""

from alembic import op

from lms_models import (
    AiQuiz,
    AiQuizAttempt,
    BatchUploadItem,
    BatchUploadJob,
    LectureOutline,
    LectureSummary,
    LectureTranscript,
    LectureVideo,
)


revision = "0002_lecture_content_and_batch_tables"
down_revision = "0001_durable_job_table"
branch_labels = None
depends_on = None

_NEW_TABLES = (
    LectureVideo,
    LectureTranscript,
    LectureOutline,
    LectureSummary,
    AiQuiz,
    AiQuizAttempt,
    BatchUploadJob,
    BatchUploadItem,
)


def upgrade():
    bind = op.get_bind()
    for model in _NEW_TABLES:
        model.__table__.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    for model in reversed(_NEW_TABLES):
        model.__table__.drop(bind, checkfirst=True)
