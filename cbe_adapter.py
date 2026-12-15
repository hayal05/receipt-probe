"""
cbe_adapter.py - CBE receipt adapter (stdlib only).

Flow: receipt link -> token -> GET mb.cbe.com.et transaction-detail JSON
      -> ReceiptFacts (normalized, provider-independent).

Design rules:
  * Only the fixed CBE API host is ever contacted; the token is validated
    against a strict pattern and URL-quoted. Redirects are refused.
  * Anything unexpected (HTTP 400/401/403/5xx, timeout, bad JSON, missing
    field) raises ProviderUnavailable or ParseError. The rules engine must
    map BOTH to `pending_review`, never to `rejected`.
  * Money is Decimal, never float.
  * Account numbers arrive masked; only the last 4 digits are kept.
  * The two client headers are read from config (env), not hard-coded,
    because CBE can change them when it updates the page.
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional

from receipt_common import (  # noqa: F401  (re-exported for callers/tests)
    ETHIOPIA_TZ, AdapterError, BadLink, ParseError, ProviderUnavailable,
    ReceiptFacts,
)

API_HOST = "mb.cbe.com.et"
API_PATH = "/api/v1/transactions/public/transaction-detail/"
LINK_HOST = "mbreciept.cbe.com.et"
TIMEOUT = 20
MAX_BODY = 64 * 1024

RE_TOKEN = re.compile(r"^v2-[A-Za-z0-9_-]{16,24}$")
RE_AMOUNT = re.compile(r"^\d{1,12}(\.\d{1,2})?$")
RE_LAST4 = re.compile(r"(\d{4})$")
RE_REF = re.compile(r"^FT[A-Z0-9]{8,14}$")


# ---- link handling -----------------------------------------------------------


def token_from_link(link: str) -> str:
    u = urllib.parse.urlsplit(link.strip())
    if u.scheme != "https" or (u.hostname or "").lower() != LINK_HOST:
        raise BadLink("not a CBE receipt link")
    if u.username or u.password or u.port not in (None, 443):
        raise BadLink("unexpected URL parts")
    token = u.path.strip("/")
    if not RE_TOKEN.match(token):
        raise BadLink("unrecognized CBE token")
    return token


def api_url(token: str) -> str:
    if not RE_TOKEN.match(token):
        raise BadLink("unrecognized CBE token")
    return f"https://{API_HOST}{API_PATH}{urllib.parse.quote(token, safe='')}"


# ---- fetching ----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _default_open(req, timeout):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def fetch_raw(token: str, app_id: str, app_version: str,
              open_fn: Callable = _default_open) -> dict:
    if not app_id or not app_version:
        raise ProviderUnavailable("CBE client headers not configured")
    req = urllib.request.Request(api_url(token), headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
        "X-App-ID": app_id,
        "X-App-Version": app_version,
    })
    try:
        with open_fn(req, TIMEOUT) as resp:
            if resp.status != 200:
                raise ProviderUnavailable(f"unexpected HTTP {resp.status}")
            body = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        # 400/401/403 usually mean the headers changed; 5xx is an outage.
        raise ProviderUnavailable(f"HTTP {e.code}") from None
    except ProviderUnavailable:
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise ProviderUnavailable(type(e).__name__) from None
    if len(body) > MAX_BODY:
        raise ParseError("response too large")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise ParseError("response is not JSON") from None
    if not isinstance(data, dict):
        raise ParseError("unexpected JSON shape")
    return data


# ---- parsing -----------------------------------------------------------------


def _req_str(data: dict, key: str) -> str:
    v = data.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ParseError(f"missing field: {key}")
    return v.strip()


def _last4(value: str, field: str) -> str:
    m = RE_LAST4.search(value)
    if not m:
        raise ParseError(f"cannot read account suffix: {field}")
    return m.group(1)


def _parse_time(data: dict) -> datetime:
    dts = data.get("dateTimes")
    if not isinstance(dts, list) or not dts or not isinstance(dts[0], str):
        raise ParseError("missing field: dateTimes")
    raw = dts[0].strip()
    if not raw.endswith("Z"):
        # We only verified the 'Z' (UTC) form. Anything else is unknown.
        raise ParseError("unexpected timestamp form")
    try:
        dt = datetime.strptime(raw[:-1], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise ParseError("unparseable timestamp") from None
    return dt.replace(tzinfo=timezone.utc).astimezone(ETHIOPIA_TZ)


def parse_cbe_json(data: dict) -> ReceiptFacts:
    txn_id = _req_str(data, "id").upper()
    if not RE_REF.match(txn_id):
        raise ParseError("unexpected reference format")

    raw_amt = _req_str(data, "amountCredited").replace(",", "")
    if not RE_AMOUNT.match(raw_amt):
        raise ParseError("unexpected amount format")
    try:
        amount = Decimal(raw_amt)
    except InvalidOperation:
        raise ParseError("unparseable amount") from None
    if amount <= 0:
        raise ParseError("non-positive amount")

    currency = _req_str(data, "creditCurrency").upper()

    return ReceiptFacts(
        provider="cbe",
        txn_id=txn_id,
        status=_req_str(data, "status").upper(),
        amount=amount,
        currency=currency,
        paid_at=_parse_time(data),
        receiver_name=_req_str(data, "creditAccountHolder"),
        receiver_last4=_last4(_req_str(data, "creditAccountNo"), "creditAccountNo"),
        payer_name=_req_str(data, "debitAccountHolder"),
        payer_last4=_last4(_req_str(data, "debitAccountNo"), "debitAccountNo"),
    )


# ---- one-call convenience ----------------------------------------------------


def lookup(link: str, app_id: Optional[str] = None,
           app_version: Optional[str] = None,
           open_fn: Callable = _default_open) -> ReceiptFacts:
    token = token_from_link(link)
    app_id = app_id or os.environ.get("CBE_APP_ID", "")
    app_version = app_version or os.environ.get("CBE_APP_VERSION", "")
    return parse_cbe_json(fetch_raw(token, app_id, app_version, open_fn))
