"""baseline

Revision ID: 2acf33fdeff7
Revises:
Create Date: 2026-12-26 16:58:22.692176

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "2acf33fdeff7"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
