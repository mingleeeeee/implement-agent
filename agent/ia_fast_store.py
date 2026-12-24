"""pytest plugin for the verify phase: a new Store copies a ready, migrated database instead of running every
migration again (about 0.5 s each time, most of the full suite's time).

Only for a new, empty SQLite database with the migration list as it was imported. Upgrade tests, patched migrations,
existing files and PostgreSQL run the real code. A failure is tested again without this plugin (check_new_failures), so
it cannot cause a false failure. It does nothing when the project has no such store.
"""
import sqlite3


def install(st) -> None:
    """st: the module with Store and _MIGRATIONS."""
    cls = st.Store
    real = cls._migrate
    if getattr(real, "_ia_fast", False):
        return
    originals = tuple(st._MIGRATIONS)
    ready = []  # one in-memory database with every migration applied

    def is_new(conn) -> bool:
        now = st._MIGRATIONS
        return (len(now) == len(originals) and all(a is b for a, b in zip(now, originals)) and not conn.in_transaction
                and conn.execute("PRAGMA user_version").fetchone()[0] == 0
                and conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0)

    def migrate(self):
        conn = self._conn
        if not is_new(conn):
            return real(self)
        if ready:
            ready[0].backup(conn)
            return None
        real(self)
        if not conn.in_transaction:
            copy = sqlite3.connect(":memory:", check_same_thread=False)
            conn.backup(copy)
            ready.append(copy)
        return None

    migrate._ia_fast = True
    cls._migrate = migrate


def pytest_collection_finish(session):
    try:
        from app.db import store
    except Exception:  # noqa: BLE001  not this project, or it does not import: the tests themselves say so
        return
    if hasattr(store, "Store") and hasattr(store, "_MIGRATIONS") and hasattr(store.Store, "_migrate"):
        install(store)
