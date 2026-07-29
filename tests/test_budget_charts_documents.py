"""Cost-boundary and portable-export tests that do not require optional renderers."""

from __future__ import annotations

import builtins
import json
import math
from pathlib import Path
from zipfile import ZipFile

import pytest
from market_review.app.services.charts import ChartService
from market_review.app.services.documents import DocumentExportService
from market_review.app.services.facts import FactSnapshotService
from market_review.app.services.reporting import ReportService


def _facts_and_report():
    facts = FactSnapshotService().build(
        review_date="2024-01-02",
        market=[{"code": "INDEX", "name": "Index", "close": 100.0, "change_pct": 1.0}],
        ranking={"full_ranking": [], "top_gainers": [], "top_losers": []},
        data_quality={"is_valid": True, "issues": []},
    )
    return facts, ReportService().build(facts)


def _block_optional_import(monkeypatch: pytest.MonkeyPatch, package: str) -> None:
    original_import = builtins.__import__

    def blocked(name, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
        if name == package or name.startswith(f"{package}."):
            raise ImportError(f"{package} deliberately unavailable for fallback test")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked)


def test_chart_option_is_sorted_and_uses_raw_ohlcv_values(
    sample_ohlcv: list[dict[str, object]],
) -> None:
    rows = [sample_ohlcv[2], sample_ohlcv[0], sample_ohlcv[1]]
    option = ChartService().build_option(
        rows,
        title="Unit chart",
        technical={
            "moving_averages": {"ma_5": 11.0},
            "supports": [9.0],
            "resistances": [13.0],
            "pivot": 10.0,
        },
    )

    assert option["xAxis"][0]["data"] == ["2024-01-01", "2024-01-02", "2024-01-03"]
    assert option["series"][0]["data"] == [
        [10.0, 10.0, 9.0, 11.0],
        [11.0, 11.0, 10.0, 12.0],
        [12.0, 12.0, 11.0, 13.0],
    ]
    assert option["meta"] == {
        "data_source": "OHLCV",
        "observations": 3,
        "renderer": "Apache ECharts",
    }
    levels = option["series"][0]["markLine"]["data"]
    assert {item["name"] for item in levels} == {"支撑位 9.00", "压力位 13.00", "最新收盘 12.00"}
    assert option["series"][0]["name"] == "K线"
    assert "markPoint" not in option["series"][0]
    assert any(item["name"] == "VMA5" for item in option["series"])
    assert option["graphic"]


def test_chart_option_treats_nan_volume_as_missing_without_invalid_json() -> None:
    option = ChartService().build_option(
        [
            {
                "date": "2024-01-01",
                "open": 10.0,
                "close": 11.0,
                "low": 9.0,
                "high": 12.0,
                "volume": math.nan,
            }
        ],
        title="Overseas index",
    )

    payload = json.dumps(option, allow_nan=False)

    assert "NaN" not in payload
    assert len(option["xAxis"]) == 1
    assert option["meta"]["observations"] == 1


def test_chart_html_escapes_title_and_png_fallback_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ChartService()
    option = service.build_option([])
    html_path = service.render_html(
        option, tmp_path / "chart.html", title="</title><script>unit-injection</script>"
    )
    html = html_path.read_text(encoding="utf-8")
    assert "<script>unit-injection</script>" not in html
    assert "&lt;/title&gt;" in html

    _block_optional_import(monkeypatch, "playwright")
    result = service.render_png(html_path, tmp_path / "chart.png")
    assert result.rendered is False
    assert result.png_path is None
    assert result.fallback_reason is not None
    assert "playwright_not_installed" in result.fallback_reason


def test_chart_missing_html_never_claims_png_success(tmp_path: Path) -> None:
    result = ChartService().render_png(tmp_path / "missing.html", tmp_path / "chart.png")
    assert result.rendered is False
    assert result.png_path is None
    assert result.fallback_reason == "chart_html_not_found"


def test_document_exports_have_one_versioned_html_source_and_optional_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts, report = _facts_and_report()
    service = DocumentExportService()

    html = service.export_html(report, facts, tmp_path / "review.html")
    body = html.path.read_text(encoding="utf-8") if html.path else ""
    assert html.success is True
    assert f'facts-version="{facts.facts_version}"' in body
    assert f'name="report-version" content="{report.report_version}"' in body

    _block_optional_import(monkeypatch, "docx")
    docx = service.export_docx(report, facts, tmp_path / "review.docx")
    assert docx.success is False
    assert docx.path is None
    assert "HTML export is available" in docx.message


def test_export_all_skips_pdf_by_default(tmp_path: Path) -> None:
    facts, report = _facts_and_report()

    exports = DocumentExportService().export_all(report, facts, tmp_path)

    assert set(exports) == {"html", "docx"}
    assert exports["html"].success is True
    assert exports["docx"].success is True
    assert not (tmp_path / "review.pdf").exists()


def test_docx_places_global_market_heatmap_before_sector_heatmap(tmp_path: Path) -> None:
    facts = FactSnapshotService().build(
        review_date="2026-07-28",
        market=[
            {"code": "000001.SH", "name": "上证指数", "pct_change": 0.82},
            {"code": "HSTECH.HI", "name": "恒生科技指数", "pct_change": -0.55},
            {"code": "SPX.GI", "name": "标普500", "pct_change": 0.31},
            {"code": "DJI.GI", "name": "道琼斯工业平均", "pct_change": -0.14},
        ],
        ranking={
            "full_ranking": [],
            "top_gainers": [{"code": "G1", "name": "强势行业", "change_pct": 3.2}],
            "top_losers": [{"code": "L1", "name": "弱势行业", "change_pct": -2.4}],
        },
        data_quality={"is_valid": True, "issues": []},
        extras={
            "overseas_market_as_of": "2026-07-28",
            "hong_kong_market_as_of": "2026-07-28",
        },
    )
    report = ReportService().build(facts)

    result = DocumentExportService().export_docx(report, facts, tmp_path / "review.docx")

    assert result.success is True
    assert result.path is not None
    with ZipFile(result.path) as package:
        document_xml = package.read("word/document.xml").decode("utf-8")
    global_index = document_xml.index("全球主流市场热力")
    sector_index = document_xml.index("市场强弱热力")
    assert global_index < sector_index
    assert "A股｜上证指数" in document_xml
    assert "港股｜恒生科技指数" in document_xml
    assert "美股｜标普500" in document_xml


def test_pdf_fallback_keeps_a_validated_html_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts, report = _facts_and_report()
    service = DocumentExportService()
    _block_optional_import(monkeypatch, "weasyprint")

    pdf = service.export_pdf(report, facts, tmp_path / "review.pdf")

    assert pdf.fallback_path is not None and pdf.fallback_path.exists()
    if pdf.success:
        # Some deployments ship ReportLab, which is an explicit A4 fallback
        # after WeasyPrint is unavailable rather than a false CSS-render claim.
        assert pdf.path is not None and pdf.path.exists()
        assert "reportlab_fallback_after_weasyprint_ImportError" in pdf.message
    else:
        assert pdf.path is None
        assert "pdf_export_failed" in pdf.message


def test_document_export_refuses_a_report_from_a_different_facts_snapshot(tmp_path: Path) -> None:
    facts, report = _facts_and_report()
    mismatched = FactSnapshotService().build(review_date="2024-01-03")

    with pytest.raises(ValueError, match="versions differ"):
        DocumentExportService().export_html(report, mismatched, tmp_path / "not-written.html")
