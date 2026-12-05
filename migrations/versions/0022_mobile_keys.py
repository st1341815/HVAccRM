"""移动端 API Key：mobile_keys 表。

手机 App 用长期 API Key 换会话 Cookie，从而不再依赖「账号密码 + 短信验证码」。
本迁移只建一张表；全新库走 0001 的 create_all 时表已由模型建出，
所以这里全部用 inspect 幂等守卫（与 0017/0021 一致）。

Revision ID: 0022_mobile_keys
Revises: 0021_dashboard_views
Create Date: 2026-11-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022_mobile_keys"
down_revision = "0021_dashboard_views"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "mobile_keys" not in set(inspector.get_table_names()):
        op.create_table(
            "mobile_keys",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(), nullable=False, server_default="移动端"),
            sa.Column("key_prefix", sa.String(), nullable=False, unique=True),
            sa.Column("key_hash", sa.String(), nullable=False),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("last_used_at", sa.String(), nullable=True),
            sa.Column("last_ip", sa.String(), nullable=True),
            sa.Column("last_ua", sa.String(), nullable=True),
            sa.Column("expires_at", sa.String(), nullable=True),
            sa.Column("revoked_at", sa.String(), nullable=True),
            sa.Column("revoked_by", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "mobile_keys" in set(inspector.get_table_names()):
        op.drop_table("mobile_keys")
