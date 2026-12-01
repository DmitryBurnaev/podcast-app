"""Invalidate dashboard summaries transactionally.

Revision ID: 0025
Revises: 0024
"""

import sqlalchemy as sa
from alembic import op
from alembic.operations import Operations

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels = None
depends_on = None

OWNER_FIELDS = {
    "podcast_podcasts": ("owner_id", "name", "description", "image_id"),
    "podcast_episodes": ("owner_id", "podcast_id", "audio_id"),
}
TRANSITION_TABLES = {
    "insert": "NEW TABLE AS inserted",
    "delete": "OLD TABLE AS deleted",
    "update": "OLD TABLE AS deleted NEW TABLE AS inserted",
}


def _create_trigger(operations: Operations, table: str, action: str, owners: str) -> None:
    name = f"dashboard_revision_{table}_{action}"
    operations.execute(f"""
        CREATE OR REPLACE FUNCTION {name}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE auth_users AS owner
            SET dashboard_revision = owner.dashboard_revision + 1
            FROM (
                SELECT id FROM auth_users
                WHERE id IN ({owners})
                ORDER BY id
                FOR NO KEY UPDATE
            ) AS affected
            WHERE owner.id = affected.id;
            RETURN NULL;
        END;
        $$
        """)
    operations.execute(f"""
        CREATE OR REPLACE TRIGGER {name}
        AFTER {action} ON {table}
        REFERENCING {TRANSITION_TABLES[action]}
        FOR EACH STATEMENT EXECUTE FUNCTION {name}()
        """)


def create_dashboard_revision_triggers(operations: Operations) -> None:
    """Update each affected owner once per statement, even for bulk writes."""
    for table, fields in OWNER_FIELDS.items():
        old_fields = ", ".join(f"old_row.{field}" for field in fields)
        new_fields = ", ".join(f"new_row.{field}" for field in fields)
        _create_trigger(operations, table, "insert", "SELECT owner_id FROM inserted")
        _create_trigger(operations, table, "delete", "SELECT owner_id FROM deleted")
        _create_trigger(
            operations,
            table,
            "update",
            f"""
            SELECT owners.owner_id
            FROM deleted AS old_row
            FULL JOIN inserted AS new_row USING (id)
            CROSS JOIN LATERAL (VALUES (old_row.owner_id), (new_row.owner_id)) AS owners(owner_id)
            WHERE ROW({old_fields}) IS DISTINCT FROM ROW({new_fields})
            """,
        )

    _create_trigger(
        operations,
        "media_files",
        "update",
        """
        SELECT episode.owner_id
        FROM deleted AS old_row
        JOIN inserted AS new_row USING (id)
        JOIN podcast_episodes AS episode ON episode.audio_id = new_row.id
        WHERE old_row.size IS DISTINCT FROM new_row.size
        """,
    )


def upgrade() -> None:
    op.add_column(
        "auth_users",
        sa.Column("dashboard_revision", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.create_index("ix_podcast_episodes_audio_id", "podcast_episodes", ["audio_id"])
    create_dashboard_revision_triggers(Operations(op.get_context()))


def downgrade() -> None:
    for table in (*OWNER_FIELDS, "media_files"):
        actions = ("update",) if table == "media_files" else TRANSITION_TABLES
        for action in actions:
            name = f"dashboard_revision_{table}_{action}"
            op.execute(f"DROP TRIGGER {name} ON {table}")
            op.execute(f"DROP FUNCTION {name}()")

    op.drop_index("ix_podcast_episodes_audio_id", table_name="podcast_episodes")
    op.drop_column("auth_users", "dashboard_revision")
