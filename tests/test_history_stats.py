"""Home dashboard numbers (engine.history.stats): how often freeflo is used
and how fast the person speaks, from fixed timestamps in a throwaway DB."""
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid

import support  # noqa: F401  (puts the repo on sys.path)

import config
from engine import history


def local(y, mo, d, h=12, mi=0, s=0):
    """Epoch seconds for a local wall-clock time."""
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


# "Now" is Wednesday 2026-11-25, 10:00 local time.
NOW = local(2026, 11, 25, 10)


class Stats(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='freeflo-stats-')
        self._saved_dir = config._CONFIG_DIR
        config._CONFIG_DIR = self.dir

    def tearDown(self):
        config._CONFIG_DIR = self._saved_dir
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, ts, text='one two three', duration=None, deleted=False):
        history._connect().close()       # create the schema
        conn = sqlite3.connect(history._db_path())
        try:
            conn.execute(
                "INSERT INTO history (uuid, ts, text, language, mode, duration, "
                "updated_at, deleted_at) VALUES (?, ?, ?, 'en-US', 'ptt', ?, ?, ?)",
                (str(uuid.uuid4()), ts, text, duration, ts, ts if deleted else None))
            conn.commit()
        finally:
            conn.close()

    def stats(self):
        return history.stats(now=NOW)

    # -- empty --------------------------------------------------------------

    def test_empty_history(self):
        s = self.stats()
        self.assertEqual(s['total'], 0)
        self.assertEqual(s['today'], 0)
        self.assertEqual(s['words_week'], 0)
        self.assertEqual(s['dictations_week'], 0)
        self.assertEqual(s['active_days_30'], 0)
        self.assertEqual(s['streak_days'], 0)
        self.assertIsNone(s['per_active_day'])
        self.assertEqual(s['words_total'], 0)
        self.assertIsNone(s['wpm_week'])
        self.assertIsNone(s['wpm_all'])
        self.assertEqual(s['time_saved_sec'], 0)

    def test_default_now_works(self):
        self.put(time.time() - 5, 'hello there')
        s = history.stats()
        self.assertEqual((s['total'], s['today'], s['streak_days']), (1, 1, 1))

    # -- days, streaks, midnight -------------------------------------------

    def test_streak_across_midnight(self):
        # 23:59 on the 23rd and 00:01 on the 24th are two different days.
        self.put(local(2026, 11, 23, 23, 59))
        self.put(local(2026, 11, 24, 0, 1))
        self.put(local(2026, 11, 25, 0, 0, 30))
        s = self.stats()
        self.assertEqual(s['streak_days'], 3)
        self.assertEqual(s['active_days_30'], 3)
        self.assertEqual(s['today'], 1)

    def test_streak_ending_yesterday_still_counts(self):
        self.put(local(2026, 11, 22))
        self.put(local(2026, 11, 23))
        self.put(local(2026, 11, 24, 23, 59, 59))
        self.assertEqual(self.stats()['streak_days'], 3)

    def test_gap_breaks_streak(self):
        self.put(local(2026, 11, 20))
        self.put(local(2026, 11, 21))
        self.put(local(2026, 11, 23))      # nothing on the 22nd or 24th
        s = self.stats()
        self.assertEqual(s['streak_days'], 0)
        self.assertEqual(s['active_days_30'], 3)

    def test_two_days_ago_is_no_streak_but_today_is(self):
        self.put(local(2026, 11, 23))
        self.put(local(2026, 11, 25, 9))
        self.assertEqual(self.stats()['streak_days'], 1)

    def test_active_days_window_is_30_calendar_days(self):
        self.put(local(2026, 10, 27, 23, 59))   # 29 days before today: inside
        self.put(local(2026, 10, 26, 23, 59))   # 30 days before: outside
        self.put(local(2026, 11, 25, 8))
        self.put(local(2026, 11, 25, 9))
        s = self.stats()
        self.assertEqual(s['active_days_30'], 2)
        self.assertEqual(s['per_active_day'], 1.5)   # 3 dictations / 2 days

    def test_long_streak_beyond_30_days(self):
        for i in range(45):
            self.put(NOW - i * 86400)
        s = self.stats()
        self.assertEqual(s['streak_days'], 45)
        self.assertEqual(s['active_days_30'], 30)

    # -- deleted rows ---------------------------------------------------------

    def test_deleted_rows_never_count(self):
        self.put(local(2026, 11, 25, 9), 'kept words here', duration=60)
        self.put(local(2026, 11, 24, 9), 'gone ' * 200, duration=60, deleted=True)
        self.put(local(2026, 11, 23, 9), 'gone too', deleted=True)
        s = self.stats()
        self.assertEqual(s['total'], 1)
        self.assertEqual(s['dictations_week'], 1)
        self.assertEqual(s['words_total'], 3)
        self.assertEqual(s['words_week'], 3)
        self.assertEqual(s['active_days_30'], 1)
        self.assertEqual(s['streak_days'], 1)

    def test_clear_resets_the_dashboard(self):
        self.put(local(2026, 11, 25, 9), 'a b c', duration=40)
        history.clear()
        s = self.stats()
        self.assertEqual((s['total'], s['streak_days'], s['words_total']), (0, 0, 0))
        self.assertIsNone(s['wpm_all'])

    # -- this week -------------------------------------------------------------

    def test_this_week_is_the_last_7_days(self):
        self.put(NOW - 6 * 86400, 'a b')
        self.put(NOW - 8 * 86400, 'c d e')
        self.put(NOW - 60, 'f')
        s = self.stats()
        self.assertEqual(s['dictations_week'], 2)
        self.assertEqual(s['words_week'], 3)
        self.assertEqual(s['words_total'], 6)
        self.assertEqual(s['total'], 3)

    # -- speaking speed ---------------------------------------------------------

    def test_speed_is_words_per_minute_of_recording(self):
        # 150 words in 60 s and 50 words in 30 s: 200 words / 1.5 min.
        self.put(NOW - 3600, 'w ' * 150, duration=60.0)
        self.put(NOW - 7200, 'w ' * 50, duration=30.0)
        s = self.stats()
        self.assertEqual(s['wpm_week'], 133)
        self.assertEqual(s['wpm_all'], 133)

    def test_entries_without_duration_are_left_out_of_speed(self):
        self.put(NOW - 3600, 'w ' * 120, duration=60.0)
        self.put(NOW - 3500, 'w ' * 500)                 # no duration
        self.put(NOW - 3400, 'w ' * 50, duration=0.4)    # too short a clip
        s = self.stats()
        self.assertEqual(s['wpm_all'], 120)
        self.assertEqual(s['words_total'], 670)

    def test_no_speed_until_30_seconds_of_audio(self):
        self.put(NOW - 60, 'w ' * 40, duration=20.0)
        self.assertIsNone(self.stats()['wpm_all'])
        self.put(NOW - 30, 'w ' * 20, duration=10.0)
        self.assertEqual(self.stats()['wpm_all'], 120)

    def test_week_speed_and_all_time_speed_differ(self):
        self.put(NOW - 30 * 86400, 'w ' * 60, duration=60.0)   # 60 wpm, old
        self.put(NOW - 3600, 'w ' * 180, duration=60.0)        # 180 wpm, recent
        s = self.stats()
        self.assertEqual(s['wpm_week'], 180)
        self.assertEqual(s['wpm_all'], 120)

    def test_old_only_speed_has_no_week_value(self):
        self.put(NOW - 30 * 86400, 'w ' * 60, duration=60.0)
        s = self.stats()
        self.assertIsNone(s['wpm_week'])
        self.assertEqual(s['wpm_all'], 60)

    # -- time saved ---------------------------------------------------------------

    def test_time_saved_vs_typing(self):
        # 400 words typed at 40 wpm = 10 min; spoken in 2 min -> 8 min saved.
        self.put(NOW - 3600, 'w ' * 400, duration=120.0)
        s = self.stats()
        self.assertEqual(s['typing_wpm'], 40)
        self.assertEqual(s['time_saved_sec'], 480)

    def test_time_saved_never_negative(self):
        self.put(NOW - 3600, 'w', duration=120.0)
        self.assertEqual(self.stats()['time_saved_sec'], 0)

    def test_time_saved_skips_entries_without_speaking_time(self):
        self.put(NOW - 3600, 'w ' * 400, duration=120.0)
        self.put(NOW - 3500, 'w ' * 4000)          # restored: no duration
        self.put(NOW - 3400, 'w ' * 4000, duration=0.0)
        s = self.stats()
        self.assertEqual(s['time_saved_sec'], 480)
        self.assertEqual(s['words_total'], 8400)

    # -- refined text and cached counts ----------------------------------------

    def test_speed_counts_words_said_before_refine(self):
        # Said 120 words in 60 s; a refine wrote 60 of them out.
        old = time.time
        try:
            time.time = lambda: NOW - 3600
            history.add('w ' * 60, mode='ptt', duration=60.0, spoken_words=120)
            history.add('w ' * 30, mode='ptt', duration=30.0)   # not refined
        finally:
            time.time = old
        s = self.stats()
        self.assertEqual(s['wpm_all'], 100)       # (120 + 30) / 1.5 min
        self.assertEqual(s['words_total'], 90)    # what was written
        self.assertEqual(s['time_saved_sec'], int(150 * 60 / 40 - 90))

    def test_word_counts_are_stored_once(self):
        self.put(NOW - 3600, 'a b c d', duration=60.0)
        self.stats()
        conn = sqlite3.connect(history._db_path())
        try:
            self.assertEqual(conn.execute("SELECT words FROM history").fetchone()[0], 4)
            # A cached count is used as is: the text is not split again.
            conn.execute("UPDATE history SET words = 40")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.stats()['words_total'], 40)

    def test_remote_merge_counts_words(self):
        history.upsert_from_remote({'uuid': 'u1', 'ts': NOW - 60, 'text': 'x y z',
                                    'updated_at': NOW - 60, 'duration': 30.0})
        conn = sqlite3.connect(history._db_path())
        try:
            self.assertEqual(conn.execute(
                "SELECT words FROM history WHERE uuid='u1'").fetchone()[0], 3)
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
