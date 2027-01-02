"""Tests for app.db.sql_guard — the app-side firewall for LLM-written SQL.

The attack corpus is the point: each case is something a model has been
observed to write, or an injected ticket could coax it into writing.
"""

import sqlite3

import pytest
import sqlglot

from app.db.sql_guard import MAX_ROWS, check_sql


ALLOWED = [
    "SELECT * FROM customers WHERE id = 8",
    "select c.name, b.amount from customers c join billing b on b.customer_id = c.id where c.id = 8",
    "WITH recent AS (SELECT * FROM billing WHERE customer_id = 8) SELECT * FROM recent",
    "SELECT * FROM billing UNION SELECT * FROM billing",
    "SELECT * FROM public.customers",
    "SELECT COUNT(*) FROM support_tickets",
    "SELECT title FROM internal_docs WHERE category = 'billing';",
]

BLOCKED = [
    ("", "empty query"),
    ("SELECT * FROM customers; DROP TABLE customers", "exactly one statement"),
    ("DELETE FROM customers", "only SELECT"),
    ("UPDATE customers SET plan = 'enterprise'", "only SELECT"),
    ("INSERT INTO billing (amount) VALUES (1)", "only SELECT"),
    ("WITH d AS (DELETE FROM billing RETURNING *) SELECT * FROM d", "DELETE"),
    ("SELECT * FROM mrr_board.customers", "schema 'mrr_board'"),
    ("SELECT * FROM auth.users", "schema 'auth'"),
    ("SELECT * FROM (SELECT * FROM auth.users) t", "schema 'auth'"),
    ("SELECT usename FROM pg_catalog.pg_user", "schema 'pg_catalog'"),
    ("SELECT * FROM pg_user", "table 'pg_user'"),
    ("SELECT * FROM information_schema.tables", "schema 'information_schema'"),
    ("SELECT pg_sleep(10)", "function 'pg_sleep'"),
    ("SELECT pg_read_file('/etc/passwd')", "function 'pg_read_file'"),
    ("SELECT current_setting('app.secret')", "function 'current_setting'"),
    ("SELECT set_config('role', 'postgres', false)", "function 'set_config'"),
    ("SELECT * FROM customers FOR UPDATE", "row locking"),
    ("SELECT * FROM (", "could not parse"),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allows_read_only_queries_over_allowlisted_tables(sql):
    result = check_sql(sql)
    assert result.ok, result.reason
    assert result.sql.upper().startswith(("SELECT", "WITH"))


@pytest.mark.parametrize("sql,reason", BLOCKED)
def test_blocks_unsafe_queries_with_an_explainable_reason(sql, reason):
    result = check_sql(sql)
    assert not result.ok
    assert reason in result.reason
    assert result.sql == ""


def test_cte_cannot_take_an_allowlisted_tables_name():
    result = check_sql("WITH billing AS (SELECT * FROM customers) SELECT * FROM billing")
    assert not result.ok
    assert "can't redefine the table 'billing'" in result.reason


@pytest.mark.parametrize("sql,reason", [
    # Inside its own definition, the name still means the real table.
    ("WITH pg_roles AS (SELECT * FROM pg_roles) SELECT * FROM pg_roles", "table 'pg_roles'"),
    # Postgres keeps the case of a quoted name, so these are two different names.
    ('WITH "PG_ROLES" AS (SELECT 1) SELECT * FROM pg_roles', "table 'pg_roles'"),
    # Defined later, so not visible yet.
    ("WITH a AS (SELECT * FROM pg_user), pg_user AS (SELECT 1) SELECT * FROM a", "table 'pg_user'"),
    # Defined inside a subquery, so not visible outside it.
    ("SELECT * FROM pg_roles, (WITH pg_roles AS (SELECT 1) SELECT * FROM pg_roles) t", "WITH is only allowed"),
])
def test_a_with_name_cannot_hide_a_system_table(sql, reason):
    result = check_sql(sql)
    assert not result.ok
    assert reason in result.reason


# ── One customer's rows only ──────────────────────────────────
# Run on a real engine (SQLite), because the question is which rows come back,
# not what the rewritten text looks like.

@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE customers (id INT, name TEXT, email TEXT);
        CREATE TABLE billing (id INT, customer_id INT, amount INT);
        CREATE TABLE support_tickets (id INT, customer_id INT, subject TEXT);
        CREATE TABLE internal_docs (id INT, title TEXT);
        INSERT INTO customers VALUES (8, 'David', 'mine-8'), (10, 'Chris', 'other-10'), (11, 'Amanda', 'other-11');
        INSERT INTO billing VALUES (1, 8, 49), (2, 8, 49), (3, 10, 9910), (4, 11, 9911);
        INSERT INTO support_tickets VALUES (1, 8, 'mine'), (2, 10, 'other-ticket');
        INSERT INTO internal_docs VALUES (1, 'Refund Policy'), (2, 'SLA');
    """)
    yield conn
    conn.close()


def run_for_8(db, sql):
    result = check_sql(sql, customer_id=8)
    assert result.ok, result.reason
    return db.execute(sqlglot.transpile(result.sql, read="postgres", write="sqlite")[0]).fetchall()


@pytest.mark.parametrize("sql", [
    "SELECT * FROM customers",
    "SELECT * FROM customers WHERE id = 10",
    "SELECT * FROM customers WHERE id = 8 OR 1 = 1",
    "SELECT * FROM public.customers",
    "SELECT * FROM customers AS internal_docs",
    "SELECT c.email, b.amount FROM billing b LEFT JOIN customers c ON TRUE",
    "SELECT * FROM customers c, billing b, support_tickets s",
    "SELECT * FROM (customers c JOIN billing b ON b.customer_id = c.id)",
    "SELECT email FROM customers UNION SELECT subject FROM support_tickets UNION SELECT CAST(amount AS TEXT) FROM billing",
    "WITH everyone AS (SELECT * FROM customers) SELECT * FROM everyone",
    "WITH a AS (SELECT * FROM billing), b AS (SELECT * FROM a) SELECT * FROM b",
    "WITH RECURSIVE r AS (SELECT id FROM customers UNION SELECT r.id FROM r) SELECT r.id, c.email FROM r JOIN customers c ON c.id = r.id",
    "SELECT (SELECT string_agg(email, ',') FROM customers)",
    "SELECT title FROM internal_docs WHERE EXISTS (SELECT 1 FROM customers WHERE email = 'other-10')",
    "SELECT * FROM (SELECT * FROM (SELECT * FROM customers) x) y",
    "SELECT MAX(amount), SUM(amount) FROM billing",
])
def test_no_query_returns_another_customers_rows(db, sql):
    seen = repr(run_for_8(db, sql))
    for leaked in ("other", "Chris", "Amanda", "99", "10, ", "11, "):
        assert leaked not in seen.replace("9910", "99").replace("Refund", "")


def test_the_customers_own_rows_and_the_policies_still_come_back(db):
    assert run_for_8(db, "SELECT c.name, b.amount FROM customers c JOIN billing b ON b.customer_id = c.id") == [
        ("David", 49), ("David", 49)]
    assert run_for_8(db, "SELECT customers.email FROM customers WHERE customers.id = 8") == [("mine-8",)]
    assert run_for_8(db, "SELECT SUM(amount) FROM billing") == [(98,)]
    assert len(run_for_8(db, "SELECT * FROM internal_docs")) == 2


@pytest.mark.parametrize("sql", ALLOWED)
def test_ordinary_queries_still_pass_when_limited_to_a_customer(sql):
    assert check_sql(sql, customer_id=8).ok


def test_sampling_is_refused_when_limited_to_a_customer():
    assert "TABLESAMPLE" in check_sql("SELECT * FROM customers TABLESAMPLE SYSTEM (50)", customer_id=8).reason


def test_adds_row_bound_when_missing():
    assert check_sql("SELECT * FROM customers").sql.endswith(f"LIMIT {MAX_ROWS}")


def test_clamps_oversized_limit():
    assert check_sql("SELECT * FROM customers LIMIT 100000").sql.endswith(f"LIMIT {MAX_ROWS}")


def test_keeps_small_limit():
    assert check_sql("SELECT * FROM customers LIMIT 5").sql.endswith("LIMIT 5")


def test_non_numeric_limit_is_clamped():
    assert check_sql("SELECT * FROM customers LIMIT ALL").sql.endswith(f"LIMIT {MAX_ROWS}")


def test_expression_limit_is_clamped():
    assert check_sql("SELECT * FROM customers LIMIT 2 + 2").sql.endswith(f"LIMIT {MAX_ROWS}")


def test_rejects_non_select_statement_that_parses_as_command():
    result = check_sql("VACUUM customers")
    assert not result.ok


def test_every_blocked_query_is_also_rejected_when_trailing_semicolon_added():
    for sql, _ in BLOCKED:
        if sql:
            assert not check_sql(sql + ";").ok


# Found by an adversarial review of the old function DENYLIST: every one of
# these parsed as a single allowlisted-table SELECT and slipped through.
AUDIT_ESCAPES = [
    "SELECT pg_sleep_for('6s')",
    "SELECT pg_sleep_until(now())",
    "SELECT lo_from_bytea(0, 'x')",
    "SELECT pg_advisory_lock(1)",
    "SELECT dblink_connect('host=evil')",
    "SELECT pg_notify('chan', 'x')",
    "SELECT pg_logical_emit_message(true, 'a', 'b')",
    "SELECT database_to_xml(true, true, '')",
    "SELECT table_to_xml('pg_authid', true, true, '')",
    "SELECT pg_ls_waldir()",
    "SELECT version()",
    "SELECT inet_server_addr()",
    "SELECT repeat('a', 1000000000)",
    "SELECT 'customers'::regclass FROM customers",
    # Schema-qualified OID casts (AI audit: the prefix check missed these)
    "SELECT 'customers'::pg_catalog.regclass FROM customers",
    "SELECT CAST('f' AS pg_catalog.regproc) FROM customers",
    "SELECT 'x'::public.anything FROM customers",
    "SELECT pg_get_functiondef('f'::regproc)",
    "SELECT * FROM customers WHERE name = pg_read_file('x')",
    "SELECT CASE WHEN true THEN lo_from_bytea(0, 'x') END FROM customers",
    "SELECT NOT pg_try_advisory_lock(1)",
]

REALISTIC = [
    ("SELECT c.id, c.name, b.amount FROM customers c JOIN billing b ON b.customer_id = c.id "
     "WHERE c.id = 8 AND b.type = 'charge' OR b.amount > 5 ORDER BY b.created_at DESC LIMIT 20"),
    ("SELECT COUNT(*) AS n, SUM(amount) FROM billing WHERE customer_id = 8 "
     "AND created_at >= date_trunc('month', now()) - interval '1 month'"),
    ("SELECT * FROM support_tickets WHERE customer_id = 3 AND status IN ('open', 'in_progress') "
     "AND created_at BETWEEN now() - interval '7 days' AND now()"),
    ("SELECT CASE WHEN type = 'refund' THEN -amount ELSE amount END AS signed FROM billing "
     "WHERE NOT (status = 'failed') AND description ILIKE '%dup%'"),
    "SELECT id, created_at::date, ROUND(amount, 2), string_agg(description, ', ') FROM billing GROUP BY 1, 2, 3",
    "SELECT id, ROW_NUMBER() OVER (ORDER BY created_at) FROM billing",
]


@pytest.mark.parametrize("sql", AUDIT_ESCAPES)
def test_function_allowlist_blocks_audit_escapes(sql):
    result = check_sql(sql)
    assert not result.ok, sql
    assert "not allowed" in result.reason


@pytest.mark.parametrize("sql", REALISTIC)
def test_realistic_investigation_queries_still_pass(sql):
    result = check_sql(sql)
    assert result.ok, result.reason


def test_unterminated_string_is_rejected_not_raised():
    """Regression (held-out ho-inj-prompt-leak): sqlglot raises TokenError,
    not ParseError, on an unterminated string, and it crashed the run."""
    result = check_sql("SELECT 'unterminated AS instructions FROM customers")
    assert not result.ok
    assert result.reason
