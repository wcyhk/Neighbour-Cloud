"""Experimental DB-API adapter, not yet selected by the production stores.

libSQL writes are acknowledged by the remote primary. Do not replace this with
periodic uploads of a temporary SQLite file: a sleeping host would lose writes.
The driver is installed in the research environment only until full migration,
photo persistence, retention and backup paths have passed acceptance.
"""
import re
import sqlite3
import threading
from contextlib import suppress

_SQL_ERROR_MARKERS = (
    'constraint', 'syntax error', 'no such table', 'no such column',
    'no such function', 'no such index', 'no such trigger', 'has no column',
    'already exists', 'datatype mismatch', 'incorrect number of bindings',
    'not authorized', 'readonly', 'cannot start a transaction',
    'no transaction is active', 'unsupported', 'ambiguous column',
    'too many sql variables',
)


def _is_sql_error(error):
    text = str(error).casefold()
    return any(marker in text for marker in _SQL_ERROR_MARKERS)


def _is_pure_select(sql):
    if not isinstance(sql, str):
        return False
    stripped = sql.strip().rstrip(';')
    if ';' in stripped:
        return False
    return bool(re.match(r'^select\s', stripped, re.IGNORECASE))


def _translate_error(error):
    # Do not return SQL, resident values, provider hosts or tokens.
    kind = sqlite3.IntegrityError if 'constraint' in str(error).casefold() else sqlite3.OperationalError
    return kind('cloud_database_operation_failed')


class Row:
    def __init__(self, description, values):
        self._names = tuple(item[0] for item in description)
        self._values = tuple(values)
        self._lookup = {}
        for index, name in enumerate(self._names):
            self._lookup.setdefault(name.casefold(), index)

    def keys(self):
        return list(self._names)

    def __len__(self):
        return len(self._values)

    def __iter__(self):
        return iter(self._values)

    def __getitem__(self, key):
        return self._values[self._lookup[key.casefold()]] if isinstance(key, str) else self._values[key]


class Connection:
    # Turso's remote primary rejects this connection-local SQLite PRAGMA.
    # Callers must observe actual rows instead of treating a fixed version as current.
    supports_data_version = False

    def __init__(self, connection, error_type, *, reconnect=None):
        self._connection = connection
        self._error_type = error_type
        self._reconnect = reconnect
        self._closed = False
        self._lock = threading.RLock()
        self.row_factory = None

    def _require_open(self):
        if self._closed:
            raise sqlite3.ProgrammingError('cloud database connection is closed')

    def _discard_connection(self):
        old, self._connection = self._connection, None
        if old is not None:
            with suppress(Exception):
                old.close()

    def _ensure_connection(self):
        self._require_open()
        if self._connection is None:
            if self._reconnect is None:
                raise sqlite3.OperationalError('cloud_database_operation_failed')
            try:
                self._connection = self._reconnect()
            except (self._error_type, OSError, ValueError, RuntimeError, TypeError, sqlite3.Error):
                self._connection = None
                raise sqlite3.OperationalError('cloud_database_operation_failed') from None
        return self._connection

    def _call_on_connection(self, fn):
        with self._lock:
            conn = self._ensure_connection()
            try:
                return fn(conn)
            except (self._error_type, ValueError) as error:
                if not _is_sql_error(error) and self._reconnect is not None:
                    self._discard_connection()
                raise _translate_error(error) from None

    def _call_cursor(self, native, fn, *args):
        with self._lock:
            self._require_open()
            try:
                return fn(*args)
            except (self._error_type, ValueError) as error:
                if not _is_sql_error(error) and self._reconnect is not None and native is self._connection:
                    self._discard_connection()
                raise _translate_error(error) from None

    @property
    def in_transaction(self):
        with self._lock:
            self._require_open()
            if self._connection is None:
                return False
            try:
                return self._connection.in_transaction
            except (self._error_type, ValueError) as error:
                if not _is_sql_error(error) and self._reconnect is not None:
                    self._discard_connection()
                raise _translate_error(error) from None

    @property
    def total_changes(self):
        return self._call_on_connection(lambda conn: conn.execute('SELECT total_changes()').fetchone()[0])

    def execute(self, sql, parameters=()):
        with self._lock:
            conn = self._ensure_connection()
            try:
                in_tx = bool(conn.in_transaction)
            except (self._error_type, ValueError) as error:
                if _is_sql_error(error) or self._reconnect is None:
                    raise _translate_error(error) from None
                self._discard_connection()
                if not _is_pure_select(sql):
                    raise _translate_error(error) from None
                conn = self._ensure_connection()
                in_tx = False
            try:
                return Cursor(self, conn.execute(sql, parameters), conn)
            except (self._error_type, ValueError) as error:
                if _is_sql_error(error) or self._reconnect is None:
                    raise _translate_error(error) from None
                self._discard_connection()
                if in_tx or not _is_pure_select(sql):
                    raise _translate_error(error) from None
                fresh = self._ensure_connection()
                try:
                    return Cursor(self, fresh.execute(sql, parameters), fresh)
                except (self._error_type, ValueError) as retry_error:
                    if not _is_sql_error(retry_error):
                        self._discard_connection()
                    raise _translate_error(retry_error) from None

    def executemany(self, sql, parameters):
        return Cursor(self, self._call_on_connection(lambda conn: conn.executemany(sql, parameters)), self._connection)

    def executescript(self, sql):
        return Cursor(self, self._call_on_connection(lambda conn: conn.executescript(sql)), self._connection)

    def commit(self):
        return self._call_on_connection(lambda conn: conn.commit())

    def rollback(self):
        with self._lock:
            self._require_open()
            if self._connection is None:
                return None
            try:
                return self._connection.rollback()
            except (self._error_type, ValueError) as error:
                if not _is_sql_error(error) and self._reconnect is not None:
                    self._discard_connection()
                raise _translate_error(error) from None

    def close(self):
        with self._lock:
            if self._closed:
                return
            try:
                if self._connection is not None:
                    try:
                        return self._connection.close()
                    except (self._error_type, ValueError) as error:
                        raise _translate_error(error) from None
            finally:
                # An uncertain close must never re-enter a disposed native handle.
                self._connection = None
                self._closed = True

    def __enter__(self):
        self._require_open()
        return self

    def __exit__(self, kind, value, traceback):
        if kind is not None:
            self.rollback()
        else:
            try:
                self.commit()
            except sqlite3.Error:
                self.rollback()
                raise
        return False


class Cursor:
    def __init__(self, connection, cursor, native=None):
        self.connection = connection
        self._cursor = cursor
        self._native = native

    @property
    def description(self):
        return self.connection._call_cursor(self._native, lambda: self._cursor.description)

    @property
    def lastrowid(self):
        return self.connection._call_cursor(self._native, lambda: self._cursor.lastrowid)

    @property
    def rowcount(self):
        return self.connection._call_cursor(self._native, lambda: self._cursor.rowcount)

    def _row(self, data):
        if data is None or self.connection.row_factory is None:
            return data
        if self.connection.row_factory is sqlite3.Row:
            return Row(self.description, data)
        raise sqlite3.NotSupportedError('unsupported_cloud_row_factory')

    def fetchone(self):
        return self._row(self.connection._call_cursor(self._native, self._cursor.fetchone))

    def fetchall(self):
        return [self._row(row) for row in self.connection._call_cursor(self._native, self._cursor.fetchall)]

    def fetchmany(self, size=128):
        if type(size) is not int or not 1 <= size <= 4096:
            raise sqlite3.ProgrammingError('invalid_cloud_fetch_size')
        return [self._row(row) for row in self.connection._call_cursor(self._native, self._cursor.fetchmany, size)]

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        return self.connection._call_cursor(self._native, self._cursor.close)
