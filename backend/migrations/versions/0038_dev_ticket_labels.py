"""Track ticket label changes as attributed, revisioned inbox events."""
from alembic import op
import sqlalchemy as sa

revision = "0038_dev_ticket_labels"
down_revision = "0037_dev_agent_tools"
branch_labels = None
depends_on = None

E = "dev_inbox_events"
OLD_KINDS = "'note','resolve','reopen','start','defer'"


def upgrade():
    # No existing tickets or grants are rewritten. Old events have NULL snapshots.
    with op.batch_alter_table(E) as b:
        b.add_column(sa.Column("previous_labels", sa.JSON(none_as_null=True)))
        b.add_column(sa.Column("labels", sa.JSON(none_as_null=True)))
        b.drop_constraint("ck_dev_inbox_event_kind", type_="check")
        b.create_check_constraint("ck_dev_inbox_event_kind", f"kind IN ({OLD_KINDS},'set_labels')")
        b.create_check_constraint("ck_dev_inbox_event_labels",
            "(kind = 'set_labels' AND previous_labels IS NOT NULL AND labels IS NOT NULL) OR "
            "(kind != 'set_labels' AND previous_labels IS NULL AND labels IS NULL)")


def downgrade():
    # A silent downgrade would discard label history. The tenant check respects FORCE RLS.
    db = op.get_bind()
    for tenant in db.execute(sa.text("SELECT id FROM workspaces")).scalars().all():
        if db.dialect.name == "postgresql":
            db.execute(sa.text("SELECT set_config('app.workspace_id', :w, true)"), {"w": tenant})
        if db.scalar(sa.text(f"SELECT 1 FROM {E} WHERE workspace_id=:w AND kind='set_labels' LIMIT 1"), {"w": tenant}):
            raise RuntimeError("Existing ticket label history requires 0038; preserve the database and roll back the application instead.")
    with op.batch_alter_table(E) as b:
        b.drop_constraint("ck_dev_inbox_event_labels", type_="check")
        b.drop_constraint("ck_dev_inbox_event_kind", type_="check")
        b.create_check_constraint("ck_dev_inbox_event_kind", f"kind IN ({OLD_KINDS})")
        b.drop_column("labels")
        b.drop_column("previous_labels")
