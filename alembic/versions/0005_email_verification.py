"""Email verification, single-use email codes and login lockout.

* users: email_verified_at, failed_login_attempts, locked_until.
  Existing accounts are marked as verified so nobody already registered gets locked out.
* auth_codes: replaces recovery_tokens. Stores the 6-digit code (HMAC) and the link token
  (SHA-256) for both email verification and password recovery.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0005_email_verification"
down_revision: Union[str, None] = "0004_processing_job_analysis"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

auth_code_purpose = postgresql.ENUM("email_verification", "password_reset", name="auth_code_purpose", create_type=False)


def upgrade() -> None:
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("failed_login_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    # Las cuentas creadas antes de la verificación por correo se consideran verificadas.
    op.execute("UPDATE users SET email_verified_at = created_at WHERE email_verified_at IS NULL")

    auth_code_purpose.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "auth_codes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("purpose", auth_code_purpose, nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("link_token_hash", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("link_token_hash", name="uq_auth_codes_link_token_hash"),
    )
    op.create_index("ix_auth_codes_user_purpose", "auth_codes", ["user_id", "purpose"])

    op.drop_index("ix_recovery_tokens_user_id", table_name="recovery_tokens")
    op.drop_table("recovery_tokens")


def downgrade() -> None:
    op.create_table(
        "recovery_tokens",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token_hash", sa.String(255), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("token_hash", name="uq_recovery_tokens_token_hash"),
    )
    op.create_index("ix_recovery_tokens_user_id", "recovery_tokens", ["user_id"])
    op.drop_index("ix_auth_codes_user_purpose", table_name="auth_codes")
    op.drop_table("auth_codes")
    auth_code_purpose.drop(op.get_bind(), checkfirst=True)
    op.drop_column("users", "locked_until")
    op.drop_column("users", "failed_login_attempts")
    op.drop_column("users", "email_verified_at")
