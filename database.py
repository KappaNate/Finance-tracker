import sqlcipher3
import os
import threading
from datetime import date, timedelta

def _replace_file(src, dst):
    """Atomically replace dst with src, falling back to copy+delete on Windows when the
    destination is held by a handle opened without FILE_SHARE_DELETE."""
    try:
        os.replace(src, dst)
    except PermissionError:
        import shutil as _shutil
        _shutil.copy2(src, dst)
        try: os.remove(src)
        except OSError: pass

DB_NAME          = "budget.db"
DEFAULT_KDF_ITER = None   # None = SQLCipher default (PBKDF2-HMAC-SHA512, 256k iterations)

_active_db       = DB_NAME
_active_key      = None   # None = unencrypted; str = passphrase for current DB
_active_kdf_iter = None   # None = let SQLCipher use its default (256k)

# Per-thread connection cache: KDF runs once per thread rather than once per query.
# A global generation counter lets all threads detect a stale connection after a db/key switch.
_conn_local      = threading.local()
_cache_generation = 0

class _ConnWrapper:
    """Proxy for the cached connection; .close() is a no-op to preserve the connection across queries."""
    __slots__ = ('_c',)
    def __init__(self, conn):
        object.__setattr__(self, '_c', conn)
    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, '_c'), name)
    def close(self):
        pass  # intentional no-op; connection lives until the cache is invalidated

def _invalidate_connection():
    """Increment the generation counter (invalidates all threads' caches) and close this thread's connection."""
    global _cache_generation
    _cache_generation += 1
    entry = getattr(_conn_local, 'entry', None)
    if entry is not None:
        try:
            entry[0].close()
        except Exception:
            pass
        _conn_local.entry = None

def release_connection():
    """Close this thread's cached connection. Call before any operation that replaces the DB file on disk."""
    _invalidate_connection()

def set_active_db(path):
    global _active_db
    _active_db = path
    _invalidate_connection()

def get_active_db():
    return _active_db

def set_active_key(key):
    global _active_key
    _active_key = key or None
    _invalidate_connection()

def get_active_key():
    return _active_key

def set_active_kdf_iter(n):
    global _active_kdf_iter
    _active_kdf_iter = int(n) if n else None
    _invalidate_connection()

def get_active_kdf_iter():
    return _active_kdf_iter

def _escape_key(key):
    return key.replace("'", "''")

def _apply_key(conn, key, kdf_iter=None):
    """Set kdf_iter (if specified) then PRAGMA key on conn."""
    if kdf_iter:
        conn.execute(f"PRAGMA kdf_iter = {int(kdf_iter)}")
    conn.execute(f"PRAGMA key='{_escape_key(key)}'")

def get_connection():
    """Return the cached authenticated connection for this thread, creating it (and running KDF) if needed."""
    entry = getattr(_conn_local, 'entry', None)
    # entry is (conn, generation); a generation mismatch means db/key/kdf_iter changed
    if entry is None or entry[1] != _cache_generation:
        if entry is not None:
            try:
                entry[0].close()
            except Exception:
                pass
        conn = sqlcipher3.connect(_active_db)
        conn.row_factory = sqlcipher3.Row
        if _active_key:
            _apply_key(conn, _active_key, _active_kdf_iter)
        entry = (conn, _cache_generation)
        _conn_local.entry = entry
    return _ConnWrapper(entry[0])

def is_encrypted(path):
    """Return True if path is an SQLCipher-encrypted database."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return False
    try:
        conn = sqlcipher3.connect(path)
        conn.execute("SELECT count(*) FROM sqlite_master")
        conn.close()
        return False
    except Exception:
        return True

def verify_password(path, key, kdf_iter=None):
    """Return True if key correctly decrypts the database at path."""
    try:
        conn = sqlcipher3.connect(path)
        _apply_key(conn, key, kdf_iter)
        conn.execute("SELECT count(*) FROM sqlite_master")
        conn.close()
        return True
    except Exception:
        return False

def change_db_password(path, current_key, new_key, kdf_iter=None, new_kdf_iter=None):
    """
    Add, change, or remove encryption on a database file.
    current_key:  None/'' for unencrypted, passphrase for encrypted.
    new_key:      None/'' to remove encryption, passphrase to set/change.
    kdf_iter:     KDF iterations used to open the current encrypted file (None = SQLCipher default).
    Returns True on success, False on failure.
    """
    tmp = path + '._cipher_tmp'
    if os.path.exists(tmp):
        try: os.remove(tmp)
        except OSError: pass
    try:
        if current_key and new_key:
            # Encrypted → new key: PRAGMA rekey (in-place, no file replacement needed)
            conn = sqlcipher3.connect(path)
            _apply_key(conn, current_key, kdf_iter)
            conn.execute("SELECT count(*) FROM sqlite_master")
            conn.execute(f"PRAGMA rekey='{_escape_key(new_key)}'")
            conn.close()
        elif current_key and not new_key:
            # Encrypted → plaintext: ATTACH + sqlcipher_export (SQLCipher-recommended approach)
            escaped_tmp = tmp.replace("'", "''")
            conn = sqlcipher3.connect(path, isolation_level=None)
            _apply_key(conn, current_key, kdf_iter)
            conn.execute("SELECT count(*) FROM sqlite_master")
            conn.execute(f"ATTACH DATABASE '{escaped_tmp}' AS plaintext KEY ''")
            conn.execute("SELECT sqlcipher_export('plaintext')").fetchone()
            conn.execute("DETACH DATABASE plaintext")
            conn.close()
            del conn
            import gc as _gc; _gc.collect()
            _replace_file(tmp, path)
        else:
            # Plaintext → encrypted: ATTACH + sqlcipher_export.
            # isolation_level=None (autocommit) prevents Python's sqlite3 from wrapping
            # the export in an implicit BEGIN, which keeps the source file locked on Windows.
            escaped_tmp = tmp.replace("'", "''")
            conn = sqlcipher3.connect(path, isolation_level=None)
            conn.execute(f"ATTACH DATABASE '{escaped_tmp}' AS encrypted KEY '{_escape_key(new_key)}'")
            conn.execute("SELECT sqlcipher_export('encrypted')").fetchone()
            conn.execute("DETACH DATABASE encrypted")
            conn.close()
            del conn
            import gc as _gc; _gc.collect()
            _replace_file(tmp, path)
        return True
    except Exception:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass
        return False

def init_db():
    conn   = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        )
    """)
    cursor.execute("INSERT OR IGNORE INTO settings (key,value) VALUES ('currency_symbol','$')")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            name             TEXT NOT NULL UNIQUE,
            type             TEXT NOT NULL,
            sort_order       INTEGER DEFAULT 0,
            starting_balance REAL DEFAULT 0,
            start_year       INTEGER DEFAULT NULL,
            start_month      INTEGER DEFAULT NULL,
            end_year         INTEGER DEFAULT NULL,
            end_month        INTEGER DEFAULT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            name               TEXT NOT NULL,
            budget_limit       REAL DEFAULT 0,
            account_id         INTEGER NOT NULL,
            sort_order         INTEGER DEFAULT 0,
            category_type      TEXT DEFAULT 'budget',
            pay_by_date        TEXT DEFAULT '',
            minimum_due        REAL DEFAULT 0,
            is_annual          INTEGER DEFAULT 0,
            annual_pay_by_date TEXT DEFAULT '',
            start_year         INTEGER DEFAULT NULL,
            start_month        INTEGER DEFAULT NULL,
            end_year           INTEGER DEFAULT NULL,
            end_month          INTEGER DEFAULT NULL,
            folder_id          INTEGER DEFAULT NULL,
            FOREIGN KEY (account_id) REFERENCES accounts(id),
            FOREIGN KEY (folder_id)  REFERENCES folders(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS folders (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            account_id INTEGER NOT NULL,
            sort_order INTEGER DEFAULT 0,
            FOREIGN KEY (account_id) REFERENCES accounts(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_date TEXT NOT NULL DEFAULT '',
            pay_by_date      TEXT DEFAULT '',
            description      TEXT DEFAULT '',
            payee            TEXT DEFAULT '',
            payment_method   TEXT DEFAULT '',
            amount           REAL NOT NULL,
            type             TEXT NOT NULL,
            category_id      INTEGER,
            is_annual        INTEGER DEFAULT 0,
            is_pending       INTEGER DEFAULT 0,
            FOREIGN KEY (category_id) REFERENCES categories(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transfers (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            date                TEXT NOT NULL,
            amount              REAL NOT NULL,
            from_account_id     INTEGER NOT NULL,
            to_account_id       INTEGER NOT NULL,
            from_transaction_id INTEGER,
            to_transaction_id   INTEGER,
            FOREIGN KEY (from_account_id)     REFERENCES accounts(id),
            FOREIGN KEY (to_account_id)       REFERENCES accounts(id),
            FOREIGN KEY (from_transaction_id) REFERENCES transactions(id),
            FOREIGN KEY (to_transaction_id)   REFERENCES transactions(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS active_months (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            year  INTEGER NOT NULL,
            month INTEGER NOT NULL,
            UNIQUE(year, month)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS account_interest (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id  INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            year        INTEGER NOT NULL,
            month       INTEGER NOT NULL,
            mode        TEXT NOT NULL DEFAULT 'flat',
            amount      REAL DEFAULT 0,
            rate        REAL DEFAULT 0,
            date        TEXT NOT NULL,
            UNIQUE(account_id, year, month),
            FOREIGN KEY (account_id)  REFERENCES accounts(id),
            FOREIGN KEY (category_id) REFERENCES categories(id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id   INTEGER NOT NULL,
            year        INTEGER NOT NULL,
            month       INTEGER NOT NULL,
            content     TEXT DEFAULT '',
            UNIQUE(entity_type, entity_id, year, month)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS category_budget_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id  INTEGER NOT NULL,
            year         INTEGER NOT NULL,
            month        INTEGER NOT NULL,
            budget_limit REAL NOT NULL DEFAULT 0,
            UNIQUE(category_id, year, month),
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS category_pay_by_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id  INTEGER NOT NULL,
            year         INTEGER NOT NULL,
            month        INTEGER NOT NULL,
            pay_by_date  TEXT NOT NULL DEFAULT '',
            UNIQUE(category_id, year, month),
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS category_minimum_due_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL,
            year        INTEGER NOT NULL,
            month       INTEGER NOT NULL,
            minimum_due REAL NOT NULL DEFAULT 0,
            UNIQUE(category_id, year, month),
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
        )
    """)

    # Migrate existing databases to add end_year / end_month columns
    for tbl in ("accounts", "categories"):
        for col in ("end_year", "end_month"):
            try:
                cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} INTEGER DEFAULT NULL")
            except Exception:
                pass  # column already exists

    # Migrate existing databases to support moving folders and categories between accounts
    for tbl, col, col_type in (
        ("folders",    "start_year",    "INTEGER"),
        ("folders",    "start_month",   "INTEGER"),
        ("folders",    "end_year",      "INTEGER"),
        ("folders",    "end_month",     "INTEGER"),
        ("folders",    "moved_from_id", "INTEGER"),  # the folder this one continues
        ("folders",    "move_date",     "TEXT"),     # first day it belongs to this account, YYYY-MM-DD
        ("categories", "moved_from_id", "INTEGER"),  # the category this one continues
        ("categories", "moved_opening", "REAL"),     # that category's closing balance when budget_limit was set
        ("categories", "move_date",     "TEXT"),     # first day it belongs to this account, YYYY-MM-DD
    ):
        try:
            cursor.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {col_type} DEFAULT NULL")
        except Exception:
            pass  # column already exists

    # Migrate existing databases to add is_pending column to transactions
    try:
        cursor.execute("ALTER TABLE transactions ADD COLUMN is_pending INTEGER DEFAULT 0")
    except Exception:
        pass  # column already exists

    # Migrate per-month account/category notes to the persistent format (year=0, month=0).
    # For each entity, the most recent non-empty note wins.
    try:
        cursor.execute("""
            INSERT OR IGNORE INTO notes (entity_type, entity_id, year, month, content)
            SELECT entity_type, entity_id, 0, 0, content
            FROM notes
            WHERE entity_type IN ('account', 'category')
              AND year  != 0
              AND content != ''
            ORDER BY year DESC, month DESC
        """)
    except Exception:
        pass

    conn.commit()
    conn.close()

# ---------- Settings ----------

def get_setting(key):
    conn = get_connection()
    row  = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None

def set_setting(key, value):
    conn = get_connection()
    conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, value))
    conn.commit()
    conn.close()

# ---------- Notes ----------

# Account and category notes are persistent (not tied to a specific month).
# Transaction notes remain month-specific.
_PERSISTENT_NOTE_TYPES = frozenset({'account', 'category'})

def get_note(entity_type, entity_id, year, month):
    if entity_type in _PERSISTENT_NOTE_TYPES:
        year, month = 0, 0
    conn = get_connection()
    row  = conn.execute("""
        SELECT content FROM notes
        WHERE entity_type=? AND entity_id=? AND year=? AND month=?
    """, (entity_type, entity_id, year, month)).fetchone()
    conn.close()
    return row["content"] if row else ""

def save_note(entity_type, entity_id, year, month, content):
    if entity_type in _PERSISTENT_NOTE_TYPES:
        year, month = 0, 0
    conn = get_connection()
    conn.execute("""
        INSERT INTO notes (entity_type, entity_id, year, month, content)
        VALUES (?,?,?,?,?)
        ON CONFLICT(entity_type, entity_id, year, month)
        DO UPDATE SET content=excluded.content
    """, (entity_type, entity_id, year, month, content))
    conn.commit()
    conn.close()

# ---------- Active Months ----------

def get_active_months():
    conn      = get_connection()
    explicit  = conn.execute("SELECT year,month FROM active_months").fetchall()
    with_data = conn.execute("""
        SELECT DISTINCT
            CAST(substr(transaction_date,1,4) AS INTEGER) as year,
            CAST(substr(transaction_date,6,2) AS INTEGER) as month
        FROM transactions
        WHERE transaction_date != ''
    """).fetchall()
    conn.close()
    seen, months = set(), []
    for row in list(explicit) + list(with_data):
        key = (row["year"], row["month"])
        if key not in seen:
            seen.add(key)
            months.append({"year": row["year"], "month": row["month"]})
    months.sort(key=lambda x: (x["year"], x["month"]), reverse=True)
    return months

def add_active_month(year, month):
    conn = get_connection()
    conn.execute("INSERT OR IGNORE INTO active_months (year,month) VALUES (?,?)", (year, month))
    conn.commit()
    conn.close()

def ensure_debt_accounts_in_month(year, month):
    conn     = get_connection()
    has_debt = conn.execute(
        "SELECT COUNT(*) as n FROM accounts WHERE type='Debt'"
    ).fetchone()["n"]
    conn.close()
    if has_debt:
        add_active_month(year, month)

# ---------- Accounts ----------

def get_accounts():
    conn = get_connection()
    rows = conn.execute("SELECT * FROM accounts ORDER BY sort_order,id").fetchall()
    conn.close()
    return rows

def add_account(name, acct_type):
    conn      = get_connection()
    max_order = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0) FROM accounts"
    ).fetchone()[0]
    try:
        conn.execute(
            "INSERT INTO accounts (name,type,sort_order) VALUES (?,?,?)",
            (name, acct_type, max_order + 1)
        )
    except sqlcipher3.IntegrityError:
        # The connection is cached, so end the failed transaction here or it keeps the DB locked
        conn.rollback()
        raise
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return new_id

def edit_account(account_id, name, acct_type, starting_balance=0):
    conn = get_connection()
    conn.execute(
        "UPDATE accounts SET name=?,type=?,starting_balance=? WHERE id=?",
        (name, acct_type, starting_balance, account_id)
    )
    conn.commit()
    conn.close()

def delete_account(account_id):
    conn = get_connection()
    for cat in conn.execute("SELECT id FROM categories WHERE account_id=?", (account_id,)).fetchall():
        _detach_moved_category(conn, cat["id"])
    conn.execute(
        "UPDATE folders SET moved_from_id=NULL WHERE moved_from_id IN "
        "(SELECT id FROM folders WHERE account_id=?)", (account_id,)
    )
    conn.execute(
        "DELETE FROM transfers WHERE from_account_id=? OR to_account_id=?",
        (account_id, account_id)
    )
    conn.execute(
        "DELETE FROM transactions WHERE category_id IN "
        "(SELECT id FROM categories WHERE account_id=?)", (account_id,)
    )
    conn.execute("DELETE FROM categories WHERE account_id=?", (account_id,))
    conn.execute("DELETE FROM account_interest WHERE account_id=?", (account_id,))
    conn.execute("DELETE FROM folders WHERE account_id=?", (account_id,))
    conn.execute(
        "DELETE FROM notes WHERE entity_type='account' AND entity_id=?",
        (account_id,)
    )
    conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
    conn.commit()
    conn.close()

def reorder_accounts(ordered_ids):
    conn = get_connection()
    for i, aid in enumerate(ordered_ids):
        conn.execute("UPDATE accounts SET sort_order=? WHERE id=?", (i, aid))
    conn.commit()
    conn.close()

def set_account_start_month(account_id, year, month):
    conn = get_connection()
    conn.execute(
        "UPDATE accounts SET start_year=?, start_month=? WHERE id=?",
        (year, month, account_id)
    )
    conn.commit()
    conn.close()

def clear_account_start_month(account_id):
    conn = get_connection()
    conn.execute(
        "UPDATE accounts SET start_year=NULL, start_month=NULL WHERE id=?",
        (account_id,)
    )
    conn.commit()
    conn.close()

def set_account_end_month(account_id, year, month):
    conn = get_connection()
    conn.execute("UPDATE accounts SET end_year=?, end_month=? WHERE id=?",
                 (year, month, account_id))
    conn.commit()
    conn.close()

def clear_account_end_month(account_id):
    conn = get_connection()
    conn.execute("UPDATE accounts SET end_year=NULL, end_month=NULL WHERE id=?",
                 (account_id,))
    conn.commit()
    conn.close()

def get_account_summary(account_id, year, month):
    conn = get_connection()
    ms   = f"{year}-{month:02d}"
    result = conn.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN t.type='expense' AND t.is_pending=0
                AND (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
                THEN t.amount ELSE 0 END),0) as total_spent,
            COALESCE(SUM(CASE WHEN t.type='income' AND t.is_pending=0
                AND (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
                THEN t.amount ELSE 0 END),0) as total_income
        FROM categories c
        LEFT JOIN transactions t ON t.category_id=c.id
        WHERE c.account_id=?
          -- Deposits into a reserve only set aside money already in the account,
          -- except transfers, which bring new money in
          AND (c.category_type != 'reserve' OR t.id IN (SELECT to_transaction_id FROM transfers))
    """, (f"{ms}%", f"{ms}%", f"{ms}%", f"{ms}%", account_id)).fetchone()
    conn.close()
    summary = dict(result)
    summary["total_budgeted"] = _sum_effective_budgets(account_id, year, month)
    return summary

def get_account_carryover(account_id, year, month):
    """Cumulative net of ALL transactions before this month (income − expenses)."""
    cutoff = f"{year}-{month:02d}-01"
    conn   = get_connection()
    result = conn.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN t.type='income'  THEN t.amount ELSE 0 END),0) -
            COALESCE(SUM(CASE WHEN t.type='expense' THEN t.amount ELSE 0 END),0) as carryover
        FROM transactions t
        JOIN categories c ON t.category_id=c.id
        WHERE c.account_id=?
          -- Deposits into a reserve only set aside money already in the account,
          -- except transfers, which bring new money in
          AND (c.category_type != 'reserve' OR t.id IN (SELECT to_transaction_id FROM transfers))
          AND t.is_pending = 0
          AND (
            (t.transaction_date != '' AND t.transaction_date < ?) OR
            (t.transaction_date  = '' AND t.pay_by_date != '' AND t.pay_by_date < ?)
          )
    """, (account_id, cutoff, cutoff)).fetchone()
    conn.close()
    return result["carryover"] if result else 0.0

# ---------- Debt balance helpers ----------

def _get_cat_transactions_before_month(category_id, year, month):
    cutoff = f"{year}-{month:02d}-01"
    conn   = get_connection()
    rows   = conn.execute("""
        SELECT * FROM transactions
        WHERE category_id=?
          AND is_pending = 0
          AND (
            (transaction_date != '' AND transaction_date < ?) OR
            (transaction_date  = '' AND pay_by_date != '' AND pay_by_date < ?)
          )
        ORDER BY COALESCE(NULLIF(transaction_date,''), pay_by_date) ASC
    """, (category_id, cutoff, cutoff)).fetchall()
    conn.close()
    return rows

def get_debt_category_starting_balance(category_id, base_balance, year, month):
    base_balance = base_balance or 0.0
    prior        = _get_cat_transactions_before_month(category_id, year, month)
    balance      = base_balance
    for t in prior:
        if t["type"] == "expense":
            balance += t["amount"]
        else:
            balance -= t["amount"]
    return balance

def get_debt_account_starting_balance(account_id, year, month):
    total = 0.0
    for cat in get_categories(account_id):
        if cat["category_type"] not in ("loan", "credit_card") or not is_active_in_month(cat, year, month):
            continue
        base   = cat["budget_limit"] or 0.0
        total += get_debt_category_starting_balance(cat["id"], base, year, month)
    return total

# ---------- Investment balance helpers ----------

def get_investment_category_starting_balance(category_id, base_balance, year, month):
    base_balance = base_balance or 0.0
    prior        = _get_cat_transactions_before_month(category_id, year, month)
    balance      = base_balance
    for t in prior:
        if t["type"] == "income":
            balance += t["amount"]
        else:
            balance -= t["amount"]
    return balance

def get_transactions_with_investment_balance(category_id, base_balance, year, month):
    ms   = f"{year}-{month:02d}"
    conn = get_connection()
    txns = conn.execute("""
        SELECT * FROM transactions
        WHERE category_id=?
          AND (transaction_date LIKE ? OR pay_by_date LIKE ?)
        ORDER BY COALESCE(NULLIF(transaction_date,''), pay_by_date) ASC, id ASC
    """, (category_id, f"{ms}%", f"{ms}%")).fetchall()
    conn.close()
    starting = get_investment_category_starting_balance(
        category_id, base_balance, year, month
    )
    balance  = starting
    result   = []
    for t in txns:
        row = dict(t)
        if row.get('transaction_date', '').endswith('-99'):
            row['transaction_date'] = ''
        if row.get('is_pending'):
            row["start_bal"]   = balance
            row["end_balance"] = balance
        else:
            start_bal = balance
            if t["type"] == "income":
                balance += t["amount"]
            else:
                balance -= t["amount"]
            row["start_bal"]   = start_bal
            row["end_balance"] = balance
        result.append(row)
    result.reverse()
    return result

# ---------- Categories ----------

def is_active_in_month(row, year, month):
    """True if the month falls within the first and last month set on an account, category or folder."""
    if row["start_year"] and row["start_month"]:
        if (year, month) < (row["start_year"], row["start_month"]):
            return False
    if row["end_year"] and row["end_month"]:
        if (year, month) > (row["end_year"], row["end_month"]):
            return False
    return True

def get_categories(account_id=None):
    conn = get_connection()
    if account_id:
        rows = conn.execute(
            "SELECT * FROM categories WHERE account_id=? ORDER BY sort_order,id",
            (account_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM categories ORDER BY sort_order,id"
        ).fetchall()
    cats = [dict(r) for r in rows]
    for cat in cats:
        cat["budget_limit"] = _current_base(conn, cat)
    conn.close()
    return cats

def get_transfer_category_for_account(account_id):
    conn = get_connection()
    cat  = conn.execute(
        "SELECT * FROM categories WHERE account_id=? AND category_type='transfer' LIMIT 1",
        (account_id,)
    ).fetchone()
    conn.close()
    return cat

def ensure_transfer_category(account_id):
    """Return existing transfer category id, or create one and return new id."""
    cat = get_transfer_category_for_account(account_id)
    if cat:
        return cat["id"]
    return add_category("Transfers", account_id, "transfer")

def add_category(name, account_id, category_type='budget',
                 pay_by_date='', minimum_due=0, is_annual=0,
                 annual_pay_by_date='', folder_id=None):
    conn      = get_connection()
    max_order = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0) FROM categories WHERE account_id=?",
        (account_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO categories "
        "(name,account_id,sort_order,category_type,pay_by_date,minimum_due,"
        "is_annual,annual_pay_by_date,folder_id) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (name, account_id, max_order+1, category_type,
         pay_by_date, minimum_due, is_annual, annual_pay_by_date, folder_id)
    )
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return new_id

def edit_category(category_id, name, pay_by_date='', minimum_due=0,
                  is_annual=0, annual_pay_by_date=''):
    conn = get_connection()
    conn.execute(
        "UPDATE categories SET name=?,pay_by_date=?,minimum_due=?,"
        "is_annual=?,annual_pay_by_date=? WHERE id=?",
        (name, pay_by_date, minimum_due, is_annual,
         annual_pay_by_date, category_id)
    )
    conn.commit()
    conn.close()

def delete_category(category_id):
    _detach_moved_category(get_connection(), category_id)
    # Transfers assigned to this category stay on record: the money still
    # left the other account, so move them to this account's Transfers category.
    conn = get_connection()
    linked_transfer = conn.execute("""
        SELECT c.account_id FROM categories c
        JOIN transactions t ON t.category_id = c.id
        JOIN transfers tr   ON tr.to_transaction_id = t.id
        WHERE c.id=? AND c.category_type != 'transfer'
        LIMIT 1
    """, (category_id,)).fetchone()
    if linked_transfer:
        transfer_cat_id = ensure_transfer_category(linked_transfer["account_id"])
        conn.execute("""
            UPDATE transactions SET category_id=?
            WHERE category_id=? AND id IN (SELECT to_transaction_id FROM transfers)
        """, (transfer_cat_id, category_id))
    conn.execute(
        "DELETE FROM transfers WHERE from_transaction_id IN "
        "(SELECT id FROM transactions WHERE category_id=?) OR "
        "to_transaction_id IN "
        "(SELECT id FROM transactions WHERE category_id=?)",
        (category_id, category_id)
    )
    conn.execute("DELETE FROM account_interest WHERE category_id=?", (category_id,))
    conn.execute(
        "DELETE FROM notes WHERE entity_type='category' AND entity_id=?",
        (category_id,)
    )
    conn.execute("DELETE FROM category_budget_history WHERE category_id=?", (category_id,))
    conn.execute("DELETE FROM category_pay_by_history WHERE category_id=?", (category_id,))
    conn.execute("DELETE FROM category_minimum_due_history WHERE category_id=?", (category_id,))
    conn.execute("DELETE FROM transactions WHERE category_id=?", (category_id,))
    cat = conn.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
    conn.execute("DELETE FROM categories WHERE id=?", (category_id,))
    conn.commit()
    conn.close()
    if cat and cat["moved_from_id"]:
        # Moved before it started, so the original was never shown and can't be deleted by hand
        old = conn.execute("SELECT * FROM categories WHERE id=?", (cat["moved_from_id"],)).fetchone()
        if old and old["start_year"] and old["end_year"] and \
                (old["end_year"], old["end_month"]) < (old["start_year"], old["start_month"]):
            delete_category(old["id"])

def update_budget_limit(category_id, limit):
    conn = get_connection()
    conn.execute("UPDATE categories SET budget_limit=? WHERE id=?", (limit, category_id))
    cat = conn.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
    if cat and cat["moved_from_id"] and cat["category_type"] in _BALANCE_TYPES:
        conn.execute("UPDATE categories SET moved_opening=? WHERE id=?",
                     (_closing_balance(conn, cat["moved_from_id"]), category_id))
    conn.commit()
    conn.close()

def get_effective_budget_limit(category_id, year, month):
    """Return the budget limit in effect for the given month.
    Looks for the most recent history entry on or before year/month;
    falls back to categories.budget_limit."""
    conn = get_connection()
    row = conn.execute("""
        SELECT budget_limit FROM category_budget_history
        WHERE category_id = ?
          AND (year < ? OR (year = ? AND month <= ?))
        ORDER BY year DESC, month DESC
        LIMIT 1
    """, (category_id, year, year, month)).fetchone()
    if row is not None:
        conn.close()
        return row["budget_limit"]
    row = conn.execute(
        "SELECT budget_limit FROM categories WHERE id=?", (category_id,)
    ).fetchone()
    conn.close()
    return row["budget_limit"] if row else 0

def set_budget_limit_from_month(category_id, year, month, limit):
    """Upsert a history entry: from year/month forward, the budget limit is `limit`."""
    conn = get_connection()
    conn.execute("""
        INSERT INTO category_budget_history (category_id, year, month, budget_limit)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(category_id, year, month) DO UPDATE SET budget_limit=excluded.budget_limit
    """, (category_id, year, month, limit))
    conn.commit()
    conn.close()

def get_category_base_pay_by_date(category_id):
    """Return the base pay_by_date stored directly on the category row."""
    conn = get_connection()
    row  = conn.execute("SELECT pay_by_date FROM categories WHERE id=?", (category_id,)).fetchone()
    conn.close()
    return row["pay_by_date"] if row else ""

def get_effective_pay_by_date(category_id, year, month):
    """Return the pay_by_date in effect for the given month.
    Checks history first; falls back to categories.pay_by_date."""
    conn = get_connection()
    row = conn.execute("""
        SELECT pay_by_date FROM category_pay_by_history
        WHERE category_id = ?
          AND (year < ? OR (year = ? AND month <= ?))
        ORDER BY year DESC, month DESC
        LIMIT 1
    """, (category_id, year, year, month)).fetchone()
    if row is not None:
        conn.close()
        return row["pay_by_date"]
    row = conn.execute(
        "SELECT pay_by_date FROM categories WHERE id=?", (category_id,)
    ).fetchone()
    conn.close()
    return row["pay_by_date"] if row else ""

def set_pay_by_date_from_month(category_id, year, month, pay_by_date):
    """Upsert a history entry: from year/month forward, the pay_by_date is `pay_by_date`."""
    conn = get_connection()
    conn.execute("""
        INSERT INTO category_pay_by_history (category_id, year, month, pay_by_date)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(category_id, year, month) DO UPDATE SET pay_by_date=excluded.pay_by_date
    """, (category_id, year, month, pay_by_date))
    conn.commit()
    conn.close()

def get_effective_minimum_due(category_id, year, month):
    """Return the minimum due in effect for the given month.
    Checks history first; falls back to categories.minimum_due."""
    conn = get_connection()
    row = conn.execute("""
        SELECT minimum_due FROM category_minimum_due_history
        WHERE category_id = ?
          AND (year < ? OR (year = ? AND month <= ?))
        ORDER BY year DESC, month DESC
        LIMIT 1
    """, (category_id, year, year, month)).fetchone()
    if row is not None:
        conn.close()
        return row["minimum_due"]
    row = conn.execute(
        "SELECT minimum_due FROM categories WHERE id=?", (category_id,)
    ).fetchone()
    conn.close()
    return row["minimum_due"] if row else 0

def set_minimum_due_from_month(category_id, year, month, minimum_due):
    """Upsert a history entry: from year/month forward, the minimum_due is `minimum_due`."""
    conn = get_connection()
    conn.execute("""
        INSERT INTO category_minimum_due_history (category_id, year, month, minimum_due)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(category_id, year, month) DO UPDATE SET minimum_due=excluded.minimum_due
    """, (category_id, year, month, minimum_due))
    conn.commit()
    conn.close()

def get_category_base_minimum_due(category_id):
    """Return the base minimum_due stored directly on the category row."""
    conn = get_connection()
    row = conn.execute("SELECT minimum_due FROM categories WHERE id=?", (category_id,)).fetchone()
    conn.close()
    return row["minimum_due"] if row else 0

def reorder_categories(ordered_ids):
    conn = get_connection()
    for i, cid in enumerate(ordered_ids):
        conn.execute("UPDATE categories SET sort_order=? WHERE id=?", (i, cid))
    conn.commit()
    conn.close()

# ---------- Folders ----------

def get_folders(account_id):
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM folders WHERE account_id=? ORDER BY sort_order,id",
        (account_id,)
    ).fetchall()
    conn.close()
    return rows

def add_folder(name, account_id):
    conn      = get_connection()
    max_order = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0) FROM folders WHERE account_id=?",
        (account_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO folders (name,account_id,sort_order) VALUES (?,?,?)",
        (name, account_id, max_order+1)
    )
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return new_id

def edit_folder(folder_id, name):
    conn = get_connection()
    conn.execute("UPDATE folders SET name=? WHERE id=?", (name, folder_id))
    conn.commit()
    conn.close()

def delete_folder(folder_id):
    """Unassign categories from this folder then delete it."""
    conn = get_connection()
    conn.execute(
        "UPDATE categories SET folder_id=NULL WHERE folder_id=?",
        (folder_id,)
    )
    conn.execute("UPDATE folders SET moved_from_id=NULL WHERE moved_from_id=?", (folder_id,))
    conn.execute("DELETE FROM folders WHERE id=?", (folder_id,))
    conn.commit()
    conn.close()

def reorder_folders(ordered_ids):
    conn = get_connection()
    for i, fid in enumerate(ordered_ids):
        conn.execute("UPDATE folders SET sort_order=? WHERE id=?", (i, fid))
    conn.commit()
    conn.close()

def set_category_folder(category_id, folder_id):
    """Assign or unassign a category to a folder."""
    conn = get_connection()
    conn.execute(
        "UPDATE categories SET folder_id=? WHERE id=?",
        (folder_id, category_id)
    )
    conn.commit()
    conn.close()

# ---------- Moving folders and categories between accounts ----------
#
# A move splits a category at a transfer date. The original keeps every transaction
# before that date, and a new category in the other account takes the rest. A date
# in the middle of a month leaves both showing in that month.
# The new category points back through moved_from_id. A balance it carries over is
# kept in step with the original, in case an earlier month is corrected later.

class MoveDateError(ValueError):
    """A transaction is dated on the wrong side of a category's transfer date."""

# Categories whose budget_limit is an opening balance that carries from month to month
_BALANCE_TYPES = frozenset({"loan", "credit_card", "investment", "reserve"})

def _account_group(acct_type):
    """Accounts in the same group support the same category types."""
    return acct_type if acct_type in ("Debt", "Investment") else "Cash"

def format_day(day):
    """Format a YYYY-MM-DD string or a date, e.g. May 5, 2026."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return f"{day:%B} {day.day}, {day.year}"

def _closing_balance(conn, category_id, before="9999"):
    """Opening balance of a loan, card, investment or reserve plus its settled transactions
    dated before the given day, or all of them."""
    cat = conn.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
    if not cat:
        return 0.0
    net = conn.execute("""
        SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount ELSE -amount END),0) AS net
        FROM transactions
        WHERE category_id=? AND is_pending=0
          AND COALESCE(NULLIF(transaction_date,''), pay_by_date) < ?
    """, (category_id, before)).fetchone()["net"]
    if cat["category_type"] in ("loan", "credit_card"):
        net = -net
    return round(_current_base(conn, cat) + net, 2)

def _current_base(conn, cat):
    """budget_limit, adjusted if the category it was moved from has changed since."""
    base = cat["budget_limit"]
    if not cat["moved_from_id"] or cat["category_type"] not in _BALANCE_TYPES:
        return base
    change = _closing_balance(conn, cat["moved_from_id"]) - (cat["moved_opening"] or 0)
    return round((base or 0) + change, 2)

def _detach_moved_category(conn, category_id):
    """Before a category is deleted, fix the balance of any category that continues it."""
    for cat in conn.execute(
        "SELECT * FROM categories WHERE moved_from_id=?", (category_id,)
    ).fetchall():
        conn.execute(
            "UPDATE categories SET budget_limit=?, moved_from_id=NULL, moved_opening=NULL WHERE id=?",
            (_current_base(conn, cat), cat["id"])
        )

def get_moves():
    """Every move of a category: its two halves, their accounts and the transfer date."""
    conn = get_connection()
    rows = conn.execute("""
        SELECT old.id AS from_id, new.id AS to_id, new.name AS name, new.move_date AS date,
               fa.name AS from_account, ta.name AS to_account
        FROM categories new
        JOIN categories old ON new.moved_from_id=old.id
        JOIN accounts   fa  ON old.account_id=fa.id
        JOIN accounts   ta  ON new.account_id=ta.id
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def get_date_limits():
    """Dates each moved category accepts: {id: {"from", "before", "from_message", "before_message"}}.
    A transaction must be dated on or after "from" and earlier than "before"."""
    limits = {}
    conn   = get_connection()
    # Read separately from the moves, because this side keeps its limit if the original is deleted
    for cat in conn.execute(
        "SELECT id, name, move_date FROM categories WHERE move_date IS NOT NULL"
    ).fetchall():
        limits[cat["id"]] = {
            "from": cat["move_date"],
            "from_message": f"{cat['name']} moved to this account on {format_day(cat['move_date'])}, "
                            "so it can't have transactions before that date here."
        }
    conn.close()
    for move in get_moves():
        day = format_day(move["date"])
        limits[move["to_id"]]["from_message"] = (
            f"{move['name']} moved from {move['from_account']} to {move['to_account']} on {day}. "
            f"Transactions before that date go in {move['from_account']}.")
        limits.setdefault(move["from_id"], {}).update({
            "before": move["date"],
            "before_message": f"{move['name']} moved from {move['from_account']} to {move['to_account']} on {day}. "
                              f"Transactions on or after that date go in {move['to_account']}, "
                              f"and ones without a date can't be added in {move['from_account']} that month."
        })
    return limits

def check_move_date(category_id, transaction_date, pay_by_date=""):
    """Raise MoveDateError if a transaction with these dates can't be in the category."""
    limit = get_date_limits().get(category_id)
    day   = transaction_date or pay_by_date
    if not limit or not day:
        return
    if limit.get("from") and day < limit["from"]:
        raise MoveDateError(limit["from_message"])
    if limit.get("before") and day >= limit["before"]:
        raise MoveDateError(limit["before_message"])

def plan_move(kind, item_id, move_date):
    """Work out what moving a folder or category on the given date involves.
    Raises ValueError with a message for the user if it cannot be moved."""
    conn        = get_connection()
    day         = move_date.isoformat()
    first_month = (move_date.year, move_date.month)
    last_day    = move_date - timedelta(days=1)
    last_month  = (last_day.year, last_day.month)
    moved_on    = {m["from_id"]: m for m in get_moves()}

    def ended(row):
        return bool(row["end_year"] and row["end_month"]) and (row["end_year"], row["end_month"]) < first_month

    table = {"folder": "folders", "category": "categories"}[kind]
    item  = conn.execute(f"SELECT * FROM {table} WHERE id=?", (item_id,)).fetchone()
    if not item:
        raise ValueError(f"That {kind} no longer exists.")

    if kind == "category":
        if item["category_type"] == "transfer":
            raise ValueError("A Transfers category belongs to its account and can't be moved.")
        if item_id in moved_on:
            move = moved_on[item_id]
            raise ValueError(f"{item['name']} already moved to {move['to_account']} on {format_day(move['date'])}.")
        if ended(item):
            raise ValueError(f"{item['name']} ends before {format_day(move_date)}. Choose an earlier date.")
        cats, staying = [item], []
    else:
        if item["end_year"]:
            raise ValueError(f"{item['name']} has already moved to another account.")
        if item["start_year"] and (item["start_year"], item["start_month"]) > last_month:
            raise ValueError(f"{item['name']} wasn't in this account before {format_day(move_date)}. Choose a later date.")
        in_folder = conn.execute(
            "SELECT * FROM categories WHERE folder_id=? AND account_id=? ORDER BY sort_order,id",
            (item_id, item["account_id"])
        ).fetchall()
        staying = [c for c in in_folder if c["category_type"] == "transfer"]
        cats    = [c for c in in_folder if c["category_type"] != "transfer"
                   and c["id"] not in moved_on and not ended(c)]
    for cat in cats:
        if cat["move_date"] and cat["move_date"] >= day:
            raise ValueError(f"{cat['name']} moved to this account on {format_day(cat['move_date'])}. Choose a later date.")

    source  = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
    targets = [a for a in get_accounts()
               if a["id"] != source["id"]
               and _account_group(a["type"]) == _account_group(source["type"])
               and is_active_in_month(a, *first_month)]
    later   = sum(conn.execute("""
        SELECT COUNT(*) AS n FROM transactions
        WHERE category_id=? AND COALESCE(NULLIF(transaction_date,''), pay_by_date) >= ?
    """, (c["id"], day)).fetchone()["n"] for c in cats)
    balances = [{"name": c["name"], "type": c["category_type"],
                 "balance": _closing_balance(conn, c["id"], day)}
                for c in cats if c["category_type"] in _BALANCE_TYPES]
    conn.close()
    return {
        "item": item, "source": source, "targets": targets,
        "categories": cats, "staying": staying,
        "later_transactions": later, "balances": balances,
        "first_month": first_month, "last_month": last_month,
        # Both halves show in the month the move falls in, unless it starts on the 1st
        "shared_month": first_month == last_month,
    }

def _copy_row(conn, table, row, **changes):
    """Insert a copy of row with some columns changed. Returns the new id."""
    values = {**dict(row), **changes}
    values.pop("id", None)
    conn.execute(
        f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
        tuple(values.values())
    )
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

def _move_category(conn, cat, to_account_id, folder_id, move_date, plan):
    day         = move_date.isoformat()
    first_month = plan["first_month"]
    last_month  = plan["last_month"]
    order       = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0)+1 FROM categories WHERE account_id=?", (to_account_id,)
    ).fetchone()[0]

    # One that hasn't started yet keeps its own first month, and its original never shows
    start = first_month
    if cat["start_year"] and cat["start_month"]:
        start = max(start, (cat["start_year"], cat["start_month"]))
    carries_balance = cat["category_type"] in _BALANCE_TYPES
    changes = {}
    if not carries_balance:
        changes["budget_limit"] = get_effective_budget_limit(cat["id"], *first_month)
    new_id = _copy_row(
        conn, "categories", cat, account_id=to_account_id, folder_id=folder_id, sort_order=order,
        start_year=start[0], start_month=start[1],
        moved_from_id=cat["id"], moved_opening=None, move_date=day,
        pay_by_date=get_effective_pay_by_date(cat["id"], *first_month),
        minimum_due=get_effective_minimum_due(cat["id"], *first_month),
        **changes
    )
    conn.execute("UPDATE categories SET end_year=?, end_month=? WHERE id=?",
                 (*last_month, cat["id"]))
    conn.execute("""
        UPDATE transactions SET category_id=?
        WHERE category_id=? AND COALESCE(NULLIF(transaction_date,''), pay_by_date) >= ?
    """, (new_id, cat["id"], day))
    if carries_balance:
        closing = _closing_balance(conn, cat["id"])
        conn.execute("UPDATE categories SET budget_limit=?, moved_opening=? WHERE id=?",
                     (closing, closing, new_id))
    for table in ("category_budget_history", "category_pay_by_history",
                  "category_minimum_due_history"):
        conn.execute(f"""
            UPDATE {table} SET category_id=?
            WHERE category_id=? AND (year > ? OR (year = ? AND month > ?))
        """, (new_id, cat["id"], last_month[0], last_month[0], last_month[1]))
    conn.execute("""
        INSERT INTO notes (entity_type, entity_id, year, month, content)
        SELECT entity_type, ?, year, month, content FROM notes
        WHERE entity_type='category' AND entity_id=?
    """, (new_id, cat["id"]))

    # Transfers into this category now arrive in the other account
    conn.execute("""
        UPDATE transfers SET to_account_id=?
        WHERE to_transaction_id IN (SELECT id FROM transactions WHERE category_id=?)
    """, (to_account_id, new_id))
    # Interest settings are kept once per account and month, so the other account's own win
    later_interest = "category_id=? AND date >= ?"
    conn.execute(
        f"UPDATE OR IGNORE account_interest SET account_id=?, category_id=? WHERE {later_interest}",
        (to_account_id, new_id, cat["id"], day)
    )
    conn.execute(
        f"DELETE FROM account_interest WHERE account_id=? AND {later_interest}",
        (cat["account_id"], cat["id"], day)
    )
    return new_id

def move_to_account(kind, item_id, to_account_id, move_date):
    """Move a folder or category to another account from the given date. All or nothing."""
    plan = plan_move(kind, item_id, move_date)
    if to_account_id not in {a["id"] for a in plan["targets"]}:
        raise ValueError(f"That {kind} can't be moved to the account you chose.")
    conn = get_connection()
    try:
        folder_id = None
        if kind == "folder":
            folder    = plan["item"]
            order     = conn.execute(
                "SELECT COALESCE(MAX(sort_order),0)+1 FROM folders WHERE account_id=?", (to_account_id,)
            ).fetchone()[0]
            folder_id = _copy_row(
                conn, "folders", folder, account_id=to_account_id, sort_order=order,
                start_year=plan["first_month"][0], start_month=plan["first_month"][1],
                moved_from_id=folder["id"], move_date=move_date.isoformat()
            )
            conn.execute("UPDATE folders SET end_year=?, end_month=? WHERE id=?",
                         (*plan["last_month"], folder["id"]))
        for cat in plan["categories"]:
            _move_category(conn, cat, to_account_id, folder_id, move_date, plan)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    conn.close()

def get_undo_targets(kind):
    """Map each moved folder or category to the one whose move Undo would reverse:
    the later half for an original, or itself if it hasn't moved on."""
    table = {"folder": "folders", "category": "categories"}[kind]
    conn  = get_connection()
    rows  = conn.execute(
        f"SELECT id, moved_from_id FROM {table} WHERE move_date IS NOT NULL"
    ).fetchall()
    conn.close()
    targets = {r["id"]: r["id"] for r in rows}
    targets.update({r["moved_from_id"]: r["id"] for r in rows if r["moved_from_id"]})
    return targets

def _current_account_name(conn, category_id):
    """The account a category is in now, if it has moved on from this one. None if it hasn't."""
    name = None
    while True:
        later = conn.execute("""
            SELECT c.id, a.name FROM categories c JOIN accounts a ON c.account_id=a.id WHERE c.moved_from_id=?
        """, (category_id,)).fetchone()
        if not later:
            return name
        category_id, name = later["id"], later["name"]

def plan_undo_move(kind, item_id):
    """Work out what undoing the move that created this folder or category involves.
    Raises ValueError with a message for the user if it cannot be undone."""
    conn  = get_connection()
    table = {"folder": "folders", "category": "categories"}[kind]
    item  = conn.execute(f"SELECT * FROM {table} WHERE id=?", (item_id,)).fetchone()
    if not item or not item["move_date"]:
        raise ValueError(f"That {kind} hasn't been moved.")
    original = conn.execute(f"SELECT * FROM {table} WHERE id=?", (item["moved_from_id"],)).fetchone()
    if not original:
        raise ValueError(f"The original {item['name']} or its account was deleted, so there is nowhere to move it back to.")
    later = conn.execute(f"""
        SELECT a.name AS account, x.move_date FROM {table} x JOIN accounts a ON x.account_id=a.id
        WHERE x.moved_from_id=?
    """, (item_id,)).fetchone()
    if later:
        raise ValueError(f"{item['name']} moved again, to {later['account']} on {format_day(later['move_date'])}. "
                         "Undo that move first.")

    old_account = conn.execute("SELECT * FROM accounts WHERE id=?", (original["account_id"],)).fetchone()
    new_account = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
    if _account_group(old_account["type"]) != _account_group(new_account["type"]):
        raise ValueError(f"{old_account['name']} is now a different type of account, so it can't hold this {kind}.")

    def inactive_month(category_ids=()):
        """The month transactions would be hidden in if they went back, or None."""
        last = conn.execute(f"""
            SELECT MAX(COALESCE(NULLIF(transaction_date,''), pay_by_date)) AS day FROM transactions
            WHERE category_id IN ({','.join('?' * len(category_ids))})
        """, category_ids).fetchone()["day"] or ""
        for day in (item["move_date"], max(item["move_date"], last)):
            year, month = int(day[:4]), int(day[5:7])
            if not is_active_in_month(old_account, year, month):
                return f"{date(year, month, 1):%B %Y}"
        return None

    blocked_month = inactive_month([item_id] if kind == "category" else [])
    if blocked_month:
        raise ValueError(f"{old_account['name']} isn't active in {blocked_month}, so transactions moved back would be hidden. "
                         "Change its first or last month, then try again.")

    cats, staying = ([item], []) if kind == "category" else ([], [])
    if kind == "folder":
        moved_with_folder = conn.execute("""
            SELECT new.* FROM categories new JOIN categories old ON new.moved_from_id=old.id
            WHERE old.folder_id=? AND new.account_id=? AND new.move_date=?
            ORDER BY new.sort_order, new.id
        """, (original["id"], item["account_id"], item["move_date"])).fetchall()
        # A category that can't go back doesn't hold up the folder. It stays where it is now.
        for cat in moved_with_folder:
            now_in = _current_account_name(conn, cat["id"])
            month  = inactive_month([cat["id"]])
            if now_in:
                staying.append({"name": cat["name"], "account": now_in, "reason": "it has moved again since"})
            elif month:
                staying.append({"name": cat["name"], "account": new_account["name"],
                                "reason": f"{old_account['name']} isn't active in {month}"})
            else:
                cats.append(cat)
        known = {c["id"] for c in moved_with_folder}
        for cat in conn.execute(
            "SELECT * FROM categories WHERE folder_id=? ORDER BY sort_order,id", (item_id,)
        ).fetchall():
            if cat["id"] not in known:
                came_along = cat["move_date"] == item["move_date"] and not cat["moved_from_id"]
                staying.append({"name": cat["name"],
                                "account": _current_account_name(conn, cat["id"]) or new_account["name"],
                                "reason": "its original was deleted" if came_along else "it wasn't part of this move"})

    marks = ",".join("?" * len(cats))
    ids   = [c["id"] for c in cats]
    count = conn.execute(f"SELECT COUNT(*) AS n FROM transactions WHERE category_id IN ({marks})", ids).fetchone()["n"]
    same_account = conn.execute(f"""
        SELECT COUNT(*) AS n FROM transfers tr JOIN transactions t ON tr.to_transaction_id=t.id
        WHERE t.category_id IN ({marks}) AND tr.from_account_id=?
    """, (*ids, old_account["id"])).fetchone()["n"]
    # A starting balance edited since the move has no place in the original's history
    dropped = []
    for cat in cats:
        if cat["category_type"] in _BALANCE_TYPES:
            before, after = _current_base(conn, cat), _closing_balance(conn, cat["moved_from_id"])
            if abs((before or 0) - after) >= 0.005:
                dropped.append({"name": cat["name"], "from": before or 0, "to": after})
    conn.close()
    return {
        "item": item, "original": original,
        "old_account": old_account, "new_account": new_account,
        "categories": cats, "staying": staying,
        "transactions": count, "same_account_transfers": same_account,
        "dropped_balances": dropped,
    }

def _undo_category_move(conn, new, old_account_id):
    """Fold a moved category back into its original, keeping changes made since the move."""
    old   = conn.execute("SELECT * FROM categories WHERE id=?", (new["moved_from_id"],)).fetchone()
    first = (int(new["move_date"][:4]), int(new["move_date"][5:7]))

    conn.execute("""
        UPDATE transfers SET to_account_id=?
        WHERE to_transaction_id IN (SELECT id FROM transactions WHERE category_id=?)
    """, (old_account_id, new["id"]))
    conn.execute("UPDATE transactions SET category_id=? WHERE category_id=?", (old["id"], new["id"]))
    # Interest settings are kept once per account and month, so the original account's own win
    conn.execute("UPDATE OR IGNORE account_interest SET account_id=?, category_id=? WHERE category_id=?",
                 (old_account_id, old["id"], new["id"]))
    conn.execute("DELETE FROM account_interest WHERE category_id=?", (new["id"],))

    for table, column, effective in (
        ("category_budget_history",      "budget_limit", get_effective_budget_limit),
        ("category_pay_by_history",      "pay_by_date",  get_effective_pay_by_date),
        ("category_minimum_due_history", "minimum_due",  get_effective_minimum_due),
    ):
        if column == "budget_limit" and new["category_type"] in _BALANCE_TYPES:
            conn.execute(f"DELETE FROM {table} WHERE category_id=?", (new["id"],))
            continue
        value = effective(new["id"], *first)
        conn.execute(f"""
            UPDATE OR REPLACE {table} SET category_id=?
            WHERE category_id=? AND (year > ? OR (year = ? AND month >= ?))
        """, (old["id"], new["id"], first[0], first[0], first[1]))
        conn.execute(f"DELETE FROM {table} WHERE category_id=?", (new["id"],))
        if effective(old["id"], *first) != value:
            conn.execute(f"INSERT OR REPLACE INTO {table} (category_id, year, month, {column}) VALUES (?,?,?,?)",
                         (old["id"], *first, value))

    notes = {r["entity_id"]: r["content"] for r in conn.execute("""
        SELECT entity_id, content FROM notes
        WHERE entity_type='category' AND year=0 AND month=0 AND entity_id IN (?,?)
    """, (old["id"], new["id"])).fetchall()}
    old_note, new_note = notes.get(old["id"]) or "", notes.get(new["id"]) or ""
    if new_note and new_note != old_note:
        if old_note and old_note not in new_note:
            new_note = f"{old_note}\n{new_note}"
        conn.execute("""
            INSERT OR REPLACE INTO notes (entity_type, entity_id, year, month, content)
            VALUES ('category', ?, 0, 0, ?)
        """, (old["id"], new_note))
    conn.execute("DELETE FROM notes WHERE entity_type='category' AND entity_id=?", (new["id"],))

    conn.execute("""
        UPDATE categories
        SET name=?, is_annual=?, annual_pay_by_date=?, end_year=?, end_month=? WHERE id=?
    """, (new["name"], new["is_annual"], new["annual_pay_by_date"],
          new["end_year"], new["end_month"], old["id"]))
    conn.execute("DELETE FROM categories WHERE id=?", (new["id"],))

def undo_move(kind, item_id):
    """Put a moved folder or category back in its original account. All or nothing."""
    plan = plan_undo_move(kind, item_id)
    conn = get_connection()
    try:
        for cat in plan["categories"]:
            _undo_category_move(conn, cat, plan["old_account"]["id"])
        if kind == "folder":
            conn.execute("UPDATE folders SET name=?, end_year=NULL, end_month=NULL WHERE id=?",
                         (plan["item"]["name"], plan["original"]["id"]))
            conn.execute("UPDATE categories SET folder_id=NULL WHERE folder_id=?", (item_id,))
            conn.execute("DELETE FROM folders WHERE id=?", (item_id,))
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    conn.close()
    return plan

def set_category_start_month(category_id, year, month):
    conn = get_connection()
    conn.execute(
        "UPDATE categories SET start_year=?, start_month=? WHERE id=?",
        (year, month, category_id)
    )
    conn.commit()
    conn.close()

def clear_category_start_month(category_id):
    conn = get_connection()
    conn.execute(
        "UPDATE categories SET start_year=NULL, start_month=NULL WHERE id=?",
        (category_id,)
    )
    conn.commit()
    conn.close()

def set_category_end_month(category_id, year, month):
    conn = get_connection()
    conn.execute("UPDATE categories SET end_year=?, end_month=? WHERE id=?",
                 (year, month, category_id))
    conn.commit()
    conn.close()

def clear_category_end_month(category_id):
    conn = get_connection()
    conn.execute("UPDATE categories SET end_year=NULL, end_month=NULL WHERE id=?",
                 (category_id,))
    conn.commit()
    conn.close()

def get_category_summary(category_id, year, month):
    ms   = f"{year}-{month:02d}"
    conn = get_connection()
    result = conn.execute("""
        SELECT
            c.budget_limit, c.category_type, c.pay_by_date, c.minimum_due,
            COALESCE(SUM(CASE WHEN t.type='expense' AND t.is_pending=0
                AND (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
                THEN t.amount ELSE 0 END),0) as total_spent,
            COALESCE(SUM(CASE WHEN t.type='income' AND t.is_pending=0
                AND (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
                THEN t.amount ELSE 0 END),0) as total_income
        FROM categories c
        LEFT JOIN transactions t ON t.category_id=c.id
        WHERE c.id=?
        GROUP BY c.id
    """, (f"{ms}%", f"{ms}%", f"{ms}%", f"{ms}%", category_id)).fetchone()
    conn.close()
    return result

def get_annual_reserved(account_id, year, month):
    """Sum of effective budget limits for annual-marked budget categories active in this month."""
    return _sum_effective_budgets(account_id, year, month, annual_only=True)

def _sum_effective_budgets(account_id, year, month, annual_only=False):
    """Sum of effective budget limits for budget categories active in this month."""
    conn = get_connection()
    cats = conn.execute("""
        SELECT id, start_year, start_month, end_year, end_month,
               (SELECT new.move_date FROM categories new WHERE new.moved_from_id=categories.id) AS moved_on
        FROM categories
        WHERE account_id=? AND category_type='budget' AND (is_annual=1 OR ?=0)
    """, (account_id, int(annual_only))).fetchall()
    conn.close()
    total = 0.0
    for cat in cats:
        if cat["start_year"] and cat["start_month"]:
            if (year, month) < (cat["start_year"], cat["start_month"]):
                continue
        if cat["end_year"] and cat["end_month"]:
            if (year, month) > (cat["end_year"], cat["end_month"]):
                continue
        # A budget moved partway through this month counts in the new account
        if (cat["moved_on"] or "").startswith(f"{year}-{month:02d}"):
            continue
        total += get_effective_budget_limit(cat["id"], year, month) or 0
    return total

# ---------- Transactions with running balance (debt) ----------

def get_transactions_with_running_balance(category_id, base_balance, year, month):
    ms   = f"{year}-{month:02d}"
    conn = get_connection()
    txns = conn.execute("""
        SELECT * FROM transactions
        WHERE category_id=?
          AND (transaction_date LIKE ? OR pay_by_date LIKE ?)
        ORDER BY COALESCE(NULLIF(transaction_date,''), pay_by_date) ASC, id ASC
    """, (category_id, f"{ms}%", f"{ms}%")).fetchall()
    conn.close()
    starting = get_debt_category_starting_balance(category_id, base_balance, year, month)
    balance  = starting
    result   = []
    for t in txns:
        row = dict(t)
        if row.get('transaction_date', '').endswith('-99'):
            row['transaction_date'] = ''
        if row.get('is_pending'):
            row["running_balance"] = None
        else:
            if t["type"] == "expense":
                balance += t["amount"]
            else:
                balance -= t["amount"]
            row["running_balance"] = balance
        result.append(row)
    result.reverse()
    return result

# ---------- Interest ----------

def get_interest(account_id, year, month):
    conn   = get_connection()
    result = conn.execute(
        "SELECT * FROM account_interest WHERE account_id=? AND year=? AND month=?",
        (account_id, year, month)
    ).fetchone()
    conn.close()
    return result

def upsert_interest(account_id, category_id, year, month,
                    mode, amount, rate, date):
    check_move_date(category_id, date)
    conn = get_connection()
    conn.execute("""
        INSERT INTO account_interest
            (account_id,category_id,year,month,mode,amount,rate,date)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(account_id,year,month) DO UPDATE SET
            category_id=excluded.category_id,
            mode=excluded.mode, amount=excluded.amount,
            rate=excluded.rate, date=excluded.date
    """, (account_id, category_id, year, month, mode, amount, rate, date))
    conn.commit()
    conn.close()

def delete_interest(account_id, category_id, year, month):
    """Remove the month's interest setting and the transaction it generated."""
    conn = get_connection()
    conn.execute(
        "DELETE FROM account_interest WHERE account_id=? AND year=? AND month=?",
        (account_id, year, month)
    )
    conn.execute("""
        DELETE FROM transactions
        WHERE category_id=? AND transaction_date LIKE ? AND description='Auto Interest'
    """, (category_id, f"{year}-{month:02d}%"))
    conn.commit()
    conn.close()

def apply_interest_transaction(account_id, category_id, year, month,
                               mode, amount, rate, interest_date):
    conn = get_connection()
    conn.execute("""
        DELETE FROM transactions
        WHERE category_id=?
          AND transaction_date LIKE ?
          AND description='Auto Interest'
    """, (category_id, f"{year}-{month:02d}%"))
    if mode == "percent":
        ms  = f"{year}-{month:02d}"
        row = conn.execute("""
            SELECT COALESCE(SUM(amount),0) as total_income
            FROM transactions
            WHERE category_id=?
              AND transaction_date LIKE ?
              AND type='income'
              AND description != 'Auto Interest'
        """, (category_id, f"{ms}%")).fetchone()
        base   = row["total_income"] if row else 0.0
        amount = round(base * (rate / 100.0), 2)
    if amount > 0:
        conn.execute("""
            INSERT INTO transactions
                (transaction_date, description, amount, type, category_id)
            VALUES (?, 'Auto Interest', ?, 'income', ?)
        """, (interest_date, amount, category_id))
    conn.commit()
    conn.close()
    return amount

# ---------- Transfers ----------

def get_transfers_for_category(category_id, year=None, month=None):
    conn = get_connection()
    if year and month:
        ms   = f"{year}-{month:02d}"
        rows = conn.execute("""
            SELECT tr.*,
                   fa.name as from_account_name,
                   ta.name as to_account_name,
                   t_from.category_id  as from_cat_id,
                   t_to.category_id    as to_cat_id,
                   t_from.description  as description,
                   COALESCE(t_from.is_pending, 0) as is_pending
            FROM transfers tr
            JOIN accounts fa ON tr.from_account_id=fa.id
            JOIN accounts ta ON tr.to_account_id  =ta.id
            LEFT JOIN transactions t_from ON tr.from_transaction_id=t_from.id
            LEFT JOIN transactions t_to   ON tr.to_transaction_id  =t_to.id
            WHERE (t_from.category_id=? OR t_to.category_id=?)
              AND tr.date LIKE ?
            ORDER BY tr.date DESC
        """, (category_id, category_id, f"{ms}%")).fetchall()
    else:
        rows = conn.execute("""
            SELECT tr.*,
                   fa.name as from_account_name,
                   ta.name as to_account_name,
                   t_from.description  as description,
                   COALESCE(t_from.is_pending, 0) as is_pending
            FROM transfers tr
            JOIN accounts fa ON tr.from_account_id=fa.id
            JOIN accounts ta ON tr.to_account_id  =ta.id
            LEFT JOIN transactions t_from ON tr.from_transaction_id=t_from.id
            WHERE tr.from_transaction_id IN
                  (SELECT id FROM transactions WHERE category_id=?)
               OR tr.to_transaction_id IN
                  (SELECT id FROM transactions WHERE category_id=?)
            ORDER BY tr.date DESC
        """, (category_id, category_id)).fetchall()
    conn.close()
    return rows

def get_transfers_for_month(year, month):
    """All transfers dated in the month, with the category each one lands in."""
    conn = get_connection()
    rows = conn.execute("""
        SELECT tr.*,
               fa.name as from_account_name,
               ta.name as to_account_name,
               t_from.description as description,
               COALESCE(t_from.is_pending, 0) as is_pending,
               t_to.category_id   as to_category_id,
               c_to.category_type as to_category_type
        FROM transfers tr
        JOIN accounts fa ON tr.from_account_id=fa.id
        JOIN accounts ta ON tr.to_account_id  =ta.id
        LEFT JOIN transactions t_from ON tr.from_transaction_id=t_from.id
        LEFT JOIN transactions t_to   ON tr.to_transaction_id  =t_to.id
        LEFT JOIN categories   c_to   ON t_to.category_id=c_to.id
        WHERE tr.date LIKE ?
        ORDER BY tr.date DESC
    """, (f"{year}-{month:02d}%",)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

# Category types a transfer can be assigned to, by receiving account type
TRANSFER_CATEGORY_TYPES = {
    "Debt":    ("loan", "credit_card"),
    "Savings": ("budget", "reserve", "income"),
}

def get_transfer_target_categories(year, month):
    """Categories a transfer can be assigned to. active is False when the
    category is outside its first/last month range for the given month."""
    account_types = {a["id"]: a["type"] for a in get_accounts()}
    targets = []
    for c in get_categories():
        account_type = account_types.get(c["account_id"])
        if c["category_type"] not in TRANSFER_CATEGORY_TYPES.get(account_type, ()):
            continue
        targets.append({"id": c["id"], "name": c["name"], "account_id": c["account_id"],
                        "required": account_type == "Debt", "active": is_active_in_month(c, year, month)})
    return targets

def create_transfer(date, amount, from_account_id, to_account_id,
                    from_cat_id, to_cat_id, description="", is_pending=0):
    check_move_date(to_cat_id, date)
    conn = get_connection()
    desc = description.strip() if description else ""
    conn.execute("""
        INSERT INTO transactions
            (transaction_date, description, amount, type, category_id, is_pending)
        VALUES (?, ?, ?, 'expense', ?, ?)
    """, (date, desc, amount, from_cat_id, is_pending))
    from_txn_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("""
        INSERT INTO transactions
            (transaction_date, description, amount, type, category_id, is_pending)
        VALUES (?, ?, ?, 'income', ?, ?)
    """, (date, desc, amount, to_cat_id, is_pending))
    to_txn_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("""
        INSERT INTO transfers
            (date,amount,from_account_id,to_account_id,
             from_transaction_id,to_transaction_id)
        VALUES (?,?,?,?,?,?)
    """, (date, amount, from_account_id, to_account_id, from_txn_id, to_txn_id))
    conn.commit()
    conn.close()
    return from_txn_id, to_txn_id

def edit_transfer(transfer_id, date, amount, description="", is_pending=0,
                  to_category_id=None):
    """Update both sides of a transfer. to_category_id moves the receiving side
    to that category; None leaves it where it is."""
    conn = get_connection()
    tr   = conn.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
    if tr:
        to_txn = conn.execute("SELECT category_id FROM transactions WHERE id=?",
                              (tr["to_transaction_id"],)).fetchone()
        check_move_date(to_category_id or (to_txn and to_txn["category_id"]), date)
        desc = description.strip() if description else ""
        conn.execute("UPDATE transfers SET date=?, amount=? WHERE id=?",
                     (date, amount, transfer_id))
        for txn_id in (tr["from_transaction_id"], tr["to_transaction_id"]):
            conn.execute("""UPDATE transactions
                            SET transaction_date=?, amount=?, description=?, is_pending=?
                            WHERE id=?""", (date, amount, desc, is_pending, txn_id))
        if to_category_id is not None:
            conn.execute("UPDATE transactions SET category_id=? WHERE id=?",
                         (to_category_id, tr["to_transaction_id"]))
    conn.commit()
    conn.close()

def delete_transfer(transfer_id):
    conn = get_connection()
    tr   = conn.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
    if tr:
        conn.execute("DELETE FROM transactions WHERE id=?", (tr["from_transaction_id"],))
        conn.execute("DELETE FROM transactions WHERE id=?", (tr["to_transaction_id"],))
        conn.execute("DELETE FROM transfers WHERE id=?", (transfer_id,))
    conn.commit()
    conn.close()

# ---------- Transactions ----------

def add_transaction(transaction_date, pay_by_date, description, payee,
                    payment_method, amount, txn_type, category_id, is_pending=0):
    """Insert a transaction and return its id."""
    check_move_date(category_id, transaction_date, pay_by_date)
    conn = get_connection()
    conn.execute("""
        INSERT INTO transactions
            (transaction_date, pay_by_date, description, payee,
             payment_method, amount, type, category_id, is_pending)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (transaction_date or '', pay_by_date or '', description or '',
          payee or '', payment_method or '', amount, txn_type,
          category_id, is_pending))
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return new_id

def edit_transaction(transaction_id, transaction_date, pay_by_date,
                     description, payee, payment_method,
                     amount, txn_type, category_id, is_annual=0, is_pending=0):
    check_move_date(category_id, transaction_date, pay_by_date)
    conn = get_connection()
    conn.execute("""
        UPDATE transactions
        SET transaction_date=?, pay_by_date=?, description=?,
            payee=?, payment_method=?, amount=?, type=?,
            category_id=?, is_annual=?, is_pending=?
        WHERE id=?
    """, (transaction_date, pay_by_date, description, payee,
          payment_method, amount, txn_type, category_id,
          is_annual, is_pending, transaction_id))
    conn.commit()
    conn.close()

def delete_transaction(transaction_id):
    conn = get_connection()
    conn.execute(
        "DELETE FROM notes WHERE entity_type='transaction' AND entity_id=?",
        (transaction_id,)
    )
    conn.execute("DELETE FROM transactions WHERE id=?", (transaction_id,))
    conn.commit()
    conn.close()

def get_transactions(category_id=None, year=None, month=None):
    conn = get_connection()
    if category_id and year and month:
        ms   = f"{year}-{month:02d}"
        rows = conn.execute("""
            SELECT t.*, c.name as category_name, c.account_id, c.category_type
            FROM transactions t
            LEFT JOIN categories c ON t.category_id=c.id
            WHERE t.category_id=?
              AND (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
            ORDER BY COALESCE(NULLIF(t.transaction_date,''), t.pay_by_date) DESC
        """, (category_id, f"{ms}%", f"{ms}%")).fetchall()
    elif category_id:
        rows = conn.execute("""
            SELECT t.*, c.name as category_name, c.account_id, c.category_type
            FROM transactions t
            LEFT JOIN categories c ON t.category_id=c.id
            WHERE t.category_id=?
            ORDER BY COALESCE(NULLIF(t.transaction_date,''), t.pay_by_date) DESC
        """, (category_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT t.*, c.name as category_name, c.account_id, c.category_type
            FROM transactions t
            LEFT JOIN categories c ON t.category_id=c.id
            ORDER BY COALESCE(NULLIF(t.transaction_date,''), t.pay_by_date) DESC
        """).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        if d.get('transaction_date', '').endswith('-99'):
            d['transaction_date'] = ''
        result.append(d)
    return result

def get_monthly_totals(year, month):
    ms   = f"{year}-{month:02d}"
    conn = get_connection()
    result = conn.execute("""
        SELECT
            COALESCE(SUM(
                CASE WHEN a.type != 'Debt' AND c.category_type != 'transfer' AND t.type='income'
                          -- Transfers assigned to a category are still not income
                          AND NOT COALESCE(t.id IN (SELECT to_transaction_id FROM transfers), 0)
                     THEN t.amount ELSE 0 END
            ), 0) AS total_income,
            COALESCE(SUM(
                CASE
                    WHEN a.type != 'Debt' AND c.category_type != 'transfer' AND t.type='expense'
                         THEN t.amount
                    -- CC/loan payments: counted as an expense here so this card
                    -- matches the cash outflow already reflected in the running balance
                    WHEN a.type = 'Debt' AND c.category_type IN ('loan','credit_card') AND t.type='income'
                         THEN t.amount
                    ELSE 0
                END
            ), 0) AS total_expenses
        FROM transactions t
        JOIN categories c ON t.category_id=c.id
        JOIN accounts   a ON c.account_id =a.id
        WHERE (t.transaction_date LIKE ? OR t.pay_by_date LIKE ?)
          AND t.is_pending = 0
          AND c.category_type != 'reserve'
    """, (f"{ms}%", f"{ms}%")).fetchone()
    conn.close()
    return result

def get_overall_balance(account_data):
    return sum(
        a["net_balance"] for a in account_data
        if a["type"] in ("Checking","Savings","Cash","Investment")
    )

def get_running_balance(account_data, year, month):
    """Cumulative running balance through the viewed month.

    Logic mirrors the income/expense summary cards (which exclude transfers):
      Non-debt accounts  →  income adds, expenses subtract, transfers ignored
      Debt accounts      →  loan/credit_card PAYMENTS (income) deducted as
                            outgoing cash; charges and transfers ignored

    CC payments flow:
      The transfer from checking to the CC account is excluded (transfer
      category).  The separately-recorded payment in the CC credit_card
      category is deducted here, so each payment is counted exactly once.
    """
    all_ids = [a["id"] for a in account_data]
    if not all_ids:
        return 0.0
    viewed_ym    = f"{year}-{month:02d}"
    placeholders = ",".join("?" * len(all_ids))
    conn   = get_connection()
    result = conn.execute(f"""
        SELECT COALESCE(SUM(
            CASE
                -- Non-debt transfers: excluded to match income/expense card logic
                WHEN a.type IN ('Checking','Savings','Cash','Investment')
                     AND (c.category_type = 'transfer'
                          OR t.id IN (SELECT to_transaction_id FROM transfers))
                THEN 0
                -- Non-debt income (salary, interest, investment gains, etc.)
                WHEN a.type IN ('Checking','Savings','Cash','Investment')
                     AND t.type = 'income'
                THEN t.amount
                -- Non-debt expense (bills, groceries, etc.)
                WHEN a.type IN ('Checking','Savings','Cash','Investment')
                     AND t.type = 'expense'
                THEN -t.amount
                -- CC/loan payments (Paid Toward Card/Loan): deduct as outgoing cash
                WHEN a.type = 'Debt'
                     AND c.category_type IN ('loan','credit_card')
                     AND t.type = 'income'
                THEN -t.amount
                -- Everything else (debt charges, debt transfers, interest): ignore
                ELSE 0
            END
        ), 0) AS balance
        FROM transactions t
        JOIN categories c ON t.category_id = c.id
        JOIN accounts   a ON c.account_id  = a.id
        WHERE c.account_id IN ({placeholders})
          AND t.is_pending = 0
          AND c.category_type != 'reserve'
          AND (
            (t.transaction_date != '' AND SUBSTR(t.transaction_date, 1, 7) <= ?) OR
            (t.transaction_date  = '' AND t.pay_by_date != ''
             AND SUBSTR(t.pay_by_date, 1, 7) <= ?)
          )
    """, (*all_ids, viewed_ym, viewed_ym)).fetchone()
    conn.close()
    return result["balance"] if result else 0.0

def get_cumulative_non_debt_balance(year, month):
    """Running total of income − expenses across all non-debt accounts up to
    and including the viewed month.  Transfers are intentionally included so
    that payments made from a non-debt account to a debt account (transfer
    expense side) correctly reduce this balance, mirroring the old per-account
    carryover approach.  Internal non-debt transfers cancel out (−A +A = 0).
    Debt account transactions are excluded entirely; their remaining balance is
    shown separately as 'Total Debt Owed'."""
    viewed_ym = f"{year}-{month:02d}"
    conn = get_connection()
    result = conn.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN t.type = 'income'  THEN t.amount ELSE 0 END), 0) -
            COALESCE(SUM(CASE WHEN t.type = 'expense' THEN t.amount ELSE 0 END), 0) AS balance
        FROM transactions t
        JOIN categories c ON t.category_id = c.id
        JOIN accounts   a ON c.account_id  = a.id
        WHERE a.type NOT IN ('Debt')
          AND t.is_pending = 0
          AND (
            (t.transaction_date != '' AND SUBSTR(t.transaction_date, 1, 7) <= ?) OR
            (t.transaction_date  = '' AND t.pay_by_date != '' AND SUBSTR(t.pay_by_date, 1, 7) <= ?)
          )
    """, (viewed_ym, viewed_ym)).fetchone()
    conn.close()
    return result["balance"] if result else 0.0