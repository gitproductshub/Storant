"""create menu_scan_pages table

Pages of a menu scan already read, so a re-uploaded file continues where the scan stopped.

Revision ID: 0068
Revises: 0067
Create Date: 2026-12-08 12:00:00.000000

Rules: forward-only and non-destructive (old app versions must keep working against the new schema);
new tenant tables need Row-Level Security — autogenerate adds it, for hand-written ones use
app.db.rls.enable_tenant_rls("table") / enable_child_rls("table", "fk_column", "parent_table").
"""
from alembic import op
import sqlalchemy as sa

from app.db.rls import enable_tenant_rls

revision = '0068'
down_revision = '0067'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('menu_scan_pages',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('tenant_id', sa.UUID(), nullable=False),
    sa.Column('file_key', sa.String(length=80), nullable=False),
    sa.Column('page', sa.Integer(), nullable=False),
    sa.Column('mode', sa.String(length=10), nullable=False),
    sa.Column('result', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_menu_scan_pages')),
    sa.UniqueConstraint('tenant_id', 'file_key', 'page', name=op.f('uq_menu_scan_pages_tenant_id')),
    )
    op.create_index(op.f('ix_menu_scan_pages_tenant_id'), 'menu_scan_pages', ['tenant_id'], unique=False)
    enable_tenant_rls('menu_scan_pages')


def downgrade() -> None:
    op.drop_index(op.f('ix_menu_scan_pages_tenant_id'), table_name='menu_scan_pages')
    op.drop_table('menu_scan_pages')
