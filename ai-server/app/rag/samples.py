from __future__ import annotations

import sqlite3
from pathlib import Path

HANDBOOK = [
    "POPO 員工手冊",
    "年假：全職員工每年有 14 日年假，試用期過後先可以申請。",
    "病假：當日要通知主管。連續超過 2 日要醫生紙。",
    "試用期：3 個月。",
    "報銷：超過 HKD 500 嘅報銷要主管批准。",
    "辦公時間：星期一至五 09:30–18:30。",
]

SALES = [
    ("茶葉蛋", "2026-09", 12000, "香港"),
    ("咖啡", "2026-09", 34000, "香港"),
    ("茶葉蛋", "2026-10", 15000, "九龍"),
    ("咖啡", "2026-10", 28000, "新界"),
]

STAFF = [
    ("Ada Chan", "工程", "工程師"),
    ("Bo Lee", "銷售", "經理"),
    ("Cy Wong", "人事", "主任"),
]

FONTS = [
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
]


def _raw_pdf(path: Path, lines: list[str]) -> None:
    ops = ["BT", "/F1 11 Tf", "14 TL", "50 800 Td"]
    for i, line in enumerate(lines):
        safe = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in line)[:110]
        safe = safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({safe}) Tj" if i == 0 else f"T* ({safe}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    xref = [0]
    for n, body in enumerate(objects, start=1):
        xref.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(xref)}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in xref[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(xref)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def write_handbook_pdf(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    font = next((item for item in FONTS if Path(item).exists()), "")
    if font:
        try:
            from fpdf import FPDF

            pdf = FPDF()
            pdf.set_auto_page_break(auto=True, margin=18)
            pdf.add_page()
            pdf.add_font("uni", fname=font)
            pdf.set_font("uni", size=18)
            pdf.multi_cell(0, 10, HANDBOOK[0])
            pdf.ln(3)
            pdf.set_font("uni", size=12)
            for para in HANDBOOK[1:]:
                pdf.multi_cell(0, 8, para)
                pdf.ln(2)
            pdf.output(str(path))
            return
        except Exception:
            pass
    _raw_pdf(path, HANDBOOK)


def write_sales_xlsx(path: Path) -> None:
    from openpyxl import Workbook

    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = "sales"
    sheet.append(["產品", "月份", "金額", "區域"])
    for row in SALES:
        sheet.append(list(row))
    book.save(path)


def write_sql(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS staff (id INTEGER PRIMARY KEY, name TEXT, department TEXT, title TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sales (id INTEGER PRIMARY KEY, product TEXT, month TEXT, amount INTEGER, region TEXT)"
        )
        if conn.execute("SELECT COUNT(*) FROM staff").fetchone()[0] == 0:
            conn.executemany("INSERT INTO staff (name, department, title) VALUES (?, ?, ?)", STAFF)
        if conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO sales (product, month, amount, region) VALUES (?, ?, ?, ?)",
                SALES,
            )
        conn.commit()


def ensure_samples() -> None:
    from app.config import get_settings

    settings = get_settings()
    settings.docs_dir.mkdir(parents=True, exist_ok=True)
    (settings.docs_dir / "scanned").mkdir(exist_ok=True)
    pdf = settings.docs_dir / "handbook.pdf"
    xlsx = settings.docs_dir / "sales.xlsx"
    if not pdf.exists():
        write_handbook_pdf(pdf)
    if not xlsx.exists():
        try:
            write_sales_xlsx(xlsx)
        except Exception:
            pass
    if not settings.sql_path.exists():
        write_sql(settings.sql_path)
