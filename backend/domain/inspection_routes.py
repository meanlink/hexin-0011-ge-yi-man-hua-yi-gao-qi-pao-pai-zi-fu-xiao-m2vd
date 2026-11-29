"""Split inspection-claim API for two press reviewers working one edition."""
from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain import inspection_claims
from domain.briefs import InspectionClaimInput

router = APIRouter(tags=["Split inspection claims"])
reader = allow("admin")
reviewer = allow("admin")


@router.post("/editions/{edition_id}/inspection-claims")
def claim_sheet(edition_id: int, body: InspectionClaimInput, actor=Depends(reviewer)):
    with transaction() as conn:
        return inspection_claims.request_claim(
            conn, edition_id, actor["username"], body.count
        )


@router.get("/editions/{edition_id}/inspection-claims")
def claim_history(edition_id: int, claimed_by: str | None = Query(None, max_length=40),
                  _=Depends(reader)):
    with transaction() as conn:
        return inspection_claims.list_claims(conn, edition_id, claimed_by)


@router.get("/editions/{edition_id}/inspection-claims/current")
def my_current_claim(edition_id: int, actor=Depends(reviewer)):
    with transaction() as conn:
        return inspection_claims.current_claim(conn, edition_id, actor["username"])


@router.get("/inspection-claims/{claim_id}")
def claim_detail(claim_id: int, _=Depends(reader)):
    with transaction() as conn:
        return inspection_claims.detail(conn, claim_id)
