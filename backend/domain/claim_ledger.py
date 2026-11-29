"""Persistence helpers for split inspection claims.

The item table keeps one row per allocated balloon.  ``active`` marks the live
hold; the row itself is never deleted, so a settled or expired claim still
shows what it originally held and what was measured under it.
"""
from core.errors import DomainError

CLAIM_FIELDS = "id, edition_id, claimed_by, requested_count, status, expires_at, created_at, closed_at"


def claim(conn, claim_id):
    row = conn.execute(
        f"SELECT {CLAIM_FIELDS} FROM inspection_claims WHERE id = %s", (claim_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "inspection claim does not exist")
    return row


def items(conn, claim_id):
    """All items of a claim with their live and late measurement, if any."""
    return conn.execute(
        """
        SELECT i.claim_id, i.proof_id, i.balloon_id, i.page_no, i.spill_probability,
            i.selection, i.state, i.active, i.late, i.measured_at,
            b.panel_no, b.slot_no, b.shape, b.width_mm, b.height_mm, b.inset_mm,
            m.ink_width_mm, m.ink_height_mm, m.proof_scale, m.corner_spill,
            m.measured_by, m.review_note,
            late.late_ink_width_mm, late.late_ink_height_mm, late.late_proof_scale,
            late.late_corner_spill, late.late_review_note, late.late_measured_by,
            late.late_measured_at
        FROM inspection_claim_items i
        JOIN balloon_slots b ON b.id = i.balloon_id
        LEFT JOIN ink_measurements m
            ON (m.proof_id, m.balloon_id) = (i.proof_id, i.balloon_id)
        LEFT JOIN inspection_late_measurements late
            ON (late.claim_id, late.proof_id, late.balloon_id)
             = (i.claim_id, i.proof_id, i.balloon_id)
        WHERE i.claim_id = %s
        ORDER BY CASE i.selection WHEN 'page_leader' THEN 0 ELSE 1 END,
            i.spill_probability DESC NULLS LAST,
            i.page_no, b.panel_no, b.slot_no, i.balloon_id
        """,
        (claim_id,),
    ).fetchall()


def expire_due(conn, edition_id=None):
    """Close open claims whose deadline passed; free their unmeasured holds."""
    clause = "AND edition_id = %s" if edition_id is not None else ""
    params = () if edition_id is None else (edition_id,)
    ids = [
        row["id"] for row in conn.execute(
            f"""
            UPDATE inspection_claims SET status = 'expired', closed_at = now()
            WHERE status = 'open' AND expires_at <= now() {clause}
            RETURNING id
            """,
            params,
        ).fetchall()
    ]
    if ids:
        conn.execute(
            """
            UPDATE inspection_claim_items SET state = 'expired', active = false
            WHERE claim_id = ANY(%s) AND state = 'claimed'
            """,
            (ids,),
        )
    return ids


def settle(conn, claim_id):
    """Deliver a fully resolved claim so it no longer counts as open."""
    conn.execute(
        """
        UPDATE inspection_claims SET status = 'delivered', closed_at = now()
        WHERE id = %s AND status = 'open' AND NOT EXISTS (
            SELECT 1 FROM inspection_claim_items WHERE claim_id = %s AND active
        )
        """,
        (claim_id, claim_id),
    )
    return claim(conn, claim_id)


def _void(conn, where, params):
    rows = conn.execute(
        f"""
        UPDATE inspection_claim_items SET state = 'voided', active = false
        WHERE active AND {where}
        RETURNING claim_id
        """,
        params,
    ).fetchall()
    for claim_id in sorted({row["claim_id"] for row in rows}):
        conn.execute(
            """
            UPDATE inspection_claims SET status = 'voided', closed_at = now()
            WHERE id = %s AND status = 'open' AND NOT EXISTS (
                SELECT 1 FROM inspection_claim_items WHERE claim_id = %s AND active
            )
            """,
            (claim_id, claim_id),
        )


def void_page(conn, edition_id, page_no):
    """A returned or superseded print voids only that page's live holds."""
    _void(
        conn,
        """page_no = %s AND claim_id IN (
            SELECT id FROM inspection_claims WHERE edition_id = %s
        )""",
        (page_no, edition_id),
    )


def void_proof(conn, proof_id):
    _void(conn, "proof_id = %s", (proof_id,))


def live_item(conn, proof_id, balloon_id):
    """The live hold (any reviewer) on this balloon, or None."""
    return conn.execute(
        """
        SELECT i.*, c.claimed_by, c.expires_at
        FROM inspection_claim_items i
        JOIN inspection_claims c ON c.id = i.claim_id
        WHERE i.proof_id = %s AND i.balloon_id = %s AND i.active
        """,
        (proof_id, balloon_id),
    ).fetchone()


def my_live_item(conn, proof_id, balloon_id, claimant):
    row = live_item(conn, proof_id, balloon_id)
    return row if row is not None and row["claimed_by"] == claimant else None


def mark_measured(conn, claim_id, proof_id, balloon_id):
    row = conn.execute(
        """
        UPDATE inspection_claim_items SET state = 'measured', active = false,
            measured_at = now()
        WHERE claim_id = %s AND proof_id = %s AND balloon_id = %s AND active
        RETURNING *
        """,
        (claim_id, proof_id, balloon_id),
    ).fetchone()
    if row is None:
        raise DomainError(409, "the claim no longer holds this balloon")
    return row


def record_late(conn, claim_id, proof_id, balloon_id, measurement, username):
    """Keep a measurement that arrived after the claim lapsed on its origin sheet."""
    row = conn.execute(
        """
        INSERT INTO inspection_late_measurements (claim_id, proof_id, balloon_id,
            late_ink_width_mm, late_ink_height_mm, late_proof_scale,
            late_corner_spill, late_review_note, late_measured_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (claim_id, proof_id, balloon_id) DO NOTHING
        RETURNING claim_id
        """,
        (claim_id, proof_id, balloon_id, measurement["ink_width_mm"],
         measurement["ink_height_mm"], measurement["proof_scale"],
         measurement["corner_spill"], measurement["review_note"], username),
    ).fetchone()
    if row is None:
        raise DomainError(409, "this balloon already has a late measurement on that sheet")
    conn.execute(
        """
        UPDATE inspection_claim_items SET late = true
        WHERE claim_id = %s AND proof_id = %s AND balloon_id = %s
        """,
        (claim_id, proof_id, balloon_id),
    )


def newest_item_for(conn, proof_id, balloon_id, claimant=None):
    """Latest claim item covering a balloon, for late-arrival attribution."""
    clause = "AND c.claimed_by = %s" if claimant is not None else ""
    params = (proof_id, balloon_id) if claimant is None else (proof_id, balloon_id, claimant)
    return conn.execute(
        f"""
        SELECT i.*, c.claimed_by, c.status AS claim_status, c.expires_at
        FROM inspection_claim_items i
        JOIN inspection_claims c ON c.id = i.claim_id
        WHERE i.proof_id = %s AND i.balloon_id = %s {clause}
        ORDER BY i.claim_id DESC LIMIT 1
        """,
        params,
    ).fetchone()
