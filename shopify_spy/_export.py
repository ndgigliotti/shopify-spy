"""Item writers (JSONL, JSON, CSV, XLSX, XML) and the CLI's status file.

Two schemas: ``native`` writes each item as scraped, and ``unified`` writes a scraped
item's rows (one per variant, the same columns on every platform; see ``_flatten``).
JSONL, JSON and XML default to native, which matches what Scrapy's feed exporters wrote
(UTF-8, ``ensure_ascii=False``, no indentation), except that XML declares ``UTF-8``, not
Scrapy's ``utf8``, and replaces characters XML forbids. CSV is always unified; other dicts
get a column per key, nested values as JSON. XLSX is always unified too, as typed cells
(see ``_xlsx``).
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import IO, Any
from xml.sax.saxutils import XMLGenerator

from shopify_spy._flatten import COLUMNS, default_columns, flatten, item_platform
from shopify_spy._xlsx import XlsxWriter, require_xlsxwriter

logger = logging.getLogger("shopify_spy")

FORMATS: dict[str, str] = {
    ".jsonl": "jsonl",
    ".json": "json",
    ".csv": "csv",
    ".xlsx": "xlsx",
    ".xml": "xml",
}
EXTENSIONS: dict[str, str] = {v: k for k, v in FORMATS.items()}
SCHEMAS = ("native", "unified")
# Formats that hold one fixed table and so only take unified rows
UNIFIED_ONLY_FORMATS = {"csv", "xlsx"}
# An XML element name: a letter or _, then letters, digits, _, - or .
_XML_NAME = re.compile(r"[^\W\d][\w.-]*")
_XML_INVALID = re.compile(r"[^\w.-]")
# Characters XML 1.0 doesn't allow, even as character references
_XML_FORBIDDEN = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def format_for(path: str | Path, format: str | None = None) -> str:
    if format is not None:
        if format not in EXTENSIONS:
            raise ValueError(f"unknown format {format!r}; use one of {', '.join(EXTENSIONS)}")
        return format
    suffix = Path(path).suffix.lower()
    if suffix not in FORMATS:
        raise ValueError(
            f"can't tell the format of {path}; pass format='jsonl' (or json, csv, xlsx, xml)"
        )
    return FORMATS[suffix]


def schema_for(format: str, schema: str | None = None) -> str:
    """The schema a format writes: ``schema``, or the format's default when it's None."""
    if schema is None:
        return "unified" if format in UNIFIED_ONLY_FORMATS else "native"
    if schema not in SCHEMAS:
        raise ValueError(f"unknown schema {schema!r}; use native or unified")
    if schema == "native" and format in UNIFIED_ONLY_FORMATS:
        raise ValueError(
            f"{format.upper()} is always unified (a row per variant); "
            "write JSONL, JSON or XML for native items"
        )
    return schema


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_decimal_str)


def _utf8(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate (from a broken JSON escape) becomes U+FFFD, not a failed run
        return (
            text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")
        )


def _decimal_str(value: Any) -> str:
    # Unified rows have Decimal prices; anything else that isn't JSON still raises
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def unified_records(item: dict[str, Any], fields: list[str]) -> list[dict[str, Any]]:
    """The item's unified rows as records keyed by ``fields`` (repeats collapse)."""
    return [{f: row.get(f) for f in fields} for row in flatten(item) or [item]]


class ItemWriter:
    """Streams items to a file. Provisional API.

    Use as a context manager; the file is only created when the first item arrives,
    so a run without items leaves no file (like the CLI always did). ``schema``
    (see ``write_items``) picks between items as scraped and unified rows, a row per
    variant of a scraped item; ``fields`` picks a unified row's columns, which
    otherwise are ``_flatten.COLUMNS`` for scraped items of any platform (or the
    first item's keys, for other dicts). XLSX needs the ``excel`` extra and is only
    written on close.

    Each item is encoded in full before any of it is written, and a failed write is
    rolled back, so the file holds whole items only (XLSX: rows already handed to
    xlsxwriter stay).
    """

    def __init__(
        self,
        path: str | Path,
        format: str | None = None,
        *,
        fields: list[str] | None = None,
        append: bool = False,
        schema: str | None = None,
    ) -> None:
        self.path = Path(path)
        self.format = format_for(self.path, format)
        self.schema = schema_for(self.format, schema)
        if fields and self.schema == "native":
            logger.warning("fields only applies to the unified schema; writing native items")
        if append and self.format not in ("jsonl", "csv"):
            raise ValueError("append is only supported for jsonl and csv")
        if self.format == "xlsx":
            require_xlsxwriter()  # fail before any scraping
        self.fields = list(fields) if fields else None
        self.append = append
        # Items in the file (0 once a failed XLSX close removed it)
        self.count = 0
        self._file: IO[bytes] | None = None
        self._seekable = False
        # One buffer per format, reused for every item
        self._buffer = io.StringIO() if self.format == "csv" else io.BytesIO()
        self._csv = csv.writer(self._buffer) if self.format == "csv" else None
        self._xml = XMLGenerator(self._buffer, encoding="utf-8") if self.format == "xml" else None
        self._xlsx: XlsxWriter | None = None
        self._dropped: set[str] = set()
        # Columns the caller picked may leave out fields without a warning
        self._picked = self.fields is not None
        self._field_set: set[str] = set()

    def __enter__(self) -> ItemWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _open(self, item: dict[str, Any]) -> None:
        existing = self.append and self.path.exists() and self.path.stat().st_size > 0
        if existing and self.format == "jsonl" and item_platform(item):
            self._check_jsonl_schema()
        if self.schema == "unified":
            self._columns(item, existing)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.format == "xlsx":
            assert self.fields is not None
            self._xlsx = XlsxWriter(self.path, self.fields)
            return
        # Unbuffered: each item is one write, so a failed one can be cut off cleanly
        self._file = open(self.path, "ab" if self.append else "wb", buffering=0)  # noqa: SIM115
        # A pipe can't seek, so there's nothing to cut off there
        self._seekable = self._file.seekable()
        try:
            if self.format == "json":
                self._write_all(b"[\n")
            elif self.format == "xml":
                # Scrapy wrote "utf8", which ElementTree and other parsers reject
                self._write_all(b'<?xml version="1.0" encoding="UTF-8"?>\n<items>\n')
            elif self.format == "csv" and not existing:
                self._write_all(self._csv_rows([self.fields]))
            elif existing and not self._ends_with_newline():
                # Else the first new record would run on from the file's last one
                self._write_all(b"\r\n" if self.format == "csv" else b"\n")
        except BaseException:
            # Without its header the file is no use; the next write starts it again
            self._file.close()
            self._file = None
            if not existing:
                self.path.unlink(missing_ok=True)
            raise

    def _ends_with_newline(self) -> bool:
        with open(self.path, "rb") as f:
            f.seek(-1, io.SEEK_END)
            return f.read(1) == b"\n"

    def _check_jsonl_schema(self) -> None:
        """Refuse to append scraped items in one schema to a JSONL file in the other."""
        with open(self.path, encoding="utf-8") as f:
            try:
                first = json.loads(f.readline())
            except ValueError:
                return
        if not isinstance(first, dict):
            return
        if item_platform(first):
            found = "native"
        elif {"platform", "kind", "variant_id"} <= first.keys():
            found = "unified"
        else:
            return
        if found != self.schema:
            raise ValueError(
                f"{self.path} holds {found} items; append with schema={found!r} "
                f"or write {self.schema} items to a new file"
            )

    def _columns(self, item: dict[str, Any], existing: bool) -> None:
        """Settle the unified columns before the file is touched."""
        known = COLUMNS if item_platform(item) else None
        if existing and self.format == "csv":
            with open(self.path, newline="", encoding="utf-8") as f:
                header = next(csv.reader(f), None) or []
            if known and {"product", "collection", "prices"} & set(header):
                raise ValueError(
                    f"{self.path} has CSV columns from shopify-spy 0.3 or earlier "
                    "(one per item field); write the new one-row-per-variant CSV to a new file"
                )
            if self.fields is None or (header and set(self.fields) == set(header)):
                # Rows follow the header the file has, whatever order fields lists
                self.fields = header or self.fields
            elif header:
                raise ValueError(
                    f"{self.path} has the columns {', '.join(header)}, not "
                    f"{', '.join(self.fields)}; append the same fields or write to a new file"
                )
        if self.fields is None:
            self.fields = default_columns(item) or list(item.keys())
        elif known and self._picked:
            unknown = [f for f in self.fields if f not in known]
            if unknown:
                logger.warning(
                    "Field(s) not among the unified columns, left empty: %s",
                    ", ".join(unknown),
                )
        self._field_set = set(self.fields)

    def write(self, item: dict[str, Any]) -> None:
        if self._file is None and self._xlsx is None:
            self._open(item)
        fields = self.fields or []
        if self.format == "xlsx":
            assert self._xlsx is not None
            rows = self._rows(item)
            self._xlsx.write([[_xlsx_value(row.get(f)) for f in fields] for row in rows])
            self.count += 1
            return
        if self.format == "csv":
            data = self._csv_rows(
                [_csv_value(row.get(f)) for f in fields] for row in self._rows(item)
            )
        else:
            if self.schema == "unified":
                records = [{f: row.get(f) for f in fields} for row in self._rows(item)]
            else:
                records = [item]
            if self.format == "json":
                # Every item has a record, so the count says whether one came before
                data = b",\n".join(_utf8(_dumps(r)) for r in records)
                data = (b",\n" if self.count else b"") + data
            elif self.format == "jsonl":
                data = b"".join(_utf8(_dumps(r) + "\n") for r in records)
            else:
                data = b"".join(self._xml_record(r) for r in records)
        self._write_item(data)
        self.count += 1

    def _xml_record(self, record: dict[str, Any]) -> bytes:
        assert self._xml is not None and isinstance(self._buffer, io.BytesIO)
        self._buffer.seek(0)
        self._buffer.truncate()
        self._xml.startElement("item", {})
        for name, value in record.items():
            # Unified rows read like CSV cells: true/false, and empty for None
            _xml_field(self._xml, name, _csv_value(value) if self.schema == "unified" else value)
        self._xml.endElement("item")
        self._xml.characters("\n")
        self._xml.endDocument()  # only flushes
        return self._buffer.getvalue()

    def _csv_rows(self, rows: Iterable[Iterable[Any]]) -> bytes:
        assert self._csv is not None and isinstance(self._buffer, io.StringIO)
        self._buffer.seek(0)
        self._buffer.truncate()
        self._csv.writerows(rows)
        return _utf8(self._buffer.getvalue())

    def _write_item(self, data: bytes) -> None:
        assert self._file is not None
        if not self._seekable:
            self._write_all(data)
            return
        start = self._file.tell()
        try:
            self._write_all(data)
        except BaseException:
            # Cut off the partial item so the file ends on a whole one
            try:
                self._file.truncate(start)
                self._file.seek(start)
            except OSError:
                logger.exception("Could not remove a partly written item from %s", self.path)
            raise

    def _write_all(self, data: bytes) -> None:
        assert self._file is not None
        view = memoryview(data)
        while view:
            view = view[self._file.write(view) :]

    def _rows(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """The item's unified rows, warning once about fields the columns leave out."""
        rows = flatten(item) or [item]
        extra = set() if self._picked else rows[0].keys() - self._field_set - self._dropped
        if extra:
            self._dropped |= extra
            logger.warning("Columns are fixed; dropping field(s): %s", ", ".join(sorted(extra)))
        return rows

    def close(self) -> None:
        if self._xlsx is not None:
            xlsx, self._xlsx = self._xlsx, None
            try:
                xlsx.close()
            except BaseException:
                # Don't leave a half-written zip that Excel can't open
                try:
                    self.path.unlink(missing_ok=True)
                except OSError:  # still open on Windows; the close error matters more
                    logger.exception("Could not remove the partial %s", self.path)
                self.count = 0
                raise
        if self._file is None:
            return
        try:
            if self.format == "json":
                self._write_all(b"\n]")
            elif self.format == "xml":
                self._write_all(b"</items>")
        finally:
            self._file.close()
            self._file = None


def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    # Lists of strings are comma-joined, as Scrapy's CSV exporter did (image_urls);
    # other nested values are JSON, where Scrapy wrote unparseable Python reprs
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return ",".join(value)
    if isinstance(value, (dict, list, tuple)):
        return _dumps(value)
    return value


def _xlsx_value(value: Any) -> Any:
    """Scalars as they are, for typed cells; nested values as in CSV."""
    return _csv_value(value) if isinstance(value, (dict, list, tuple)) else value


def _xml_name(name: str) -> str:
    """An XML element name for a key; valid names are kept as they are.

    Keys such as JSON-LD's ``@type`` aren't valid names; their invalid characters
    become ``_``.
    """
    if _XML_NAME.fullmatch(name):
        return name
    name = _XML_INVALID.sub("_", name)
    return name if _XML_NAME.fullmatch(name) else f"_{name}"


def _xml_field(xml: XMLGenerator, name: str, value: Any) -> None:
    name = _xml_name(name)
    xml.startElement(name, {})
    if isinstance(value, dict):
        for sub, v in value.items():
            _xml_field(xml, str(sub), v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _xml_field(xml, "value", v)
    else:
        text = value if isinstance(value, str) else str(value)
        xml.characters(_XML_FORBIDDEN.sub("\ufffd", text))
    xml.endElement(name)


def write_items(
    items: Iterable[dict[str, Any]],
    path: str | Path,
    *,
    format: str | None = None,
    fields: list[str] | None = None,
    append: bool = False,
    schema: str | None = None,
) -> int:
    """Write items to a file, streaming; return how many were written.

    ``items`` can be any iterable, including a run from ``scrape()``. The format
    comes from the extension (.jsonl, .json, .csv, .xlsx, .xml) unless ``format`` is given.
    ``append=True`` adds to an existing JSONL or CSV file. CSV keeps its header and
    writes rows in its column order; ``fields`` naming other columns raises
    ValueError, as does a 0.3.0 CSV of scraped items, which had a column per item
    field. JSONL refuses scraped items in the other schema.

    ``schema="native"`` writes each item as scraped; ``schema="unified"`` writes one
    row per product variant (WooCommerce: per variation; Magento: per configurable
    variant; BigCommerce: per variant; generic: per ``hasVariant`` entry or per
    offer; Wix: per ``productItems`` entry; collections and products without
    variants: one row), every value a scalar, with the same columns on every
    platform and a ``platform`` column.
    JSONL, JSON and XML default to native; CSV and XLSX are always unified
    (``schema="native"`` raises ValueError). ``fields`` picks a unified row's
    columns. Dicts that aren't scraped items, such as ``summarize().asdict()``, get
    a column per key of the first one. Returns the number of items, not rows. No
    file is created when there are no items.

    XLSX (needs ``pip install 'shopify-spy[excel]'``) has the unified rows as typed
    cells: prices, counts and ratings are numbers, booleans are booleans, timestamps
    are dates in UTC, and IDs and other text are strings (never formulas), cut at
    Excel's 32,767-character cell limit. The header is frozen and filterable; past
    Excel's 1,048,576 rows the items continue on a new sheet. Rows wait in a temporary
    folder next to the file (``<name>.tmp-*``, deleted on close) and the workbook is
    built when the writer closes (a failure there removes the partial file), so a
    killed process leaves no usable file; write JSONL for long runs and convert it
    afterwards.

    XML has a UTF-8 declaration, and characters XML 1.0 forbids (control characters
    other than tab and newlines, U+FFFE, U+FFFF, lone surrogates) become U+FFFD.

    A write that fails partway is cut off, so the file ends on the last whole item.
    """
    with ItemWriter(path, format, fields=fields, append=append, schema=schema) as writer:
        for item in items:
            writer.write(item)
        return writer.count


def write_status(
    path: str | Path,
    stores: list[Any],
    *,
    finish_reason: str,
    duration: float,
    log_file: str | None,
    skipped_urls: list[str] | None = None,
    output_error: str | None = None,
    items_written: int | None = None,
    data_file: str | None = None,
) -> None:
    """Write the CLI's per-run status file, ``status/<name>_status.json`` (provisional API).

    Per-URL ``status`` strings are the CLI's labels; ``code`` is the StoreStatus.
    ``output_error`` says why the data file couldn't be written (None when it was), and
    ``items_written`` how many items the data file holds; it falls short of
    ``items_scraped`` when a write failed. ``products_from`` names the host a Shopify
    store's products came from when its own /products.json was a 404, or is
    "product pages" for a PrestaShop store read from its product pages rather than
    its category listings or a Wix store whose catalog API gave none (None
    otherwise), and
    ``identity_changes`` how often the store switched browser profile after a refusal.
    ``hint`` is ``StoreResult.hint`` (None when there is none), and ``stop_note`` is
    ``StoreResult.stop_note``: why part of the catalog couldn't be read, None when
    nothing is known missing or for an invalid URL. ``platform`` is the
    adapter that ran (``"auto"`` when detection reached no verdict) and ``detection``
    is ``StoreResult.detection``: "detected", "not_detected" (read as generic),
    "failed", or None when the platform was given; both are None for an invalid URL.
    A detected BigCommerce store whose homepage exposes no API token has ``platform``
    "generic" with ``detection`` "detected", and its ``hint`` says why.
    ``detection_seconds`` is ``StoreResult.detection_seconds`` rounded to 0.1 s.
    ``proxy`` (``scheme://host:port``, no credentials), ``proxy_line`` (its 1-based
    line in the proxy file or list) and ``proxy_changes`` are the store's
    ``StoreResult`` fields: None, None and 0 without a proxy list.
    ``complete``, ``finish_reason``, ``suggested_platform`` and ``robots_unreachable``
    are the store's ``StoreResult`` fields. ``data_file`` is the data file's absolute
    path, or None when none was written.
    """
    entries = [
        {
            "url": s.input_url,
            "items": s.items,
            "status": s.status.label,
            "code": s.status.value,
            "platform": s.platform,
            "detection": s.detection,
            "detection_seconds": (
                None if s.detection_seconds is None else round(s.detection_seconds, 1)
            ),
            "products_from": s.products_from,
            "identity_changes": s.identity_changes,
            "proxy": s.proxy,
            "proxy_line": s.proxy_line,
            "proxy_changes": s.proxy_changes,
            "hint": s.hint,
            "stop_note": s.stop_note,
            "complete": s.complete,
            "finish_reason": s.finish_reason,
            "suggested_platform": s.suggested_platform,
            "robots_unreachable": list(s.robots_unreachable),
        }
        for s in stores
    ]
    entries += [
        {
            "url": u,
            "items": 0,
            "status": "invalid URL",
            "code": "invalid_url",
            "platform": None,
            "detection": None,
            "detection_seconds": None,
            "products_from": None,
            "identity_changes": 0,
            "proxy": None,
            "proxy_line": None,
            "proxy_changes": 0,
            "hint": None,
            "stop_note": None,
            "complete": False,
            "finish_reason": None,
            "suggested_platform": None,
            "robots_unreachable": [],
        }
        for u in skipped_urls or []
    ]
    data = {
        "items_scraped": sum(s.items for s in stores),
        "items_written": items_written,
        "data_file": data_file,
        "urls": entries,
        "finish_reason": finish_reason,
        "duration_seconds": round(duration, 1),
        "log_file": log_file,
        "output_error": output_error,
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
