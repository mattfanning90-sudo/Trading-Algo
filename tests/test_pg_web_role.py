"""The website's database login can read the books and write nothing (AC7)."""
import uuid
from urllib.parse import quote, urlsplit, urlunsplit

import pytest

psycopg = pytest.importorskip("psycopg")

from trading_algo import pg_store  # noqa: E402

TABLES = ("books", "docs", "job_runs")
WRITES = ("INSERT INTO books (store, account, state) VALUES ('x', 'y', '{}')",
          "INSERT INTO docs (key, owner, body) VALUES ('k', 'worker', '{}')",
          "INSERT INTO job_runs (job, slot) VALUES ('fx', now())")


def url_with_user(url: str, user: str, password: str) -> str:
    """``url`` with its credentials swapped; the query (search_path) is kept."""
    p = urlsplit(url)
    host = p.hostname + (f":{p.port}" if p.port else "")
    return urlunsplit(p._replace(netloc=f"{quote(user, safe='')}:{quote(password, safe='')}@{host}"))


@pytest.fixture
def role(monkeypatch, pg_url):
    """A unique role name; dropped (with its grants) at teardown."""
    name = f"web_{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("WEB_DB_ROLE", name)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    pg_store.reset_shared()
    try:
        yield name
    finally:
        pg_store.reset_shared()
        base = pg_url.split("?")[0]
        with psycopg.connect(base, autocommit=True) as admin:
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
                admin.execute(f'DROP OWNED BY "{name}"')
                admin.execute(f'DROP ROLE "{name}"')


def migrate() -> None:
    pg_store.migrate(pg_store.shared())


def web(pg_url, role, pw):
    return pg_store.connect(url_with_user(pg_url, role, pw))


def test_web_role_reads_but_cannot_write_anything(role, pg_url, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    migrate()
    conn = web(pg_url, role, "pw")
    for table in TABLES:
        conn.execute(f"SELECT * FROM {table}")
    for stmt in WRITES:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(stmt)
    for stmt in ("UPDATE books SET state = '{}'", "DELETE FROM docs", "TRUNCATE job_runs"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(stmt)


def test_web_role_cannot_create_a_table(role, pg_url, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    migrate()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        web(pg_url, role, "pw").execute("CREATE TABLE sneaky (x int)")


def test_awkward_password_works_and_does_not_inject(role, pg_url, monkeypatch):
    pw = "a'b\"c\\d$$e'; DROP TABLE books; --"
    monkeypatch.setenv("WEB_DB_PASSWORD", pw)
    migrate()
    web(pg_url, role, pw).execute("SELECT 1 FROM books")
    pg_store.shared().execute("SELECT 1 FROM books")   # books survived


def test_rotating_the_password_takes_effect_on_next_migrate(role, pg_url, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "old")
    migrate()
    web(pg_url, role, "old").execute("SELECT 1 FROM books")
    monkeypatch.setenv("WEB_DB_PASSWORD", "new")
    migrate()
    with pytest.raises(psycopg.errors.OperationalError):
        web(pg_url, role, "old")
    web(pg_url, role, "new").execute("SELECT 1 FROM books")


def test_migrate_twice_is_fine(role, pg_url, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    migrate()
    migrate()
    web(pg_url, role, "pw").execute("SELECT 1 FROM docs")


def test_no_password_means_no_role(role, monkeypatch):
    monkeypatch.delenv("WEB_DB_PASSWORD", raising=False)
    migrate()
    n = pg_store.shared().execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (role,)).fetchone()[0]
    assert n == 0


def test_web_role_attributes_are_pinned_on_create_and_alter(role, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    admin = pg_store.shared()
    q = ("SELECT rolsuper, rolcreatedb, rolcreaterole, rolcanlogin FROM pg_roles WHERE rolname = %s")
    migrate()
    assert admin.execute(q, (role,)).fetchone() == (False, False, False, True)
    # Someone widened it by hand; the next migrate narrows it again.
    admin.execute(f'ALTER ROLE "{role}" CREATEDB CREATEROLE')
    migrate()
    assert admin.execute(q, (role,)).fetchone() == (False, False, False, True)


@pytest.mark.parametrize("bad", ["", "pg_monitor", "pg_anything"])
def test_refuses_empty_and_reserved_role_names(bad, role, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    monkeypatch.setenv("WEB_DB_ROLE", bad)
    with pytest.raises(ValueError, match="WEB_DB_ROLE"):
        migrate()


def test_refuses_the_workers_own_role(role, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    me = pg_store.shared().execute("SELECT current_user").fetchone()[0]
    monkeypatch.setenv("WEB_DB_ROLE", me)
    with pytest.raises(ValueError, match="worker itself"):
        migrate()


def test_refuses_an_existing_superuser(role, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    admin = pg_store.shared()
    if not admin.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
        pytest.skip("test login cannot create a superuser")
    admin.execute(f'CREATE ROLE "{role}" SUPERUSER')
    with pytest.raises(ValueError, match="superuser"):
        migrate()
    assert admin.execute("SELECT rolsuper FROM pg_roles WHERE rolname = %s", (role,)).fetchone()[0]


def test_refusals_happen_before_any_write(role, monkeypatch):
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    monkeypatch.setenv("WEB_DB_ROLE", "pg_nope")
    with pytest.raises(ValueError):
        migrate()
    assert pg_store.shared().execute(
        "SELECT count(*) FROM pg_roles WHERE rolname = 'pg_nope'").fetchone()[0] == 0


def test_a_failed_grant_leaves_the_previous_privileges_intact(role, pg_url, monkeypatch):
    """REVOKE and GRANT are one transaction: if it dies midway, web_ro still reads."""
    monkeypatch.setenv("WEB_DB_PASSWORD", "pw")
    migrate()
    conn = pg_store.shared()
    real = conn.execute

    def failing(query, *a, **k):
        if "GRANT SELECT" in (query.as_string(conn) if hasattr(query, "as_string") else str(query)):
            raise RuntimeError("boom")
        return real(query, *a, **k)
    monkeypatch.setattr(conn, "execute", failing)
    with pytest.raises(RuntimeError):
        pg_store.migrate(conn)
    monkeypatch.undo()
    web(pg_url, role, "pw").execute("SELECT 1 FROM books")
