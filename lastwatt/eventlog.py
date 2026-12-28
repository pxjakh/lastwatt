"""Append-only SQLite log. Each entry is one accepted command, its events, the resulting state
fingerprint and the previous entry's hash. Accounts and sign-in sessions live beside it."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time

from .reducer import State, apply, fingerprint

SCHEMA = """
CREATE TABLE IF NOT EXISTS log(
  seq INTEGER PRIMARY KEY, idem TEXT UNIQUE NOT NULL, digest TEXT NOT NULL, who TEXT NOT NULL,
  command TEXT NOT NULL, events TEXT NOT NULL, result TEXT NOT NULL,
  fingerprint TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log BEGIN SELECT RAISE(ABORT,'log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log BEGIN SELECT RAISE(ABORT,'log is append-only'); END;
CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, salt BLOB NOT NULL, pin_hash BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, name TEXT NOT NULL, expires REAL NOT NULL);
"""


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fold(state, events):
    for e in events:
        state = apply(state, e)
    state.version += 1
    return state


class CorruptLog(RuntimeError):
    pass


class EventLog:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = None
        try:
            self.db = sqlite3.connect(path, check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")     # an acknowledged command survives a power cut
            self.db.executescript(SCHEMA)
        except sqlite3.DatabaseError as err:
            if self.db:
                self.db.close()
            raise CorruptLog(f"it is not a usable database file ({err})") from err

    def close(self):
        with self.lock:
            self.db.close()

    def rows(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def write(self, sql, *args):
        with self.lock, self.db:
            self.db.execute(sql, args)

    # ---- log
    def append(self, seq, idem, digest, who, command, events, result, print_):
        """Commit entry `seq`. Fails if anyone else has already written that number."""
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")        # another process cannot write between the read and the insert
            last = self.db.execute("SELECT seq,hash FROM log ORDER BY seq DESC LIMIT 1").fetchone() or (0, "")
            if last[0] != seq - 1:
                raise CorruptLog(f"another process wrote entry {last[0]} to this log; stop one of them and restart")
            cells = (seq, idem, digest, who, command, json.dumps(events), json.dumps(result), print_, last[1])
            self.db.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?,?,?,?)", cells + (sha(json.dumps(cells)),))

    def find(self, idem):
        row = self.rows("SELECT seq,digest,result FROM log WHERE idem=?", idem)
        return (row[0][0], row[0][1], json.loads(row[0][2])) if row else None

    def entries(self):
        try:
            return self.rows("SELECT * FROM log ORDER BY seq")
        except sqlite3.DatabaseError as err:
            raise CorruptLog(f"the file cannot be read ({err})") from err

    @staticmethod
    def replay(entries):
        """Rebuild state from nothing, checking every hash and fingerprint on the way."""
        state, prev = State(), ""
        for row in entries:
            *cells, digest = row
            if cells[0] != state.version + 1 or cells[8] != prev or sha(json.dumps(cells)) != digest:
                raise CorruptLog(f"entry {cells[0]} was changed after it was written, or one before it is missing")
            try:
                state, prev = fold(state, json.loads(cells[5])), digest
            except Exception as err:
                raise CorruptLog(f"entry {cells[0]} cannot be applied ({type(err).__name__})") from err
            if fingerprint(state) != cells[7]:
                raise CorruptLog(f"entry {cells[0]} does not reproduce its recorded state")
        return state

    def recent(self, count=30):
        keys = ("seq", "who", "type", "hash")
        return [dict(zip(keys, (r[0], r[1], json.loads(r[2])["type"], r[3][:12])))
                for r in self.rows("SELECT seq,who,command,hash FROM log ORDER BY seq DESC LIMIT ?", count)]

    # ---- accounts
    @staticmethod
    def _pin_hash(pin, salt):
        return hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1)

    def set_pin(self, name, pin):
        """Create the account or change its PIN. A changed PIN ends every open session."""
        row = self.rows("SELECT salt,pin_hash FROM users WHERE name=?", name)
        if row and hmac.compare_digest(self._pin_hash(pin, row[0][0]), row[0][1]):
            return
        salt = os.urandom(16)
        self.write("DELETE FROM sessions WHERE name=?", name)
        self.write("INSERT OR REPLACE INTO users VALUES(?,?,?)", name, salt, self._pin_hash(pin, salt))

    def login(self, name, pin):
        row = self.rows("SELECT salt,pin_hash FROM users WHERE name=?", name)
        salt, known = row[0] if row else (b"\0" * 16, b"\0" * 64)
        if not hmac.compare_digest(self._pin_hash(pin, salt), known):
            return None
        token = secrets.token_urlsafe(32)
        self.write("DELETE FROM sessions WHERE expires<?", time.time())
        self.write("INSERT INTO sessions VALUES(?,?,?)", sha(token), name, time.time() + 12 * 3600)
        return token

    def who(self, token):
        row = self.rows("SELECT name FROM sessions WHERE token_hash=? AND expires>?", sha(token or ""), time.time())
        return row[0][0] if row else None

    def logout(self, token):
        self.write("DELETE FROM sessions WHERE token_hash=?", sha(token or ""))
