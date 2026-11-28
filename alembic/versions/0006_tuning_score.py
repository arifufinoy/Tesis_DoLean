"""Tuning score per analysis (0-100) for scoring and progress history.

Adds tuning_score, mean_abs_cents, in_tune_ratio and scored_notes to analyses and backfills
completed analyses with the same formula as app/services/scoring.py:
note score = 100 * clamp(1 - (|cents| - 10) / 40, 0, 1), weighted by note duration.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0006_tuning_score"
down_revision: Union[str, None] = "0005_email_verification"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("tuning_score", sa.Float(), nullable=True))
    op.add_column("analyses", sa.Column("mean_abs_cents", sa.Float(), nullable=True))
    op.add_column("analyses", sa.Column("in_tune_ratio", sa.Float(), nullable=True))
    op.add_column("analyses", sa.Column("scored_notes", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE analyses AS a
        SET tuning_score = s.score, mean_abs_cents = s.cents, in_tune_ratio = s.in_tune, scored_notes = s.notes
        FROM (
            SELECT analysis_id,
                   ROUND(CAST(SUM((end_time - start_time) * 100 * GREATEST(0, LEAST(1, 1 - (GREATEST(0, ABS(deviation_cents) - 10)) / 40.0)))
                              / SUM(end_time - start_time) AS numeric), 1) AS score,
                   ROUND(CAST(SUM((end_time - start_time) * ABS(deviation_cents)) / SUM(end_time - start_time) AS numeric), 1) AS cents,
                   ROUND(CAST(SUM(CASE WHEN ABS(deviation_cents) <= 20 THEN end_time - start_time ELSE 0 END)
                              / SUM(end_time - start_time) AS numeric), 3) AS in_tune,
                   COUNT(*) AS notes
            FROM note_segments
            WHERE deviation_cents IS NOT NULL AND end_time > start_time
            GROUP BY analysis_id
        ) AS s
        WHERE a.id = s.analysis_id AND a.status = 'completed'
        """
    )
    op.create_index("ix_analyses_created_at", "analyses", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_analyses_created_at", table_name="analyses")
    op.drop_column("analyses", "scored_notes")
    op.drop_column("analyses", "in_tune_ratio")
    op.drop_column("analyses", "mean_abs_cents")
    op.drop_column("analyses", "tuning_score")
