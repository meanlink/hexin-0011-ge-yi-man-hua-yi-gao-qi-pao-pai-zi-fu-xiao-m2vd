"""End-to-end checks for split inspection claims against a live PostgreSQL.

Claim allocation is serialised on the edition row and guarded by a partial
unique index on live holds, so these checks only mean something against real
PostgreSQL.  Point ``DATABASE_URL`` at a scratch database, opt in with
``HEXIN_TEST_DB=1`` and from ``backend/`` run::

    DATABASE_URL=postgresql://... HEXIN_TEST_DB=1 python3 -m unittest tests.test_inspection_claims

The module truncates the domain tables first, so never aim it at data you want
to keep.
"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

LIVE = os.environ.get("HEXIN_TEST_DB") == "1" and bool(os.environ.get("DATABASE_URL"))

if LIVE:
    from core.db import transaction
    from domain import (copybook, inspection_claims, press_inspection,
                        proof_actions, proof_requests)
    from domain.calibration import insert
    from domain.sample_library import controls

BASE_MEASUREMENT = {"proof_scale": 1.0, "corner_spill": False, "review_note": "reviewed"}


def _reset(conn):
    conn.execute(
        "TRUNCATE inspection_late_measurements, ink_measurements, inspection_claim_items, "
        "inspection_claims, proof_items, page_proofs, balloon_copy, balloon_slots, "
        "press_editions, jobs RESTART IDENTITY CASCADE"
    )


def _stage(conn, pages=2, per_page=3, code="E1", reference="art.tiff"):
    for strip in controls():
        insert(conn, strip, duplicate_ok=True)
    conn.execute(
        "INSERT INTO press_editions(code,title,locale,page_count,source_reference,created_by) "
        "VALUES (%s,'test','zh-CN',%s,%s,'test')",
        (code, pages, reference),
    )
    for page in range(1, pages + 1):
        for slot in range(1, per_page + 1):
            balloon = conn.execute(
                "INSERT INTO balloon_slots(edition_id,page_no,panel_no,slot_no,"
                "width_mm,height_mm,inset_mm,shape) VALUES (1,%s,1,%s,32,18,1.5,'box') "
                "RETURNING id",
                (page, slot),
            ).fetchone()
            conn.execute(
                "INSERT INTO balloon_copy(balloon_id,copy_no,phrase,point_size,line_height,"
                "note,authored_by) VALUES (%s,1,'今晚的渡口又停运了吗？',%s,1.2,'draft','test')",
                (balloon["id"], 9 + slot),
            )


def _submit_and_score(pages):
    from domain.proof_scoring import grade
    for page in pages:
        with transaction() as conn:
            proof_requests.request_page(conn, 1, page, "operator")
    with transaction() as conn:
        for job in conn.execute(
            "SELECT id, payload FROM jobs WHERE kind='score_page_proof' AND status='queued'"
        ).fetchall():
            grade(conn, job["payload"]["proof_id"])
            conn.execute("UPDATE jobs SET status='succeeded' WHERE id=%s", (job["id"],))


def _measure(conn, item, who, width=10.0, height=4.0, **overrides):
    body = {**BASE_MEASUREMENT, "ink_width_mm": width, "ink_height_mm": height, **overrides}
    return press_inspection.measure(conn, item["proof_id"], item["balloon_id"], body, who)


def _expire(claim_id):
    with transaction() as conn:
        conn.execute(
            "UPDATE inspection_claims SET expires_at = now() - interval '1 second' WHERE id=%s",
            (claim_id,),
        )


@unittest.skipUnless(LIVE, "set DATABASE_URL and HEXIN_TEST_DB=1 to run against PostgreSQL")
class InspectionClaimLiveTest(unittest.TestCase):
    def setUp(self):
        with transaction() as conn:
            _reset(conn)
            _stage(conn)
        _submit_and_score((1, 2))

    def test_leaders_first_then_probability_then_disjoint(self):
        with transaction() as conn:
            candidates = inspection_claims._ordered_candidates(conn, 1)
        leaders = [c for c in candidates if c["selection"] == "page_leader"]
        self.assertEqual(sorted(c["page_no"] for c in leaders), [1, 2])
        self.assertEqual(
            [c["spill_probability"] for c in leaders],
            sorted((c["spill_probability"] for c in leaders), reverse=True),
        )
        with transaction() as conn:
            alice = inspection_claims.request_claim(conn, 1, "alice", 4)
            bob = inspection_claims.request_claim(conn, 1, "bob", 10)
        selections = [item["selection"] for item in alice["items"]]
        self.assertEqual(selections[:2], ["page_leader", "page_leader"])
        self.assertEqual(alice["granted_count"], 4)
        self.assertEqual(bob["granted_count"], 2)
        alice_keys = {(i["proof_id"], i["balloon_id"]) for i in alice["items"]}
        bob_keys = {(i["proof_id"], i["balloon_id"]) for i in bob["items"]}
        self.assertFalse(alice_keys & bob_keys)

    def test_concurrent_claims_never_overlap(self):
        results, errors = [], []

        def worker(name):
            try:
                with transaction() as conn:
                    results.append(inspection_claims.request_claim(conn, 1, name, 1))
            except Exception as exc:  # noqa: BLE001 - the point is to collect it
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"r{i}",)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        held = [(i["proof_id"], i["balloon_id"]) for r in results for i in r["items"] if i["active"]]
        self.assertEqual(len(held), len(set(held)))
        self.assertEqual(len(held), 6)
        for exc in errors:
            self.assertEqual(getattr(exc, "status", None), 409)

    def test_measurement_requires_your_own_hold(self):
        with transaction() as conn:
            alice = inspection_claims.request_claim(conn, 1, "alice", 1)
            inspection_claims.request_claim(conn, 1, "bob", 10)
        item = alice["items"][0]
        with self.assertRaises(Exception) as caught:
            with transaction() as conn:
                _measure(conn, item, "bob")
        self.assertEqual(getattr(caught.exception, "status", None), 409)

    def test_expiry_reopens_and_late_filing_stays_on_the_old_sheet(self):
        with transaction() as conn:
            alice = inspection_claims.request_claim(conn, 1, "alice", 2)
        item = alice["items"][0]
        _expire(alice["id"])
        with transaction() as conn:
            bob = inspection_claims.request_claim(conn, 1, "bob", 10)
        bob_keys = {(i["proof_id"], i["balloon_id"]) for i in bob["items"] if i["active"]}
        self.assertIn((item["proof_id"], item["balloon_id"]), bob_keys)

        with transaction() as conn:
            late = _measure(conn, item, "alice", width=99.0, height=99.0)
        self.assertEqual(late["recorded"], "late")
        self.assertFalse(late["applies_to_seal"])
        with transaction() as conn:
            live = conn.execute(
                "SELECT count(*) AS c FROM ink_measurements WHERE proof_id=%s AND balloon_id=%s",
                (item["proof_id"], item["balloon_id"]),
            ).fetchone()["c"]
            sheet = inspection_claims.detail(conn, alice["id"])
        self.assertEqual(live, 0)
        self.assertTrue(sheet["items"][0]["late"])

    def test_return_and_supersede_void_only_their_page(self):
        with transaction() as conn:
            alice = inspection_claims.request_claim(conn, 1, "alice", 10)
        page1_proof = next(i["proof_id"] for i in alice["items"] if i["page_no"] == 1)
        with transaction() as conn:
            proof_actions.return_page(conn, page1_proof, "retypeset", "alice")
        with transaction() as conn:
            rows = conn.execute(
                "SELECT page_no, active, state FROM inspection_claim_items WHERE claim_id=%s",
                (alice["id"],),
            ).fetchall()
        self.assertTrue(all(not r["active"] for r in rows if r["page_no"] == 1))
        self.assertTrue(all(r["active"] for r in rows if r["page_no"] == 2))

        _submit_and_score((1,))
        with transaction() as conn:
            carol = inspection_claims.request_claim(conn, 1, "carol", 10)
        page1_state = [i for i in carol["items"] if i["page_no"] == 1]
        self.assertTrue(page1_state)
        with transaction() as conn:
            copybook.append(
                conn, 1, page1_state[0]["balloon_id"],
                {"based_on": 1, "phrase": "渡口停运了？", "point_size": 9,
                 "line_height": 1.2, "note": "shorten"}, "operator",
            )
            after = conn.execute(
                "SELECT active FROM inspection_claim_items WHERE claim_id=%s", (carol["id"],)
            ).fetchall()
            page2 = conn.execute(
                "SELECT active FROM inspection_claim_items WHERE claim_id=%s AND page_no=2",
                (alice["id"],),
            ).fetchall()
        self.assertTrue(all(not r["active"] for r in after))
        self.assertTrue(all(r["active"] for r in page2))

    def test_seal_requires_every_balloon_measured_and_fitting(self):
        with transaction() as conn:
            alice = inspection_claims.request_claim(conn, 1, "alice", 10)
        proof_id = next(i["proof_id"] for i in alice["items"] if i["page_no"] == 1)
        items = [i for i in alice["items"] if i["proof_id"] == proof_id]
        with transaction() as conn:
            _measure(conn, items[0], "alice")
        with self.assertRaises(Exception) as caught:
            with transaction() as conn:
                proof_actions.seal_page(conn, proof_id, "seal", "alice")
        self.assertIn("missing", caught.exception.detail)

        with transaction() as conn:
            for item in items[1:]:
                _measure(conn, item, "alice")
            sealed = proof_actions.seal_page(conn, proof_id, "seal", "alice")
        self.assertEqual(sealed["state"], "sealed")


if __name__ == "__main__":
    unittest.main()
