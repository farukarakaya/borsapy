# SPDX-License-Identifier: Apache-2.0
"""Read KAP company snapshots, historical searches, subjects and specialized reports."""

import json
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from borsapy._providers.kap import get_kap_provider
from borsapy.exceptions import APIError, DataNotAvailableError, RateLimitError

_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_ZONE = ZoneInfo("Europe/Istanbul")
_ROOT = "https://www.kap.org.tr/tr"
_FINANCIAL_REPORT_OID = "4028328c594bfdca01594c0af9aa0057"
_SUBJECT_CLASSES = frozenset({"FR", "ODA", "DG", "DUY"})
_BY_CRITERIA_MAX_SLICE_DAYS = 365
_REPORT_TYPES = {
    "FAR": "FAR",
    "ACTIVITY": "FAR",
    "OPERATING": "FAR",
    "KYUR": "KYUR",
    "GOVERNANCE": "KYUR",
    "SUR": "SUR",
    "SUSTAINABILITY": "SUR",
    "KDP": "KDP",
    "DIVIDEND_POLICY": "KDP",
    "DEG": "DEG",
    "VALUATION": "DEG",
}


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


def _value_columns(soup) -> tuple[int, int | None]:
    """Select (current, previous) cell indices; bank/finance balance sheets use TP/YP/Toplam."""
    for row in soup.find_all("tr"):
        if "data-input-row" in row.get("class", []):
            continue
        labels = [
            cell.get_text(" ", strip=True)
            for cell in row.find_all(["td", "th"], recursive=False)
            if cell.get_text(" ", strip=True)
        ]
        if labels == ["TP", "YP", "Toplam", "TP", "YP", "Toplam"]:
            return 2, 5
        if labels == ["TP", "YP", "Toplam"]:
            return 2, None
    return 0, 1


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
            cur_idx, prev_idx = _value_columns(soup)
            pending = None
            for row in soup.find_all("tr"):
                # Context order matters. A missing current value must never pick up last year.
                if "data-input-row" in row.get("class", []):
                    field = row.select_one(".taxonomy-field-name")
                    cells = row.select("td.taxonomy-context-value")
                    value = cells[cur_idx].select_one("[title]") if len(cells) > cur_idx else None
                    previous = (
                        cells[prev_idx].select_one("[title]")
                        if prev_idx is not None and len(cells) > prev_idx
                        else None
                    )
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


def _fetch(url, *, headers=None):
    try:
        response = get_kap_provider()._client.get(url, headers=headers, timeout=15)
    except Exception:
        raise APIError("KAP request failed") from None
    if response.status_code == 429:
        raise RateLimitError("KAP rate limit reached")
    if response.status_code != 200:
        raise APIError("KAP request failed", response.status_code)
    return response.text


def _post(url, payload, *, headers=None):
    try:
        response = get_kap_provider()._client.post(url, json=payload, headers=headers, timeout=20)
    except Exception:
        raise APIError("KAP request failed") from None
    if response.status_code == 429:
        raise RateLimitError("KAP rate limit reached")
    if response.status_code != 200:
        raise APIError("KAP request failed", response.status_code)
    return response.text


def _coerce_date(value: str | date | None, default: date) -> date:
    if value is None:
        return default
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(value)


def _normalize_symbol(symbol: str) -> str:
    code = symbol.strip().upper().removeprefix("XIST:").removesuffix(".IS").removesuffix(".E")
    if not code or not re.fullmatch(r"[A-Z0-9]{1,12}", code):
        raise ValueError("Invalid BIST symbol")
    return code


def parse_subjects(html: str) -> list[dict]:
    """Parse KAP byCriteria disclosure subjects from the Turkish search form."""
    try:
        page = _Page(html)
        topics = page.field("disclosureTopic", '[{"disclosureClass":')
        rows = []
        seen = set()
        for item in topics:
            cls = str(item["disclosureClass"]).strip().upper()
            subject = str(item["subject"]).strip()
            oid = str(item["subjectOid"]).strip()
            if not (cls and subject and oid) or oid in seen:
                raise ValueError("Invalid or duplicate KAP subject")
            seen.add(oid)
            rows.append({"disclosure_class": cls, "subject": subject, "subject_oid": oid})
        if not rows:
            raise ValueError("Empty KAP subject catalog")
        return rows
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataNotAvailableError("Incomplete KAP disclosure subject catalog") from None


def kap_subjects(disclosure_class: str | None = None) -> list[dict]:
    """Return available KAP disclosure subjects, optionally filtered by class (FR, ODA, DG, DUY)."""
    cls = disclosure_class.strip().upper() if disclosure_class else None
    if cls is not None and cls not in _SUBJECT_CLASSES:
        raise ValueError(f"Unsupported KAP disclosure class: {disclosure_class}")
    provider = get_kap_provider()
    now = time.time()
    cached = getattr(provider, "_subjects_cache", None)
    cached_at = getattr(provider, "_subjects_cache_time", 0.0)
    if cached is None or (now - cached_at) >= provider.CACHE_DURATION:
        cached = parse_subjects(
            _fetch(f"{_ROOT}/bildirim-sorgu", headers={"Accept-Language": "tr"})
        )
        provider._subjects_cache = cached
        provider._subjects_cache_time = now
    if cls is None:
        return [dict(row) for row in cached]
    return [dict(row) for row in cached if row["disclosure_class"] == cls]


def parse_member_disclosures(text: str) -> list[dict]:
    """Decode Turkish /tr/api/disclosure/members/byCriteria JSON without collapsing revisions."""
    try:
        records = json.loads(text)
        if not isinstance(records, list):
            raise ValueError("Expected a KAP member results array")
        rows = []
        seen = set()
        for record in records:
            key = record["disclosureIndex"]
            if type(key) is not int or key <= 0 or key in seen:
                raise ValueError("Invalid or duplicate KAP disclosure ID")
            seen.add(key)
            stamp = datetime.strptime(record["publishDate"], "%d.%m.%Y %H:%M:%S").replace(
                tzinfo=_ZONE
            )
            symbols = {
                code.strip()
                for field in ("stockCodes", "relatedStocks")
                for code in (record.get(field) or "").split(",")
                if code.strip()
            }
            if not all(
                isinstance(record.get(k), str) and record[k].strip()
                for k in ("subject", "disclosureType", "disclosureClass")
            ):
                raise ValueError(f"Missing KAP classification for {key}")
            rows.append(
                {
                    "id": key,
                    "title": record["subject"].strip(),
                    "type": record["disclosureType"].strip(),
                    "disclosure_class": record["disclosureClass"].strip(),
                    "published_at": stamp.isoformat(),
                    "symbols": sorted(symbols),
                    "summary": (record.get("summary") or "").strip(),
                    "change": record.get("modifyStatus"),
                    "attachment_count": record.get("attachmentCount"),
                    "year": record.get("year"),
                    "quarter": record.get("period"),
                    "url": f"{_ROOT}/Bildirim/{key}",
                }
            )
        return rows
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataNotAvailableError("Invalid KAP member search response") from None


def _resolve_subject_oids(subjects: list[str] | None) -> list[str]:
    if not subjects:
        return []
    if isinstance(subjects, str):
        raise ValueError("subjects must be a sequence of subject OIDs or names")
    cleaned = [s.strip() for s in subjects if isinstance(s, str) and s.strip()]
    if len(cleaned) != len(subjects):
        raise ValueError("Invalid KAP subject filter")
    if all(re.fullmatch(r"[a-zA-Z0-9]{10,}", s) for s in cleaned):
        return cleaned
    catalog = kap_subjects()
    by_oid = {row["subject_oid"] for row in catalog}
    by_name = {row["subject"].casefold(): row["subject_oid"] for row in catalog}
    resolved = []
    for item in cleaned:
        if item in by_oid:
            resolved.append(item)
        elif oid := by_name.get(item.casefold()):
            resolved.append(oid)
        else:
            raise ValueError(f"Unknown KAP subject: {item}")
    return list(dict.fromkeys(resolved))


def kap_search(
    symbols: list[str] | None = None,
    *,
    start: str | date | None = None,
    end: str | date | None = None,
    disclosure_class: str | None = None,
    subjects: list[str] | None = None,
    year: int | None = None,
    term: str | None = None,
) -> list[dict]:
    """Query KAP byCriteria with automatic <=365-day chunking for targeted company histories."""
    if isinstance(symbols, str):
        raise ValueError("symbols must be a list of BIST tickers")
    codes = list(dict.fromkeys(_normalize_symbol(s) for s in (symbols or ())))
    cls = disclosure_class.strip().upper() if disclosure_class else ""
    if cls and cls not in _SUBJECT_CLASSES:
        raise ValueError(f"Unsupported KAP disclosure class: {disclosure_class}")
    subject_oids = _resolve_subject_oids(subjects)

    today = datetime.now(_ZONE).date()
    last = _coerce_date(end, today)
    default_span = 30 if codes else 2
    first = _coerce_date(start, last - timedelta(days=default_span - 1))
    if first > last:
        raise ValueError("Invalid date range")

    targeted = bool(codes and (cls or subject_oids))
    max_days = 3653 if targeted else (366 if codes else 2)
    if (last - first).days >= max_days:
        raise ValueError(f"KAP search span exceeds maximum of {max_days} days")

    oids = []
    if codes:
        provider = get_kap_provider()
        for code in codes:
            oid = provider.get_member_oid(code)
            if not oid:
                raise DataNotAvailableError(f"Missing KAP member for {code}")
            oids.append(oid)

    items: dict[int, dict] = {}
    slice_end = last
    while slice_end >= first:
        slice_start = max(first, slice_end - timedelta(days=_BY_CRITERIA_MAX_SLICE_DAYS - 1))
        body = {
            "fromDate": slice_start.isoformat(),
            "toDate": slice_end.isoformat(),
            "memberType": "IGS" if codes else "",
            "mkkMemberOidList": oids,
            "inactiveMkkMemberOidList": [],
            "disclosureClass": cls,
            "subjectList": subject_oids,
            "isLate": "",
            "mainSector": "",
            "sector": "",
            "subSector": "",
            "marketOid": "",
            "index": "",
            "bdkReview": "",
            "bdkMemberOidList": [],
            "year": str(year) if year is not None else "",
            "term": term or "",
            "ruleType": "",
            "period": "",
            "fromSrc": False,
            "srcCategory": "",
            "disclosureIndexList": [],
        }
        rows = parse_member_disclosures(
            _post(
                f"{_ROOT}/api/disclosure/members/byCriteria",
                body,
                headers={"Accept-Language": "tr"},
            )
        )
        for row in rows:
            published_day = date.fromisoformat(row["published_at"][:10])
            if not slice_start <= published_day <= slice_end:
                raise DataNotAvailableError("KAP returned disclosure outside requested date range")
            if codes and not set(codes).intersection(row["symbols"]):
                continue
            key = row["id"]
            if key in items and items[key] != row:
                raise DataNotAvailableError("Inconsistent KAP disclosure revision")
            items[key] = row
        slice_end = slice_start - timedelta(days=1)

    return [items[k] for k in sorted(items, reverse=True)]


def kap_financial_reports(
    symbol: str,
    *,
    start: str | date | None = None,
    end: str | date | None = None,
    years: int = 3,
) -> list[dict]:
    """Discover historical Finansal Rapor filings for one BIST company, keeping corrections."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("Expected a single BIST symbol")
    if not 1 <= years <= 10:
        raise ValueError("years must be between 1 and 10")
    today = datetime.now(_ZONE).date()
    last = _coerce_date(end, today)
    first = _coerce_date(start, last - timedelta(days=365 * years))
    return kap_search(
        [symbol],
        start=first,
        end=last,
        disclosure_class="FR",
        subjects=[_FINANCIAL_REPORT_OID],
    )


def parse_company_reports(text: str, report_type: str) -> list[dict]:
    """Parse /tr/api/company-detail/disclosures/{type}/{oid} JSON into normalized filings."""
    try:
        records = json.loads(text)
        if not isinstance(records, list):
            raise ValueError("Expected a KAP company report array")
        rows = []
        seen = set()
        for entry in records:
            item = (
                entry["disclosureBasic"]
                if isinstance(entry, dict) and "disclosureBasic" in entry
                else entry
            )
            if item.get("isBlocked"):
                continue
            key = int(item["disclosureIndex"])
            if key <= 0 or key in seen or not item.get("title"):
                raise ValueError("Invalid or duplicate KAP report")
            seen.add(key)
            stamp = datetime.strptime(item["publishDate"], "%d.%m.%Y %H:%M:%S").replace(
                tzinfo=_ZONE
            )
            symbols = {
                code.strip()
                for field in ("stockCode", "relatedStocks")
                for code in (item.get(field) or "").split(",")
                if code.strip()
            }
            cls = str(item.get("disclosureClass") or "").strip()
            native = str(item.get("disclosureType") or cls).strip()
            if not (cls and native):
                raise ValueError(f"Missing KAP classification for {key}")
            rows.append(
                {
                    "id": key,
                    "title": str(item["title"]).strip(),
                    "type": native,
                    "disclosure_class": cls,
                    "published_at": stamp.isoformat(),
                    "symbols": sorted(symbols),
                    "summary": str(item.get("summary") or "").strip(),
                    "change": item.get("isChanged"),
                    "attachment_count": item.get("attachmentCount"),
                    "year": item.get("year"),
                    "quarter": item.get("donem"),
                    "period": item.get("period"),
                    "report_type": report_type,
                    "url": f"{_ROOT}/Bildirim/{key}",
                }
            )
        rows.sort(key=lambda r: r["id"], reverse=True)
        return rows
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataNotAvailableError("Invalid KAP company report archive") from None


def kap_company_reports(symbol: str, report_type: str) -> list[dict]:
    """Fetch multi-year specialized KAP archives: FAR, KYUR, SUR, KDP or DEG."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("Expected a single BIST symbol")
    if not isinstance(report_type, str) or not report_type.strip():
        raise ValueError("Expected a KAP report type")
    canonical = _REPORT_TYPES.get(report_type.strip().upper())
    if canonical is None:
        raise ValueError(
            "Unsupported KAP report type. Use FAR (activity), KYUR (governance), "
            "SUR (sustainability), KDP (dividend_policy) or DEG (valuation)."
        )
    code = _normalize_symbol(symbol)
    oid = get_kap_provider().get_member_oid(code)
    if not oid:
        raise DataNotAvailableError(f"Missing KAP member for {code}")
    return parse_company_reports(
        _fetch(
            f"{_ROOT}/api/company-detail/disclosures/{canonical}/{oid}",
            headers={"Accept-Language": "tr"},
        ),
        canonical,
    )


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
