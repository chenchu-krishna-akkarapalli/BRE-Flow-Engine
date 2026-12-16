"""Run from the repo root with python -B -m unittest discover -s diagnostics/paddle."""
import io
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import server
from pipeline import bounds, normalize


def picture(fmt):
    buffer = io.BytesIO()
    img = Image.new("RGB", (240, 300), "white")
    if fmt == "PDF":
        img.save(buffer, fmt, save_all=True, append_images=[img.copy()])
    else:
        img.save(buffer, fmt)
    return buffer.getvalue()


RAW = {"res": {
    "layout_det_res": {"boxes": [{"label": "text", "coordinate": [1, 2, 140, 80], "score": .92}]},
    "parsing_res_list": [
        {"block_label": "text", "block_bbox": [1, 2, 140, 80], "block_order": 1,
         "block_content": "Salary slip April 2026"},
        {"block_label": "table", "block_bbox": [2, 84, 200, 160], "block_order": None,
         "block_content": "<table><tr><td>Net Pay</td><td>25000</td></tr></table>"}
    ]
}}


class InspectorTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app, base_url="http://127.0.0.1:8046")
        self.url = "/api/v1/dev/payslip/paddleocr-vl-inspect"

    @patch("server.recognize", return_value=RAW)
    def test_uploads(self, recognize):
        for fmt, count in [("PDF", 2), ("JPEG", 1), ("PNG", 1)]:
            response = self.client.post(self.url, files={"file": ("test", picture(fmt))})
            self.assertEqual(response.status_code, 200, response.text[:250])
            self.assertEqual(response.headers["cache-control"], "no-store")
            data = response.json()
            self.assertEqual(data["raw_json"], [RAW] * count)
            self.assertEqual(len(data["pages"]), count)
            self.assertEqual(data["architecture_mapping_preview"][0]["tolerance_paise"], 100)
            self.assertTrue(data["architecture_mapping_preview"][0]["reviewRequired"])
            page = data["pages"][-1]
            self.assertEqual(page["boxes"][0]["score"], .92)
            self.assertIsNone(page["boxes"][1]["score"])
            self.assertIsNone(page["boxes"][1]["order"])
            self.assertEqual(page["boxes"][0]["id"], f"p{count}-0")
            self.assertTrue(page["image"].startswith("data:image/png;base64,"))
        self.assertEqual(recognize.call_count, 4)

    @patch("server.recognize")
    def test_rejected_before_inference(self, recognize):
        for data in [b"%PDF-1.4 bad", b"bad", b"", b"a" * (5*1024*1024+1)]:
            self.assertIn(self.client.post(self.url, files={"file": ("x.pdf", data)}).status_code,
                          (422, 413))
        self.assertEqual(self.client.post(self.url, files=[("file", b"x"), ("file", b"y")]).status_code, 400)
        response = self.client.post(self.url, files={"file": b"x"}, headers={"Origin": "https://example.org"})
        self.assertEqual(response.status_code, 403)
        recognize.assert_not_called()

    def test_polygons_and_invalid_boxes(self):
        self.assertEqual(bounds([[3,4],[9,1],[12,7]], 10, 10), [3,1,10,7])
        self.assertIsNone(bounds([3,1,2,5], 10, 10))
        warnings = []
        self.assertEqual(normalize({"res": {}}, 1, 40, 40, warnings), [])
        self.assertTrue(warnings)

    @patch("server.recognize", side_effect=RuntimeError("PRIVATE"))
    def test_no_leak(self, _):
        response = self.client.post(self.url, files={"file": ("x.png", picture("PNG"))})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("PRIVATE", response.text)

    @patch("server.recognize", return_value=RAW)
    def test_detect_endpoint_and_hierarchy_child_overlays(self, _):
        import base64
        side_by_side_raw = {"res": {
            "layout_det_res": {"boxes": [{"label": "table", "coordinate": [10, 40, 230, 260], "score": .95}]},
            "parsing_res_list": [
                {"block_label": "table", "block_bbox": [10, 40, 230, 260], "block_order": 1,
                 "block_content": (
                     "<table><tr><td colspan='2'>Earnings</td><td colspan='2'>Deductions</td></tr>"
                     "<tr><td>Basic</td><td>50000.00</td><td>PF</td><td>1800.00</td></tr>"
                     "<tr><td>Total Earnings</td><td>50000.00</td><td>Total Deductions</td><td>1800.00</td></tr></table>"
                 )}
            ],
        }}
        with patch("server.recognize", return_value=side_by_side_raw):
            inspect_resp = self.client.post(self.url, files={"file": ("slip.png", picture("PNG"))})
            self.assertEqual(inspect_resp.status_code, 200)
            payload = inspect_resp.json()
            self.assertTrue(payload["pages"][0]["child_boxes"])
            hierarchy = payload["architecture_mapping_preview"][0]["hierarchy"]
            self.assertEqual(hierarchy[0]["semantic_type"], "main_payslip")
            self.assertEqual([c["semantic_type"] for c in hierarchy[0]["children"]], ["earnings", "deductions"])

        detect_resp = self.client.post(
            "/detect",
            json={"image_base64": base64.b64encode(picture("PNG")).decode("ascii")},
        )
        self.assertEqual(detect_resp.status_code, 200)
        self.assertEqual(detect_resp.json()["boxes"][0]["label"], "text")
