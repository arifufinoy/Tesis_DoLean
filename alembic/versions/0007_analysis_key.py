"""Detected key (tonality) per analysis.

Adds key_tonic ("C".."B"), key_mode ("major"/"minor") and key_confidence (Pearson correlation
with the Krumhansl-Kessler profile) to analyses and backfills completed analyses with
app/dsp/key.py.
"""

from types import SimpleNamespace
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0007_analysis_key"
down_revision: Union[str, None] = "0006_tuning_score"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("key_tonic", sa.String(2), nullable=True))
    op.add_column("analyses", sa.Column("key_mode", sa.String(5), nullable=True))
    op.add_column("analyses", sa.Column("key_confidence", sa.Float(), nullable=True))

    from app.dsp.key import estimate_key

    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT n.analysis_id, n.detected_midi, n.start_time, n.end_time FROM note_segments n "
            "JOIN analyses a ON a.id = n.analysis_id WHERE a.status = 'completed' AND n.detected_midi IS NOT NULL"
        )
    )
    notes_by_analysis: dict = {}
    for analysis_id, midi, start, end in rows:
        notes_by_analysis.setdefault(analysis_id, []).append(SimpleNamespace(detected_midi=midi, start_time=start, end_time=end))
    for analysis_id, notes in notes_by_analysis.items():
        estimate = estimate_key(notes)
        if estimate is None:
            continue
        bind.execute(
            sa.text("UPDATE analyses SET key_tonic = :tonic, key_mode = :mode, key_confidence = :confidence WHERE id = :id"),
            {"tonic": estimate.key.tonic_name, "mode": estimate.key.mode, "confidence": estimate.key.correlation, "id": analysis_id},
        )


def downgrade() -> None:
    op.drop_column("analyses", "key_confidence")
    op.drop_column("analyses", "key_mode")
    op.drop_column("analyses", "key_tonic")
