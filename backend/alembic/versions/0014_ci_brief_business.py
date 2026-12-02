"""Attach the business view to stored intelligence briefs."""

from alembic import op
import sqlalchemy as sa

revision = "0014_ci_brief_business"
down_revision = "0013_ci_my_products"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ci_briefs", sa.Column("business", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("ci_briefs", "business")
