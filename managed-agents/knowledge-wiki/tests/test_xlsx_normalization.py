"""Offline tests for the knowledge-wiki Excel normalizer."""

import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import Workbook
from openpyxl.worksheet.formula import ArrayFormula
from utilities import normalize_any


class ExcelNormalizationTests(unittest.TestCase):
    def test_preserves_uncached_formulas_and_formula_only_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "totals.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.title = "Sales"
            sheet.append(["North", 10])
            sheet.append(["South", 20])
            sheet.append(["Total", "=SUM(B1:B2)"])
            summary = book.create_sheet("Summary")
            summary.append(["=Sales!B3", "=Sales!B3/2"])
            summary["A2"] = ArrayFormula("A2:A3", "=Sales!B1:B2*2")
            book.save(path)

            self.assertEqual(
                normalize_any(path),
                "## Sheet: Sales\nNorth | 10\nSouth | 20\n"
                "Total | [formula: =SUM(B1:B2)]\n"
                "## Sheet: Summary\n[formula: =Sales!B3] | [formula: =Sales!B3/2]\n"
                "[formula: =Sales!B1:B2*2] | ",
            )

    def test_skips_formulas_hidden_by_a_merged_cell(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "merged.xlsx"
            book = Workbook()
            book.active.append(["=1", "=2"])
            # Declare the range without clearing the formula stored beneath it.
            book.active.merged_cells.add("A1:B1")
            book.save(path)

            self.assertEqual(normalize_any(path), "## Sheet: Sheet\n[formula: =1] | ")

    def test_prefers_cached_zero_and_false_and_keeps_blanks(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.xlsx"
            path = Path(directory) / "cached.xlsx"
            book = Workbook()
            book.active.append(["=1-1", None, "=1>2"])
            book.save(source)

            # openpyxl writes formulas without cached results. Supply the two
            # results in the worksheet XML so this test needs no spreadsheet app.
            with ZipFile(source) as original, ZipFile(path, "w") as cached:
                for name in original.namelist():
                    data = original.read(name)
                    if name == "xl/worksheets/sheet1.xml":
                        sheet = ElementTree.fromstring(data)
                        a1, c1 = sheet.findall(".//{*}c")
                        c1.set("t", "b")
                        for cell in (a1, c1):
                            value = cell.find("{*}v")
                            if value is None:
                                value = ElementTree.SubElement(
                                    cell, cell.tag[:-1] + "v"
                                )
                            value.text = "0"
                        data = ElementTree.tostring(sheet)
                    cached.writestr(name, data)

            self.assertEqual(normalize_any(path), "## Sheet: Sheet\n0 |  | False")
