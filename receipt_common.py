"""
receipt_common.py - types and errors shared by every provider adapter.

Rules-engine contract:
  BadLink              -> ask the user to resend a valid link (no provider call made)
  ProviderUnavailable  -> pending_review  (never auto-reject)
  ParseError           -> pending_review  (never auto-reject)
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

ETHIOPIA_TZ = timezone(timedelta(hours=3), "EAT")


class AdapterError(Exception):
    """Base class."""


class BadLink(AdapterError):
    """Link/token is malformed: safe to reject without calling the provider."""


class ProviderUnavailable(AdapterError):
    """Network/HTTP problem, or the provider changed its contract."""


class ParseError(AdapterError):
    """Response did not look as expected."""


@dataclass(frozen=True)
class ReceiptFacts:
    provider: str               # "cbe" | "telebirr"
    txn_id: str                 # dedupe key; unique per (provider, txn_id)
    status: str                 # normalized upper-case, e.g. COMPLETED
    amount: Decimal             # amount the receiver gets (not incl. fees)
    currency: str
    paid_at: datetime           # timezone-aware, Ethiopia time
    receiver_name: str
    receiver_last4: str
    payer_name: str             # audit only
    payer_last4: str            # audit only

    @property
    def completed(self) -> bool:
        return self.status == "COMPLETED"
