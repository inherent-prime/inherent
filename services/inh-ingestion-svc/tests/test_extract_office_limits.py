"""DOCX, XLSX and PPTX files that expand to far more than their upload size.

An Office file is a ZIP of XML parts, and the libraries that read it set no
limit of their own. These tests cover the package check that runs first, the
limits inside each reader, and that the bounded readers still return the same
text as the libraries do.
"""

import datetime
import io
import re
import time
import zipfile

import docx
import openpyxl
import pptx
import pytest
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from pptx.util import Inches
from temporalio.exceptions import ApplicationError

from src.temporal.activities import extract
from src.temporal.activities.docx_numbering import StyleNumbering, _to_roman
from src.temporal.activities.extract import (
    _check_office_package,
    _docx_paragraph_text,
    _extract_docx_text,
    _extract_pptx_text,
    _extract_xlsx_text,
    _open_xlsx,
    _xlsx_rows,
)

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


@pytest.fixture(autouse=True)
def cleanup_test_data():
    """These tests use no database."""
    yield


def _parts(document) -> dict[str, bytes]:
    buffer = io.BytesIO()
    document.save(buffer)
    with zipfile.ZipFile(buffer) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _pack(parts: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _docx(body: str, **extra: bytes) -> bytes:
    parts = _parts(docx.Document())
    parts["word/document.xml"] = (
        f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>'.encode()
    )
    parts.update(extra)
    return _pack(parts)


def _pptx(shapes: str = "") -> dict[str, bytes]:
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Title"
    slide.notes_slide.notes_text_frame.text = "Said aloud"
    parts = _parts(deck)
    xml = parts["ppt/slides/slide1.xml"]
    parts["ppt/slides/slide1.xml"] = xml.replace(b"</p:spTree>", shapes.encode() + b"</p:spTree>")
    return parts


def _xlsx(sheet: str | None = None) -> dict[str, bytes]:
    workbook = openpyxl.Workbook()
    workbook.active.append(["x", 3])
    parts = _parts(workbook)
    if sheet is not None:
        parts["xl/worksheets/sheet1.xml"] = f'<worksheet xmlns="{_S}">{sheet}</worksheet>'.encode()
    return parts


def _refused(extractor, content: bytes, error_type: str) -> ApplicationError:
    with pytest.raises(ApplicationError) as exc_info:
        extractor(content, "report")
    assert exc_info.value.type == error_type
    assert exc_info.value.non_retryable is True
    return exc_info.value


_EXTRACTORS = {
    "Docx": (_extract_docx_text, lambda: _parts(docx.Document())),
    "Pptx": (_extract_pptx_text, _pptx),
    "Xlsx": (_extract_xlsx_text, _xlsx),
}


@pytest.fixture(params=list(_EXTRACTORS))
def kind(request) -> str:
    return request.param


class TestPackageCheck:
    def test_large_expansion_is_refused_before_the_library_opens_it(self, kind):
        extractor, make = _EXTRACTORS[kind]
        parts = make()
        parts["media/unused.bin"] = b"\1" * (extract._MAX_OFFICE_BYTES + 1)
        content = _pack(parts)
        assert len(content) < 1_000_000

        error = _refused(extractor, content, f"{kind}ExpandedTooLarge")
        assert "report" in str(error)

    def test_too_much_xml_is_refused(self, kind, monkeypatch):
        extractor, make = _EXTRACTORS[kind]
        monkeypatch.setattr(extract, "_MAX_OFFICE_XML_BYTES", 1_000_000)
        parts = make()
        parts["custom/item.dat"] = b"<a>" + b" " * 1_000_000 + b"</a>"
        _refused(extractor, _pack(parts), f"{kind}ExpandedTooLarge")

    def test_the_same_size_of_plain_data_is_not(self, kind, monkeypatch):
        extractor, make = _EXTRACTORS[kind]
        monkeypatch.setattr(extract, "_MAX_OFFICE_XML_BYTES", 1_000_000)
        parts = make()
        parts["media/picture.png"] = b"\x89PNG" + b"</" * 1_000_000
        extractor(_pack(parts), "report")

    def test_too_many_parts_are_refused(self, kind, monkeypatch):
        extractor, make = _EXTRACTORS[kind]
        monkeypatch.setattr(extract, "_MAX_OFFICE_PARTS", 3)
        _refused(extractor, _pack(make()), f"{kind}ExpandedTooLarge")

    def test_unsupported_compression_is_refused(self, kind):
        extractor, make = _EXTRACTORS[kind]
        content = _pack(make(), zipfile.ZIP_BZIP2)
        _refused(extractor, content, f"{kind}UnsupportedCompression")

    @pytest.mark.parametrize(
        "part",
        [
            b'<?xml version="1.0" encoding="utf-7"?><a/>',
            b'<?xml version="1.0" encoding="cp500"?><a/>',
            '<?xml version="1.0"?><a/>'.encode("cp500"),
            b"<?xml " + b" " * 2_000 + b"?><a/>",
        ],
    )
    def test_xml_whose_markup_cannot_be_counted_is_refused(self, kind, part):
        extractor, make = _EXTRACTORS[kind]
        parts = make()
        parts["custom/item.xml"] = part
        _refused(extractor, _pack(parts), f"{kind}UnsupportedEncoding")

    @pytest.mark.parametrize("encoding", ["utf-8", "UTF-8", "utf-16", "iso-8859-1", "gb18030"])
    def test_ordinary_encodings_are_accepted(self, kind, encoding):
        extractor, make = _EXTRACTORS[kind]
        parts = make()
        parts["custom/item.xml"] = f'<?xml version="1.0" encoding="{encoding}"?><a/>'.encode(
            encoding
        )
        extractor(_pack(parts), "report")

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-be"])
    def test_every_kind_of_node_is_counted(self, encoding):
        xml = "<r a=\"1\" b='2'><e></e><e/><!-- c --><?p i?>text</r>"
        counted = _check_office_package(_pack({"p.xml": xml.encode(encoding)}), "Xlsx", "f")
        # 3 elements, 2 attributes, 1 comment, 1 instruction
        assert counted == {"p.xml": 7}

    def test_a_node_split_across_two_reads_is_counted(self, monkeypatch):
        monkeypatch.setattr(extract, "_OFFICE_BLOCK", 7)
        counted = _check_office_package(
            _pack({"p.xml": b"<r>" + b"<e/>" * 50 + b"</r>"}), "Xlsx", "f"
        )
        assert counted == {"p.xml": 51}

    def test_a_file_that_is_no_zip_keeps_its_own_error(self, kind):
        extractor, _ = _EXTRACTORS[kind]
        _refused(extractor, b"not a zip", f"{kind}OpenFailed")


class TestDocx:
    def test_many_empty_paragraphs_are_refused_quickly(self):
        content = _docx("<w:p/>" * (extract._MAX_OFFICE_XML_NODES + 1))
        assert len(content) < 200_000
        started = time.monotonic()
        _refused(_extract_docx_text, content, "DocxExpandedTooLarge")
        assert time.monotonic() - started < 5

    def test_many_relationships_between_many_parts_are_refused(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_DOCX_PART_LOOKUPS", 10)
        _refused(_extract_docx_text, _docx("<w:p/>"), "DocxExpandedTooLarge")

    def test_a_wide_merged_cell_is_refused(self):
        cell = '<w:tc><w:tcPr><w:gridSpan w:val="999999999"/></w:tcPr><w:p/></w:tc>'
        content = _docx(f"<w:tbl><w:tr>{cell}</w:tr></w:tbl>")
        _refused(_extract_docx_text, content, "DocxTextCapExceeded")

    def test_repeated_text_is_refused(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_DOCX_TEXT_CHARS", 1_000)
        first = '<w:tr><w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>' + (
            "x" * 100 + "</w:t></w:r></w:p></w:tc></w:tr>"
        )
        more = "<w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc></w:tr>" * 20
        content = _docx(f"<w:tbl>{first}{more}</w:tbl>")
        _refused(_extract_docx_text, content, "DocxTextCapExceeded")

    def test_mixed_children_take_linear_time(self):
        content = _docx("<w:p>" + "<w:r/><w:hyperlink/>" * 100_000 + "</w:p>")
        started = time.monotonic()
        assert _extract_docx_text(content, "report") == ""
        assert time.monotonic() - started < 10

    def test_long_vertical_merge_does_not_recurse(self):
        row = "<w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc></w:tr>"
        text = _extract_docx_text(_docx(f"<w:tbl>{row * 5_000}</w:tbl>"), "report")
        assert text.count("\n") == 5_000

    def test_paragraph_text_matches_the_library(self):
        document = docx.Document()
        paragraph = document.add_paragraph("a")
        run = paragraph.add_run("b\tc\nd")
        run.add_break(docx.enum.text.WD_BREAK.PAGE)
        for name in ("noBreakHyphen", "ptab", "cr", "sym"):
            run._r.append(OxmlElement(f"w:{name}"))
        link = OxmlElement("w:hyperlink")
        link.append(paragraph.add_run("linked")._r)
        paragraph._p.append(link)
        paragraph.add_run("after")
        inserted = OxmlElement("w:ins")
        inserted.append(paragraph.add_run("tracked")._r)
        paragraph._p.append(inserted)

        assert _docx_paragraph_text(paragraph._p) == paragraph.text
        assert "linkedafter" in paragraph.text

    def test_merged_table_matches_the_library(self):
        document = docx.Document()
        table = document.add_table(6, 5)
        for r, row in enumerate(table.rows):
            for c, cell in enumerate(row.cells):
                cell.text = f"{r}.{c}"
        table.cell(0, 0).merge(table.cell(2, 1))
        table.cell(3, 2).merge(table.cell(5, 2))
        table.cell(5, 3).merge(table.cell(5, 4))
        table.cell(1, 4).add_paragraph("second | line")

        expected = [
            "| " + " | ".join(extract._docx_escape_table_cell(c.text) for c in row.cells) + " |"
            for row in table.rows
        ]
        lines = extract._docx_table_to_markdown(table, extract._DocxBudget("f")).split("\n")
        assert [lines[0], *lines[2:]] == expected
        assert lines[1] == "| --- | --- | --- | --- | --- |"

    def test_nested_table_walk_is_unchanged(self):
        document = docx.Document()
        document.add_paragraph("before")
        document.add_table(1, 1).cell(0, 0).text = "in"
        document.add_paragraph("after")
        body = [
            (
                Paragraph(child, document).text
                if child.tag == qn("w:p")
                else Table(child, document).cell(0, 0).text
            )
            for child in document.element.body
            if child.tag in (qn("w:p"), qn("w:tbl"))
        ]
        assert body == ["before", "in", "after"]
        text = _extract_docx_text(_pack(_parts(document)), "report")
        assert text == "before\n\n| in |\n| --- |\n\nafter"


class TestStyleNumbering:
    def _document(self, styles: str):
        parts = _parts(docx.Document())
        parts["word/styles.xml"] = f'<w:styles xmlns:w="{_W}">{styles}</w:styles>'.encode()
        return docx.Document(io.BytesIO(_pack(parts)))

    @staticmethod
    def _style(name: str, *, based_on: str = "", num: str = "", attrs: str = "") -> str:
        based = f'<w:basedOn w:val="{based_on}"/>' if based_on else ""
        numbered = f'<w:pPr><w:numPr><w:numId w:val="{num}"/></w:numPr></w:pPr>' if num else ""
        return f'<w:style w:type="paragraph" w:styleId="{name}" {attrs}>{based}{numbered}</w:style>'

    def test_inherits_through_based_on(self):
        styles = StyleNumbering(
            self._document(
                self._style("A", num="7")
                + self._style("B", based_on="A")
                + self._style("C", based_on="B")
                + self._style("D")
            )
        )
        assert styles.for_style("C") == ("7", 0)
        assert styles.for_style("B") == ("7", 0)
        assert styles.for_style("D") is None

    def test_unknown_style_uses_the_default(self):
        styles = StyleNumbering(
            self._document(self._style("N", num="3", attrs='w:default="1"') + self._style("A"))
        )
        assert styles.for_style(None) == ("3", 0)
        assert styles.for_style("missing") == ("3", 0)
        assert styles.for_style("A") is None

    def test_cycle_ends(self):
        styles = StyleNumbering(
            self._document(self._style("A", based_on="B") + self._style("B", based_on="A"))
        )
        assert styles.for_style("A") is None
        assert styles.for_style("B") is None

    def test_long_chain_is_walked_once(self):
        chain = "".join(self._style(f"s{i}", based_on=f"s{i + 1}") for i in range(20_000))
        styles = StyleNumbering(self._document(chain))
        started = time.monotonic()
        for _ in range(20_000):
            assert styles.for_style("s0") is None
        assert time.monotonic() - started < 5

    def test_level_and_number_from_the_file_are_bounded(self):
        paragraph = (
            '<w:p><w:pPr><w:numPr><w:ilvl w:val="999999999"/><w:numId w:val="1"/></w:numPr></w:pPr>'
            "<w:r><w:t>text</w:t></w:r></w:p>"
        )
        assert _extract_docx_text(_docx(paragraph), "report") == "text"
        assert _to_roman(3999) == "MMMCMXCIX"
        assert _to_roman(10**9) == "1000000000"


class TestPptx:
    def test_too_many_nodes_are_refused(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_OFFICE_XML_NODES", 100_000)
        content = _pack(_pptx("<p:sp/>" * 100_000))
        _refused(_extract_pptx_text, content, "PptxExpandedTooLarge")

    def test_too_many_shapes_are_refused(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_PPTX_SHAPES", 1_000)
        _refused(_extract_pptx_text, _pack(_pptx("<p:sp/>" * 1_000)), "PptxShapeCapExceeded")

    def test_many_shapes_take_linear_time(self):
        started = time.monotonic()
        text = _extract_pptx_text(_pack(_pptx("<p:sp/>" * 20_000)), "report")
        assert time.monotonic() - started < 10
        assert text == "## Slide 1: Title\nNotes:\nSaid aloud"

    def test_a_slide_listed_twice_is_refused(self):
        parts = _pptx()
        listed = re.search(rb"<p:sldId [^>]*/>", parts["ppt/presentation.xml"])
        assert listed is not None
        again = listed.group().replace(b'id="256"', b'id="257"')
        parts["ppt/presentation.xml"] = parts["ppt/presentation.xml"].replace(
            listed.group(), listed.group() + again
        )
        _refused(_extract_pptx_text, _pack(parts), "PptxRepeatedPart")

    def test_table_rows_and_cells_are_unchanged(self):
        deck = pptx.Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        table = slide.shapes.add_table(3, 2, 0, 0, Inches(1), Inches(1)).table
        for r in range(3):
            for c in range(2):
                table.cell(r, c).text = f"{r}{c}"
        text = _extract_pptx_text(_pack(_parts(deck)), "report")
        assert text == "## Slide 1\n00 | 01\n10 | 11\n20 | 21"


class TestXlsx:
    def _rows(self, content: bytes) -> list[tuple[list, list]]:
        """What the bounded reader and openpyxl's own reader return, per sheet."""
        nodes = _check_office_package(content, "Xlsx", "f")
        ours = _open_xlsx(content, "f", nodes)
        theirs = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            assert ours.sheetnames == theirs.sheetnames
            return [
                (list(_xlsx_rows(a)), [tuple(row) for row in b.iter_rows(values_only=True)])
                for a, b in zip(ours.worksheets, theirs.worksheets, strict=True)
            ]
        finally:
            ours.close()
            theirs.close()

    def test_rows_match_the_library(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet["B2"] = "text"
        sheet["D2"] = datetime.datetime(2026, 1, 2)
        sheet["A9"] = 1.5
        sheet["C9"] = True
        sheet.merge_cells("B2:C3")
        sheet.column_dimensions["A"].width = 30
        sheet.row_dimensions[4].height = 40
        workbook.create_sheet("Empty")
        workbook.create_sheet("Last").append([1, None, 3])
        results = self._rows(_pack(_parts(workbook)))
        assert len(results) == 3
        for ours, theirs in results:
            assert ours == theirs
        assert results[0][0][1] == (None, "text", None, datetime.datetime(2026, 1, 2))

    def test_a_chart_sheet_is_skipped(self):
        workbook = openpyxl.Workbook()
        workbook.active.append(["x"])
        workbook.create_chartsheet("Chart")
        workbook.create_sheet("Last").append([1])
        text = _extract_xlsx_text(_pack(_parts(workbook)), "report")
        assert text == "## Sheet: Sheet\nx\n\n## Sheet: Last\n1"

    @pytest.mark.parametrize(
        "sheet",
        [
            '<sheetData><row r="3"><c r="B3"><v>1</v></c></row><row><c><v>2</v></c></row></sheetData>',
            '<dimension ref="A1:B2"/><sheetData><row r="1"/><row r="7"><c r="A7"><v>1</v></c></row></sheetData>',
            '<dimension ref="B2:C9"/><sheetData><row r="4"><c r="C4"><v>1</v></c></row></sheetData>',
            "<sheetData><row><c><v>1</v></c><c/><c><v>3</v></c></row><row/></sheetData>",
            '<sheetData><row r="5"><c r="A5"><v>5</v></c></row><row r="2"><c r="A2"><v>2</v></c></row></sheetData>',
            "<sheetData/>",
            "<cols><col min='1' max='2'/></cols>",
        ],
    )
    def test_unusual_sheets_match_the_library(self, sheet):
        [(ours, theirs)] = self._rows(_pack(_xlsx(sheet)))
        assert ours == theirs

    def test_blank_rows_are_limited(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_XLSX_ROWS", 1_000)
        content = _pack(_xlsx("<sheetData>" + "<row/>" * 1_001 + "</sheetData>"))
        _refused(_extract_xlsx_text, content, "XlsxRowCapExceeded")

    def test_a_jump_in_row_numbers_is_limited(self):
        content = _pack(_xlsx('<sheetData><row r="999999999"><c><v>1</v></c></row></sheetData>'))
        _refused(_extract_xlsx_text, content, "XlsxRowCapExceeded")

    def test_cells_in_one_row_are_limited(self):
        content = _pack(_xlsx("<sheetData><row>" + "<c/>" * 16_385 + "</row></sheetData>"))
        _refused(_extract_xlsx_text, content, "XlsxCellCapExceeded")

    def test_nothing_after_the_rows_is_read(self):
        rules = '<dataValidation sqref="' + "A1 " * 1_000_000 + '"/>'
        content = _pack(
            _xlsx(
                "<sheetData><row><c><v>1</v></c></row></sheetData>"
                f"<dataValidations>{rules}</dataValidations>"
            )
        )
        started = time.monotonic()
        assert _extract_xlsx_text(content, "report") == "## Sheet: Sheet\n1"
        assert time.monotonic() - started < 5

    def test_large_sheet_is_refused(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_XLSX_SHEET_NODES", 10_000)
        content = _pack(_xlsx("<a/>" * 10_000 + "<sheetData/>"))
        _refused(_extract_xlsx_text, content, "XlsxExpandedTooLarge")

    def test_large_shared_strings_are_refused_under_any_name(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_XLSX_SHEET_NODES", 10_000)
        parts = _xlsx()
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Override PartName="/media/a.png" ContentType="application/vnd.openxmlformats-'
            b'officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        )
        parts["media/a.png"] = f'<sst xmlns="{_S}">{"<si/>" * 10_001}</sst>'.encode()
        _refused(_extract_xlsx_text, _pack(parts), "XlsxExpandedTooLarge")

    @pytest.mark.parametrize(
        "name", ["xl/styles.xml", "xl/workbook.xml", "[Content_Types].xml", "docProps/core.xml"]
    )
    def test_large_parts_that_are_read_whole_are_refused(self, name, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_XLSX_OTHER_NODES", 20_000)
        parts = _xlsx()
        head, close, tail = parts[name].rpartition(b"</")
        parts[name] = head + b"<a/>" * 20_000 + close + tail
        _refused(_extract_xlsx_text, _pack(parts), "XlsxExpandedTooLarge")

    def test_large_parts_that_are_never_read_are_accepted(self, monkeypatch):
        monkeypatch.setattr(extract, "_MAX_XLSX_OTHER_NODES", 20_000)
        monkeypatch.setattr(extract, "_MAX_XLSX_SHEET_NODES", 20_000)
        parts = _xlsx()
        parts["xl/pivotCache/pivotCacheRecords1.xml"] = b"<r>" + b"<x/>" * 50_000 + b"</r>"
        assert _extract_xlsx_text(_pack(parts), "report") == "## Sheet: Sheet\nx | 3"

    def test_a_sheet_listed_twice_is_refused_before_it_is_opened(self, monkeypatch):
        parts = _xlsx()
        listed = re.search(rb"<sheet [^>]*/>", parts["xl/workbook.xml"])
        assert listed is not None
        parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
            listed.group(), listed.group() * 2
        )
        opened: list[str] = []
        monkeypatch.setattr(ReadOnlyWorksheet, "_get_size", lambda self: opened.append(self.title))
        _refused(_extract_xlsx_text, _pack(parts), "XlsxRepeatedPart")
        assert opened == []
