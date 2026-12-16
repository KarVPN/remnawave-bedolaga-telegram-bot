"""Миграция 0134: курсор прочтения, индексы и таблица устройств на PostgreSQL совпадают с моделью."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Ticket, TicketMessage, TicketPushDevice
from tests.fixtures.postgres_db import postgres_engine


MIGRATION = Path('migrations/alembic/versions/0134_ticket_app_notifications.py')


def _migration():
    spec = importlib.util.spec_from_file_location('m0134', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chain():
    module = _migration()
    assert (module.revision, module.down_revision) == ('0134', '0133')


def _run(connection, step: str) -> dict:
    module = _migration()
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        getattr(module, step)()
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    columns = {column['name'] for column in inspector.get_columns('tickets') if column['name'] == 'last_read_message_id'}
    return {
        'cursor_column': bool(columns),
        'indexes': {
            tuple(index['column_names'])
            for table in ('tickets', 'ticket_messages', 'ticket_push_devices')
            if table in tables
            for index in inspector.get_indexes(table)
        },
        'device_columns': (
            {column['name'] for column in inspector.get_columns('ticket_push_devices')}
            if 'ticket_push_devices' in tables
            else set()
        ),
        'device_token_unique': (
            {tuple(unique['column_names']) for unique in inspector.get_unique_constraints('ticket_push_devices')}
            if 'ticket_push_devices' in tables
            else set()
        ),
    }


def _restore_model_tables(connection) -> None:
    for model in (TicketPushDevice, Ticket, TicketMessage):
        model.__table__.create(connection, checkfirst=True)


@pytest.mark.postgres
async def test_upgrade_matches_model_and_downgrade_reverts(postgres_database):
    async with postgres_engine(postgres_database, [TicketPushDevice.__table__, Ticket.__table__]) as engine:
        async with engine.begin() as connection:
            try:
                await connection.run_sync(_run, 'downgrade')
                created = await connection.run_sync(_run, 'upgrade')
            finally:
                await connection.run_sync(_restore_model_tables)

    assert created['cursor_column']
    assert created['device_columns'] == {column.name for column in TicketPushDevice.__table__.columns}
    assert ('token',) in created['device_token_unique']
    assert ('user_id',) in created['indexes']
    assert ('ticket_id', 'is_from_admin', 'id') in created['indexes']
