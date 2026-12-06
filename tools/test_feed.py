#!/usr/bin/env python3
"""The feed's rules, proved on a small fake library.

No live database, no model: every test builds its own trunk.db in a temporary
directory and the one function that would call Qwen is replaced by a stub.

    python3 -m unittest tools.test_feed -v
"""

import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import db          # noqa: E402
import feed        # noqa: E402
import score_cards as sc   # noqa: E402
from feed import EVERY_NTH_NEW   # noqa: E402

NOW = int(time.time())

PARAS = [
    "The first paragraph says that most people decide from evidence, which is "
    "the thing this whole argument is built on and it is repeated often.",
    "The second paragraph says the opposite: people decide first and then go "
    "looking for the evidence that agrees with the choice they already made.",
    "A third paragraph adds that the search stops as soon as one agreeable fact "
    "turns up, so the reasoning is never tested against anything that disagrees.",
    "The fourth paragraph closes with advice: argue the other side out loud "
    "before you commit, because the first draft of a reason is usually a mood.",
]


def para_text(n=1):
    return "\n\n".join((PARAS * n))


def quote(i=1):
    """A sentence that really occurs in the fixture body, punctuation and all."""
    return PARAS[i].split(". ")[0].strip()


# ---------------------------------------------------------------- the fixture

def build_db(path):
    con = db.init(path)
    for pid, name in ((db.DEFAULT_PROFILE, "Me"), ("kid", "Kid")):
        con.execute("INSERT OR IGNORE INTO profiles (id,name,is_kid,created_at) VALUES (?,?,?,?)",
                    (pid, name, 0, 0))
    # six text items; item 1 is the one that gets played, the rest are shelves
    for i in range(1, 7):
        con.execute("""INSERT INTO items (id,kind,title,body,added_at,source,path)
                       VALUES (?,?,?,?,?,?,?)""",
                    (i, "article", f"Article {i}", para_text(2), NOW - i * 1000, "scan",
                     f"library/Shelf {i}/Article {i}.txt"))
    return con


def add_card(con, cid, item_id, claim, score=None, **kw):
    con.execute("""INSERT INTO cards (id,item_id,claim,why,how,quote,kind,confidence,
                            created_at,t_start_ms,locator,score,score_reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, item_id, claim, kw.get("why", "because it changes what you do"),
                 kw.get("how", "try it on the next decision"), kw.get("quote", quote()),
                 "principle", kw.get("confidence", 0.8), kw.get("created_at", NOW - cid),
                 kw.get("t_start_ms"), kw.get("locator", "para 2"),
                 score, kw.get("reason", "fixture")))
    con.commit()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = build_db(os.path.join(self.tmp.name, "trunk.db"))
        self._ask = sc._ask

    def tearDown(self):
        sc._ask = self._ask
        self.con.close()
        self.tmp.cleanup()

    def ids(self, res):
        return [c["id"] for c in res]


# ------------------------------------------------------------------- the rules

class Eligibility(Base):
    """What the feed is allowed to show."""

    def test_below_threshold_is_left_out(self):
        add_card(self.con, 1, 1, "A good card about evidence and how it is used", 8)
        add_card(self.con, 2, 1, "A weak card about something else entirely here", 3)
        got = self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE))
        self.assertIn(1, got)
        self.assertNotIn(2, got)

    def test_unscored_is_shown(self):
        add_card(self.con, 3, 1, "A card the scorer has not reached yet at all", None)
        self.assertIn(3, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))

    def test_duplicates_are_left_out(self):
        add_card(self.con, 4, 1, "People decide first and look for evidence afterwards", 8)
        add_card(self.con, 5, 2, "People decide first and look for evidence afterwards", 7)
        dup = sc.find_duplicates([dict(r) for r in self.con.execute(
            "SELECT id,claim,confidence,created_at FROM cards")])
        self.assertEqual(len(dup), 1)          # one of the pair gives way to the other
        rep, gone = next(iter(dup.items()))
        self.assertEqual({rep, gone}, {4, 5})

    def test_hidden_is_left_out(self):
        add_card(self.con, 6, 1, "A card on the first shelf worth reading once", 8)
        add_card(self.con, 7, 2, "A card on the second shelf worth reading twice", 8)
        feed.mark(self.con, db.DEFAULT_PROFILE, 7, "hide")
        self.assertNotIn(7, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))

    def test_hiding_a_card_demotes_its_item_without_erasing_it(self):
        add_card(self.con, 8, 1, "First card on the shelf that was hidden by hand", 8)
        add_card(self.con, 9, 1, "Second card on the shelf, same item as the first", 8)
        add_card(self.con, 12, 2, "A card from a shelf nobody has hidden anything on", 8)
        before = self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE))
        feed.mark(self.con, db.DEFAULT_PROFILE, 8, "hide")
        after = self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE))
        self.assertNotIn(8, after)
        self.assertIn(9, after)                # the item is demoted, not deleted
        self.assertLess(after.index(9), len(after))


class Recap(Base):
    """A card from the passage just heard ranks first and says so."""

    def test_card_behind_the_saved_position_is_a_recap(self):
        add_card(self.con, 10, 1, "A card from the part of the item already played", 8,
                 t_start_ms=30_000)
        add_card(self.con, 11, 2, "A card from an item nobody has played at all", 9)
        self.con.execute("""INSERT INTO progress (item_id,profile_id,position_ms,updated_at)
                            VALUES (1,?,120000,?)""", (db.DEFAULT_PROFILE, NOW - 3600))
        self.con.commit()
        ranked = feed.eligible(self.con, db.DEFAULT_PROFILE)
        first = ranked[0]
        self.assertEqual(first["id"], 10)
        self.assertEqual(first["reason_chip"], "Just heard")


class Mix(Base):
    """One item must not own the page."""

    def test_no_more_than_three_from_one_item_in_a_row(self):
        for i in range(8):
            add_card(self.con, 20 + i, 1, f"Card number {i} from the one busy item here", 8,
                     created_at=NOW - i)
        for i in range(4):
            add_card(self.con, 40 + i, 2 + i, f"Card {i} from another shelf of the library", 7,
                     created_at=NOW - 100 - i)
        page = feed.feed(self.con, db.DEFAULT_PROFILE, limit=8)
        run, last = 0, None
        for c in page["cards"]:
            run = run + 1 if c["item_id"] == last else 1
            last = c["item_id"]
            self.assertLessEqual(run, 3, "one item owned four cards in a row")

    def test_every_fifth_card_comes_from_an_untouched_shelf(self):
        # a played shelf with plenty of cards, and untouched shelves that have far
        # fewer and worse-scored ones: the fifth slot must still come from them
        self.con.execute("""INSERT INTO progress (item_id,profile_id,position_ms,updated_at)
                            VALUES (1,?,1000,?)""", (db.DEFAULT_PROFILE, NOW - 3600))
        self.con.commit()
        for i in range(20):
            add_card(self.con, 60 + i, 1, f"Played shelf card number {i} about evidence", 10,
                     created_at=NOW - i)
        for i, item in enumerate((2, 3, 4)):
            for k in range(2):
                add_card(self.con, 90 + i * 2 + k, item,
                         f"Fresh shelf card {i} number {k} that was never opened", 6,
                         created_at=NOW - i)
        page = feed.feed(self.con, db.DEFAULT_PROFILE, limit=15)["cards"]
        self.assertEqual(len(page), 15)
        for pos in range(EVERY_NTH_NEW - 1, len(page), EVERY_NTH_NEW):
            self.assertEqual(page[pos]["reason_chip"], "Something new",
                             f"card {pos} ({page[pos]['item_id']}) is not from an untouched shelf")
            self.assertNotEqual(page[pos]["item_id"], 1)

    def test_one_item_never_runs_more_than_three_in_a_row(self):
        for i in range(20):
            add_card(self.con, 200 + i, 1, f"Card number {i} from the one busy item here", 9,
                     created_at=NOW - i)
        for i in range(3):
            add_card(self.con, 230 + i, 2 + i, f"Filler card {i} from a different shelf", 7)
        page = feed.feed(self.con, db.DEFAULT_PROFILE, limit=12)["cards"]
        run, last = 0, None
        for c in page:
            run = run + 1 if c["item_id"] == last else 1
            last = c["item_id"]
            self.assertLessEqual(run, 3, "one item owned four cards in a row")

    def test_a_busy_item_can_fill_a_page_when_nothing_else_is_left(self):
        for i in range(10):
            add_card(self.con, 240 + i, 1, f"Only shelf card number {i} in the library", 8,
                     created_at=NOW - i)
        page = feed.feed(self.con, db.DEFAULT_PROFILE, limit=6)["cards"]
        self.assertEqual(len(page), 6)          # a thin library still fills the page


class Marks(Base):
    """Saving, and what seeing a saved card does to the ladder."""

    def test_save_adds_a_review_at_one_day(self):
        add_card(self.con, 80, 1, "A card worth keeping for a second look later", 8)
        out = feed.mark(self.con, db.DEFAULT_PROFILE, 80, "save")
        self.assertTrue(out["ok"])
        rv = self.con.execute("SELECT interval_s,next_due FROM reviews"
                              " WHERE profile_id=? AND subject_kind='card' AND subject_id=80",
                              (db.DEFAULT_PROFILE,)).fetchone()
        self.assertIsNotNone(rv)
        self.assertEqual(rv["interval_s"], 86400)
        self.assertGreaterEqual(rv["next_due"], NOW + 86000)

    def test_a_due_saved_card_moves_up_the_ladder_when_seen(self):
        add_card(self.con, 81, 1, "A due card the feed put back in front of him", 8)
        feed.mark(self.con, db.DEFAULT_PROFILE, 81, "save")
        self.con.execute("UPDATE reviews SET next_due=? WHERE subject_id=81", (NOW - 60,))
        self.con.commit()
        feed.seen(self.con, db.DEFAULT_PROFILE, [{"id": 81, "dwell_ms": 4000}])
        rv = self.con.execute("SELECT interval_s FROM reviews WHERE subject_id=81"
                              " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(rv["interval_s"], 4 * 86400)

    def test_show_puts_an_ai_hidden_card_back(self):
        add_card(self.con, 83, 1, "A card the model thought was filler and not worth it", 3)
        self.assertNotIn(83, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))
        out = feed.mark(self.con, db.DEFAULT_PROFILE, 83, "show")
        self.assertTrue(out["ok"])
        row = self.con.execute("SELECT score, score_reason FROM cards WHERE id=83").fetchone()
        self.assertEqual(row["score"], db.card_min_score(self.con))
        self.assertEqual(row["score_reason"], "kept by hand")
        self.assertIn(83, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))

    def test_show_clears_a_duplicate_link(self):
        add_card(self.con, 84, 1, "People decide first and look for evidence afterwards", 9)
        add_card(self.con, 85, 2, "People decide first and look for evidence afterwards", 7)
        self.con.execute("UPDATE cards SET dup_of=84 WHERE id=85")
        self.con.commit()
        self.assertNotIn(85, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))
        feed.mark(self.con, db.DEFAULT_PROFILE, 85, "show")
        row = self.con.execute("SELECT dup_of FROM cards WHERE id=85").fetchone()
        self.assertIsNone(row["dup_of"])
        self.assertIn(85, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))

    def test_seen_records_opened(self):
        add_card(self.con, 82, 1, "A card whose source was opened to read around it", 8)
        feed.seen(self.con, db.DEFAULT_PROFILE, [{"id": 82, "dwell_ms": 0, "opened": 1}])
        row = self.con.execute("SELECT opened FROM card_seen WHERE card_id=82").fetchone()
        self.assertEqual(row["opened"], 1)


class Regen(Base):
    """The card is rewritten in place, or not at all."""

    def _card(self, cid=90):
        add_card(self.con, cid, 1, "The old claim that the model is meant to replace", 7)
        return dict(self.con.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())

    def test_quote_not_in_the_passage_leaves_the_card_alone(self):
        self._card()
        sc._ask = lambda prompt, tries=2: json.dumps({
            "claim": "A brand new claim about how reasons are written afterwards",
            "why": "because the old one was vaguer", "how": "say the other side out loud",
            "quote": "a sentence that appears nowhere in the passage at all"})
        out = feed.regen(self.con, db.DEFAULT_PROFILE, 90)
        self.assertFalse(out["ok"])
        self.assertIn("quote", out["error"])
        row = self.con.execute("SELECT claim FROM cards WHERE id=90").fetchone()
        self.assertEqual(row["claim"], "The old claim that the model is meant to replace")
        n = self.con.execute("SELECT COUNT(*) FROM card_versions WHERE card_id=90").fetchone()[0]
        self.assertEqual(n, 0)

    def test_quote_copied_from_the_passage_updates_in_place(self):
        self._card()
        good = quote(2)
        sc._ask = lambda prompt, tries=2: (
            json.dumps({"claim": "People choose first and then go looking for the reasons why",
                        "why": "because the search stops at the first agreeable fact",
                        "how": "argue the other side out loud before committing",
                        "quote": good})
            if "Passage:" in prompt else json.dumps([{"id": 90, "score": 8, "reason": "specific"}]))
        out = feed.regen(self.con, db.DEFAULT_PROFILE, 90)
        self.assertTrue(out["ok"], out)
        row = self.con.execute("SELECT claim,quote FROM cards WHERE id=90").fetchone()
        self.assertIn("choose first", row["claim"])
        self.assertEqual(row["quote"], good)
        old = self.con.execute("SELECT claim,why_gone FROM card_versions WHERE card_id=90").fetchone()
        self.assertEqual(old["claim"], "The old claim that the model is meant to replace")
        self.assertEqual(old["why_gone"], "regenerated by request")

    def test_the_model_refusing_is_an_answer(self):
        self._card(91)
        sc._ask = lambda prompt, tries=2: json.dumps({"refuse": True})
        out = feed.regen(self.con, db.DEFAULT_PROFILE, 91)
        self.assertFalse(out["ok"])
        self.assertIn("one thing", out["error"])


class Scoring(Base):
    """A reply that forgets a card leaves that card unscored."""

    def test_missing_id_stays_null(self):
        cards = [{"id": 100, "claim": "first claim here about evidence and reasons",
                  "why": "w", "how": "h", "quote": "q", "kind": "principle"},
                 {"id": 101, "claim": "second claim here about choices and moods",
                  "why": "w", "how": "h", "quote": "q", "kind": "principle"}]
        sc._ask = lambda prompt, tries=2: json.dumps([{"id": 100, "score": 9, "reason": "sharp"}])
        got, err = sc.score_group(cards)
        self.assertEqual(err, "")
        self.assertIn(100, got)
        self.assertNotIn(101, got)

    def test_a_careless_reply_is_not_a_verdict(self):
        cards = [{"id": 102, "claim": "a claim that the model will not judge at all",
                  "why": "w", "how": "h", "quote": "q", "kind": "principle"}]
        sc._ask = lambda prompt, tries=2: "I am afraid I cannot help with that."
        got, err = sc.score_group(cards)
        self.assertEqual(got, {})
        self.assertTrue(err)


class Profiles(Base):
    """Two people, two feeds."""

    def test_a_hide_for_tim_does_not_touch_ella(self):
        add_card(self.con, 110, 1, "A card that one of the two people hid by hand", 8)
        feed.mark(self.con, db.DEFAULT_PROFILE, 110, "hide")
        self.assertNotIn(110, self.ids(feed.eligible(self.con, db.DEFAULT_PROFILE)))
        self.assertIn(110, self.ids(feed.eligible(self.con, "ella")))

    def test_a_save_for_tim_does_not_touch_ella(self):
        add_card(self.con, 111, 1, "A card saved by one person and not the other one", 8)
        feed.mark(self.con, db.DEFAULT_PROFILE, 111, "save")
        saved = feed.feed(self.con, "ella", saved=True)["cards"]
        self.assertEqual(saved, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
