"""Allocate and settle split inspection claims for an edition.

Two press reviewers often start measuring the same page at the same time.  A
reviewer asks for a number of balloons; the allocator hands out a claim sheet
that nobody else can take while it is live.  Allocation is serialised on the
edition row and the live-hold unique index is the hard backstop, so
simultaneous requests can never be handed the same balloon.

Allocation order follows the press-review model:

1. A page whose current print has no live hold anywhere and no measurement at
   all is "virgin".  From each virgin page pick the single balloon with the
   highest spill probability.
2. Hand those page leaders out first, in descending probability.
3. Fill the remainder strictly by descending probability.

The model only ranks where to look; sealing still needs a physical
measurement for every balloon on the page.
"""
from core.config import INSPECTION_CLAIM_SECONDS
from core.errors import DomainError
from domain import claim_ledger
from domain.editions import draft
from domain.press_inspection import verdict

SELECTION_PAGE_LEADER = "page_leader"
SELECTION_PROBABILITY_FILL = "probability_fill"

# The current print of every page, with the per-page facts allocation needs.
_CANDIDATES = """
WITH latest AS (
    SELECT p.* FROM page_proofs p
    WHERE p.edition_id = %s AND p.state = 'scored'
      AND p.proof_no = (
          SELECT max(q.proof_no) FROM page_proofs q
          WHERE q.edition_id = p.edition_id AND q.page_no = p.page_no
      )
)
SELECT l.id AS proof_id, l.page_no, i.balloon_id, i.spill_probability,
    b.panel_no, b.slot_no,
    EXISTS (
        SELECT 1 FROM ink_measurements m WHERE m.proof_id = l.id
    ) AS page_measured,
    EXISTS (
        SELECT 1 FROM inspection_claim_items ci
        WHERE ci.proof_id = l.id AND ci.active
    ) AS page_claimed
FROM latest l
JOIN proof_items i ON i.proof_id = l.id
JOIN balloon_slots b ON b.id = i.balloon_id
WHERE NOT EXISTS (
        SELECT 1 FROM ink_measurements m
        WHERE m.proof_id = i.proof_id AND m.balloon_id = i.balloon_id
    )
  AND NOT EXISTS (
        SELECT 1 FROM inspection_claim_items ci
        WHERE ci.proof_id = i.proof_id AND ci.balloon_id = i.balloon_id AND ci.active
    )
ORDER BY i.spill_probability DESC NULLS LAST, l.page_no, b.panel_no, b.slot_no, i.balloon_id
"""


def _ordered_candidates(conn, edition_id):
    rows = conn.execute(_CANDIDATES, (edition_id,)).fetchall()
    leaders, filled, virgin_pages = [], [], set()
    for row in rows:
        virgin = not row["page_measured"] and not row["page_claimed"]
        if virgin and row["proof_id"] not in virgin_pages:
            # Rows arrive probability-first, so the first available balloon of
            # a virgin page is exactly that page's highest-risk balloon.
            virgin_pages.add(row["proof_id"])
            leaders.append({**row, "selection": SELECTION_PAGE_LEADER})
        else:
            filled.append({**row, "selection": SELECTION_PROBABILITY_FILL})
    return leaders + filled


def request_claim(conn, edition_id, claimant, requested_count):
    """Hand ``requested_count`` unclaimed, unmeasured balloons to ``claimant``."""
    draft(conn, edition_id)  # locks the edition: one allocator at a time
    claim_ledger.expire_due(conn, edition_id)
    candidates = _ordered_candidates(conn, edition_id)
    if not candidates:
        raise DomainError(409, "no unclaimed, unmeasured balloons remain on this edition")
    granted = candidates[:requested_count]

    claim = conn.execute(
        """
        INSERT INTO inspection_claims (edition_id, claimed_by, requested_count, expires_at)
        VALUES (%s, %s, %s, now() + make_interval(secs => %s))
        RETURNING id
        """,
        (edition_id, claimant, requested_count, INSPECTION_CLAIM_SECONDS),
    ).fetchone()
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO inspection_claim_items
                (claim_id, proof_id, balloon_id, page_no, spill_probability, selection)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [
                (claim["id"], row["proof_id"], row["balloon_id"], row["page_no"],
                 row["spill_probability"], row["selection"])
                for row in granted
            ],
        )
    return detail(conn, claim["id"])


def _presented_item(item):
    late = None
    if item["late"] and item["late_ink_width_mm"] is not None:
        late = {
            "ink_width_mm": item["late_ink_width_mm"],
            "ink_height_mm": item["late_ink_height_mm"],
            "proof_scale": item["late_proof_scale"],
            "corner_spill": item["late_corner_spill"],
            "review_note": item["late_review_note"],
            "measured_by": item["late_measured_by"],
            "measured_at": item["late_measured_at"],
        }
    measured = item["measured_at"] is not None
    return {
        **{field: item[field] for field in (
            "claim_id", "proof_id", "balloon_id", "page_no", "panel_no", "slot_no",
            "shape", "width_mm", "height_mm", "inset_mm", "spill_probability",
            "selection", "state", "active", "late", "measured_at", "measured_by",
        )},
        "measurement": {
            "ink_width_mm": item["ink_width_mm"],
            "ink_height_mm": item["ink_height_mm"],
            "proof_scale": item["proof_scale"],
            "corner_spill": item["corner_spill"],
            "review_note": item["review_note"],
            "verdict": verdict(item) if measured else {"outcome": "not_measured"},
        } if measured else None,
        "late_measurement": late,
    }


def detail(conn, claim_id):
    claim = claim_ledger.claim(conn, claim_id)
    items = claim_ledger.items(conn, claim_id)
    return {
        **claim,
        "granted_count": len(items),
        "measured_count": sum(1 for item in items if item["state"] == "measured"),
        "outstanding_count": sum(1 for item in items if item["active"]),
        "items": [_presented_item(item) for item in items],
    }


def list_claims(conn, edition_id, claimed_by=None):
    claim_ledger.expire_due(conn, edition_id)
    query = "SELECT id FROM inspection_claims WHERE edition_id = %s"
    params = [edition_id]
    if claimed_by is not None:
        query += " AND claimed_by = %s"
        params.append(claimed_by)
    query += " ORDER BY id DESC LIMIT 100"
    return [detail(conn, row["id"]) for row in conn.execute(query, params).fetchall()]


def current_claim(conn, edition_id, claimed_by):
    claim_ledger.expire_due(conn, edition_id)
    row = conn.execute(
        """
        SELECT id FROM inspection_claims
        WHERE edition_id = %s AND claimed_by = %s AND status = 'open'
        ORDER BY id DESC LIMIT 1
        """,
        (edition_id, claimed_by),
    ).fetchone()
    if row is None:
        raise DomainError(404, "you have no open inspection claim on this edition")
    return detail(conn, row["id"])
