from __future__ import annotations

from fastapi import APIRouter, HTTPException

from config.account_config import account_recipient


router = APIRouter(prefix="/api/v1/recipients", tags=["Recipients"])


# ---- the one recipient (= the verified account holder) ---------------
# There is no recipients.json: the care recipient IS the account (see
# config.account_config.account_recipient). These endpoints keep the
# same shape the wizard already consumes — a single-element list. Nobody is
# enrolled or recognised (2.0): falls and stillness are watched for everyone.
@router.get("")
def list_recipients():
    r = account_recipient()
    return [dict(r)] if r is not None else []


@router.post("")
def create_recipient():
    """Confirm the verified account holder as this device's care recipient
    (idempotent). Identity comes from account.json — no body needed, no
    separate recipient record is written."""
    r = account_recipient()
    if r is None:
        raise HTTPException(400, "verify the account first — no care recipient yet")
    return {"status": "ready", "recipient_id": r["recipient_id"], "full_name": r["full_name"]}
