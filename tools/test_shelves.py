#!/usr/bin/env python3
"""What a shelf is, proved on a fake library.

The real layout is copied here by path, not by name: Millionaire Mind Mastery
has Module 1..12 subfolders, Music holds loose files, Devine Invocation guide
has files of its own next to the course folder. If the shelf rules ever drift,
these fail before the app does. No live database, no drive, no media needed.

    python3 tools/test_shelves.py -v
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db          # noqa: E402
import drive       # noqa: E402
import shelves     # noqa: E402

ALBUM = "media/USB Drive(D)/_media-no-transcript/Music"
MM = ALBUM + "/Devine Invocation guide 14-3-24/Millionaire Mind Mastery"
DEVINE = ALBUM + "/Devine Invocation guide 14-3-24"
GENIE = ALBUM + "/Genie Script"
# a LibriVox audiobook: the same text twice, once as an EPUB and once as chapters
BOOK = ALBUM + "/Test Book"
BOOK_ONLY = ALBUM + "/Test Book Alone"

# (path, minutes) — the shape of the real drive, small enough to read
FILES = [
    # a course in twelve numbered parts, each with an intro file named after
    # its own module, exactly like the real one
    *[(f"{MM}/Module {n}/Module {n} Title.mp3", 3) for n in range(1, 13)],
    *[(f"{MM}/Module {n}/Lesson {n}.{k}.mp3", 4) for n in range(1, 13) for k in (1, 2)],
    # the course folder's own extras, not inside a module
    (f"{MM}/Welcome.mp3", 2),
    # the guide's own files sit beside the course folder, not in it
    (f"{DEVINE}/Intro to the guide.mp3", 5),
    (f"{DEVINE}/Closing thoughts.mp3", 6),
    # loose files in a catch-all folder: one shelf each
    (f"{ALBUM}/Angelic Wealth Blessings.mp3", 10),
    (f"{ALBUM}/Cash Cosmos.mp3", 16),
    # a numbered part inside a non-catch-all folder stays a section
    (f"{GENIE}/Wealth frequency sounds/Part 1.mp3", 11),
    (f"{GENIE}/Wealth frequency sounds/Part 2.mp3", 11),
    # three chapters of an audiobook, ten minutes each — inserted out of order,
    # because the db order must not decide what you hear first
    (f"{BOOK}/02 Chapter 2.mp3", 10),
    (f"{BOOK}/03 Chapter 3.mp3", 10),
    (f"{BOOK}/01 Chapter 1.mp3", 10),
]

# (path, words) — books, whose length is read rather than played.
# 15,840 words is 72 minutes at shelves.WPM (220).
BOOKS = [
    (f"{BOOK}/00 Test Book (book).epub", 15840),
    (f"{BOOK_ONLY}/00 Alone (book).epub", 11000),
]


def build_db(path):
    con = db.init(path)
    con.execute("INSERT OR IGNORE INTO profiles (id,name,is_kid,created_at)"
                " VALUES (?,?,0,0)", (db.DEFAULT_PROFILE, "Me"))
    now = 1_700_000_000
    for i, (p, mins) in enumerate(FILES, start=1):
        con.execute("INSERT INTO items (id,kind,title,path,duration_s,added_at,source)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (i, "audio", os.path.splitext(os.path.basename(p))[0],
                     p, mins * 60, now + i, "scan"))
    first = len(FILES)
    for j, (p, words) in enumerate(BOOKS, start=1):
        con.execute("INSERT INTO items (id,kind,title,path,words,added_at,source)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (first + j, "epub", os.path.splitext(os.path.basename(p))[0],
                     p, words, now + first + j, "scan"))
    # one web source, one shelf
    con.execute("INSERT INTO sources (id,name,kind,slug,url,created_at)"
                " VALUES (99,'Test Channel','youtube_channel','test-channel','https://example.invalid/',?)", (now,))
    for i, title in enumerate(("Newest video", "Older video"), start=100):
        con.execute("INSERT INTO items (id,kind,title,path,url,added_at,source,source_id)"
                    " VALUES (?,?,?,NULL,?,?,'url',99)",
                    (i, "video", title, "https://example.invalid/v", now + i))
    drive.migrate(con)                  # drive_log, so build_queue can run
    con.commit()
    return con


def count_paths(con):
    return {r["path"]: r["id"] for r in con.execute("SELECT id,path FROM items")}


class ShelfRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "trunk.db")
        cls.con = build_db(cls.db_path)
        cls.ids = count_paths(cls.con)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmp.cleanup()

    def shelf_keys(self):
        return {s["key"]: s for s in shelves.snapshot(self.con, db.DEFAULT_PROFILE)["shelves"]}

    # --- what is a shelf ---------------------------------------------------
    def test_mind_mastery_is_one_shelf_of_twelve_sections(self):
        key = "dir:" + MM
        s = self.shelf_keys().get(key)
        self.assertIsNotNone(s, "the course folder should be one shelf")
        self.assertEqual(s["n"], 37)                       # 12 intros + 24 lessons + welcome
        names = [x["name"] for x in s["sections"] if x["name"]]
        self.assertEqual(names, [f"Module {n}" for n in range(1, 13)])

    def test_module_numbers_sort_naturally(self):
        s = self.shelf_keys()["dir:" + MM]
        names = [x["name"] for x in s["sections"] if x["name"]]
        self.assertEqual(names[1], "Module 2")
        self.assertEqual(names[9], "Module 10")            # not "Module 10" after "Module 1"

    def test_intro_file_comes_first_in_each_section(self):
        s = self.shelf_keys()["dir:" + MM]
        mod4 = [x for x in s["sections"] if x["name"] == "Module 4"][0]
        self.assertEqual(mod4["items"][0]["title"], "Module 4 Title")
        self.assertEqual(mod4["items"][0]["id"], self.ids[f"{MM}/Module 4/Module 4 Title.mp3"])

    def test_loose_files_in_music_are_singles(self):
        keys = self.shelf_keys()
        for name in ("Angelic Wealth Blessings", "Cash Cosmos"):
            key = "item:" + str(self.ids[f"{ALBUM}/{name}.mp3"])
            self.assertIn(key, keys, name + " should be a shelf of one")
            self.assertEqual(keys[key]["type"], "single")
            self.assertEqual(keys[key]["n"], 1)

    def test_guide_and_its_course_are_two_shelves(self):
        keys = self.shelf_keys()
        self.assertIn("dir:" + DEVINE, keys)
        self.assertIn("dir:" + MM, keys)

    def test_web_source_is_one_shelf_newest_first(self):
        s = [x for x in shelves.snapshot(self.con, db.DEFAULT_PROFILE)["shelves"]
             if x["key"] == "source:99"][0]
        self.assertEqual(s["n"], 2)
        self.assertEqual(s["flat"][0]["id"], 101)           # newest first

    def test_dates_are_stripped_from_titles(self):
        self.assertEqual(shelves.strip_date("Devine Invocation guide 14-3-24"),
                         "Devine Invocation guide")
        self.assertEqual(shelves.strip_date("Course 2024-03-14"), "Course")
        self.assertEqual(shelves.strip_date("Module 4"), "Module 4")   # not a date

    # --- a book beside its own audiobook -----------------------------------
    def test_companion_book_is_not_counted_as_a_lesson(self):
        s = self.shelf_keys()["dir:" + BOOK]
        self.assertEqual(s["n"], 3, "the EPUB is a reading copy, not a fourth lesson")
        self.assertEqual(s["minutes"], 30, "only the audio is listened to")
        self.assertEqual(s["minutes_left"], 30)

    def test_companion_book_is_never_what_you_continue_with(self):
        s = self.shelf_keys()["dir:" + BOOK]
        self.assertEqual(s["next"]["id"], self.ids[f"{BOOK}/01 Chapter 1.mp3"])
        self.assertEqual(s["book_id"], self.ids[f"{BOOK}/00 Test Book (book).epub"])
        self.assertIsNone(self.shelf_keys()["dir:" + BOOK_ONLY]["book_id"])

    def test_companion_book_is_on_the_page_but_not_in_the_order(self):
        got = shelves.get_shelf(self.con, db.DEFAULT_PROFILE, "dir:" + BOOK)
        self.assertEqual(got["book"]["id"], self.ids[f"{BOOK}/00 Test Book (book).epub"])
        self.assertTrue(got["book"]["companion"])
        rows = [it for sec in got["sections_detail"] for it in sec["items"]]
        self.assertNotIn(got["book"]["id"], [it["id"] for it in rows])
        self.assertEqual(len(rows), 3)
        self.assertEqual(got["items"], 3)

    def test_a_book_alone_on_its_shelf_still_counts(self):
        s = self.shelf_keys()["dir:" + BOOK_ONLY]
        self.assertEqual(s["n"], 1)
        self.assertEqual(s["minutes"], round(11000 / shelves.WPM))     # 50 minutes read
        self.assertEqual(s["next"]["id"], self.ids[f"{BOOK_ONLY}/00 Alone (book).epub"])

    def test_a_started_companion_is_in_the_continue_row(self):
        """You opened the book: it is part-way through, and the Library must say so.

        It is still not a lesson: it does not add to the shelf's item count, done count,
        or listening minutes, and it is never what the Continue button plays."""
        con = build_db(os.path.join(self.tmp.name, "c.db"))
        try:
            book = con.execute("SELECT id FROM items WHERE path=?",
                               (f"{BOOK}/00 Test Book (book).epub",)).fetchone()["id"]
            con.execute("INSERT INTO item_progress (item_id,profile_id,pct,status,last_touched)"
                        " VALUES (?,?,?,?,?)", (book, db.DEFAULT_PROFILE, 0.03, "reading", 1_700_000_999))
            con.commit()
            rows = shelves.in_progress(con, db.DEFAULT_PROFILE)
            self.assertEqual([r["id"] for r in rows], [book], "the book belongs there, exactly once")
            self.assertTrue(rows[0]["companion"])
            self.assertEqual(rows[0]["pct"], 3.0)
            self.assertAlmostEqual(rows[0]["left_minutes"], 70)      # 72 minutes at 3% read
            self.assertEqual(rows[0]["of"], None, "a book has no place in a running order")
            s = shelves.get_shelf(con, db.DEFAULT_PROFILE, "dir:" + BOOK)
            self.assertEqual(s["partial"], 0, "a reading copy is not a lesson in progress")
            self.assertEqual(s["progress_n"], 1, "but the count on the shelf must match the row shown")
            self.assertEqual(s["minutes"], 30, "reading time is not listening time")
            self.assertEqual(s["minutes_left"], 30)
            self.assertEqual(s["next"]["id"], self.ids[f"{BOOK}/01 Chapter 1.mp3"],
                             "Continue is the audio, never the reading copy")
        finally:
            con.close()

    def test_a_book_not_opened_and_a_book_finished_are_not_in_the_continue_row(self):
        for pct, status in ((0, "reading"), (1.0, "finished"), (0.5, "finished")):
            con = build_db(os.path.join(self.tmp.name, "n%s.db" % (pct,)))
            try:
                book = con.execute("SELECT id FROM items WHERE path=?",
                                   (f"{BOOK}/00 Test Book (book).epub",)).fetchone()["id"]
                con.execute("INSERT INTO item_progress (item_id,profile_id,pct,status,last_touched)"
                            " VALUES (?,?,?,?,?)", (book, db.DEFAULT_PROFILE, pct, status, 1_700_000_999))
                con.commit()
                self.assertEqual(shelves.in_progress(con, db.DEFAULT_PROFILE), [],
                                 "pct=%r status=%r should not be in progress" % (pct, status))
                self.assertEqual(shelves.get_shelf(con, db.DEFAULT_PROFILE, "dir:" + BOOK)["progress_n"], 0)
            finally:
                con.close()

    def test_library_count_matches_the_continue_rows(self):
        """'N in progress' on a tile and in the summary line are those rows, added up."""
        con = build_db(os.path.join(self.tmp.name, "m.db"))
        try:
            book = con.execute("SELECT id FROM items WHERE path=?",
                               (f"{BOOK}/00 Test Book (book).epub",)).fetchone()["id"]
            lesson = con.execute("SELECT id,duration_s FROM items WHERE path=?",
                                 (f"{BOOK}/02 Chapter 2.mp3",)).fetchone()
            con.execute("INSERT INTO item_progress (item_id,profile_id,pct,status,last_touched)"
                        " VALUES (?,?,?,?,?)", (book, db.DEFAULT_PROFILE, 12, "reading", 1_700_000_900))
            con.execute("INSERT INTO progress (item_id,profile_id,position_ms,updated_at)"
                        " VALUES (?,?,?,?)", (lesson["id"], db.DEFAULT_PROFILE, 60_000, 1_700_000_950))
            con.commit()
            rows = shelves.in_progress(con, db.DEFAULT_PROFILE)
            self.assertEqual(len(rows), 2)
            per_shelf = {}
            for r in rows:
                per_shelf[r["shelf_key"]] = per_shelf.get(r["shelf_key"], 0) + 1
            total = 0
            for s in shelves.list_shelves(con, db.DEFAULT_PROFILE):
                self.assertEqual(s["progress_n"], per_shelf.get(s["key"], 0), s["key"])
                total += s["progress_n"]
            self.assertEqual(total, len(rows), "the summary 'N in progress' is these rows")
        finally:
            con.close()

    def test_cards_from_the_companion_still_count(self):
        con = build_db(os.path.join(self.tmp.name, "k.db"))
        try:
            book = con.execute("SELECT id FROM items WHERE path=?",
                               (f"{BOOK}/00 Test Book (book).epub",)).fetchone()["id"]
            con.execute("INSERT INTO cards (item_id,claim,created_at)"
                        " VALUES (?,?,?)", (book, "A claim from the book", 1))
            con.commit()
            s = shelves.get_shelf(con, db.DEFAULT_PROFILE, "dir:" + BOOK)
            self.assertEqual(s["cards"], 1)
        finally:
            con.close()

    # --- done, partial, new, next -----------------------------------------
    def test_progress_turns_new_into_partial_and_done(self):
        con = build_db(os.path.join(self.tmp.name, "p.db"))
        try:
            mm = con.execute("SELECT id FROM items WHERE path=?"
                             " AND title LIKE 'Module 1 Title%'", (f"{MM}/Module 1/Module 1 Title.mp3",)).fetchone()["id"]
            done = con.execute("SELECT id FROM items WHERE path=?",
                               (f"{MM}/Module 1/Lesson 1.1.mp3",)).fetchone()["id"]
            mid = con.execute("SELECT id FROM items WHERE path=?",
                              (f"{MM}/Module 2/Lesson 2.1.mp3",)).fetchone()["id"]
            con.execute("INSERT INTO progress (item_id,profile_id,position_ms,updated_at)"
                        " VALUES (?,?,?,?)", (done, db.DEFAULT_PROFILE, 240_000, 1_700_000_500))
            con.execute("INSERT INTO progress (item_id,profile_id,position_ms,updated_at)"
                        " VALUES (?,?,?,?)", (mid, db.DEFAULT_PROFILE, 60_000, 1_700_000_900))
            con.commit()
            shelf = shelves.get_shelf(con, db.DEFAULT_PROFILE, "dir:" + MM)
            self.assertEqual(shelf["done"], 1)
            self.assertEqual(shelf["partial"], 1)
            # a partial is what you continue with, and it is the newest touched
            nxt = shelves.snapshot(con, db.DEFAULT_PROFILE)["shelves"]
            mm_shelf = [s for s in nxt if s["key"] == "dir:" + MM][0]
            self.assertEqual(mm_shelf["next"]["id"], mid)
            cont = shelves.in_progress(con, db.DEFAULT_PROFILE)
            self.assertEqual([c["id"] for c in cont], [mid])
        finally:
            con.close()

    def test_position_at_the_end_counts_as_finished(self):
        con = build_db(os.path.join(self.tmp.name, "f.db"))
        try:
            it = con.execute("SELECT id,duration_s FROM items WHERE path=?",
                             (f"{ALBUM}/Cash Cosmos.mp3",)).fetchone()
            con.execute("INSERT INTO progress (item_id,profile_id,position_ms,updated_at)"
                        " VALUES (?,?,?,?)",
                        (it["id"], db.DEFAULT_PROFILE, it["duration_s"] * 1000 - shelves.FINISHED_MS // 2, 1))
            con.commit()
            s = shelves.get_shelf(con, db.DEFAULT_PROFILE, "item:%d" % it["id"])
            self.assertEqual(s["done"], 1)
            self.assertEqual(s["partial"], 0)
        finally:
            con.close()

    # --- navigation --------------------------------------------------------
    def test_previous_and_next_cross_a_module_boundary(self):
        # the last lesson of Module 4, then the intro of Module 5
        last4 = self.ids[f"{MM}/Module 4/Lesson 4.2.mp3"]
        first5 = self.ids[f"{MM}/Module 5/Module 5 Title.mp3"]
        d = shelves.snapshot(self.con, db.DEFAULT_PROFILE)
        mm = [s for s in d["shelves"] if s["key"] == "dir:" + MM][0]
        order = [x["id"] for x in mm["flat"]]
        self.assertEqual(order[order.index(last4) + 1], first5)

    def test_item_shelf_reports_index_and_neighbours(self):
        target = self.ids[f"{MM}/Module 5/Module 5 Title.mp3"]
        got = shelves.item_shelf(self.con, db.DEFAULT_PROFILE, target)
        self.assertEqual(got["key"], "dir:" + MM)
        mm = [s for s in shelves.snapshot(self.con, db.DEFAULT_PROFILE)["shelves"]
              if s["key"] == "dir:" + MM][0]
        order = [x["id"] for x in mm["flat"]]
        self.assertEqual(got["index"], order.index(target) + 1)
        self.assertEqual(got["count"], 37)
        self.assertEqual(got["prev_id"], self.ids[f"{MM}/Module 4/Lesson 4.2.mp3"])
        self.assertEqual(got["next_id"], self.ids[f"{MM}/Module 5/Lesson 5.1.mp3"])

    # --- the drive uses the same order -------------------------------------
    def test_drive_plays_module_4_then_module_5(self):
        con = build_db(os.path.join(self.tmp.name, "d.db"))
        try:
            # start the drive just before module 4's last lesson
            m4 = con.execute("SELECT id FROM items WHERE path=?",
                             (f"{MM}/Module 4/Lesson 4.2.mp3",)).fetchone()["id"]
            con.execute("INSERT INTO progress (item_id,profile_id,position_ms,updated_at)"
                        " VALUES (?,?,?,?)", (m4, db.DEFAULT_PROFILE, 0, 1_700_000_000))
            con.commit()
            q = drive.build_queue(con, db.DEFAULT_PROFILE, 20)["queue"]
            ids = [x.get("item_id") or x.get("id") for x in q if x.get("type") == "item"]
            i = ids.index(m4)
            self.assertEqual(ids[i + 1], con.execute(
                "SELECT id FROM items WHERE path=?",
                (f"{MM}/Module 5/Module 5 Title.mp3",)).fetchone()["id"])
            why = [x for x in q if x.get("type") == "item"
                   and (x.get("item_id") or x.get("id")) == m4][0]["why"]
            self.assertIn("Millionaire Mind Mastery", why)
        finally:
            con.close()

    # --- the bin -----------------------------------------------------------
    def test_binned_items_are_not_in_a_shelf(self):
        con = build_db(os.path.join(self.tmp.name, "b.db"))
        try:
            it = con.execute("SELECT id FROM items WHERE path=?",
                             (f"{ALBUM}/Cash Cosmos.mp3",)).fetchone()["id"]
            con.execute("UPDATE items SET binned_at=1 WHERE id=?", (it,))
            con.commit()
            keys = {s["key"] for s in shelves.snapshot(con, db.DEFAULT_PROFILE)["shelves"]}
            self.assertNotIn("item:%d" % it, keys)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM items WHERE id=?",
                                         (it,)).fetchone()[0], 1)   # the row survives
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
