"""Index episode audio references for invalidating dashboard summaries.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_podcast_episodes_audio_id", "podcast_episodes", ["audio_id"])


def downgrade() -> None:
    op.drop_index("ix_podcast_episodes_audio_id", table_name="podcast_episodes")
