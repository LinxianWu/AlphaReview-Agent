"""Consistent HTML, DOCX, and PDF exports from one validated report/facts snapshot."""

from __future__ import annotations

import io
import logging
import os
from collections.abc import Iterable, Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path
from typing import Any
from uuid import uuid4

from .facts import FactSnapshotService, FactsSnapshot
from .reporting import GeneratedReport


@dataclass(frozen=True)
class DocumentExportResult:
    format: str
    success: bool
    path: Path | None
    facts_version: str
    report_version: str
    fallback_path: Path | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        for key in ("path", "fallback_path"):
            result[key] = str(result[key]) if result[key] else None
        return result


class DocumentExportService:
    """Exports only when report.facts_version equals the supplied FactsSnapshot."""

    def _validate_source(
        self, report: GeneratedReport | Mapping[str, Any], facts: FactsSnapshot | Mapping[str, Any]
    ) -> tuple[dict[str, Any], FactsSnapshot]:
        snapshot = FactSnapshotService().ensure(facts)
        report_map = report.to_dict() if hasattr(report, "to_dict") else dict(report)
        if str(report_map.get("facts_version") or "") != snapshot.facts_version:
            raise ValueError("Refusing export: report and facts snapshot versions differ")
        if not report_map.get("html"):
            raise ValueError("Refusing export: report has no HTML source")
        return report_map, snapshot

    @staticmethod
    def _write_text(path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
        return path

    @staticmethod
    def _chart_records(
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None,
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for item in chart_paths or ():
            metadata = dict(item) if isinstance(item, Mapping) else {}
            candidate = (
                metadata.get("path")
                or metadata.get("png_path")
                or metadata.get("asset_path")
                if metadata
                else item
            )
            if not candidate:
                continue
            path = Path(str(candidate))
            if not path.exists() or path.suffix.lower() != ".png":
                continue
            records.append(
                {
                    **metadata,
                    "name": str(
                        metadata.get("name")
                        or metadata.get("title")
                        or metadata.get("code")
                        or "K线图"
                    ),
                    "path": path,
                }
            )
        return records

    @staticmethod
    def _chart_rows(
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None,
    ) -> list[tuple[str, Path]]:
        return [
            (str(item["name"]), Path(item["path"]))
            for item in DocumentExportService._chart_records(chart_paths)
        ]

    def export_html(
        self,
        report: GeneratedReport | Mapping[str, Any],
        facts: FactsSnapshot | Mapping[str, Any],
        path: str | Path,
    ) -> DocumentExportResult:
        report_map, snapshot = self._validate_source(report, facts)
        target = Path(path)
        css = """
@page{size:A4 portrait;margin:16mm 16mm 18mm}
:root{--ink:#172033;--muted:#5d6b82;--navy:#17365d;--blue:#2f75b5;--line:#d8e0ea;--soft:#f3f7fb;--callout:#eaf2f8}
*{box-sizing:border-box} body{font-family:Arial,'Microsoft YaHei','PingFang SC',sans-serif;color:var(--ink);line-height:1.75;font-size:10.5pt}
article{max-width:178mm;margin:auto}.report-cover{text-align:center;border-bottom:2px solid var(--navy);padding:4mm 0 5mm;margin-bottom:6mm}
h1{font-size:24pt;letter-spacing:.5pt;color:var(--navy);margin:0 0 2mm;font-weight:700}h2{font-size:15pt;color:var(--navy);margin:9mm 0 3mm;padding:0 0 2mm;border-bottom:1.2px solid #9fbad0}
h3{font-size:12pt;color:#1f4e79;margin:5mm 0 1.5mm}.subtitle{color:var(--muted);font-size:9.5pt;margin:0}.core-judgment .callout{background:var(--callout);border-left:4px solid var(--blue);padding:3.5mm 4mm;margin:0 0 4mm}.core-judgment h2{margin-top:0}.core-judgment p{margin:0}
p{margin:0 0 3.5mm;text-align:justify}ul{padding-left:5mm;margin:2mm 0 4mm}li{margin:1.2mm 0}table{width:100%;border-collapse:collapse;margin:3mm 0 5mm;font-size:9pt;page-break-inside:avoid}th,td{border:1px solid var(--line);padding:2mm 2.2mm;text-align:left;vertical-align:top}th{background:#dce6f1;color:#17365d;font-weight:700}tr:nth-child(even) td{background:#f8fafc}.ai-brief{background:#fafbfd;border:1px solid var(--line);padding:3mm 4mm;margin:4mm 0}.ai-brief h3{margin-top:0}.data-note{color:var(--muted);font-size:9.5pt}.source-label{font-size:9pt;font-weight:700;margin-bottom:0}.source-links,.news-links{font-size:8.5pt;line-height:1.45}.news-links{padding-left:4mm}a{color:#1d4ed8;word-break:break-all}.market-review>section{break-inside:auto}
"""
        html = f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="facts-version" content="{escape(snapshot.facts_version)}"><meta name="report-version" content="{escape(str(report_map.get("report_version") or ""))}"><style>{css}</style></head><body>{report_map["html"]}</body></html>'
        self._write_text(target, html)
        return DocumentExportResult(
            "html",
            True,
            target,
            snapshot.facts_version,
            str(report_map.get("report_version") or ""),
        )

    def export_docx(
        self,
        report: GeneratedReport | Mapping[str, Any],
        facts: FactsSnapshot | Mapping[str, Any],
        path: str | Path,
        *,
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None = None,
    ) -> DocumentExportResult:
        """Export an A4 portrait research report with compact two-chart pages."""

        report_map, snapshot = self._validate_source(report, facts)
        target = Path(path)
        try:
            from docx import Document
            from docx.enum.style import WD_STYLE_TYPE
            from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
            from docx.enum.text import WD_ALIGN_PARAGRAPH
            from docx.oxml import OxmlElement
            from docx.oxml.ns import qn
            from docx.shared import Cm, Inches, Pt, RGBColor
        except ImportError:
            return DocumentExportResult(
                "docx",
                False,
                None,
                snapshot.facts_version,
                str(report_map.get("report_version") or ""),
                None,
                "python-docx is not installed; HTML export is available",
            )

        def set_run_font(
            run: Any,
            size: float,
            *,
            bold: bool = False,
            color: str | None = None,
            east_asia: str = "宋体",
        ) -> None:
            run.font.name = "Arial"
            run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), east_asia)
            run.font.size = Pt(size)
            run.bold = bold
            if color:
                run.font.color.rgb = RGBColor.from_string(color)

        def shade(cell: Any, fill: str) -> None:
            properties = cell._tc.get_or_add_tcPr()
            shading = properties.find(qn("w:shd"))
            if shading is None:
                shading = OxmlElement("w:shd")
                properties.append(shading)
            shading.set(qn("w:fill"), fill)

        def set_cell_margin(cell: Any, *, top: int = 70, start: int = 90, bottom: int = 70, end: int = 90) -> None:
            tc = cell._tc
            tc_pr = tc.get_or_add_tcPr()
            tc_mar = tc_pr.first_child_found_in("w:tcMar")
            if tc_mar is None:
                tc_mar = OxmlElement("w:tcMar")
                tc_pr.append(tc_mar)
            for margin, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
                node = tc_mar.find(qn(f"w:{margin}"))
                if node is None:
                    node = OxmlElement(f"w:{margin}")
                    tc_mar.append(node)
                node.set(qn("w:w"), str(value))
                node.set(qn("w:type"), "dxa")

        def keep_row_together(row: Any) -> None:
            properties = row._tr.get_or_add_trPr()
            if properties.find(qn("w:cantSplit")) is None:
                properties.append(OxmlElement("w:cantSplit"))

        def set_cell_text(
            cell: Any,
            value: str,
            *,
            bold: bool = False,
            color: str | None = None,
            size: float = 8.5,
            align: Any | None = None,
        ) -> None:
            cell.text = ""
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_after = Pt(0)
            paragraph.paragraph_format.line_spacing = 1.05
            if align is not None:
                paragraph.alignment = align
            run = paragraph.add_run(value)
            set_run_font(run, size, bold=bold, color=color)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margin(cell)

        def add_markdown_table(lines: list[str]) -> None:
            if len(lines) < 2:
                return
            parsed = [
                [part.strip() for part in line.strip().strip("|").split("|")]
                for line in lines
            ]
            headers = parsed[0]
            body = [row for row in parsed[2:] if any(row)]
            table = document.add_table(rows=1, cols=len(headers))
            table.style = "Table Grid"
            table.autofit = True
            keep_row_together(table.rows[0])
            for index, header in enumerate(headers):
                cell = table.rows[0].cells[index]
                shade(cell, "17365D")
                set_cell_text(cell, header, bold=True, color="FFFFFF", size=8.3)
            for row_index, row in enumerate(body):
                cells = table.add_row().cells
                keep_row_together(table.rows[-1])
                if row_index % 2:
                    for cell in cells:
                        shade(cell, "F5F8FB")
                for index in range(len(headers)):
                    value = row[index] if index < len(row) else ""
                    set_cell_text(cells[index], value)
            spacer = document.add_paragraph()
            spacer.paragraph_format.space_after = Pt(0)
            spacer.paragraph_format.space_before = Pt(0)

        def add_callout(text: str) -> None:
            table = document.add_table(rows=1, cols=1)
            table.autofit = False
            cell = table.cell(0, 0)
            shade(cell, "EAF2F8")
            set_cell_text(cell, text, size=9.3, color="172033")
            properties = cell._tc.get_or_add_tcPr()
            borders = properties.first_child_found_in("w:tcBorders")
            if borders is None:
                borders = OxmlElement("w:tcBorders")
                properties.append(borders)
            left_border = OxmlElement("w:left")
            left_border.set(qn("w:val"), "single")
            left_border.set(qn("w:sz"), "20")
            left_border.set(qn("w:color"), "2F75B5")
            borders.append(left_border)
            document.add_paragraph().paragraph_format.space_after = Pt(0)

        def add_paragraph(text: str, *, bullet: bool = False, callout: bool = False) -> None:
            if callout:
                add_callout(text)
                return
            paragraph = document.add_paragraph(style="List Bullet" if bullet else "BodyCN")
            paragraph.paragraph_format.space_after = Pt(3)
            paragraph.paragraph_format.line_spacing = 1.25
            paragraph.paragraph_format.widow_control = True
            if not bullet:
                paragraph.paragraph_format.first_line_indent = Cm(0.74)
            run = paragraph.add_run(text)
            set_run_font(run, 9.5)

        def add_markdown_content(markdown: str) -> None:
            lines = markdown.splitlines()
            position = 0
            while position < len(lines):
                line = lines[position].strip()
                if not line or line.startswith("## ") or line.startswith("<!--"):
                    position += 1
                    continue
                if line.startswith("### "):
                    heading = document.add_heading(line[4:], level=2)
                    heading.paragraph_format.space_before = Pt(6)
                    heading.paragraph_format.space_after = Pt(3)
                    heading.paragraph_format.keep_with_next = True
                    for run in heading.runs:
                        set_run_font(run, 11.5, bold=True, color="1F4E79")
                    position += 1
                    continue
                if line.startswith("|"):
                    table_lines: list[str] = []
                    while position < len(lines) and lines[position].strip().startswith("|"):
                        table_lines.append(lines[position].strip())
                        position += 1
                    add_markdown_table(table_lines)
                    continue
                if line.startswith("> "):
                    add_paragraph(line[2:].strip(), callout=True)
                elif line.startswith("- "):
                    add_paragraph(line[2:].strip(), bullet=True)
                elif line in {"风险提示", "次日观察"}:
                    paragraph = document.add_paragraph()
                    paragraph.paragraph_format.space_after = Pt(2)
                    paragraph.paragraph_format.keep_with_next = True
                    set_run_font(paragraph.add_run(line), 9.5, bold=True, color="1F4E79")
                else:
                    add_paragraph(line)
                position += 1

        def percentage(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def heat_fill(change: float | None, *, max_abs: float = 9.0) -> tuple[str, str]:
            if change is None:
                return "EEF2F6", "5D6B82"
            strength = min(abs(change), max_abs) / max_abs
            if change >= 0:
                palette = ("FDECEC", "F8CBCB", "F29A9A", "D94B4B")
            else:
                palette = ("E8F5EE", "C5E6D4", "8FC9AA", "3A9B69")
            index = min(3, int(strength * 4))
            return palette[index], "7F1D1D" if change >= 0 else "14532D"

        def add_global_market_heatmap() -> None:
            market_rows = snapshot.payload.get("market")
            if not isinstance(market_rows, list):
                return
            markets_by_code = {
                str(item.get("code") or ""): item
                for item in market_rows
                if isinstance(item, Mapping) and item.get("code")
            }
            market_order = (
                ("000001.SH", "A股", "上证指数"),
                ("000300.SH", "A股", "沪深300"),
                ("000688.SH", "A股", "科创50"),
                ("399001.SZ", "A股", "深证成指"),
                ("399006.SZ", "A股", "创业板指"),
                ("HSTECH.HI", "港股", "恒生科技"),
                ("SPX.GI", "美股", "标普500"),
                ("DJI.GI", "美股", "道琼斯"),
                ("NDX.GI", "美股", "纳指100"),
                ("SOX.GI", "美股", "费城半导体"),
            )
            selected = [
                (markets_by_code[code], region, fallback_name)
                for code, region, fallback_name in market_order
                if code in markets_by_code
            ]
            if not selected:
                return

            label = document.add_paragraph()
            label.alignment = WD_ALIGN_PARAGRAPH.CENTER
            label.paragraph_format.space_before = Pt(1)
            label.paragraph_format.space_after = Pt(4)
            set_run_font(
                label.add_run("全球主流市场热力（A股 / 港股 / 美股）"),
                9,
                bold=True,
                color="5D6B82",
            )
            columns = 5
            rows_needed = (len(selected) + columns - 1) // columns
            table = document.add_table(rows=rows_needed, cols=columns)
            table.autofit = False
            for row in table.rows:
                row.height = Cm(1.05)
                row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
                keep_row_together(row)
            for index, (item, region, fallback_name) in enumerate(selected):
                cell = table.cell(index // columns, index % columns)
                change = percentage(item.get("pct_change", item.get("change_pct")))
                fill, color = heat_fill(change, max_abs=4.0)
                shade(cell, fill)
                name = str(item.get("name") or fallback_name)
                change_text = f"{change:+.2f}%" if change is not None else "--"
                set_cell_text(
                    cell,
                    f"{region}｜{name[:8]}\n{change_text}",
                    bold=True,
                    color=color,
                    size=7.5,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                )
            for index in range(len(selected), rows_needed * columns):
                shade(table.cell(index // columns, index % columns), "F5F7FA")

            review_date = str(snapshot.payload.get("review_date") or "--")
            us_date = str(snapshot.payload.get("overseas_market_as_of") or review_date)
            hk_date = str(snapshot.payload.get("hong_kong_market_as_of") or review_date)
            note = document.add_paragraph()
            note.alignment = WD_ALIGN_PARAGRAPH.CENTER
            note.paragraph_format.space_before = Pt(2)
            note.paragraph_format.space_after = Pt(5)
            set_run_font(
                note.add_run(
                    f"红色表示上涨，绿色表示下跌；A股 {review_date}，港股 {hk_date}，美股 {us_date}。"
                ),
                7.5,
                color="7A8699",
            )

        def add_heatmap() -> None:
            ranking = snapshot.payload.get("ranking")
            ranking_map = ranking if isinstance(ranking, Mapping) else {}
            candidates: list[Mapping[str, Any]] = []
            for key in ("top_gainers", "top_losers"):
                values = ranking_map.get(key, [])
                if isinstance(values, list):
                    candidates.extend(item for item in values[:10] if isinstance(item, Mapping))
            unique: list[Mapping[str, Any]] = []
            seen: set[str] = set()
            for item in candidates:
                code = str(item.get("code") or item.get("name") or "")
                if code and code not in seen:
                    unique.append(item)
                    seen.add(code)
            if not unique:
                return
            label = document.add_paragraph()
            label.alignment = WD_ALIGN_PARAGRAPH.CENTER
            label.paragraph_format.space_before = Pt(1)
            label.paragraph_format.space_after = Pt(4)
            set_run_font(label.add_run("市场强弱热力（行业 / 概念样本）"), 9, bold=True, color="5D6B82")
            columns = 5
            rows_needed = (len(unique) + columns - 1) // columns
            table = document.add_table(rows=rows_needed, cols=columns)
            table.autofit = False
            for row in table.rows:
                row.height = Cm(1.05)
                row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
                keep_row_together(row)
            for index, item in enumerate(unique):
                cell = table.cell(index // columns, index % columns)
                change = percentage(item.get("change_pct"))
                fill, color = heat_fill(change)
                shade(cell, fill)
                name = str(item.get("name") or item.get("code") or "--")
                change_text = f"{change:+.2f}%" if change is not None else "--"
                set_cell_text(
                    cell,
                    f"{name[:10]}\n{change_text}",
                    bold=True,
                    color=color,
                    size=7.8,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                )
            for index in range(len(unique), rows_needed * columns):
                shade(table.cell(index // columns, index % columns), "F5F7FA")
            note = document.add_paragraph()
            note.alignment = WD_ALIGN_PARAGRAPH.CENTER
            note.paragraph_format.space_before = Pt(2)
            note.paragraph_format.space_after = Pt(6)
            set_run_font(note.add_run("红色表示上涨，绿色表示下跌；仅展示事实快照中的强弱样本。"), 7.5, color="7A8699")

        def add_page_number(paragraph: Any) -> None:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            set_run_font(paragraph.add_run("市场复盘终端  |  "), 7.5, color="7A8699")
            begin = OxmlElement("w:fldChar")
            begin.set(qn("w:fldCharType"), "begin")
            instruction = OxmlElement("w:instrText")
            instruction.set(qn("xml:space"), "preserve")
            instruction.text = " PAGE "
            separate = OxmlElement("w:fldChar")
            separate.set(qn("w:fldCharType"), "separate")
            end = OxmlElement("w:fldChar")
            end.set(qn("w:fldCharType"), "end")
            run = paragraph.add_run()
            run._r.extend((begin, instruction, separate, end))

        def technical_note(item: Mapping[str, Any]) -> str:
            """Explain a chart with deterministic indicators, in the reference-report style."""
            technical = item.get("technical")
            data = technical if isinstance(technical, Mapping) else {}
            name = str(item.get("name") or data.get("name") or "该标的")
            trend = {
                "up": "上行",
                "down": "下行",
                "range": "震荡",
                "insufficient_data": "数据不足",
            }.get(str(data.get("trend") or ""), str(data.get("trend") or "未判定"))
            close = percentage(data.get("close"))
            supports = data.get("supports") if isinstance(data.get("supports"), list) else []
            resistances = data.get("resistances") if isinstance(data.get("resistances"), list) else []
            moving = data.get("moving_averages") if isinstance(data.get("moving_averages"), Mapping) else {}
            ma5 = percentage(moving.get("ma_5"))
            ma10 = percentage(moving.get("ma_10"))
            ma20 = percentage(moving.get("ma_20"))
            short_ma = [value for value in (ma5, ma10, ma20) if value is not None]
            close_relation = "均线数据待补充"
            if close is not None and short_ma:
                above = sum(close >= value for value in short_ma)
                if above == len(short_ma):
                    close_relation = "收盘位于MA5、MA10和MA20上方"
                elif above == 0:
                    close_relation = "收盘位于MA5、MA10和MA20下方"
                else:
                    close_relation = f"收盘仅站上{above}条短期均线"
            support_values = [value for raw in supports[:2] if (value := percentage(raw)) is not None]
            resistance_values = [value for raw in resistances[:2] if (value := percentage(raw)) is not None]
            support_text = "、".join(f"{value:.2f}" for value in support_values) or "待补充"
            resistance_text = "、".join(f"{value:.2f}" for value in resistance_values) or "待补充"
            close_text = f"{close:.2f}" if close is not None else "待补充"
            condition = (
                "若能在首道支撑上方企稳并重新收复首道压力，才可将反弹视作进一步确认；"
                if trend == "下行"
                else "若回踩不破首道支撑且量价保持稳定，可继续观察趋势延续；"
                if trend == "上行"
                else "后续应以突破压力或跌破支撑作为方向确认条件；"
            )
            return (
                f"{name}日K｜收盘{close_text}，技术状态为{trend}，{close_relation}。"
                f"下方先看{support_text}支撑，上方关注{resistance_text}压力；{condition}"
                "图中均线、成交量及支撑/压力位均由真实OHLCV数据确定性计算，不构成交易指令。"
            )

        chart_records = self._chart_records(chart_paths)
        chart_buckets: dict[str, list[dict[str, Any]]] = {
            "一、市场全景与交易特征": [],
            "三、当日结构拆解": [],
            "四、重点方向技术观察": [],
            "五、领涨与弱势方向": [],
            "六、海外市场与跨市场观察": [],
        }
        core_charts = [item for item in chart_records if "核心" in str(item.get("group") or "")]
        overseas_charts = [
            item
            for item in chart_records
            if "海外" in str(item.get("group") or "") or "港股" in str(item.get("group") or "")
        ]
        sector_charts = [item for item in chart_records if item not in core_charts and item not in overseas_charts]
        chart_buckets["一、市场全景与交易特征"] = core_charts[:1]
        chart_buckets["三、当日结构拆解"] = core_charts[1:]
        chart_buckets["四、重点方向技术观察"] = sector_charts[:3]
        chart_buckets["五、领涨与弱势方向"] = sector_charts[3:]
        chart_buckets["六、海外市场与跨市场观察"] = overseas_charts
        chart_counter = 0

        def add_chart_blocks(items: list[Mapping[str, Any]]) -> None:
            """Place a small chart cluster immediately after the relevant analysis section."""
            nonlocal chart_counter
            for local_index, item in enumerate(items):
                if local_index and local_index % 2 == 0:
                    document.add_page_break()
                chart_counter += 1
                caption = document.add_paragraph(style="CaptionCN")
                caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
                caption.paragraph_format.space_before = Pt(3)
                caption.paragraph_format.space_after = Pt(1)
                caption.paragraph_format.keep_with_next = True
                group = str(item.get("group") or "未分组")
                set_run_font(
                    caption.add_run(f"图{chart_counter}｜{item['name']}日K线与技术位置（{group}）"),
                    8.8,
                    bold=True,
                    color="1F4E79",
                )
                picture = document.add_picture(str(item["path"]), width=Inches(6.45))
                picture.alignment = WD_ALIGN_PARAGRAPH.CENTER
                note = document.add_paragraph(style="CaptionCN")
                note.paragraph_format.space_before = Pt(0)
                note.paragraph_format.space_after = Pt(4)
                note.paragraph_format.line_spacing = 1.05
                set_run_font(note.add_run(technical_note(item)), 7.7, color="5D6B82")

        def cover_takeaways() -> list[str]:
            ranking = snapshot.payload.get("ranking")
            ranking_map = ranking if isinstance(ranking, Mapping) else {}
            gainers = ranking_map.get("top_gainers") if isinstance(ranking_map.get("top_gainers"), list) else []
            losers = ranking_map.get("top_losers") if isinstance(ranking_map.get("top_losers"), list) else []
            strong = str(gainers[0].get("name") or "强势方向") if gainers else "强势方向"
            weak = str(losers[0].get("name") or "弱势方向") if losers else "弱势方向"
            overseas_note = (
                "海外与港股OHLC已取得时将纳入图表验证。"
                if overseas_charts
                else "海外与港股OHLC未取得时不生成模拟K线，跨市场判断保持审慎。"
            )
            return [
                "仓位立场：以中性风险预算为基准，单日市场表现不足以单独触发趋势仓位调整。",
                f"配置取舍：强势样本集中于{strong}，弱势样本以{weak}为代表；关注结构扩散与回踩承接，而非追逐单日涨幅。",
                "执行纪律：支撑、压力与短期均线是下一交易日的验证条件；仓位调整仍需同时满足流动性、公告与风险预算约束。",
                f"风险边界：{overseas_note}",
            ]

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            document = Document()
            section = document.sections[0]
            section.page_width, section.page_height = Cm(21), Cm(29.7)
            section.top_margin, section.bottom_margin = Cm(1.35), Cm(1.25)
            section.left_margin, section.right_margin = Cm(1.45), Cm(1.45)
            section.header_distance, section.footer_distance = Cm(0.55), Cm(0.55)

            normal = document.styles["Normal"]
            normal.font.name = "Arial"
            normal._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
            normal.font.size = Pt(9.5)
            normal.paragraph_format.line_spacing = 1.25
            normal.paragraph_format.space_after = Pt(3)
            for style_name, size, color in (
                ("Title", 24, "17365D"),
                ("Heading 1", 15, "17365D"),
                ("Heading 2", 11.5, "1F4E79"),
            ):
                style = document.styles[style_name]
                style.font.name = "Arial"
                style._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
                style.font.size = Pt(size)
                style.font.color.rgb = RGBColor.from_string(color)

            body_style = document.styles.add_style("BodyCN", WD_STYLE_TYPE.PARAGRAPH)
            body_style.base_style = normal
            body_style.font.name = "Arial"
            body_style._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
            body_style.font.size = Pt(9.5)
            body_style.paragraph_format.line_spacing = 1.25
            body_style.paragraph_format.space_after = Pt(3)
            caption_style = document.styles.add_style("CaptionCN", WD_STYLE_TYPE.PARAGRAPH)
            caption_style.base_style = normal
            caption_style.font.name = "Arial"
            caption_style._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
            caption_style.font.size = Pt(8.2)
            caption_style.paragraph_format.space_after = Pt(2)

            header = section.header.paragraphs[0]
            header.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            set_run_font(header.add_run("A股市场复盘｜内部研究"), 7.5, color="A0A8B5")
            add_page_number(section.footer.paragraphs[0])

            review_date = str(snapshot.payload.get("review_date") or "")
            pretty_date = review_date
            try:
                year, month, day = (int(part) for part in review_date.split("-"))
                pretty_date = f"{year}年{month}月{day}日"
            except (TypeError, ValueError):
                pass
            date_line = document.add_paragraph()
            date_line.alignment = WD_ALIGN_PARAGRAPH.CENTER
            date_line.paragraph_format.space_after = Pt(3)
            set_run_font(date_line.add_run(pretty_date), 9, bold=True, color="2F75B5")
            title = document.add_paragraph()
            title.alignment = WD_ALIGN_PARAGRAPH.CENTER
            title.paragraph_format.space_after = Pt(4)
            set_run_font(title.add_run("A股市场复盘报告"), 24, bold=True, color="17365D")
            subtitle = document.add_paragraph()
            subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
            subtitle.paragraph_format.space_after = Pt(8)
            set_run_font(
                subtitle.add_run("收盘复盘｜量价、结构、技术位置与跨市场观察"),
                9,
                color="7A8699",
            )
            divider = document.add_paragraph()
            divider.paragraph_format.space_after = Pt(5)
            divider_pr = divider._p.get_or_add_pPr()
            borders = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            bottom.set(qn("w:val"), "single")
            bottom.set(qn("w:sz"), "16")
            bottom.set(qn("w:color"), "17365D")
            borders.append(bottom)
            divider_pr.append(borders)
            add_global_market_heatmap()
            add_heatmap()

            started_body = False
            inserted_chart_ids: set[int] = set()
            for item in report_map.get("sections") or []:
                section_map = item if isinstance(item, Mapping) else {}
                section_title = str(section_map.get("title") or "")
                if not section_title:
                    continue
                if section_title == "核心观点":
                    heading = document.add_paragraph()
                    heading.paragraph_format.space_before = Pt(2)
                    heading.paragraph_format.space_after = Pt(3)
                    heading.paragraph_format.keep_with_next = True
                    set_run_font(heading.add_run("核心观点"), 11.5, bold=True, color="1F4E79")
                    add_markdown_content(str(section_map.get("markdown") or ""))
                    for takeaway in cover_takeaways():
                        add_paragraph(takeaway, bullet=True)
                    continue
                if not started_body:
                    document.add_page_break()
                    started_body = True
                heading = document.add_heading(section_title, level=1)
                heading.paragraph_format.space_before = Pt(7)
                heading.paragraph_format.space_after = Pt(4)
                heading.paragraph_format.keep_with_next = True
                for run in heading.runs:
                    set_run_font(run, 15, bold=True, color="17365D")
                add_markdown_content(str(section_map.get("markdown") or ""))
                scoped_charts = chart_buckets.get(section_title, [])
                if scoped_charts:
                    add_chart_blocks(scoped_charts)
                    inserted_chart_ids.update(id(chart) for chart in scoped_charts)

            remaining_charts = [chart for chart in chart_records if id(chart) not in inserted_chart_ids]
            if remaining_charts:
                document.add_page_break()
                chart_heading = document.add_heading("十、补充K线图与技术批注", level=1)
                chart_heading.paragraph_format.space_after = Pt(3)
                for run in chart_heading.runs:
                    set_run_font(run, 15, bold=True, color="17365D")
                add_chart_blocks(remaining_charts)

            target.parent.mkdir(parents=True, exist_ok=True)
            # Use a per-run temporary file: an old ``review.docx.tmp`` can itself be
            # held by Word or an antivirus scanner after an interrupted prior export.
            temporary = target.with_name(
                f".{target.stem}.{uuid4().hex}.tmp{target.suffix}"
            )
            document.save(str(temporary))
            try:
                temporary.replace(target)
                saved_target = target
                message = ""
            except PermissionError:
                # Word commonly locks the previous DOCX.  A unique sibling avoids
                # overwriting an older fallback copy that could also be open in Word.
                saved_target = target.with_name(
                    f"{target.stem}_新版_{uuid4().hex[:8]}{target.suffix}"
                )
                temporary.replace(saved_target)
                message = "standard_docx_locked_exported_new_copy"
            return DocumentExportResult(
                "docx",
                True,
                saved_target,
                snapshot.facts_version,
                str(report_map.get("report_version") or ""),
                None,
                message,
            )
        except Exception as exc:
            return DocumentExportResult(
                "docx",
                False,
                None,
                snapshot.facts_version,
                str(report_map.get("report_version") or ""),
                None,
                f"docx_export_failed: {type(exc).__name__}: {str(exc)[:180]}",
            )

    @staticmethod
    def _export_pdf_with_reportlab(
        target: Path,
        report_map: Mapping[str, Any],
        snapshot: FactsSnapshot,
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None = None,
    ) -> None:
        """Create a readable A4 fallback when WeasyPrint lacks native libraries.

        The report's already validated title, sections, and facts/report IDs are
        used directly, so this remains the same content snapshot rather than a
        substitute report.  It is intentionally a fallback and is marked as
        such in the export result instead of pretending CSS-to-PDF succeeded.
        """
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas

        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        font_name = "Helvetica"
        # A TrueType CJK font embeds cleanly in the Windows build and avoids
        # requiring Poppler's optional Adobe-GB language pack to inspect PDFs.
        # Other deployments retain the CID/Latin fallbacks below.
        windows_font = Path(os.environ.get("WINDIR", r"C:\\Windows")) / "Fonts" / "msyh.ttc"
        try:
            if windows_font.exists():
                pdfmetrics.registerFont(
                    TTFont("MarketReviewCJK", str(windows_font), subfontIndex=0)
                )
                font_name = "MarketReviewCJK"
        except Exception:
            pass
        if font_name == "Helvetica":
            try:
                pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
                font_name = "STSong-Light"
            except Exception:
                # Latin text stays readable even if the runtime lacks a CJK font.
                pass
        page_width, page_height = A4
        document = canvas.Canvas(str(temporary), pagesize=A4)
        left, right, top, bottom = 48, 48, page_height - 52, 48
        y = top

        def page_footer() -> None:
            document.setFont(font_name, 7)
            document.setFillColorRGB(0.35, 0.38, 0.42)
            document.drawCentredString(
                page_width / 2,
                28,
                f"Facts {snapshot.facts_version[:12]} | Report {str(report_map.get('report_version') or '')[:12]}",
            )
            document.setFillColorRGB(0, 0, 0)

        def new_page() -> None:
            nonlocal y
            page_footer()
            document.showPage()
            y = top

        def wrap(text: str, size: float) -> list[str]:
            # CJK text has no spaces, so wrap by a conservative glyph count.
            max_chars = max(18, int((page_width - left - right) / max(size, 1) * 1.55))
            output: list[str] = []
            current = ""
            for char in text:
                current += char
                if len(current) >= max_chars:
                    output.append(current)
                    current = ""
            if current or not output:
                output.append(current)
            return output

        def paragraph(
            text: str, size: float = 9.5, leading: float | None = None, bold: bool = False
        ) -> None:
            nonlocal y
            leading = leading or size * 1.55
            for line in wrap(text, size):
                if y - leading < bottom:
                    new_page()
                document.setFont(font_name, size)
                document.drawString(left, y, line)
                y -= leading
            y -= 3

        title = str(report_map.get("title") or "Market review")
        subtitle = str(report_map.get("subtitle") or "")
        document.setFont(font_name, 22)
        document.drawCentredString(page_width / 2, y, title)
        y -= 32
        document.setFont(font_name, 10)
        document.setFillColorRGB(0.35, 0.38, 0.42)
        for line in wrap(subtitle, 10):
            document.drawCentredString(page_width / 2, y, line)
            y -= 15
        document.setFillColorRGB(0, 0, 0)
        y -= 18
        for item in report_map.get("sections") or []:
            section = item if isinstance(item, Mapping) else {}
            heading = str(section.get("title") or section.get("heading") or "")
            if heading:
                if y - 24 < bottom:
                    new_page()
                document.setFont(font_name, 14)
                document.drawString(left, y, heading)
                y -= 22
            raw = str(section.get("markdown") or section.get("content") or "")
            for line in raw.splitlines():
                cleaned = line.strip()
                if not cleaned or cleaned.startswith("#") or cleaned.startswith("|"):
                    continue
                paragraph(cleaned[2:] if cleaned.startswith("- ") else cleaned)
        for chart_name, chart_path in DocumentExportService._chart_rows(chart_paths):
            new_page()
            document.setFont(font_name, 14)
            document.drawString(left, y, f"K线图：{chart_name}")
            y -= 24
            image = ImageReader(str(chart_path))
            image_width, image_height = image.getSize()
            maximum_width = page_width - left - right
            maximum_height = y - bottom - 20
            ratio = min(maximum_width / image_width, maximum_height / image_height)
            draw_width, draw_height = image_width * ratio, image_height * ratio
            document.drawImage(
                image,
                left,
                y - draw_height,
                width=draw_width,
                height=draw_height,
                preserveAspectRatio=True,
                mask="auto",
            )
            y -= draw_height + 16
        page_footer()
        document.save()
        temporary.replace(target)

    def export_pdf(
        self,
        report: GeneratedReport | Mapping[str, Any],
        facts: FactsSnapshot | Mapping[str, Any],
        path: str | Path,
        *,
        html_path: str | Path | None = None,
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None = None,
    ) -> DocumentExportResult:
        report_map, snapshot = self._validate_source(report, facts)
        target = Path(path)
        source_path = Path(html_path) if html_path else target.with_suffix(".html")
        html_result = self.export_html(report_map, snapshot, source_path)
        try:
            # On Windows, WeasyPrint can emit a multi-line native-library
            # diagnostic while importing.  The result explicitly records the
            # fallback reason below, so keep a batch job's JSON status clean.
            previous_logging_level = logging.root.manager.disable
            try:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    logging.disable(logging.CRITICAL)
                    from weasyprint import HTML
            finally:
                logging.disable(previous_logging_level)

            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".tmp")
            HTML(filename=str(source_path)).write_pdf(str(temporary))
            temporary.replace(target)
            return DocumentExportResult(
                "pdf",
                True,
                target,
                snapshot.facts_version,
                str(report_map.get("report_version") or ""),
                html_result.path,
            )
        except Exception as weasy_error:
            try:
                self._export_pdf_with_reportlab(target, report_map, snapshot, chart_paths)
                return DocumentExportResult(
                    "pdf",
                    True,
                    target,
                    snapshot.facts_version,
                    str(report_map.get("report_version") or ""),
                    html_result.path,
                    f"reportlab_fallback_after_weasyprint_{type(weasy_error).__name__}",
                )
            except Exception as fallback_error:
                return DocumentExportResult(
                    "pdf",
                    False,
                    None,
                    snapshot.facts_version,
                    str(report_map.get("report_version") or ""),
                    html_result.path,
                    f"pdf_export_failed: {type(weasy_error).__name__}; reportlab_fallback_failed: {type(fallback_error).__name__}",
                )

    def export_all(
        self,
        report: GeneratedReport | Mapping[str, Any],
        facts: FactsSnapshot | Mapping[str, Any],
        output_dir: str | Path,
        *,
        stem: str = "review",
        chart_paths: Iterable[Mapping[str, Any] | str | Path] | None = None,
        include_pdf: bool = False,
    ) -> dict[str, DocumentExportResult]:
        root = Path(output_dir)
        html = self.export_html(report, facts, root / f"{stem}.html")
        docx = self.export_docx(report, facts, root / f"{stem}.docx", chart_paths=chart_paths)
        exports: dict[str, DocumentExportResult] = {"html": html, "docx": docx}
        if include_pdf:
            exports["pdf"] = self.export_pdf(
                report, facts, root / f"{stem}.pdf", html_path=html.path, chart_paths=chart_paths
            )
        return exports

    export_word = export_docx


def export_documents(
    report: GeneratedReport | Mapping[str, Any],
    facts: FactsSnapshot | Mapping[str, Any],
    output_dir: str | Path,
    **kwargs: Any,
) -> dict[str, DocumentExportResult]:
    return DocumentExportService().export_all(report, facts, output_dir, **kwargs)

