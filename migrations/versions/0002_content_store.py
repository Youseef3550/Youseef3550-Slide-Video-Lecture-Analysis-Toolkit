"""Store videos and their transcripts, chapters, OCR text and quizzes in the database.

Revision ID: 0002_content_store
Revises: 0001_durable_job_table
Create Date: 2026-12-06
"""

from alembic import op

from lms_models import QuestionNote, Video, VideoContent


revision = "0002_content_store"
down_revision = "0001_durable_job_table"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    Video.__table__.create(bind, checkfirst=True)
    VideoContent.__table__.create(bind, checkfirst=True)
    QuestionNote.__table__.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    QuestionNote.__table__.drop(bind, checkfirst=True)
    VideoContent.__table__.drop(bind, checkfirst=True)
    Video.__table__.drop(bind, checkfirst=True)
