"""indexes matching the hot queries

Revision ID: b8e4d2f6a913
Revises: a7f3e91c2d05
Create Date: 2026-12-24 18:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8e4d2f6a913'
down_revision: Union[str, Sequence[str], None] = 'a7f3e91c2d05'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        'ix_events_user_type_created', 'events', ['user_id', 'event_type', 'created_at']
    )
    op.drop_index('ix_events_user_id', table_name='events')
    op.drop_index('ix_events_event_type', table_name='events')

    op.create_index(
        'ix_jobs_pending',
        'jobs',
        ['created_at'],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index('ix_jobs_status', table_name='jobs')

    op.create_index('ix_posts_created_at_id', 'posts', ['created_at', 'id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_posts_created_at_id', table_name='posts')

    op.create_index('ix_jobs_status', 'jobs', ['status'])
    op.drop_index('ix_jobs_pending', table_name='jobs')

    op.create_index('ix_events_event_type', 'events', ['event_type'])
    op.create_index('ix_events_user_id', 'events', ['user_id'])
    op.drop_index('ix_events_user_type_created', table_name='events')
