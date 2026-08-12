from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from xlsx_export import export_xlsx


class XlsxExportTests(unittest.TestCase):
    def test_exports_synthetic_product_without_network_access(self) -> None:
        product = {
            "article": "EXAMPLE-001",
            "name": "Example kit",
            "characteristics": {"D": "00.0"},
            "image_urls": ["https://example.invalid/image.jpg"],
            "applications": [{
                "brand": "Example brand",
                "model": "Example model",
                "version": "Example version",
                "type": "Example type",
                "date": "2000-2001",
                "notes": "Synthetic fixture",
            }],
            "related_articles": ["EXAMPLE-002"],
            "product_url": "https://example.invalid/products/EXAMPLE-001",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            json_path = root / "products.json"
            xlsx_path = root / "products.xlsx"
            json_path.write_text(json.dumps([product]), encoding="utf-8")

            export_xlsx(json_path, xlsx_path)

            workbook = load_workbook(xlsx_path, read_only=True)
            try:
                sheet = workbook["Products"]
                self.assertEqual(sheet["A2"].value, "EXAMPLE-001")
                self.assertEqual(sheet["B2"].value, "Example kit")
                self.assertIn("characteristic:D", [cell.value for cell in sheet[1]])
            finally:
                workbook.close()


if __name__ == "__main__":
    unittest.main()
