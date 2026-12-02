"""Index referencing columns used by owner queries and foreign keys.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels = None
depends_on = None

FK_INDEXES = (
    ("auth_invites", ("owner_id",)),
    ("auth_sessions", ("user_id",)),
    ("auth_user_access_tokens", ("user_id",)),
    ("podcast_cookies", ("owner_id",)),
    ("podcast_podcasts", ("owner_id", "id")),
    ("podcast_podcasts", ("image_id",)),
    ("podcast_podcasts", ("rss_id",)),
    ("podcast_episodes", ("audio_id",)),
    ("podcast_episodes", ("image_id",)),
    ("podcast_episodes", ("cookie_id",)),
)


def upgrade() -> None:
    for table, columns in FK_INDEXES:
        op.create_index(f"ix_{table}_{'_'.join(columns)}", table, columns)


def downgrade() -> None:
    for table, columns in reversed(FK_INDEXES):
        op.drop_index(f"ix_{table}_{'_'.join(columns)}", table_name=table)
