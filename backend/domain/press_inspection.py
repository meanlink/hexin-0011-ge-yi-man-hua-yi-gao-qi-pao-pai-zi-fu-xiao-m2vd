"""Translate measured ink into an authoritative print-fit verdict."""
from core.errors import DomainError

from domain import claim_ledger
from domain.editions import draft
from domain.proof_reads import proof, proof_items
from domain.typography import interior_mm
from domain.briefs import ProofState

MEASUREMENT_MARGIN_MM = 0.05


def verdict(item):
    if item["proof_scale"] is None:
        return {"outcome": "not_measured"}
    width, height = interior_mm(item)
    actual_width = item["ink_width_mm"] / item["proof_scale"]
    actual_height = item["ink_height_mm"] / item["proof_scale"]
    reasons = []
    if item["corner_spill"]:
        reasons.append("corner_spill")
    if actual_width > width + MEASUREMENT_MARGIN_MM:
        reasons.append("width_spill")
    if actual_height > height + MEASUREMENT_MARGIN_MM:
        reasons.append("height_spill")
    return {
        "outcome": "spill" if reasons else "fit",
        "reasons": reasons,
        "normalized_ink_mm": [round(actual_width, 3), round(actual_height, 3)],
        "print_interior_mm": [round(width, 3), round(height, 3)],
    }


def _existing_measurement(conn, proof_id, balloon_id):
    return conn.execute(
        "SELECT inspection_claim_id FROM ink_measurements "
        "WHERE proof_id = %s AND balloon_id = %s",
        (proof_id, balloon_id),
    ).fetchone()


def _record_late(conn, proof_id, balloon_id, item, request, username, origin):
    """Keep a post-deadline measurement on the sheet it was promised for.

    It is persisted in ``inspection_late_measurements`` only; the live
    ``ink_measurements`` row stays untouched so a late reading can never be
    mistaken for the current print's verdict or unblock a seal.
    """
    claim_ledger.record_late(
        conn, origin["claim_id"], proof_id, balloon_id, request, username
    )
    return {
        "recorded": "late",
        "late": True,
        "applies_to_seal": False,
        "claim_id": origin["claim_id"],
        "claim_status": origin["claim_status"],
        "balloon_id": balloon_id,
        "measurement": request,
        "measured_by": username,
        "verdict": verdict({**item, **request}),
    }


def _claims_in_use(conn, edition_id):
    """Once anyone claims on an edition, every reading follows the sheets."""
    return not conn.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM inspection_claims WHERE edition_id = %s) AS direct",
        (edition_id,),
    ).fetchone()["direct"]


def _measure(conn, proof_id, balloon_id, request, username, claim_id=None):
    if _existing_measurement(conn, proof_id, balloon_id) is not None:
        raise DomainError(409, "measurement already recorded; return proof for a fresh print")
    return conn.execute(
        """
        INSERT INTO ink_measurements (proof_id, balloon_id, ink_width_mm, ink_height_mm,
            proof_scale, corner_spill, review_note, measured_by, inspection_claim_id)
        VALUES (%(proof_id)s, %(balloon_id)s, %(ink_width_mm)s, %(ink_height_mm)s,
            %(proof_scale)s, %(corner_spill)s, %(review_note)s, %(username)s, %(claim_id)s)
        RETURNING *
        """,
        {**request, "proof_id": proof_id, "balloon_id": balloon_id,
         "username": username, "claim_id": claim_id},
    ).fetchone()


def measure(conn, proof_id, balloon_id, request, username):
    initial = proof(conn, proof_id)
    draft(conn, initial["edition_id"])
    claim_ledger.expire_due(conn, initial["edition_id"])
    record = proof(conn, proof_id)
    items = {item["balloon_id"]: item for item in proof_items(conn, proof_id)}
    if balloon_id not in items:
        raise DomainError(404, "balloon is outside the proof snapshot")

    hold = claim_ledger.live_item(conn, proof_id, balloon_id)
    mine = claim_ledger.newest_item_for(conn, proof_id, balloon_id, username)

    # A reviewer whose sheet lapsed may still file the reading.  It is pinned
    # to that lapsed sheet and never counts toward the live print's seal, even
    # if the print has since been returned or someone re-claimed the balloon.
    if mine is not None and mine["claim_status"] == "expired" and mine["state"] == "expired":
        return _record_late(conn, proof_id, balloon_id, items[balloon_id],
                            request, username, mine)

    if record["state"] != ProofState.SCORED:
        raise DomainError(409, "measurements require an active scored proof")

    if hold is not None and hold["claimed_by"] == username:
        measurement = _measure(conn, proof_id, balloon_id, request, username,
                               hold["claim_id"])
        claim_ledger.mark_measured(conn, hold["claim_id"], proof_id, balloon_id)
        claim_ledger.settle(conn, hold["claim_id"])
        return {
            "recorded": "measured",
            "late": False,
            "applies_to_seal": True,
            "claim_id": hold["claim_id"],
            **measurement,
            "verdict": verdict({**items[balloon_id], **measurement}),
        }

    if hold is not None:
        raise DomainError(409, f'balloon is currently claimed by {hold["claimed_by"]}')

    # Before an edition starts splitting work, one reviewer may still measure
    # directly.  Once a sheet exists, a reading must come from a live claim and
    # its claimant, so two reviewers can never both settle the same print.
    if _claims_in_use(conn, initial["edition_id"]):
        raise DomainError(409, "measurement requires a live inspection claim for this balloon")
    measurement = _measure(conn, proof_id, balloon_id, request, username)
    return {
        "recorded": "measured",
        "late": False,
        "applies_to_seal": True,
        "claim_id": None,
        **measurement,
        "verdict": verdict({**items[balloon_id], **measurement}),
    }


def read_with_verdicts(conn, proof_id):
    record = proof(conn, proof_id)
    items = proof_items(conn, proof_id)
    return {
        **record,
        "items": [{**item, "verdict": verdict(item)} for item in items],
    }
