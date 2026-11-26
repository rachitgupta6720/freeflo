"""Local dictation history, stored in SQLite.

Thread-safety: sqlite3 Connection objects are bound to the thread that created
them. Transcription runs on daemon threads while the UI reads on the main
thread, so we open a fresh connection per call (cheap for this volume) rather
than sharing one — avoids the 'objects created in a thread' error entirely.

Sync model (used by engine.backup): every row carries a stable `uuid` that
survives across devices, unlike the local AUTOINCREMENT `id`, plus an
`updated_at` watermark. Deletes are soft (`deleted_at` tombstones) so a delete
on one device can propagate to another instead of being silently resurrected
by the next merge. `synced_at` tracks whether a row's current state has
already reached the backup.
"""
import os
import json
import datetime
import time
import uuid as _uuidlib
import sqlite3

import config

_NEW_COLUMNS = {
    'uuid':       'ALTER TABLE history ADD COLUMN uuid TEXT',
    'updated_at': 'ALTER TABLE history ADD COLUMN updated_at REAL',
    'deleted_at': 'ALTER TABLE history ADD COLUMN deleted_at REAL',
    'synced_at':  'ALTER TABLE history ADD COLUMN synced_at REAL',
    # Word counts, cached so the Home numbers are SQL sums instead of a split
    # of every transcript on each refresh. `words` counts the stored text;
    # `spoken_words` counts what was said before any refine rewrote it (NULL
    # when nothing did, or for rows from a backup), and is what speaking speed
    # uses. Both are local only -- never part of the backup.
    'words':        'ALTER TABLE history ADD COLUMN words INTEGER',
    'spoken_words': 'ALTER TABLE history ADD COLUMN spoken_words INTEGER',
}


def _db_path():
    return os.path.join(config._CONFIG_DIR, 'history.db')


def _connect():
    os.makedirs(config._CONFIG_DIR, exist_ok=True)
    conn = sqlite3.connect(_db_path())
    conn.execute(
        """CREATE TABLE IF NOT EXISTS history (
               id       INTEGER PRIMARY KEY AUTOINCREMENT,
               ts       REAL    NOT NULL,   -- epoch seconds
               text     TEXT    NOT NULL,
               language TEXT,
               mode     TEXT,               -- ptt | toggle | test
               duration REAL                -- recording seconds
           )"""
    )
    _migrate_schema(conn)
    return conn


def _migrate_schema(conn):
    """Add sync columns to DBs created before backup support existed, and
    backfill them for any rows that predate the columns."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    added_uuid_col = 'uuid' not in existing
    for name, ddl in _NEW_COLUMNS.items():
        if name not in existing:
            conn.execute(ddl)
    conn.execute("UPDATE history SET updated_at = ts WHERE updated_at IS NULL")
    if added_uuid_col:
        rows = conn.execute("SELECT id FROM history WHERE uuid IS NULL").fetchall()
        conn.executemany(
            "UPDATE history SET uuid = ? WHERE id = ?",
            [(str(_uuidlib.uuid4()), row[0]) for row in rows],
        )
    conn.commit()


def add(text, language=None, mode=None, duration=None, spoken_words=None):
    """Store one dictation. ``spoken_words`` is the word count of the
    transcript before a refine rewrote it (None when it was not rewritten)."""
    if not text:
        return
    conn = _connect()
    try:
        now = time.time()
        conn.execute(
            "INSERT INTO history (uuid, ts, text, language, mode, duration, updated_at, "
            "words, spoken_words) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(_uuidlib.uuid4()), now, text, language, mode, duration, now,
             _words(text), spoken_words),
        )
        conn.commit()
    finally:
        conn.close()


def list_entries(query=None, limit=300):
    conn = _connect()
    try:
        if query:
            rows = conn.execute(
                "SELECT id, uuid, ts, text, language, mode, duration FROM history "
                "WHERE deleted_at IS NULL AND text LIKE ? ORDER BY id DESC LIMIT ?",
                ('%' + query + '%', limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, uuid, ts, text, language, mode, duration FROM history "
                "WHERE deleted_at IS NULL ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    finally:
        conn.close()
    return [
        {'id': r[0], 'uuid': r[1], 'ts': r[2], 'text': r[3],
         'language': r[4], 'mode': r[5], 'duration': r[6]}
        for r in rows
    ]


_SNAPSHOT_SCHEMA = 1


def snapshot_path():
    return os.path.join(config._CONFIG_DIR, 'history-snapshot.json')


def write_snapshot():
    """Atomically write a local JSON snapshot of every entry (including
    soft-delete tombstones) — an always-on safety net so history survives DB
    corruption or accidental deletion even when cloud backup is off. Returns
    the number of entries written."""
    entries = all_entries_for_sync()
    path = snapshot_path()
    tmp = path + '.tmp'
    os.makedirs(config._CONFIG_DIR, exist_ok=True)
    with open(tmp, 'w') as f:
        json.dump({'schema': _SNAPSHOT_SCHEMA, 'written': time.time(),
                   'entries': entries}, f)
    os.replace(tmp, path)   # atomic on the same filesystem
    return len(entries)


def restore_from_snapshot_if_empty():
    """If the DB holds no rows (fresh/corrupted/reset) but a local snapshot
    exists, merge the snapshot back in. Uses the same last-write-wins upsert as
    remote restore, so it's safe even if the DB isn't truly empty. Returns the
    number of entries restored (0 if nothing to do)."""
    conn = _connect()
    try:
        n = conn.execute("SELECT COUNT(*) FROM history").fetchone()[0]
    finally:
        conn.close()
    if n > 0:
        return 0
    path = snapshot_path()
    if not os.path.exists(path):
        return 0
    try:
        with open(path) as f:
            entries = json.load(f).get('entries', [])
    except (OSError, ValueError):
        return 0
    for e in entries:
        try:
            upsert_from_remote(e)
        except Exception:
            pass
    return len(entries)


TYPING_WPM = 40          # an average typist, for "time saved"
_MIN_SPEED_CLIP = 1.0    # seconds: shorter recordings are ignored for speed
_MIN_SPEED_AUDIO = 30.0  # seconds of speech needed before a speed is shown


def _local_midnight(t):
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _day_key(t):
    return time.strftime('%Y-%m-%d', time.localtime(t))


def _shift_day(key, days):
    d = datetime.date(*map(int, key.split('-'))) + datetime.timedelta(days=days)
    return d.isoformat()


def _words(text):
    return len((text or '').split())


def _fill_word_counts(conn):
    """Count words for rows stored without a count (rows from before the
    column existed, or merged from a backup). Usually touches nothing."""
    rows = conn.execute("SELECT id, text FROM history WHERE words IS NULL").fetchall()
    if rows:
        conn.executemany("UPDATE history SET words = ? WHERE id = ?",
                         [(_words(t), i) for i, t in rows])
        conn.commit()


def _wpm(words, seconds):
    if seconds < _MIN_SPEED_AUDIO or words <= 0:
        return None
    return int(round(words / (seconds / 60.0)))


def stats(now=None):
    """Counts for the Home dashboard. Soft-deleted rows never count, and
    "today" / days are local-time calendar days.

    total, today, words_week   entries, entries since local midnight, words
                               in the last 7 days (rolling)
    dictations_week            entries in the last 7 days (rolling)
    active_days_30             distinct days with a dictation among today and
                               the 29 days before it
    streak_days                consecutive days with a dictation, ending
                               today (or yesterday, if nothing yet today)
    per_active_day             dictations per active day over those 30 days
                               (None if none)
    words_total                words dictated, all time
    wpm_week, wpm_all          speaking speed = words said (before any refine)
                               / minutes recorded, over entries with a
                               recording >= 1 s; None until there are 30 s of
                               such recordings
    time_saved_sec             time typing the words said at TYPING_WPM would
                               take, minus the time spent saying them (>= 0);
                               only entries with a recorded duration count
    """
    now = time.time() if now is None else now
    midnight = _local_midnight(now)
    week_ago = now - 7 * 86400
    today_key = _day_key(now)
    first_key = _shift_day(today_key, -29)
    conn = _connect()
    try:
        _fill_word_counts(conn)
        # Words said, for speed: the pre-refine count when there is one.
        spoken = "COALESCE(spoken_words, words, 0)"
        (total, today, dictations_week, words_total, words_week,
         timed_words, timed_sec, sp_w_all, sp_s_all, sp_w_week, sp_s_week) = conn.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(ts >= :midnight), 0), COALESCE(SUM(ts >= :week), 0), "
            "COALESCE(SUM(words), 0), "
            "COALESCE(SUM(CASE WHEN ts >= :week THEN words END), 0), "
            f"COALESCE(SUM(CASE WHEN duration > 0 THEN {spoken} END), 0), "
            "COALESCE(SUM(CASE WHEN duration > 0 THEN duration END), 0), "
            f"COALESCE(SUM(CASE WHEN duration >= :clip THEN {spoken} END), 0), "
            "COALESCE(SUM(CASE WHEN duration >= :clip THEN duration END), 0), "
            f"COALESCE(SUM(CASE WHEN duration >= :clip AND ts >= :week THEN {spoken} END), 0), "
            "COALESCE(SUM(CASE WHEN duration >= :clip AND ts >= :week THEN duration END), 0) "
            "FROM history WHERE deleted_at IS NULL",
            {'midnight': midnight, 'week': week_ago, 'clip': _MIN_SPEED_CLIP},
        ).fetchone()
        # One row per local day with any dictation, newest first.
        days = conn.execute(
            "SELECT date(ts, 'unixepoch', 'localtime') AS d, COUNT(*) "
            "FROM history WHERE deleted_at IS NULL AND ts <= ? "
            "GROUP BY d ORDER BY d DESC",
            (now,),
        ).fetchall()
    finally:
        conn.close()

    day_counts = dict(days)
    recent_days = [(d, c) for d, c in days if d >= first_key]
    active_days_30 = len(recent_days)
    dictations_30 = sum(c for _, c in recent_days)

    streak = 0
    day = today_key if today_key in day_counts else _shift_day(today_key, -1)
    while day in day_counts:
        streak += 1
        day = _shift_day(day, -1)

    # Time saved only over entries whose speaking time is known: a word with
    # no recorded duration would otherwise count as all typing time saved.
    typing_sec = timed_words * 60.0 / TYPING_WPM
    return {
        'total': total,
        'today': today,
        'words_week': words_week,
        'dictations_week': dictations_week,
        'active_days_30': active_days_30,
        'streak_days': streak,
        'per_active_day': (round(dictations_30 / active_days_30, 1)
                           if active_days_30 else None),
        'words_total': words_total,
        'wpm_week': _wpm(sp_w_week, sp_s_week),
        'wpm_all': _wpm(sp_w_all, sp_s_all),
        'typing_wpm': TYPING_WPM,
        'time_saved_sec': int(max(0.0, typing_sec - timed_sec)),
    }


def clear():
    """Soft-delete every entry, so the deletion can sync to other devices as a
    tombstone instead of a hard DELETE a later merge would resurrect."""
    conn = _connect()
    try:
        now = time.time()
        conn.execute(
            "UPDATE history SET deleted_at = ?, updated_at = ? WHERE deleted_at IS NULL",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _row_to_sync_dict(r):
    return {'uuid': r[0], 'ts': r[1], 'text': r[2], 'language': r[3],
            'mode': r[4], 'duration': r[5], 'updated_at': r[6], 'deleted_at': r[7]}


_SYNC_COLUMNS = "uuid, ts, text, language, mode, duration, updated_at, deleted_at"


def dirty_entries():
    """Rows whose current state hasn't reached the backup yet."""
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT {_SYNC_COLUMNS} FROM history "
            "WHERE synced_at IS NULL OR synced_at < updated_at"
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_sync_dict(r) for r in rows]


def all_entries_for_sync():
    """Every row, including soft-deleted ones — the outgoing backup snapshot."""
    conn = _connect()
    try:
        rows = conn.execute(f"SELECT {_SYNC_COLUMNS} FROM history").fetchall()
    finally:
        conn.close()
    return [_row_to_sync_dict(r) for r in rows]


def mark_synced(uuids, synced_at):
    if not uuids:
        return
    conn = _connect()
    try:
        conn.executemany(
            "UPDATE history SET synced_at = ? WHERE uuid = ?",
            [(synced_at, u) for u in uuids],
        )
        conn.commit()
    finally:
        conn.close()


def upsert_from_remote(entry):
    """Merge one remote entry into the local DB, last-write-wins on
    updated_at. The merged row is marked synced immediately since it now
    matches the backup.

    Note: updated_at is wall-clock time from whichever device wrote the row, so
    a badly skewed clock on one Mac could let its writes win incorrectly. That's
    acceptable here — entries are append-only plus soft-delete, never edited, so
    the only real conflict is create-vs-delete of the same uuid, which is rare.
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT updated_at FROM history WHERE uuid = ?", (entry['uuid'],)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO history (uuid, ts, text, language, mode, duration, "
                "updated_at, deleted_at, synced_at, words) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry['uuid'], entry['ts'], entry['text'], entry.get('language'),
                 entry.get('mode'), entry.get('duration'), entry['updated_at'],
                 entry.get('deleted_at'), entry['updated_at'], _words(entry['text'])),
            )
        elif entry['updated_at'] > (row[0] or 0):
            conn.execute(
                "UPDATE history SET text = ?, language = ?, mode = ?, duration = ?, "
                "updated_at = ?, deleted_at = ?, synced_at = ?, words = ?, "
                "spoken_words = CASE WHEN text = ? THEN spoken_words END "
                "WHERE uuid = ?",
                (entry['text'], entry.get('language'), entry.get('mode'),
                 entry.get('duration'), entry['updated_at'], entry.get('deleted_at'),
                 entry['updated_at'], _words(entry['text']), entry['text'], entry['uuid']),
            )
        conn.commit()
    finally:
        conn.close()
