from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app.config.account_managers import DEFAULT_MANAGER_ID, legacy_manager_id, parse_bot_managers
from app.config.settings import get_settings


def migrate_trades_table(engine: Engine) -> None:
    """Add trade tracking columns to existing SQLite databases."""
    inspector = inspect(engine)
    if "trades" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("trades")}
    additions: list[tuple[str, str]] = [
        ("source_tweet_id", "VARCHAR(64)"),
        ("order_type", "VARCHAR(32)"),
        ("ask_price", "REAL"),
        ("limit_price", "REAL"),
        ("fill_price", "REAL"),
        ("error_message", "VARCHAR(512)"),
        ("account_number", "VARCHAR(64)"),
        ("updated_at", "DATETIME"),
        ("manager_id", "VARCHAR(32)"),
    ]

    with engine.begin() as connection:
        for column_name, column_type in additions:
            if column_name in existing:
                continue
            connection.execute(text(f"ALTER TABLE trades ADD COLUMN {column_name} {column_type}"))
            existing.add(column_name)

        if "updated_at" in existing:
            connection.execute(text("UPDATE trades SET updated_at = created_at WHERE updated_at IS NULL"))
        if "manager_id" in existing:
            backfill_manager = legacy_manager_id(get_settings())
            connection.execute(
                text("UPDATE trades SET manager_id = :manager_id WHERE manager_id IS NULL"),
                {"manager_id": backfill_manager},
            )


def migrate_parsed_signals_table(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    if "manager_id" in existing:
        return

    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE parsed_signals ADD COLUMN manager_id VARCHAR(32)"))
        backfill_manager = legacy_manager_id(get_settings())
        connection.execute(
            text("UPDATE parsed_signals SET manager_id = :manager_id WHERE manager_id IS NULL"),
            {"manager_id": backfill_manager},
        )


def migrate_recognized_tickers_table(engine: Engine) -> None:
    inspector = inspect(engine)
    if "recognized_tickers" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("recognized_tickers")}
    if "manager_id" in columns:
        return

    settings = get_settings()
    manager_ids = [cfg.id for cfg in parse_bot_managers(settings)]
    backfill_manager = legacy_manager_id(settings)

    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE recognized_tickers_new (
                    manager_id VARCHAR(32) NOT NULL,
                    ticker VARCHAR(16) NOT NULL,
                    first_seen_at DATETIME,
                    source_tweet_id VARCHAR(64),
                    PRIMARY KEY (manager_id, ticker)
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO recognized_tickers_new (manager_id, ticker, first_seen_at, source_tweet_id)
                SELECT :manager_id, ticker, first_seen_at, source_tweet_id
                FROM recognized_tickers
                """
            ),
            {"manager_id": backfill_manager},
        )
        for manager_id in manager_ids:
            if manager_id == backfill_manager:
                continue
            connection.execute(
                text(
                    """
                    INSERT OR IGNORE INTO recognized_tickers_new (manager_id, ticker, first_seen_at, source_tweet_id)
                    SELECT :manager_id, ticker, first_seen_at, source_tweet_id
                    FROM recognized_tickers
                    """
                ),
                {"manager_id": manager_id},
            )
        connection.execute(text("DROP TABLE recognized_tickers"))
        connection.execute(text("ALTER TABLE recognized_tickers_new RENAME TO recognized_tickers"))


def migrate_parsed_signals_watch_conviction(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    if "watch_conviction" in existing:
        return

    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE parsed_signals ADD COLUMN watch_conviction VARCHAR(32)"))


def migrate_parsed_signals_target_portfolio_pct(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    if "target_portfolio_pct" in existing:
        return

    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE parsed_signals ADD COLUMN target_portfolio_pct FLOAT"))


def migrate_parsed_signals_needs_review(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    with engine.begin() as connection:
        if "needs_review" not in existing:
            connection.execute(
                text("ALTER TABLE parsed_signals ADD COLUMN needs_review BOOLEAN DEFAULT 0")
            )
        if "review_reason" not in existing:
            connection.execute(text("ALTER TABLE parsed_signals ADD COLUMN review_reason VARCHAR(64)"))


def migrate_tweet_labels_table(engine: Engine) -> None:
    """Ensure tweet_labels exists on older DBs (create_all also handles fresh DBs)."""
    inspector = inspect(engine)
    if "tweet_labels" in inspector.get_table_names():
        return
    from app.models.db_models import TweetLabel

    TweetLabel.__table__.create(bind=engine)


def migrate_admin_action_dismissals_table(engine: Engine) -> None:
    inspector = inspect(engine)
    if "admin_action_dismissals" in inspector.get_table_names():
        return
    from app.models.db_models import AdminActionDismissal

    AdminActionDismissal.__table__.create(bind=engine)


def migrate_open_stop_orders_table(engine: Engine) -> None:
    inspector = inspect(engine)
    if "open_stop_orders" in inspector.get_table_names():
        return
    from app.models.db_models import OpenStopOrder

    OpenStopOrder.__table__.create(bind=engine)


def migrate_parsed_signals_deferred_orders(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    additions: list[tuple[str, str]] = [
        ("portfolio_allocation_pct", "FLOAT"),
        ("sell_fraction", "FLOAT"),
        ("sell_sizing_explicit", "BOOLEAN DEFAULT 0"),
        ("deferred_status", "VARCHAR(32)"),
        ("deferred_expires_at", "DATETIME"),
        ("buy_conviction", "VARCHAR(32)"),
    ]
    with engine.begin() as connection:
        for column_name, column_type in additions:
            if column_name in existing:
                continue
            connection.execute(
                text(f"ALTER TABLE parsed_signals ADD COLUMN {column_name} {column_type}")
            )


def migrate_parsed_signals_short_fields(engine: Engine) -> None:
    inspector = inspect(engine)
    if "parsed_signals" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
    additions: list[tuple[str, str]] = [
        ("open_short", "BOOLEAN DEFAULT 0"),
        ("cover_short", "BOOLEAN DEFAULT 0"),
        ("entry_price", "FLOAT"),
    ]
    with engine.begin() as connection:
        for column_name, column_type in additions:
            if column_name in existing:
                continue
            connection.execute(
                text(f"ALTER TABLE parsed_signals ADD COLUMN {column_name} {column_type}")
            )


def migrate_supervisor_columns(engine: Engine) -> None:
    """Source markers, uncertain-tweet flag, and the idempotent decision table."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    def _add(connection, table: str, existing: set[str], column: str, ddl: str) -> None:
        if column in existing:
            return
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))

    if "tweets" in tables:
        existing = {column["name"] for column in inspector.get_columns("tweets")}
        with engine.begin() as connection:
            _add(connection, "tweets", existing, "uncertain", "BOOLEAN DEFAULT 0")
            _add(connection, "tweets", existing, "bot_parse_json", "TEXT")
            _add(connection, "tweets", existing, "text_truncated", "BOOLEAN DEFAULT 0")

    if "parsed_signals" in tables:
        existing = {column["name"] for column in inspector.get_columns("parsed_signals")}
        with engine.begin() as connection:
            _add(connection, "parsed_signals", existing, "source", "VARCHAR(32) DEFAULT 'parser'")
            _add(connection, "parsed_signals", existing, "rationale", "TEXT")

    if "trades" in tables:
        existing = {column["name"] for column in inspector.get_columns("trades")}
        with engine.begin() as connection:
            _add(connection, "trades", existing, "source", "VARCHAR(32) DEFAULT 'parser'")
            _add(connection, "trades", existing, "rationale", "TEXT")

    if "external_decisions" not in tables:
        from app.models.db_models import ExternalDecision

        ExternalDecision.__table__.create(bind=engine)


def migrate_portfolio_sync_reports_table(engine: Engine) -> None:
    inspector = inspect(engine)
    if "portfolio_sync_reports" in inspector.get_table_names():
        return
    from app.models.db_models import PortfolioSyncReport

    PortfolioSyncReport.__table__.create(bind=engine)


def migrate_tweet_text_truncated(engine: Engine) -> None:
    inspector = inspect(engine)
    if "tweets" not in inspector.get_table_names():
        return
    existing = {column["name"] for column in inspector.get_columns("tweets")}
    if "text_truncated" in existing:
        return
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE tweets ADD COLUMN text_truncated BOOLEAN DEFAULT 0"))


def run_migrations(engine: Engine) -> None:
    migrate_trades_table(engine)
    migrate_parsed_signals_table(engine)
    migrate_recognized_tickers_table(engine)
    migrate_parsed_signals_watch_conviction(engine)
    migrate_parsed_signals_target_portfolio_pct(engine)
    migrate_parsed_signals_needs_review(engine)
    migrate_tweet_labels_table(engine)
    migrate_admin_action_dismissals_table(engine)
    migrate_open_stop_orders_table(engine)
    migrate_parsed_signals_deferred_orders(engine)
    migrate_parsed_signals_short_fields(engine)
    migrate_supervisor_columns(engine)
    migrate_tweet_text_truncated(engine)
    migrate_portfolio_sync_reports_table(engine)
