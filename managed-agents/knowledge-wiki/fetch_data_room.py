#!/usr/bin/env python3
"""Build a REAL M&A data room from SEC EDGAR filings.

Downloads the public filings named in the tier manifest (see
build_manifest.py) and converts them to plain text for knowledge-wiki
extraction.

Usage:
    python3 fetch_data_room.py --tier=core        # 8 filings, 2.8 MB text: the recorded run (default)
    python3 fetch_data_room.py --tier=quickstart  # 8 short deal-window filings: the cheap path
    python3 fetch_data_room.py --tier=mini        # 26 docs, ~0.5 MB text
    python3 fetch_data_room.py --tier=standard    # +proxy, tender docs, 10-Qs
    python3 fetch_data_room.py --tier=full        # all 42 deal-window filings
    python3 fetch_data_room.py --convert          # re-extract docs/ from raw/

The notebook builds whatever is in data_room/docs/, and the tiers name some of the same filings differently, so
the script stops if docs/ already holds text files that are not part of the chosen tier: empty the folder (or
pass --keep-other-files if you mean to mix them) and run it again.

Stdlib only — no pip installs needed. SEC asks for a descriptive
User-Agent on all EDGAR requests; set EDGAR_USER_AGENT or edit below.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).parent
RAW = HERE / "data_room" / "raw"
DOCS = HERE / "data_room" / "docs"


USER_AGENT = os.environ.get("EDGAR_USER_AGENT", "")
if not USER_AGENT:
    USER_AGENT = "research demo admin@example.com"
    print(
        "note: EDGAR_USER_AGENT not set — using a placeholder. SEC asks for a "
        "real 'name email' contact and may throttle placeholder agents."
    )


class TextExtractor(HTMLParser):
    """Extract readable text from an EDGAR HTML filing.

    Preserves multi-column table alignment (dropping only pure-spacer columns
    that are empty in every row) so financial tables do not shift values left
    when an individual data cell is blank.
    """

    SKIP = {"script", "style", "head"}
    BLOCK = {"p", "div", "tr", "table", "br", "h1", "h2", "h3", "h4", "li", "hr"}
    _MAX_COLSPAN = 64

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.skip_depth = 0
        # Stack of open tables: each entry is {"rows": list[list[str]], "row": list[str] | None,
        # "cell": list[str] | None, "colspan": int}.
        self._tables = []

    @staticmethod
    def _parse_colspan(attrs) -> int:
        for key, value in attrs:
            if key.lower() == "colspan" and value is not None:
                try:
                    span = int(value.strip())
                except ValueError:
                    return 1
                return max(1, min(span, TextExtractor._MAX_COLSPAN))
        return 1

    @staticmethod
    def _clean_cell(chunks: list[str]) -> str:
        raw = "".join(chunks).replace("\xa0", " ")
        return re.sub(r"\s+", " ", raw).strip()

    def _close_cell(self, table: dict) -> None:
        if table["cell"] is None:
            return
        if table["row"] is None:
            table["row"] = []
        cell_text = self._clean_cell(table["cell"])
        table["row"].append(cell_text)
        for _ in range(table["colspan"] - 1):
            table["row"].append("")
        table["cell"] = None
        table["colspan"] = 1

    def _close_row(self, table: dict) -> None:
        self._close_cell(table)
        if table["row"] is not None:
            table["rows"].append(table["row"])
            table["row"] = None

    @staticmethod
    def _render_table(rows: list[list[str]]) -> str:
        non_empty_rows = [r for r in rows if any(c for c in r)]
        if not non_empty_rows:
            return ""
        width = max(len(r) for r in non_empty_rows)
        padded = [r + [""] * (width - len(r)) for r in non_empty_rows]
        # Drop columns that are blank in every row (EDGAR layout spacers), while
        # keeping blank cells inside columns that carry data in other rows.
        keep_cols = [col for col in range(width) if any(r[col] for r in padded)]
        if not keep_cols:
            return ""
        if len(keep_cols) == 1:
            col = keep_cols[0]
            return "\n".join(r[col] for r in padded if r[col])
        lines = []
        for row in padded:
            cells = [row[col].replace("|", "/") for col in keep_cols]
            lines.append("| " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def _close_table(self) -> None:
        if not self._tables:
            return
        table = self._tables.pop()
        self._close_row(table)
        rendered = self._render_table(table["rows"])
        if not rendered:
            return
        if self._tables and self._tables[-1]["cell"] is not None:
            self._tables[-1]["cell"].append(" " + rendered.replace("\n", " ") + " ")
        else:
            self.out.append("\n" + rendered + "\n")

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "table":
            self._tables.append({"rows": [], "row": None, "cell": None, "colspan": 1})
            return
        if self._tables:
            table = self._tables[-1]
            if tag == "tr":
                self._close_row(table)
                table["row"] = []
                return
            if tag in ("td", "th"):
                self._close_cell(table)
                if table["row"] is None:
                    table["row"] = []
                table["cell"] = []
                table["colspan"] = self._parse_colspan(attrs)
                return
            if tag in self.BLOCK and table["cell"] is not None:
                table["cell"].append(" ")
                return
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag == "table" and self._tables:
            self._close_table()
            return
        if self._tables:
            table = self._tables[-1]
            if tag in ("td", "th"):
                self._close_cell(table)
                return
            if tag == "tr":
                self._close_row(table)
                return
            if tag in self.BLOCK and table["cell"] is not None:
                table["cell"].append(" ")
                return
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self._tables:
            table = self._tables[-1]
            if table["cell"] is not None:
                table["cell"].append(data)
            return
        self.out.append(data)

    def text(self):
        while self._tables:
            self._close_table()
        raw = "".join(self.out)
        raw = raw.replace("\xa0", " ")
        lines = []
        for ln in raw.split("\n"):
            if ln.startswith("| ") and ln.endswith(" |"):
                lines.append(ln)
                continue
            cleaned = re.sub(r"[ \t]+", " ", ln).strip()
            if cleaned:
                lines.append(cleaned)
        text = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", text)


_RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}


def _retry_delay(exc: Exception, attempt: int) -> float:
    if isinstance(exc, urllib.error.HTTPError) and exc.headers is not None:
        retry_after = exc.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.5, min(float(retry_after.strip()), 30.0))
            except ValueError:
                pass
    return min(float(2**attempt), 15.0)


def fetch(url: str, dest: Path, *, max_retries: int = 3):
    # cache key includes the URL: editing manifest.json invalidates stale raw files
    url_marker = dest.with_suffix(".url")
    if (
        dest.exists()
        and url_marker.exists()
        and url_marker.read_text(encoding="utf-8") == url
    ):
        print(f"  cached  {dest.name}")
        return
    if not url.startswith("https://www.sec.gov/"):  # the manifests point at EDGAR only
        raise ValueError(f"refusing to fetch {url!r}: not an https://www.sec.gov/ URL")

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    payload: bytes | None = None
    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = resp.read()
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in _RETRYABLE_HTTP_STATUSES or attempt == max_retries:
                raise
            time.sleep(_retry_delay(exc, attempt))
        except urllib.error.URLError as exc:
            if attempt == max_retries:
                raise
            time.sleep(_retry_delay(exc, attempt))

    assert payload is not None
    tmp_path = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    url_marker.write_text(url, encoding="utf-8")
    print(f"  fetched {dest.name} ({dest.stat().st_size:,} bytes)")
    time.sleep(0.5)  # stay well under EDGAR's 10 req/s limit


def convert(raw_path: Path, txt_path: Path, meta: dict):
    parser = TextExtractor()
    parser.feed(raw_path.read_text(encoding="utf-8", errors="replace"))
    body = parser.text()
    if len(body) < 500 or parser.skip_depth:
        print(
            f"  WARNING {raw_path.name}: suspiciously empty extraction "
            f"({len(body)} chars, skip_depth={parser.skip_depth}) — check the HTML"
        )
    header = (
        f"[SOURCE: SEC EDGAR | form: {meta['form']} | filed: {meta['filed']} | "
        f"accession: {meta['accession']} | url: {meta['url']}]\n\n"
    )
    txt_path.write_text(header + body, encoding="utf-8")
    print(f"  wrote   {txt_path.name} ({txt_path.stat().st_size:,} bytes)")


def main():
    tier = "core"
    for a in sys.argv[1:]:
        if a.startswith("--tier="):
            tier = a.split("=", 1)[1]
    manifest_path = HERE / f"manifest_{tier}.json"
    if not manifest_path.exists():
        sys.exit(f"{manifest_path.name} not found (the tiers are core, quickstart, mini, standard and full)")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    print(f"tier={tier}: {len(manifest['documents'])} documents")
    RAW.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    convert_only = "--convert" in sys.argv
    # The notebook builds every .txt file in docs/. Files left from another tier (or anything else) would be built
    # too, some of them the same filing under another name, so stop unless the caller says to keep them. The worked
    # example's own companions, which the notebook writes there, are fine.
    example_files = {"analyst_note.txt", "data_provider_extract.csv.txt", "board_deck_cii.txt"}
    wanted = {f"{item['slug']}.txt" for item in manifest["documents"]} | example_files
    others = sorted(p.name for p in DOCS.glob("*.txt") if p.name not in wanted)
    if others and "--keep-other-files" not in sys.argv:
        sys.exit(
            f"{DOCS} already holds {len(others)} text file(s) that are not part of tier {tier!r} "
            f"(first: {others[0]}). Empty the folder, or pass --keep-other-files to build them as well."
        )

    for item in manifest["documents"]:
        if not re.fullmatch(r"[a-z0-9_.-]+", item["slug"]) or ".." in item["slug"]:  # a file name, nothing more
            sys.exit(f"bad slug in {manifest_path.name}: {item['slug']!r}")
        raw_path = RAW / f"{item['slug']}.htm"
        txt_path = DOCS / f"{item['slug']}.txt"
        if not convert_only:
            fetch(item["url"], raw_path)
        if raw_path.exists():
            convert(raw_path, txt_path, item)
        else:
            print(f"  MISSING raw file for {item['slug']} — run without --convert")


if __name__ == "__main__":
    main()
