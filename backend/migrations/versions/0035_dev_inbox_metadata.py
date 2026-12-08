"""Persist private ticket metadata and attribute operations to their actual principal."""
from alembic import op
import sqlalchemy as sa

revision = "0035_dev_inbox_metadata"
down_revision = "0034_dev_inbox"
branch_labels = None
depends_on = None

T, E, L, C = "dev_inbox_tickets", "dev_inbox_events", "dev_inbox_labels", "dev_inbox_counters"
STATUSES = "status IN ('pending','active','resolved')"
KINDS = "kind IN ('note','resolve','reopen','start','defer')"


def _scopes(db):
    # Existing inbox tables FORCE RLS, including for the owner. Never disable it
    # during a migration: backfill one registered tenant at a time.
    tenants = db.execute(sa.text("SELECT w.id, w.owner_user_id, u.username FROM workspaces w "
                                 "JOIN users u ON u.id=w.owner_user_id")).all()
    for tenant, uid, name in tenants:
        if db.dialect.name == "postgresql":
            db.execute(sa.text("SELECT set_config('app.workspace_id', :tenant, true)"), {"tenant": tenant})
        yield {"tenant": tenant, "actor": "user:" + str(uid), "name": name}


def upgrade():
    db = op.get_bind()
    for table in (T, E):
        op.add_column(table, sa.Column("actor_key", sa.String(80)))
        op.add_column(table, sa.Column("author_name", sa.String(120)))
    op.add_column(T, sa.Column("number", sa.Integer()))
    op.add_column(T, sa.Column("type", sa.String(16), nullable=False, server_default="other"))
    op.add_column(T, sa.Column("rationale", sa.Text()))
    op.add_column(T, sa.Column("updated_at", sa.DateTime(timezone=True)))
    op.add_column(T, sa.Column("comment_count", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(C, sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
                                 primary_key=True), sa.Column("last_number", sa.Integer(), nullable=False))
    for scope in _scopes(db):
        # Prior contract permitted only the owner of this private workspace to create native tickets.
        db.execute(sa.text(f"""WITH ranked AS (
            SELECT id,row_number() OVER (ORDER BY created_at,id) AS n FROM {T} WHERE workspace_id=:tenant
        ) UPDATE {T} SET number=(SELECT n FROM ranked WHERE ranked.id={T}.id),
          actor_key=:actor,author_name=:name,
          updated_at=COALESCE((SELECT max(e.created_at) FROM {E} e WHERE e.workspace_id=:tenant AND e.ticket_id={T}.id),created_at),
          comment_count=(SELECT count(*) FROM {E} e WHERE e.workspace_id=:tenant AND e.ticket_id={T}.id AND e.kind='note')
          WHERE workspace_id=:tenant"""), scope)
        db.execute(sa.text(f"""UPDATE {E} SET actor_key='user:' || CAST(actor_user_id AS VARCHAR),
          author_name=(SELECT username FROM users WHERE users.id={E}.actor_user_id) WHERE workspace_id=:tenant"""), scope)
        db.execute(sa.text(f"""INSERT INTO {C}(workspace_id,last_number)
          SELECT workspace_id,max(number) FROM {T} WHERE workspace_id=:tenant GROUP BY workspace_id"""), scope)

    with op.batch_alter_table(T) as batch:
        batch.alter_column("actor_key", existing_type=sa.String(80), nullable=False)
        batch.alter_column("author_name", existing_type=sa.String(120), nullable=False)
        batch.alter_column("number", existing_type=sa.Integer(), nullable=False)
        batch.alter_column("updated_at", existing_type=sa.DateTime(timezone=True), nullable=False)
        batch.drop_constraint("uq_dev_inbox_origin", type_="unique")
        batch.drop_constraint("ck_dev_inbox_status", type_="check")
        batch.create_unique_constraint("uq_dev_inbox_actor_origin", ["workspace_id", "actor_key", "source_key"])
        batch.create_unique_constraint("uq_dev_inbox_number", ["workspace_id", "number"])
        batch.create_check_constraint("ck_dev_inbox_type", "type IN ('bug','feature','improvement','other')")
        batch.create_check_constraint("ck_dev_inbox_status", STATUSES)
    with op.batch_alter_table(E) as batch:
        batch.alter_column("actor_key", existing_type=sa.String(80), nullable=False)
        batch.alter_column("author_name", existing_type=sa.String(120), nullable=False)
        batch.alter_column("actor_user_id", existing_type=sa.Integer(), nullable=True)
        batch.drop_constraint("uq_dev_inbox_event_request", type_="unique")
        batch.drop_constraint("ck_dev_inbox_event_kind", type_="check")
        batch.drop_constraint("ck_dev_inbox_event_status", type_="check")
        batch.create_unique_constraint("uq_dev_inbox_actor_event_request", ["workspace_id", "ticket_id", "actor_key", "request_key"])
        batch.create_check_constraint("ck_dev_inbox_event_kind", KINDS)
        batch.create_check_constraint("ck_dev_inbox_event_status", STATUSES)
    op.create_table(L,
        sa.Column("workspace_id", sa.String(36), primary_key=True),
        sa.Column("ticket_id", sa.String(36), primary_key=True),
        sa.Column("label", sa.String(32), primary_key=True),
        sa.ForeignKeyConstraint(["workspace_id","ticket_id"], [T+".workspace_id",T+".id"],
                                name="fk_dev_inbox_label_tenant_ticket", ondelete="CASCADE"))
    op.create_index("ix_dev_inbox_label_search", L, ["workspace_id","label","ticket_id"])
    if db.dialect.name == "postgresql":
        clause = "workspace_id = current_setting('app.workspace_id', true)"
        for table in (L, C):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY workspace_scope ON {table} USING ({clause}) WITH CHECK ({clause})")


def downgrade():
    db = op.get_bind()
    for scope in _scopes(db):
        unsupported = db.execute(sa.text(f"""SELECT EXISTS (SELECT 1 FROM {T} WHERE workspace_id=:tenant AND
            (source!='studiolo' OR status='active' OR type!='other' OR rationale IS NOT NULL)) OR
            EXISTS (SELECT 1 FROM {L} WHERE workspace_id=:tenant) OR
            EXISTS (SELECT 1 FROM {E} WHERE workspace_id=:tenant AND
                 (actor_user_id IS NULL OR status='active' OR kind NOT IN ('note','resolve','reopen')))"""), scope).scalar()
        if unsupported:
            raise RuntimeError("Older inbox cannot represent these records; keep the data and roll back the application instead.")
    op.drop_table(L)
    op.drop_table(C)
    with op.batch_alter_table(E) as batch:
        batch.drop_constraint("uq_dev_inbox_actor_event_request", type_="unique")
        batch.drop_constraint("ck_dev_inbox_event_status", type_="check")
        batch.drop_constraint("ck_dev_inbox_event_kind", type_="check")
        batch.create_check_constraint("ck_dev_inbox_event_status", "status IN ('pending','resolved')")
        batch.create_check_constraint("ck_dev_inbox_event_kind", "kind IN ('note','resolve','reopen')")
        batch.create_unique_constraint("uq_dev_inbox_event_request", ["workspace_id","ticket_id","request_key"])
        batch.alter_column("actor_user_id", existing_type=sa.Integer(), nullable=False)
        batch.drop_column("actor_key")
        batch.drop_column("author_name")
    with op.batch_alter_table(T) as batch:
        batch.drop_constraint("uq_dev_inbox_actor_origin", type_="unique")
        batch.drop_constraint("uq_dev_inbox_number", type_="unique")
        batch.drop_constraint("ck_dev_inbox_type", type_="check")
        batch.drop_constraint("ck_dev_inbox_status", type_="check")
        batch.create_check_constraint("ck_dev_inbox_status", "status IN ('pending','resolved')")
        batch.create_unique_constraint("uq_dev_inbox_origin", ["workspace_id","source","source_key"])
        for column in ("actor_key","author_name","number","type","rationale","updated_at","comment_count"):
            batch.drop_column(column)
