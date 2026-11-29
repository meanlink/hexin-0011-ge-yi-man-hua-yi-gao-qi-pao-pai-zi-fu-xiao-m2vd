"""Proof close-out separates returned prints from sealed handoff candidates."""
from core.errors import DomainError

from domain import claim_ledger
from domain.editions import draft
from domain.press_inspection import read_with_verdicts
from domain.proof_reads import proof
from domain.briefs import ProofState


def _close(conn, proof_id, next_state, note, username):
    return conn.execute(
        """
        UPDATE page_proofs SET state = %s, close_note = %s, closed_by = %s
        WHERE id = %s RETURNING *
        """,
        (next_state, note, username, proof_id),
    ).fetchone()


def return_page(conn, proof_id, note, username):
    current = proof(conn, proof_id)
    draft(conn, current["edition_id"])
    if proof(conn, proof_id)["state"] not in {ProofState.QUEUED, ProofState.SCORED}:
        raise DomainError(409, "only an open proof can be returned")
    result = _close(conn, proof_id, ProofState.RETURNED, note, username)
    claim_ledger.void_page(conn, current["edition_id"], current["page_no"])
    return result


def seal_page(conn, proof_id, note, username):
    current = proof(conn, proof_id)
    draft(conn, current["edition_id"])
    claim_ledger.expire_due(conn, current["edition_id"])
    reviewed = read_with_verdicts(conn, proof_id)
    if reviewed["state"] != ProofState.SCORED:
        raise DomainError(409, "seal requires the current scored page proof")
    missing = [f'{item["panel_no"]}.{item["slot_no"]}'
               for item in reviewed["items"] if item["verdict"]["outcome"] == "not_measured"]
    if missing:
        raise DomainError(
            409, f'every balloon must be measured before sealing; missing at slots {", ".join(missing)}'
        )
    rework = [f'{item["panel_no"]}.{item["slot_no"]}'
              for item in reviewed["items"] if item["verdict"]["outcome"] != "fit"]
    if rework:
        raise DomainError(409, f'physical proof still blocked at slots {", ".join(rework)}')
    claim_ledger.void_proof(conn, proof_id)
    return _close(conn, proof_id, ProofState.SEALED, note, username)
