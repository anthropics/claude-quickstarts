"""Offline regression tests for knowledge-wiki data-room ingestion and batching.

Covers SEC EDGAR HTML table extraction, atomic/retrying fetches, and
boundary-aware document batching without making network or API calls.
"""

from __future__ import annotations

import io
import sys
import urllib.error
from pathlib import Path

import pytest

WIKI_DIR = Path(__file__).resolve().parents[1]
if str(WIKI_DIR) not in sys.path:
    sys.path.insert(0, str(WIKI_DIR))

import fetch_data_room  # noqa: E402
import utilities as kw  # noqa: E402


class TestEdgarTextExtractor:
    """Verify EDGAR HTML table extraction preserves financial column alignment."""

    def test_preserves_empty_data_cells_without_shifting_columns(self):
        html = """
        <html><body>
        <table>
          <tr><th>Metric</th><th>2022</th><th>2023</th><th>2024</th></tr>
          <tr><td>Debt</td><td></td><td>$500</td><td>$600</td></tr>
          <tr><td>Cash</td><td>$100</td><td></td><td>$250</td></tr>
        </table>
        </body></html>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        lines = [ln for ln in parser.text().splitlines() if ln.strip()]

        assert lines == [
            "| Metric | 2022 | 2023 | 2024 |",
            "| Debt |  | $500 | $600 |",
            "| Cash | $100 |  | $250 |",
        ]

    def test_preserves_leading_empty_header_corner_and_prunes_spacer_columns(self):
        html = """
        <html><body>
        <table>
          <tr><td></td><td></td><th>Q1</th><td></td><th>Q2</th></tr>
          <tr><td>Revenue</td><td></td><td>$100</td><td></td><td>$120</td></tr>
        </table>
        </body></html>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        lines = [ln for ln in parser.text().splitlines() if ln.strip()]

        assert lines == [
            "|  | Q1 | Q2 |",
            "| Revenue | $100 | $120 |",
        ]

    def test_block_tags_inside_cells_do_not_split_table_rows(self):
        html = """
        <html><body>
        <table>
          <tr><td><p>Adjusted EBITDA</p></td><td><div>$234.5M</div></td></tr>
          <tr><td><p>Net<br>Debt</p></td><td><p>$512.0M</p></td></tr>
        </table>
        </body></html>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        lines = [ln for ln in parser.text().splitlines() if ln.strip()]

        assert lines == [
            "| Adjusted EBITDA | $234.5M |",
            "| Net Debt | $512.0M |",
        ]

    def test_single_column_layout_table_emits_plain_paragraphs(self):
        html = """
        <html><body>
        <style>.hidden { display: none; }</style>
        <table>
          <tr><td>Merger agreement summary paragraph.</td></tr>
          <tr><td>Second paragraph inside layout wrapper.</td></tr>
        </table>
        </body></html>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        text = parser.text()

        assert "|" not in text
        assert "Merger agreement summary paragraph." in text
        assert "Second paragraph inside layout wrapper." in text
        assert "display: none" not in text

    def test_colspan_aligns_header_with_underlying_columns(self):
        html = """
        <html><body>
        <table>
          <tr><th>Item</th><th colspan="2">FY2024</th></tr>
          <tr><td>Revenue</td><td>$</td><td>1,012</td></tr>
        </table>
        </body></html>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        lines = [ln for ln in parser.text().splitlines() if ln.strip()]

        assert lines == [
            "| Item | FY2024 |  |",
            "| Revenue | $ | 1,012 |",
        ]

    def test_handles_unclosed_table_and_nested_layout_table(self):
        html = """
        <html><body>
        <table>
          <tr><th>Party</th><th>Advisor</th>
          <tr><td>Target</td><td><table><tr><td>Centerview</td></tr></table></td>
        """
        parser = fetch_data_room.TextExtractor()
        parser.feed(html)
        lines = [ln for ln in parser.text().splitlines() if ln.strip()]

        assert lines == [
            "| Party | Advisor |",
            "| Target | Centerview |",
        ]


class TestFetchReliability:
    """Verify atomic downloads and bounded retries on transient EDGAR errors."""

    def test_retries_transient_429_and_writes_atomically(self, tmp_path, monkeypatch):
        dest = tmp_path / "filing.htm"
        url = "https://www.sec.gov/Archives/edgar/data/1496963/filing.htm"
        attempts = {"count": 0}
        sleeps: list[float] = []

        class _Resp:
            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=60):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise urllib.error.HTTPError(
                    url, 429, "Too Many Requests", {"Retry-After": "1"}, io.BytesIO(b"")
                )
            return _Resp(b"<html><body>ok</body></html>")

        monkeypatch.setattr(fetch_data_room.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(fetch_data_room.time, "sleep", sleeps.append)

        fetch_data_room.fetch(url, dest)

        assert attempts["count"] == 2
        assert dest.read_bytes() == b"<html><body>ok</body></html>"
        assert dest.with_suffix(".url").read_text(encoding="utf-8") == url
        assert not list(tmp_path.glob("*.tmp"))
        assert any(s >= 1.0 for s in sleeps)

    def test_interrupted_download_leaves_no_partial_dest_or_tmp(self, tmp_path, monkeypatch):
        dest = tmp_path / "filing.htm"
        url = "https://www.sec.gov/Archives/edgar/data/1496963/filing.htm"

        class _BrokenResp:
            def read(self) -> bytes:
                raise OSError("connection reset mid-stream")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(
            fetch_data_room.urllib.request, "urlopen", lambda req, timeout=60: _BrokenResp()
        )
        monkeypatch.setattr(fetch_data_room.time, "sleep", lambda _: None)

        with pytest.raises(OSError, match="connection reset"):
            fetch_data_room.fetch(url, dest)

        assert not dest.exists()
        assert not dest.with_suffix(".url").exists()
        assert not list(tmp_path.glob("*.tmp"))

    def test_refuses_non_edgar_url(self, tmp_path):
        with pytest.raises(ValueError, match="https://www.sec.gov/"):
            fetch_data_room.fetch("https://example.com/filing.htm", tmp_path / "f.htm")


class TestBatchDocuments:
    """Verify boundary-aware splitting, provenance preservation, and name uniqueness."""

    def test_rejects_non_positive_batch_chars(self, tmp_path):
        doc = tmp_path / "a.txt"
        doc.write_text("hello", encoding="utf-8")
        for bad in (0, -100):
            with pytest.raises(ValueError, match="batch_chars"):
                kw.batch_documents([doc], batch_chars=bad)

    def test_splits_large_document_on_line_boundaries_without_cutting_numbers(self, tmp_path):
        header = "[SOURCE: SEC EDGAR | form: 10-K | filed: 2024-02-28]"
        rows = [f"| Fiscal Metric Row {i:03d} | $1,012,{i:03d} | $2,345,{i:03d} |" for i in range(40)]
        doc = tmp_path / "big_10k.txt"
        doc.write_text(header + "\n\n" + "\n".join(rows) + "\n", encoding="utf-8")

        batches = kw.batch_documents([doc], batch_chars=260)

        assert len(batches) > 1
        reconstructed_rows: list[str] = []
        for idx, batch in enumerate(batches, 1):
            assert len(batch) == 1
            name, content = batch[0]
            assert name == f"big_10k.part{idx}.txt"
            first_line, rest = content.split("\n\n", 1)
            assert first_line == f"{header[:-1]} | part {idx} of {len(batches)}]"
            assert len(rest) <= 260
            # Every emitted row must be intact (never split mid-number or mid-row).
            for line in rest.splitlines():
                if line.strip():
                    assert line.startswith("| Fiscal Metric Row ")
                    assert line.endswith(" |")
                    reconstructed_rows.append(line)

        assert reconstructed_rows == rows

    def test_does_not_drop_first_line_when_source_prefix_lacks_closing_bracket(self, tmp_path):
        doc = tmp_path / "unclosed.txt"
        first = "[SOURCE: draft note without closing bracket"
        body = "\n".join(f"line {i} content value" for i in range(25))
        doc.write_text(first + "\n" + body, encoding="utf-8")

        batches = kw.batch_documents([doc], batch_chars=120)
        joined = "\n".join(text for batch in batches for _, text in batch)

        assert first in joined
        assert "line 0 content value" in joined
        assert "line 24 content value" in joined

    def test_preserves_header_only_oversized_document(self, tmp_path):
        doc = tmp_path / "header_only.txt"
        header = "[SOURCE: " + "x" * 100 + "]"
        doc.write_text(header, encoding="utf-8")

        batches = kw.batch_documents([doc], batch_chars=50)

        assert len(batches) == 1
        name, content = batches[0][0]
        assert name == "header_only.part1.txt"
        assert content.startswith(f"{header[:-1]} | part 1 of 1]")

    def test_disambiguates_duplicate_filenames_and_stems_across_directories(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        f1 = dir_a / "memo.txt"
        f2 = dir_b / "memo.txt"
        f1.write_text("alpha memo", encoding="utf-8")
        f2.write_text("beta memo", encoding="utf-8")

        batches = kw.batch_documents([f1, f2], batch_chars=10_000)
        names = [name for batch in batches for name, _ in batch]
        assert len(names) == 2
        assert len(set(names)) == 2

        big1 = dir_a / "filing.txt"
        big2 = dir_b / "filing.txt"
        big1.write_text("word " * 80, encoding="utf-8")
        big2.write_text("item " * 80, encoding="utf-8")

        big_batches = kw.batch_documents([big1, big2], batch_chars=100)
        big_names = [name for batch in big_batches for name, _ in batch]
        assert len(big_names) == len(set(big_names))

    def test_reads_utf8_explicitly(self, tmp_path, monkeypatch):
        doc = tmp_path / "utf8_filing.txt"
        content = "[SOURCE: memo]\n\nValuation: €500M — café"
        doc.write_text(content, encoding="utf-8")

        orig_read_text = Path.read_text
        seen_encodings: list[str | None] = []

        def spy_read_text(self, encoding=None, errors=None):
            seen_encodings.append(encoding)
            return orig_read_text(self, encoding=encoding or "utf-8", errors=errors)

        monkeypatch.setattr(Path, "read_text", spy_read_text)
        batches = kw.batch_documents([doc], batch_chars=10_000)

        assert batches == [[("utf8_filing.txt", content)]]
        assert seen_encodings == ["utf-8"]
