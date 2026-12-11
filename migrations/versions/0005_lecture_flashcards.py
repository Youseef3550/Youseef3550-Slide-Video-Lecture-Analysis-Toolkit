"""Add lecture_flashcards table for AI flashcards and spaced repetition tracking.

Revision ID: 0005_lecture_flashcards
Revises: 0004_per_user_lecture_notes
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa


revision = "0005_lecture_flashcards"
down_revision = "0004_per_user_lecture_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "lecture_flashcards" in inspector.get_table_names():
        return
    op.create_table(
        "lecture_flashcards",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("video_id", sa.String(length=64), nullable=False, index=True),
        sa.Column("user_id", sa.String(length=64), nullable=False, server_default="anonymous", index=True),
        sa.Column("chapter_index", sa.Integer(), nullable=True),
        sa.Column("chapter_title", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("front", sa.Text(), nullable=False),
        sa.Column("back", sa.Text(), nullable=False),
        sa.Column("source_timestamp", sa.String(length=16), nullable=False, server_default="00:00"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="new"),
        sa.Column("review_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("lecture_flashcards")
