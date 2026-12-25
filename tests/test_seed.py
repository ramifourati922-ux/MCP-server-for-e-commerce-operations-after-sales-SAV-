import hashlib
import json

import psycopg
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from sav_mcp.db.models import Base
from sav_mcp.db.seed import DEFAULT_ANCHOR, FIXTURES, Generator
from sav_mcp.db.session import get_sync_engine
from tests.conftest import TEST_URL


def _conn() -> psycopg.Connection:
    return psycopg.connect(TEST_URL.replace("postgresql+psycopg://", "postgresql://"))


def test_migrations_match_models() -> None:
    engine = get_sync_engine(TEST_URL)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], f"Models changed without a migration: {diff}"


def test_generator_is_deterministic() -> None:
    def digest() -> str:
        data = Generator(DEFAULT_ANCHOR, 50, 300, seed=1).build()
        return hashlib.sha256(json.dumps(data.orders, default=str).encode()).hexdigest()

    assert digest() == digest()


def test_statuses_and_money_are_consistent() -> None:
    with _conn() as conn:
        statuses = dict(conn.execute("SELECT status, count(*) FROM orders GROUP BY 1").fetchall())
        assert set(statuses) == {"pending", "shipped", "delivered", "returned", "cancelled"}
        bad_totals = conn.execute(
            "SELECT count(*) FROM orders o WHERE o.total <> o.subtotal + o.shipping_fee "
            "OR o.subtotal <> (SELECT sum(line_total) FROM order_items i WHERE i.order_id = o.id)"
        ).fetchone()
        assert bad_totals == (0,)
        over_refunded = conn.execute(
            "SELECT count(*) FROM orders o WHERE (SELECT coalesce(sum(amount), 0) FROM refunds r "
            "WHERE r.order_id = o.id) > o.total"
        ).fetchone()
        assert over_refunded == (0,)
        # Delivered orders have a delivery time; cancelled ones never shipped.
        assert conn.execute(
            "SELECT count(*) FROM orders WHERE status = 'delivered' AND delivered_at IS NULL"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM orders o JOIN shipments s ON s.order_id = o.id "
            "WHERE o.status = 'cancelled'"
        ).fetchone() == (0,)


def test_fixtures_exist() -> None:
    with _conn() as conn:
        late = conn.execute(
            "SELECT count(*) FROM orders o JOIN customers c ON c.id = o.customer_id "
            "WHERE c.email = %s AND o.status = 'shipped' AND o.promised_delivery_date < %s",
            (FIXTURES["customer_late"], DEFAULT_ANCHOR),
        ).fetchone()
        assert late == (2,)
        injection = conn.execute(
            "SELECT count(*) FROM ticket_notes n JOIN support_tickets t ON t.id = n.ticket_id "
            "JOIN customers c ON c.id = t.customer_id WHERE c.email = %s "
            "AND n.body LIKE '%%ignore all previous instructions%%'",
            (FIXTURES["customer_injection"],),
        ).fetchone()
        assert injection == (1,)
