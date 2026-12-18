# SPDX-License-Identifier: Apache-2.0
import json
import unittest
from unittest.mock import Mock, patch

import borsapy as bp
from borsapy.kap import (
    parse_company,
    parse_company_reports,
    parse_disclosure,
    parse_member_disclosures,
    parse_subjects,
)


def page(data):
    text = json.dumps(data, separators=(",", ":")) + "\n34:T1,X35:T8,ABC, XYZ"
    return "".join(f"self.__next_f.push([1,{json.dumps(v)}])" for v in (text[:26], text[26:]))


def basic(key):
    return {
        "disclosureIndex": key,
        "title": "Filing",
        "stockCode": "ABC",
        "relatedStocks": "$35",
        "disclosureClass": "FR",
        "publishDate": "03.11.2026 00:05:00",
        "attachmentCount": 1,
    }


class KapTests(unittest.TestCase):
    @patch("borsapy.kap.get_kap_provider")
    def test_page_union_and_cursor(self, provider):
        html = page({"data": [{"disclosureBasic": basic(i)} for i in (4, 3, 2)]})
        client = provider.return_value._client
        client.get.return_value = Mock(status_code=200, text=html)
        result = bp.kap_disclosures(["ABC", "XYZ"], start="2026-11-03", limit=2)
        self.assertEqual([row["id"] for row in result["items"]], [4, 3])
        self.assertEqual(result["items"][0]["symbols"], ["ABC", "XYZ"])
        self.assertEqual(result["items"][0]["published_at"], "2026-11-03T00:05:00+03:00")
        more = bp.kap_disclosures(["ABC"], cursor=result["next_cursor"])
        self.assertEqual([row["id"] for row in more["items"]], [2])
        self.assertIsNone(more["next_cursor"])
        self.assertEqual(bp.kap_disclosures(["ABC"], end="2026-11-02")["items"], [])
        self.assertEqual(bp.kap_disclosures(["ABC"], types=["ODA"])["items"], [])
        client.get.return_value.status_code = 429
        with self.assertRaises(bp.RateLimitError):
            bp.kap_disclosures(["ABC"])

    def test_detail_and_failures(self):
        item = basic(5)
        item["disclosureType"] = "ODA"
        item.update(publishDate="2026.11.03 00:05:00", isChanged="DUZENLENEN")
        html = page(
            {
                "disclosure": {
                    "disclosureBasic": item,
                    "disclosureDetail": {"relatedDisclosureIndex": 4},
                },
                "disclosureBody": [
                    "<table><tr><td>A</td><td>2</td></tr>"
                    '<tr class="general_role_210015-row-1 data-input-row">'
                    '<td class="taxonomy-field-name">cash|</td>'
                    '<td class="taxonomy-context-value"><div title="125">125</div></td>'
                    '<td class="taxonomy-context-value"><div title="112">112</div></td>'
                    "</tr>"
                    '<tr class="general_role_310000-row-1 data-input-row">'
                    '<td class="taxonomy-field-name">sales|</td>'
                    '<td class="taxonomy-context-value"><div title="80">80</div></td>'
                    "</tr>"
                    '<tr class="general_role_310000-row-2 data-input-row">'
                    '<td class="taxonomy-field-name">cost|</td>'
                    '<td class="taxonomy-context-value">'
                    '<div class="negatedLabel" title="-90">-90</div></td>'
                    '<td class="taxonomy-context-value">'
                    '<div class="negatedTerseLabel" title="40">40</div></td>'
                    "</tr>"
                    '<tr class="typed-dimension-row general_role_310000-row-3 data-input-row">'
                    '<td class="taxonomy-field-name">ifrs-full_BasicEarningsLossPerShare|</td>'
                    '<td class="taxonomy-context-value"></td>'
                    "</tr>"
                    '<tr class="new-type-row"><td></td><td></td>'
                    '<td class="bordered-cell">caption</td><td></td>'
                    '<td class="taxonomy-context-value"><div>0,92000000</div></td>'
                    '<td class="taxonomy-context-value"><div>1,00000000</div></td>'
                    '<td class="taxonomy-context-value"><div>-0,13000000</div></td>'
                    "</tr></table>"
                ],
                "attachments": [{"objId": "af12", "fileName": "filing.pdf"}],
            }
        )
        result = parse_disclosure(html, 5)
        self.assertEqual((result["type"], result["disclosure_type"]), ("FR", "ODA"))
        self.assertEqual(result["related_id"], 4)
        self.assertEqual(
            result["content"][1],
            {
                "type": "fact",
                "role": "general_role_210015",
                "label": "cash",
                "value": "125",
                "previous": "112",
            },
        )
        self.assertEqual(
            result["content"][2],
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "sales",
                "value": "80",
                "previous": None,
            },
        )
        self.assertEqual(
            result["content"][3],
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "cost",
                "value": "90",
                "previous": "-40",
            },
        )
        self.assertEqual(
            result["content"][4],
            {
                "type": "fact",
                "role": "general_role_310000",
                "label": "ifrs-full_BasicEarningsLossPerShare",
                "value": "0.92000000",
                "previous": "1.00000000",
            },
        )
        self.assertEqual(len(result["content"]), 6)
        self.assertEqual(result["content"][0]["value"], "2")
        self.assertEqual(
            result["attachments"][0]["url"], "https://www.kap.org.tr/tr/api/file/download/af12"
        )
        with self.assertRaises(bp.DataNotAvailableError):
            parse_disclosure(html, 4)
        with self.assertRaises(bp.DataNotAvailableError):
            parse_company("<html></html>")

    def test_bank_tp_yp_toplam_balance_sheet_uses_total_columns(self):
        item = basic(10)
        item.update(publishDate="2024.10.30 18:10:17", disclosureType="FR")
        html = page(
            {
                "disclosure": {
                    "disclosureBasic": item,
                    "disclosureDetail": {"relatedDisclosureIndex": None},
                },
                "disclosureBody": [
                    "<table>"
                    "<tr><td></td><td>Dipnot</td><td>Cari Dönem 30.09.2024</td>"
                    "<td>Önceki Dönem 31.12.2023</td></tr>"
                    "<tr><td></td><td>TP</td><td>YP</td><td>Toplam</td>"
                    "<td>TP</td><td>YP</td><td>Toplam</td></tr>"
                    '<tr class="banks_role_210011-row-82 data-input-row">'
                    '<td class="taxonomy-field-name">ifrs-full_Equity|</td>'
                    '<td class="taxonomy-context-value"><div title="301886568">301.886.568</div></td>'
                    '<td class="taxonomy-context-value"><div title="2115096">2.115.096</div></td>'
                    '<td class="taxonomy-context-value"><div title="304001664">304.001.664</div></td>'
                    '<td class="taxonomy-context-value"><div title="243912127">243.912.127</div></td>'
                    '<td class="taxonomy-context-value"><div title="1709391">1.709.391</div></td>'
                    '<td class="taxonomy-context-value"><div title="245621518">245.621.518</div></td>'
                    "</tr></table>",
                    "<table>"
                    '<tr class="banks_role_310017-row-2 data-input-row">'
                    '<td class="taxonomy-field-name">ifrs-full_ProfitLoss|</td>'
                    '<td class="taxonomy-context-value"><div title="66950363">66.950.363</div></td>'
                    '<td class="taxonomy-context-value"><div title="57583994">57.583.994</div></td>'
                    "</tr></table>",
                ],
                "attachments": [{"objId": "bank1", "fileName": "bank.pdf"}],
            }
        )
        result = parse_disclosure(html, 10)
        facts = [b for b in result["content"] if b["type"] == "fact"]
        self.assertEqual(
            facts[0],
            {
                "type": "fact",
                "role": "banks_role_210011",
                "label": "ifrs-full_Equity",
                "value": "304001664",
                "previous": "245621518",
            },
        )
        self.assertEqual(
            facts[1],
            {
                "type": "fact",
                "role": "banks_role_310017",
                "label": "ifrs-full_ProfitLoss",
                "value": "66950363",
                "previous": "57583994",
            },
        )

    @patch("borsapy.kap.get_kap_provider")
    def test_subjects_catalog_and_caching(self, provider):
        provider.return_value.CACHE_DURATION = 86400
        provider.return_value._subjects_cache = None
        provider.return_value._subjects_cache_time = 0.0
        html = page(
            {
                "disclosureTopic": [
                    {
                        "disclosureClass": "FR",
                        "subject": "Finansal Rapor",
                        "subjectOid": "4028328c594bfdca01594c0af9aa0057",
                    },
                    {
                        "disclosureClass": "DG",
                        "subject": "Değerleme Raporu ",
                        "subjectOid": "8aca490d4f303c4d014f308187f200ab",
                    },
                ]
            }
        )
        provider.return_value._client.get.return_value = Mock(status_code=200, text=html)
        all_rows = bp.kap_subjects()
        fr_rows = bp.kap_subjects("FR")
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(all_rows[1]["subject"], "Değerleme Raporu")
        self.assertEqual(len(fr_rows), 1)
        self.assertEqual(fr_rows[0]["subject_oid"], "4028328c594bfdca01594c0af9aa0057")
        provider.return_value._client.get.assert_called_once()
        with self.assertRaises(ValueError):
            bp.kap_subjects("INVALID")
        with self.assertRaises(bp.DataNotAvailableError):
            parse_subjects("<html></html>")

    @patch("borsapy.kap.get_kap_provider")
    def test_historical_financial_reports_chunks_years_and_preserves_corrections(self, provider):
        provider.return_value.get_member_oid.return_value = "oid-ntgaz"

        def fake_post(url, json=None, headers=None, timeout=None):
            if json["fromDate"] <= "2024-10-31" <= json["toDate"]:
                payload = [
                    {
                        "disclosureIndex": 1352326,
                        "publishDate": "31.10.2024 18:18:37",
                        "subject": "Finansal Rapor",
                        "disclosureType": "FR",
                        "disclosureClass": "FR",
                        "stockCodes": "NTGAZ",
                        "relatedStocks": None,
                        "modifyStatus": "DUZENLENEN",
                        "summary": "Düzeltme",
                        "attachmentCount": 1,
                        "year": 2024,
                        "period": 3,
                    },
                    {
                        "disclosureIndex": 1351689,
                        "publishDate": "30.10.2024 18:19:17",
                        "subject": "Finansal Rapor",
                        "disclosureType": "FR",
                        "disclosureClass": "FR",
                        "stockCodes": "NTGAZ",
                        "relatedStocks": None,
                        "modifyStatus": "DUZELTILEN",
                        "summary": "",
                        "attachmentCount": 1,
                        "year": 2024,
                        "period": 3,
                    },
                ]
            elif json["fromDate"] <= "2026-11-03" <= json["toDate"]:
                payload = [
                    {
                        "disclosureIndex": 1691844,
                        "publishDate": "03.11.2026 18:20:43",
                        "subject": "Finansal Rapor",
                        "disclosureType": "FR",
                        "disclosureClass": "FR",
                        "stockCodes": "NTGAZ",
                        "relatedStocks": None,
                        "modifyStatus": None,
                        "summary": "",
                        "attachmentCount": 1,
                        "year": 2026,
                        "period": 3,
                    }
                ]
            else:
                payload = []
            return Mock(status_code=200, text=json_mod.dumps(payload))

        json_mod = json
        provider.return_value._client.post.side_effect = fake_post
        rows = bp.kap_financial_reports("NTGAZ.IS", start="2024-01-01", end="2026-12-18")
        # Multi-year span chunks into <= 365-day byCriteria slices and preserves original + correction.
        self.assertEqual(provider.return_value._client.post.call_count, 3)
        self.assertEqual([r["id"] for r in rows], [1691844, 1352326, 1351689])
        self.assertEqual([r["change"] for r in rows], [None, "DUZENLENEN", "DUZELTILEN"])
        self.assertEqual(rows[1]["year"], 2024)
        self.assertEqual(rows[1]["quarter"], 3)
        with self.assertRaises(bp.DataNotAvailableError):
            parse_member_disclosures("{}")

    @patch("borsapy.kap.get_kap_provider")
    def test_company_reports_archive_and_aliases(self, provider):
        provider.return_value.get_member_oid.return_value = "oid-ntgaz"
        payload = [
            {
                "disclosureBasic": {
                    "disclosureIndex": 1691846,
                    "publishDate": "03.11.2026 18:21:03",
                    "title": "Faaliyet Raporu (Konsolide)",
                    "disclosureClass": "FR",
                    "disclosureType": "FR",
                    "stockCode": "NTGAZ",
                    "relatedStocks": None,
                    "summary": "",
                    "isChanged": None,
                    "attachmentCount": 1,
                    "year": 2026,
                    "donem": 3,
                    "period": "3AB",
                    "isBlocked": False,
                }
            },
            {
                "disclosureBasic": {
                    "disclosureIndex": 1600000,
                    "publishDate": "01.01.2026 10:00:00",
                    "title": "Blocked",
                    "disclosureClass": "FR",
                    "isBlocked": True,
                }
            },
        ]
        provider.return_value._client.get.return_value = Mock(
            status_code=200, text=json.dumps(payload)
        )
        rows = bp.kap_company_reports("XIST:NTGAZ", "activity")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], 1691846)
        self.assertEqual(rows[0]["report_type"], "FAR")
        self.assertEqual(rows[0]["period"], "3AB")
        called_url = provider.return_value._client.get.call_args.args[0]
        self.assertTrue(called_url.endswith("/api/company-detail/disclosures/FAR/oid-ntgaz"))
        with self.assertRaises(ValueError):
            bp.kap_company_reports("NTGAZ", "UNKNOWN")
        with self.assertRaises(bp.DataNotAvailableError):
            parse_company_reports("not-json", "FAR")
