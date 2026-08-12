from __future__ import annotations

import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.table import Table, TableStyleInfo


def export_xlsx(json_path: Path, xlsx_path: Path) -> None:
    """Create a portable flattened workbook from the canonical JSON export."""
    products = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(products, list):
        raise ValueError("JSON export must contain a list of products")

    characteristic_names = sorted(
        {
            name
            for product in products
            for name in (product.get("characteristics") or {})
        }
    )
    headers = [
        "article", "name", "price", "currency", "image_urls", "product_url",
        "application_count", "brands", "models", "versions", "types", "dates",
        "notes", "related_articles",
        *[f"characteristic:{name}" for name in characteristic_names],
    ]

    def unique_join(applications: list[dict[str, object]], key: str) -> str:
        return "; ".join(
            dict.fromkeys(str(item[key]) for item in applications if item.get(key))
        )

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Products"
    sheet.append(headers)
    for product in products:
        applications = product.get("applications") or []
        characteristics = product.get("characteristics") or {}
        sheet.append([
            product.get("article", ""), product.get("name", ""),
            product.get("price", ""), product.get("currency", ""),
            "\n".join(product.get("image_urls") or []),
            product.get("product_url", ""), len(applications),
            unique_join(applications, "brand"), unique_join(applications, "model"),
            unique_join(applications, "version"), unique_join(applications, "type"),
            unique_join(applications, "date"), unique_join(applications, "notes"),
            "; ".join(product.get("related_articles") or []),
            *[characteristics.get(name, "") for name in characteristic_names],
        ])

    sheet.freeze_panes = "A2"
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = min(
            50, max(12, max(len(str(cell.value or "")) for cell in column) + 2)
        )
        for cell in column[1:]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    if sheet.max_row > 1:
        table = Table(displayName="Products", ref=sheet.dimensions)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False,
            showLastColumn=False, showRowStripes=True, showColumnStripes=False,
        )
        sheet.add_table(table)

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(xlsx_path)
