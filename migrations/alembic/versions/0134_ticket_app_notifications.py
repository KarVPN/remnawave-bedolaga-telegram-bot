"""App support ticket read cursors and push-device registrations."""

import sqlalchemy as sa
from alembic import op


revision = '0134'
down_revision = '0133'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('tickets', sa.Column('last_read_message_id', sa.Integer(), server_default='0', nullable=False))
    op.create_index('ix_tickets_user_id', 'tickets', ['user_id'])
    op.create_index('ix_ticket_messages_ticket_admin_id', 'ticket_messages', ['ticket_id', 'is_from_admin', 'id'])
    op.create_table(
        'ticket_push_devices',
        sa.Column('device_id', sa.String(128), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('token', sa.String(2048), unique=True, nullable=False),
        sa.Column('platform', sa.String(7), nullable=False),
        sa.Column('locale', sa.String(2), nullable=False),
        sa.Column('registration_id', sa.String(32), nullable=False),
        sa.Column('registered_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_ticket_push_devices_user_id', 'ticket_push_devices', ['user_id'])


def downgrade():
    op.drop_table('ticket_push_devices')
    op.drop_index('ix_ticket_messages_ticket_admin_id', table_name='ticket_messages')
    op.drop_index('ix_tickets_user_id', table_name='tickets')
    op.drop_column('tickets', 'last_read_message_id')
