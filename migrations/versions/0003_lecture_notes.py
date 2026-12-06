"""Add lecture_notes table for Notes tab persistence.

Revision ID: 0003_lecture_notes
Revises: 0002_lecture_content_and_batch_tables
Create Date: 2026-12-07
"""

from alembic import op

from lms_models import LectureNote


revision = "0003_lecture_notes"
down_revision = "0002_lecture_content_and_batch_tables"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    LectureNote.__table__.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    LectureNote.__table__.drop(bind, checkfirst=True)
