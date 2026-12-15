"""EX-04 admission records (journal schema v12). Paper-only and offline.

v12 adds the append-only exposure_ceilings change log (account/product ceiling history) and three
columns on order_admissions (ceiling_ack, exposure_result, exposure_limit). The account-wide total cap
logs its changes in the same exposure_ceilings table under the reserved product key '*', and
order_admissions gains total_exposure_result, total_exposure_limit and ceilings_exceeded.

v12 adds one append-only table, order_admissions: one row per order submitted from v12 on, recording
the requested and approved base units, the risk decision and its policy revision, decision references,
the manual-override mark with what risk would have decided, the effective permission ceiling, the
reservation (including any fee allowance or all-in market-buy cap), the fee profile used and the
bot trading state at admission. Per book: exported and deleted with an archived book.

Orders recorded before v12 have no admission row; their reads report a legacy record.
"""

ADMISSION_TABLES = ('order_admissions', 'exposure_ceilings')

APPEND_ONLY = "BEGIN SELECT RAISE(ABORT,'append-only journal'); END"
DELETED = 'EXISTS (SELECT 1 FROM deletions d WHERE d.account=OLD.account AND d.book=OLD.book)'
ARCHIVED = ("EXISTS (SELECT 1 FROM archives a WHERE a.account=NEW.account AND a.book=NEW.book AND NOT EXISTS "
            "(SELECT 1 FROM restores r WHERE r.account=a.account AND r.archive=a.command))")
RECORDED = ('recorded_us INTEGER NOT NULL, recorded_ns INTEGER NOT NULL '
            "CHECK(typeof(recorded_ns)='integer' AND recorded_ns BETWEEN 0 AND 999)")


def _exposure_schema(db):
    """Exposure ceiling columns and change log, part of v12 (v12 was never committed)."""
    db.execute("ALTER TABLE order_admissions ADD COLUMN ceiling_ack INTEGER NOT NULL DEFAULT 0 "
               "CHECK(ceiling_ack IN (0,1))")
    db.execute("ALTER TABLE order_admissions ADD COLUMN exposure_result TEXT CHECK(exposure_result IS NULL OR "
               "exposure_result IN ('within','exceeded','unknown'))")
    db.execute("ALTER TABLE order_admissions ADD COLUMN exposure_limit TEXT")
    # Account-level configuration history: not tied to one book, so book deletion never removes it.
    db.execute(f"""CREATE TABLE exposure_ceilings (
        account TEXT NOT NULL, product TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1),
        old_percent TEXT NOT NULL, new_percent TEXT NOT NULL, source TEXT NOT NULL,
        {RECORDED},
        PRIMARY KEY(account, product, revision))""")
    db.execute(f'CREATE TRIGGER prevent_UPDATE_exposure_ceilings BEFORE UPDATE ON exposure_ceilings {APPEND_ONLY}')
    db.execute(f'CREATE TRIGGER prevent_DELETE_exposure_ceilings BEFORE DELETE ON exposure_ceilings {APPEND_ONLY}')
    db.execute("""CREATE TRIGGER next_revision_exposure_ceilings BEFORE INSERT ON exposure_ceilings
        WHEN NEW.revision != 1 + (SELECT count(*) FROM exposure_ceilings e WHERE e.account=NEW.account
                                  AND e.product=NEW.product)
        BEGIN SELECT RAISE(ABORT,'exposure ceiling revision'); END""")
    _total_schema(db)


def _total_schema(db):
    """Account-wide total exposure columns on order_admissions, part of v12 (never committed)."""
    db.execute("ALTER TABLE order_admissions ADD COLUMN total_exposure_result TEXT "
               "CHECK(total_exposure_result IS NULL OR total_exposure_result IN ('within','exceeded','unknown'))")
    db.execute("ALTER TABLE order_admissions ADD COLUMN total_exposure_limit TEXT")
    db.execute("ALTER TABLE order_admissions ADD COLUMN ceilings_exceeded TEXT CHECK(ceilings_exceeded IS NULL OR "
               "ceilings_exceeded IN ('product','total','product,total'))")


def extend(db):
    """Bring an earlier uncommitted v12 layout (without the exposure ceiling) up to the current v12."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'order_admissions' not in tables:
        raise ValueError('unexpected admission journal layout')
    if 'exposure_ceilings' not in tables:
        _exposure_schema(db)  # also adds the total exposure columns
        return
    columns = {r[1] for r in db.execute('PRAGMA table_info(order_admissions)')}
    if 'total_exposure_result' not in columns:
        _total_schema(db)


def upgrade(db):
    """v11 -> v12 under the caller's BEGIN IMMEDIATE; a damaged v11 raises and stays v11."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    needed = {'prevent_UPDATE_orders', 'prevent_UPDATE_order_events', 'order_event_order',
              'prevent_UPDATE_sim_evaluations', 'next_seq_sim_evaluations'}
    if not {'orders', 'order_events', 'sim_evaluations', 'deletions', 'archives', 'restores'} <= tables \
            or tables & set(ADMISSION_TABLES) or not needed <= triggers:
        raise ValueError('unexpected simulation journal layout')
    recorded = RECORDED

    def units(c):
        return (f"{c} TEXT CHECK({c} IS NULL OR (CAST({c} AS INTEGER) >= 0 "
                f"AND CAST(CAST({c} AS INTEGER) AS TEXT) = {c}))")
    db.execute(f"""CREATE TABLE order_admissions (
        account TEXT NOT NULL, book TEXT NOT NULL, client TEXT NOT NULL,
        {units('requested')}, {units('approved')},
        risk_outcome TEXT CHECK(risk_outcome IS NULL OR risk_outcome IN ('approve','resize','reject','needs_input')),
        risk_decision TEXT, risk_policy TEXT, strategy_signal TEXT, suite_decision TEXT, config_revision TEXT,
        manual_override INTEGER NOT NULL CHECK(manual_override IN (0,1)),
        would_have TEXT CHECK(would_have IS NULL OR would_have IN
            ('approve','resize','reject','needs_input','not evaluated')),
        {units('ceiling')}, reserved_asset TEXT, {units('reserved')},
        fee_allowance TEXT NOT NULL, {units('quote_cap')},
        fee_family TEXT, fee_instrument TEXT, fee_version INTEGER, fee_rate_source TEXT,
        trading_state TEXT CHECK(trading_state IS NULL OR trading_state IN ('normal','reduce_only','paused')),
        binding TEXT NOT NULL,
        {recorded},
        PRIMARY KEY(account,client),
        CHECK(manual_override = 0 OR would_have IS NOT NULL),
        FOREIGN KEY(account,client) REFERENCES orders(account,client))""")
    deleted, current, append_only = DELETED, ARCHIVED, APPEND_ONLY
    db.execute(f'CREATE TRIGGER prevent_UPDATE_order_admissions BEFORE UPDATE ON order_admissions {append_only}')
    db.execute(f'CREATE TRIGGER prevent_DELETE_order_admissions BEFORE DELETE ON order_admissions WHEN NOT {deleted} '
               f'{append_only}')
    db.execute(f"""CREATE TRIGGER archived_order_admissions BEFORE INSERT ON order_admissions WHEN {current}
        BEGIN SELECT RAISE(ABORT,'archived book'); END""")
    db.execute("""CREATE TRIGGER admission_order BEFORE INSERT ON order_admissions
        WHEN NOT EXISTS (SELECT 1 FROM orders o WHERE o.account=NEW.account AND o.client=NEW.client
                         AND o.book=NEW.book)
        BEGIN SELECT RAISE(ABORT,'unknown order'); END""")
    _exposure_schema(db)
    db.execute('PRAGMA user_version=12')
