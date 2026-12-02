"""Paired spoke-cap trial endpoints: design, ledger, gate, orders and merge."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.security import current_user, require
from src.schemas.trials import (
    CorrectionsInput,
    OrderIssueInput,
    ReviewResolveInput,
    SyncInput,
    SwitchEventInput,
    TrialCreate,
    WorkRecordsInput,
)
from src.services import trials as trial_service

router = APIRouter(prefix="/trials", tags=["Spoke-cap paired trial"])


@router.post("", status_code=201)
def create_trial(
    data: TrialCreate,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trial-create:{user['id']}", 20):
        raise Problem(429, "trial_limited", "Trial creation quota reached.")
    return trial_service.create_trial(data, user["id"])


@router.get("")
def list_trials(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return trial_service.list_trials(limit, offset)


@router.get("/{trial_id}")
def get_trial(trial_id: UUID, _user=Depends(current_user)):
    return trial_service.get_detail(trial_id)


@router.post("/{trial_id}/work-records")
def add_work_records(
    trial_id: UUID,
    data: WorkRecordsInput,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trial-ledger:{user['id']}", 60):
        raise Problem(429, "trial_limited", "Ledger update quota reached.")
    return trial_service.add_work_records(trial_id, data, user["id"])


@router.post("/{trial_id}/corrections")
def add_corrections(
    trial_id: UUID,
    data: CorrectionsInput,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trial-ledger:{user['id']}", 60):
        raise Problem(429, "trial_limited", "Ledger update quota reached.")
    return trial_service.add_corrections(trial_id, data, user["id"])


@router.post("/{trial_id}/switches")
def add_switches(
    trial_id: UUID,
    data: SwitchEventInput,
    user=Depends(require(Role.ANALYST)),
):
    return trial_service.add_switches(trial_id, data, user["id"])


@router.post("/{trial_id}/orders")
def issue_orders(
    trial_id: UUID,
    data: OrderIssueInput,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trial-orders:{user['id']}", 120):
        raise Problem(429, "trial_limited", "Order issuance quota reached.")
    return trial_service.issue_orders(trial_id, data, user["id"])


@router.post("/{trial_id}/orders/{order_no}/claim")
def claim_order(
    trial_id: UUID,
    order_no: str,
    user=Depends(require(Role.ANALYST)),
):
    return trial_service.claim_order(trial_id, order_no, user["id"])


@router.post("/{trial_id}/sync")
def sync_offline_starts(
    trial_id: UUID,
    data: SyncInput,
    user=Depends(require(Role.ANALYST)),
):
    return trial_service.sync_starts(trial_id, data, user["id"])


@router.get("/{trial_id}/review-items")
def review_items(trial_id: UUID, _user=Depends(current_user)):
    detail = trial_service.get_detail(trial_id)
    return {"trial_id": str(trial_id), "items": detail["review_items"]}


@router.post("/{trial_id}/review-items/{order_no}/resolve")
def resolve_review(
    trial_id: UUID,
    order_no: str,
    data: ReviewResolveInput,
    user=Depends(require(Role.REVIEWER)),
):
    return trial_service.resolve_review(trial_id, order_no, data, user["id"])
