# SPDX-License-Identifier: Apache-2.0
import json
import unittest
from unittest.mock import Mock, patch

import borsapy as bp
from borsapy.kap import parse_company, parse_disclosure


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
