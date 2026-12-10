"""Allow the price_changed notification kind."""

from alembic import op

revision = "0015_ci_price_notification"
down_revision = "0014_ci_brief_business"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_ci_notification_kind"
NEW_KINDS = ("run_completed", "run_failed", "brief_ready", "schedule_skipped",
             "schedule_blocked", "schedule_fired", "price_changed")
OLD_KINDS = ("run_completed", "run_failed", "brief_ready", "schedule_skipped",
             "schedule_blocked", "schedule_fired")


def _kinds(values: tuple[str, ...]) -> str:
    return "kind IN (" + ",".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, "ci_notifications", type_="check")
    op.create_check_constraint(CONSTRAINT, "ci_notifications", _kinds(NEW_KINDS))


def downgrade() -> None:
    op.execute("DELETE FROM ci_notifications WHERE kind = 'price_changed'")
    op.drop_constraint(CONSTRAINT, "ci_notifications", type_="check")
    op.create_check_constraint(CONSTRAINT, "ci_notifications", _kinds(OLD_KINDS))
