"""
telebirr_adapter.py - Telebirr receipt adapter (stdlib only).

Flow: receipt link -> GET transactioninfo.ethiotelecom.et/receipt/{ID} (static
      HTML) -> table cells keyed on the ENGLISH half of the bilingual labels
      -> ReceiptFacts.

Design rules:
  * Fixed host, strict ID pattern, redirects refused, size-capped body.
  * Labels are Amharic/English ("የከፋይ ስም/Payer Name"); we key on the text
    after the last slash, case-insensitively.
  * A label that appears zero times OR more than once is a ParseError. Free-text
    cells (e.g. Customer Note) can't be used to smuggle in a second
    "Credited Party name" - ambiguity always means pending_review.
  * The invoice number on the page must equal the ID in the link.
  * Amount used for matching is "Settled Amount" (what the receiver gets),
    never "Total Paid Amount" (includes fees). We also check
    settled + fee + fee VAT == total when stamp duty and discount are zero.
  * Page text is "DD-MM-YYYY HH:MM:SS" Ethiopia local time (UTC+3).
  * Script/style content and HTML comments are ignored.
  * Money is Decimal. Only masked account suffixes (last 4) are kept.
"""

import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Callable, List

from receipt_common import (
    ETHIOPIA_TZ, AdapterError, BadLink, ParseError, ProviderUnavailable,
    ReceiptFacts,
)

HOST = "transactioninfo.ethiotelecom.et"
TIMEOUT = 30
MAX_BODY = 256 * 1024

RE_ID = re.compile(r"^[A-Z0-9]{8,14}$")
RE_MONEY = re.compile(r"^(\d[\d,]*(?:\.\d{1,2})?)\s*birr$", re.I)
RE_LAST4 = re.compile(r"(\d{4})$")


# ---- link handling -----------------------------------------------------------


def id_from_link(link: str) -> str:
    u = urllib.parse.urlsplit(link.strip())
    if u.scheme != "https" or (u.hostname or "").lower() != HOST:
        raise BadLink("not a Telebirr receipt link")
    if u.username or u.password or u.port not in (None, 443):
        raise BadLink("unexpected URL parts")
    parts = [p for p in u.path.split("/") if p]
    if len(parts) != 2 or parts[0] != "receipt" or not RE_ID.match(parts[1]):
        raise BadLink("unrecognized Telebirr link shape")
    return parts[1]


def page_url(txn_id: str) -> str:
    if not RE_ID.match(txn_id):
        raise BadLink("bad Telebirr id")
    return f"https://{HOST}/receipt/{urllib.parse.quote(txn_id, safe='')}"


# ---- fetching ----------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _default_open(req, timeout):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def fetch_html(txn_id: str, open_fn: Callable = _default_open) -> str:
    req = urllib.request.Request(page_url(txn_id), headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html",
    })
    try:
        with open_fn(req, TIMEOUT) as resp:
            if resp.status != 200:
                raise ProviderUnavailable(f"unexpected HTTP {resp.status}")
            body = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        raise ProviderUnavailable(f"HTTP {e.code}") from None
    except ProviderUnavailable:
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise ProviderUnavailable(type(e).__name__) from None
    if len(body) > MAX_BODY:
        raise ParseError("response too large")
    return body.decode("utf-8", errors="replace")


# ---- HTML -> rows of cell text ------------------------------------------------


def _clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


class _TableParser(HTMLParser):
    """Flattens every <tr>/<td> into rows of cleaned text. Tolerates the
    unclosed <td> and stray end tags seen on real receipts; ignores
    <script>/<style> and comments (comments never reach handle_data)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: List[List[str]] = []
        self._row = None
        self._cell = None
        self._skip = 0

    def _end_cell(self):
        if self._cell is not None:
            if self._row is None:
                self._row = []
                self.rows.append(self._row)
            self._row.append(_clean("".join(self._cell)))
            self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "tr":
            self._end_cell()
            self._row = []
            self.rows.append(self._row)
        elif tag in ("td", "th"):
            self._end_cell()
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("td", "th"):
            self._end_cell()
        elif tag == "tr":
            self._end_cell()
            self._row = None

    def handle_data(self, data):
        if not self._skip and self._cell is not None:
            self._cell.append(data)


def _rows(html: str) -> List[List[str]]:
    p = _TableParser()
    try:
        p.feed(html)
        p.close()
    except Exception:
        raise ParseError("unparseable HTML") from None
    p._end_cell()
    return p.rows


def _eng(label: str) -> str:
    return label.rsplit("/", 1)[-1].strip().casefold()


# ---- field extraction ---------------------------------------------------------


def _value(rows, label: str, required: bool = True):
    """Value cell next to the (exactly one) cell whose English label matches."""
    want = label.casefold()
    hits = [row[i + 1] for row in rows for i, c in enumerate(row)
            if _eng(c) == want and i + 1 < len(row)]
    if len(hits) > 1:
        raise ParseError(f"ambiguous label: {label}")
    if not hits:
        if required:
            raise ParseError(f"missing label: {label}")
        return None
    if required and not hits[0]:
        raise ParseError(f"empty value: {label}")
    return hits[0]


def _money(text: str, what: str) -> Decimal:
    m = RE_MONEY.match(text or "")
    if not m:
        raise ParseError(f"unexpected amount format: {what}")
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        raise ParseError(f"unparseable amount: {what}") from None


def _last4(text: str, what: str) -> str:
    m = RE_LAST4.search(text or "")
    if not m:
        raise ParseError(f"cannot read account suffix: {what}")
    return m.group(1)


def _invoice_triplet(rows):
    """The 'Invoice details' table: a header row with the three labels, then
    a value row in the same column order."""
    need = ("invoice no.", "payment date", "settled amount")
    found = []
    for idx, row in enumerate(rows):
        eng = [_eng(c) for c in row]
        if all(n in eng for n in need):
            found.append((idx, [eng.index(n) for n in need]))
    if len(found) != 1:
        raise ParseError("invoice table not found or ambiguous")
    idx, cols = found[0]
    if idx + 1 >= len(rows):
        raise ParseError("invoice value row missing")
    vals = rows[idx + 1]
    if len(vals) <= max(cols):
        raise ParseError("invoice value row too short")
    return vals[cols[0]], vals[cols[1]], vals[cols[2]]


def parse_telebirr_html(html: str, expected_id: str = None) -> ReceiptFacts:
    rows = _rows(html)
    if not rows:
        raise ParseError("no tables found")

    invoice, date_txt, settled_txt = _invoice_triplet(rows)
    if not RE_ID.match(invoice):
        raise ParseError("unexpected invoice number format")
    if expected_id is not None and invoice != expected_id:
        raise ParseError("invoice number does not match link")

    try:
        paid_at = datetime.strptime(date_txt, "%d-%m-%Y %H:%M:%S") \
            .replace(tzinfo=ETHIOPIA_TZ)
    except ValueError:
        raise ParseError("unparseable payment date") from None

    settled = _money(settled_txt, "Settled Amount")
    if settled <= 0:
        raise ParseError("non-positive amount")

    # Integrity check on the fee arithmetic (only when nothing else adjusts it).
    fee = _money(_value(rows, "Service fee"), "Service fee")
    fee_vat = _money(_value(rows, "Service fee VAT"), "Service fee VAT")
    total = _money(_value(rows, "Total Paid Amount"), "Total Paid Amount")
    stamp = _value(rows, "Stamp Duty", required=False)
    disc = _value(rows, "Discount Amount", required=False)
    plain = all(v is not None and _money(v, "adjustment") == 0
                for v in (stamp, disc))
    if plain and settled + fee + fee_vat != total:
        raise ParseError("amount arithmetic does not add up")

    return ReceiptFacts(
        provider="telebirr",
        txn_id=invoice,
        status=_value(rows, "transaction status").upper(),
        amount=settled,
        currency="ETB",
        paid_at=paid_at,
        receiver_name=_value(rows, "Credited Party name"),
        receiver_last4=_last4(_value(rows, "Credited party account no"),
                              "Credited party account no"),
        payer_name=_value(rows, "Payer Name"),
        payer_last4=_last4(_value(rows, "Payer telebirr no."),
                           "Payer telebirr no."),
    )


# ---- one-call convenience -----------------------------------------------------


def lookup(link: str, open_fn: Callable = _default_open) -> ReceiptFacts:
    txn_id = id_from_link(link)
    return parse_telebirr_html(fetch_html(txn_id, open_fn), expected_id=txn_id)
