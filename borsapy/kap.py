# SPDX-License-Identifier: Apache-2.0
"""Read KAP company snapshots without inferring historical coverage from row dates."""

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from borsapy._providers.kap import get_kap_provider
from borsapy.exceptions import APIError, DataNotAvailableError, RateLimitError

_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_ZONE = ZoneInfo("Europe/Istanbul")
_ROOT = "https://www.kap.org.tr/tr"


def _number(text):
    text = text.strip()
    if not text:
        return None
    try:
        return str(Decimal(text.replace(".", "").replace(",", ".")))
    except InvalidOperation:
        raise ValueError("Invalid KAP number") from None


def _fact_value(element):
    try:
        number = Decimal(element["title"])
    except InvalidOperation:
        raise ValueError("Invalid KAP fact") from None
    if any(cls.startswith("negated") for cls in element.get("class", [])):
        number = -number
    return str(number)


class _Page:
    def __init__(self, html):
        self.data = "".join(json.loads(f'"{part}"') for part in _CHUNK.findall(html))
        self.records = {f"${m[1]}": m for m in re.finditer(r"([0-9a-f]+):T([0-9a-f]+),", self.data)}

    def text(self, ref):
        if not ref.startswith("$"):
            return ref
        match = self.records[ref]
        size = int(match[2], 16)
        raw = self.data[match.end() : match.end() + size].encode()[:size]
        if len(raw) != size:
            raise ValueError("Incomplete KAP text")
        return raw.decode()

    def field(self, name, prefix):
        start = self.data.index(f'"{name}":{prefix}') + len(name) + 3
        return json.JSONDecoder().raw_decode(self.data[start:])[0]

    def basic(self, item, fmt):
        if item.get("isBlocked"):
            raise DataNotAvailableError("KAP disclosure is blocked")
        key = int(item["disclosureIndex"])
        if key <= 0 or not item["title"]:
            raise ValueError("Invalid disclosure")
        symbols = {
            code.strip()
            for field in ("stockCode", "relatedStocks")
            for code in self.text(item.get(field) or "").split(",")
            if code.strip()
        }
        published = datetime.strptime(item["publishDate"], fmt).replace(tzinfo=_ZONE)
        return {
            "id": key,
            "title": self.text(item["title"]),
            "type": item["disclosureClass"],
            "disclosure_type": item.get("disclosureType"),
            "published_at": published.isoformat(),
            "symbols": sorted(symbols),
            "summary": self.text(item.get("summary") or ""),
            "change": item.get("isChanged"),
            "attachment_count": item["attachmentCount"],
            "url": f"{_ROOT}/Bildirim/{key}",
        }


def parse_company(html: str) -> list[dict]:
    """Parse original Turkish results HTML. An empty shell cannot establish zero filings."""
    try:
        page = _Page(html)
        data = page.field("data", '[{"disclosureBasic":')
        return [page.basic(row["disclosureBasic"], "%d.%m.%Y %H:%M:%S") for row in data]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataNotAvailableError("Incomplete KAP company results") from None


def parse_disclosure(html: str, disclosure_id: int) -> dict:
    """Parse Turkish body blocks and attachment links, preserving raw correction metadata."""
    try:
        page = _Page(html)
        disclosure = page.field("disclosure", '{"disclosureBasic":')
        item = page.basic(disclosure["disclosureBasic"], "%Y.%m.%d %H:%M:%S")
        if item["id"] != disclosure_id:
            raise ValueError("Wrong ID")
        item["related_id"] = disclosure["disclosureDetail"].get("relatedDisclosureIndex")
        item["year"] = disclosure["disclosureBasic"].get("year")
        item["quarter"] = disclosure["disclosureBasic"].get("donem")
        blocks = []
        for ref in page.field("disclosureBody", "["):
            soup = BeautifulSoup(page.text(ref), "html.parser")
            for hidden in soup.select(
                '.content-en, [style*="display: none"], [style*="display:none"]'
            ):
                hidden.decompose()
            pending = None
            for row in soup.find_all("tr"):
                # Context order matters. A missing current value must never pick up last year.
                if "data-input-row" in row.get("class", []):
                    field = row.select_one(".taxonomy-field-name")
                    cells = row.select("td.taxonomy-context-value")
                    value = cells[0].select_one("[title]") if cells else None
                    previous = cells[1].select_one("[title]") if len(cells) > 1 else None
                    role = next(cls for cls in row["class"] if "-row-" in cls).split("-row-")[0]
                    label = field.get_text(strip=True).split("|")[0] if field else None
                    if field and value:
                        blocks.append(
                            {
                                "type": "fact",
                                "role": role,
                                "label": label,
                                "value": _fact_value(value),
                                "previous": _fact_value(previous) if previous else None,
                            }
                        )
                        pending = None
                    elif field:
                        # Typed-dimension facts keep their values in the following new-type-row.
                        pending = (role, label)
                    else:
                        pending = None
                    continue
                if row.find_parent("tr", class_="data-input-row"):
                    continue
                if pending and "new-type-row" in row.get("class", []):
                    values = [
                        _number(cell.get_text()) for cell in row.select("td.taxonomy-context-value")
                    ]
                    if values and values[0] is not None:
                        blocks.append(
                            {
                                "type": "fact",
                                "role": pending[0],
                                "label": pending[1],
                                "value": values[0],
                                "previous": values[1] if len(values) > 1 else None,
                            }
                        )
                    pending = None
                    continue
                pending = None
                cells = [
                    cell.get_text(" ", strip=True)
                    for cell in row.find_all(["td", "th"], recursive=False)
                ]
                if cells and any(cells) and not row.find("tr"):
                    blocks.append(
                        {"type": "row", "label": cells[0], "value": " | ".join(cells[1:])}
                    )
            if text := soup.get_text(" ", strip=True):
                blocks.append({"type": "text", "value": text})
        if not blocks:
            raise ValueError("Empty body")
        attachments = []
        if item["attachment_count"]:
            for att in page.field("attachments", "[{"):
                oid = att["objId"]
                if not re.fullmatch("[a-zA-Z0-9-]+", oid):
                    raise ValueError("Invalid attachment")
                attachments.append(
                    {"name": att["fileName"], "url": f"{_ROOT}/api/file/download/{oid}"}
                )
            if len(attachments) != item["attachment_count"]:
                raise ValueError("Incomplete attachments")
        return dict(item, content=blocks, attachments=attachments)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataNotAvailableError("Incomplete or mismatched KAP disclosure") from None


def _fetch(url):
    try:
        response = get_kap_provider()._client.get(url, timeout=15)
    except Exception:
        raise APIError("KAP request failed") from None
    if response.status_code == 429:
        raise RateLimitError("KAP rate limit reached")
    if response.status_code != 200:
        raise APIError("KAP request failed", response.status_code)
    return response.text


def kap_disclosure(disclosure_id: int) -> dict:
    if not isinstance(disclosure_id, int) or disclosure_id <= 0:
        raise ValueError("Expected a positive KAP ID")
    return parse_disclosure(_fetch(f"{_ROOT}/Bildirim/{disclosure_id}"), disclosure_id)


def kap_attachments(disclosure_id: int) -> list[dict]:
    return kap_disclosure(disclosure_id)["attachments"]


def kap_disclosures(symbols, start=None, end=None, types=None, cursor=None, limit=100):
    """Filter available company pages. Cursor is an exclusive ID, not a historical backfill."""
    if not symbols or isinstance(symbols, str):
        raise ValueError("KAP requires a list of company symbols")
    if not 1 <= limit <= 100 or (cursor is not None and cursor <= 0):
        raise ValueError("Invalid limit or cursor")
    first = date.fromisoformat(start) if start else date.min
    last = date.fromisoformat(end) if end else date.max
    if first > last:
        raise ValueError("Invalid date range")
    provider = get_kap_provider()
    items = {}
    for symbol in dict.fromkeys(symbols):
        oid = provider.get_member_oid(symbol)
        if not oid:
            raise DataNotAvailableError("Missing KAP member")
        for row in parse_company(_fetch(f"{provider.DISCLOSURE_URL}?member={oid}")):
            key = row["id"]
            if cursor is not None and key >= cursor:
                continue
            if types and row["type"] not in types:
                continue
            if first <= date.fromisoformat(row["published_at"][:10]) <= last:
                if key in items and items[key] != row:
                    raise DataNotAvailableError("Inconsistent KAP revisions")
                items[key] = row
    keys = sorted(items, reverse=True)
    return {
        "items": [items[k] for k in keys[:limit]],
        "next_cursor": keys[limit - 1] if len(keys) > limit else None,
        "coverage": "company_snapshot",
    }
