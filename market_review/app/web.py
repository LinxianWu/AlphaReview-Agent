# ruff: noqa: E501, B008
"""Server-rendered FastAPI pages for published reviews and controlled approval."""

from __future__ import annotations

import hmac
import json
import os
import re
import subprocess
import sys
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from .db import Database
from .logging_config import redact_sensitive_data
from .repositories import (
    REVIEW_STATUSES,
    JobRepository,
    ReviewNotFoundError,
    ReviewRecord,
    ReviewRepository,
    ReviewStateError,
    json_snapshot,
)

APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "templates"
PROJECT_ROOT = APP_DIR.parent.parent
# Exports are deliberately rooted in the project data directory.  Snapshot
# values may contain absolute paths, but the UI must never turn an arbitrary
# filesystem path into a public download URL.
EXPORTS_DIR = (PROJECT_ROOT / "data" / "exports").resolve()
AGENT_RUNS_DIR = (PROJECT_ROOT / "data" / "agent_runs").resolve()
RUNTIME_DIR = (PROJECT_ROOT / "data" / "runtime").resolve()
_AGENT_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXPORT_MEDIA_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
router = APIRouter()
_MORNING_PROCESS: subprocess.Popen[bytes] | None = None
_MORNING_LOG_PATH: Path | None = None

STATUS_LABELS = {
    "generating": "生成中",
    "deterministic_ready": "确定性稿已就绪",
    "llm_generating": "润色中",
    "validation_failed": "校验未通过",
    "pending_review": "待人工审核",
    "published": "已发布",
    "withdrawn": "已撤回",
    "failed": "失败",
    "budget_fallback": "预算降级稿",
    "queued": "排队中",
    "running": "运行中",
    "completed": "已完成",
    "completed_with_warnings": "完成（有警告）",
    "pass": "通过",
    "warn": "警告",
    "fail": "失败",
    "skip": "跳过",
}


def get_session(request: Request) -> Generator[Session, None, None]:
    database = getattr(request.app.state, "database", None)
    if not isinstance(database, Database):
        raise RuntimeError("Database has not been initialised on the application")
    with database.session() as session:
        yield session


def _admin_allowed(request: Request) -> bool:
    expected = os.getenv("ADMIN_TOKEN")
    supplied = request.headers.get("X-Admin-Token", "")
    if expected:
        return hmac.compare_digest(supplied, expected)
    return os.getenv("APP_ENV", "development").lower() in {"development", "dev", "test", "testing"}


def require_admin(request: Request) -> None:
    """Protect review mutations without ever exposing an expected credential."""

    if not _admin_allowed(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access is required"
        )


def _render(request: Request, name: str, **context: Any) -> Response:
    context.setdefault("active_path", request.url.path)
    context.setdefault("status_labels", STATUS_LABELS)
    context.setdefault("is_admin", _admin_allowed(request))
    return templates.TemplateResponse(request=request, name=name, context=context)


def _morning_run_state() -> dict[str, Any]:
    """Return only local operational state; neither arguments nor logs contain secrets."""

    global _MORNING_PROCESS
    process = _MORNING_PROCESS
    if process is None:
        return {"running": False, "log": None}
    return_code = process.poll()
    if return_code is None:
        return {"running": True, "log": str(_MORNING_LOG_PATH) if _MORNING_LOG_PATH else None}
    _MORNING_PROCESS = None
    return {
        "running": False,
        "completed": True,
        "return_code": return_code,
        "log": str(_MORNING_LOG_PATH) if _MORNING_LOG_PATH else None,
    }


def _start_morning_review() -> bool:
    """Start the local morning runner once and retain its audit output on disk."""

    global _MORNING_PROCESS, _MORNING_LOG_PATH
    if _morning_run_state()["running"]:
        return False
    runner = PROJECT_ROOT / "scripts" / "run_morning_review.py"
    venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    python = venv_python if venv_python.is_file() else Path(sys.executable)
    if not runner.is_file():
        raise RuntimeError("morning review runner was not found")
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    _MORNING_LOG_PATH = RUNTIME_DIR / "morning_review_latest.log"
    log_handle = _MORNING_LOG_PATH.open("wb")
    try:
        _MORNING_PROCESS = subprocess.Popen(
            [str(python), str(runner)],
            cwd=PROJECT_ROOT,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        log_handle.close()
        raise
    log_handle.close()
    return True


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, Mapping):
        return list(value.values())
    return []


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in _as_items(value) if item is not None and str(item).strip()]


def _safe_external_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    clean_query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if not any(
            sensitive in key.lower()
            for sensitive in (
                "password",
                "token",
                "api_key",
                "authorization",
                "cookie",
                "secret",
                "credential",
            )
        )
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(clean_query), ""))


def _safe_asset_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.replace("\\", "/").lstrip("/")
    if normalized.startswith("static/"):
        return "/" + normalized
    if normalized.startswith("generated/"):
        return "/static/" + normalized
    return None


def _safe_export_url(value: Any) -> str | None:
    """Return a download URL only for an existing, in-root DOCX/PDF export.

    Export records are persisted as structured dictionaries, while historical
    records may contain a plain path.  Both forms are accepted, but resolving
    the path against ``data/exports`` prevents a stored snapshot from exposing
    arbitrary local files through the web application.
    """

    if isinstance(value, Mapping):
        if value.get("success") is False:
            return None
        value = value.get("path")
    if not isinstance(value, str) or not value.strip():
        return None

    candidate = Path(value.strip())
    if not candidate.is_absolute():
        project_candidate = (PROJECT_ROOT / candidate).resolve()
        # Accept both persisted project-relative paths (data/exports/...) and
        # concise export-relative paths (YYYY-MM-DD/review.pdf).  Each route is
        # still subsequently constrained to the export root.
        candidate = (
            project_candidate
            if project_candidate.is_relative_to(EXPORTS_DIR)
            else (EXPORTS_DIR / candidate).resolve()
        )
    else:
        candidate = candidate.resolve()
    try:
        relative = candidate.relative_to(EXPORTS_DIR)
    except ValueError:
        return None
    if candidate.suffix.lower() not in _EXPORT_MEDIA_TYPES or not candidate.is_file():
        return None
    return "/exports/" + quote(relative.as_posix(), safe="/")


async def _form_values(request: Request) -> dict[str, str]:
    """Parse standard HTML urlencoded forms without requiring multipart support."""

    body = (await request.body()).decode("utf-8", errors="replace")
    return {
        key: values[-1] if values else ""
        for key, values in parse_qs(body, keep_blank_values=True).items()
    }


def _markdown_paragraphs(value: Any) -> list[str]:
    """Extract readable prose from the report's trusted deterministic Markdown.

    Tables stay in the downloadable DOCX/PDF/HTML exports; the web reader keeps
    narrative paragraphs, including the deliberate blank-line separation in the
    DeepSeek research brief.
    """

    if not isinstance(value, str):
        return []
    paragraphs: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            paragraph = " ".join(current).strip()
            if paragraph:
                paragraphs.append(paragraph)
            current.clear()

    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith("#") or line.startswith("|"):
            flush()
            continue
        if line.startswith(">"):
            current.append(line.lstrip(">").strip())
            continue
        if line.startswith("- "):
            flush()
            paragraphs.append(f"— {line[2:].strip()}")
            continue
        current.append(line)
    flush()
    return paragraphs


def _normalise_sections(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    summary = _strings(report.get("executive_summary"))
    if summary:
        sections.append({"key": "summary", "heading": "核心摘要", "paragraphs": summary})
    for index, item in enumerate(_as_items(report.get("sections"))):
        if isinstance(item, Mapping):
            paragraphs = _strings(item.get("paragraphs") or item.get("content"))
            markdown = item.get("markdown")
            if not paragraphs:
                paragraphs = _markdown_paragraphs(markdown)
            heading = str(item.get("heading") or item.get("title") or f"报告章节 {index + 1}")
            is_manager_brief = (
                "投资经理" in heading
                or "deepseek" in str(markdown or "").lower()
                or "deepseek" in heading.lower()
            )
        else:
            paragraphs, heading, is_manager_brief = _strings(item), f"报告章节 {index + 1}", False
        if paragraphs:
            sections.append(
                {
                    "key": str(index),
                    "heading": heading,
                    "paragraphs": paragraphs,
                    "is_manager_brief": is_manager_brief,
                }
            )
    if not sections and report.get("text"):
        sections.append(
            {"key": "text", "heading": "报告正文", "paragraphs": _strings(report.get("text"))}
        )
    return sections

def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_number(value: Any, *, digits: int = 2, grouped: bool = False) -> str:
    number = _number(value)
    if number is None:
        return "?"
    return f"{number:{',' if grouped else ''}.{digits}f}"


def _normalise_card(item: Any) -> dict[str, Any]:
    row = _as_mapping(item)
    close = row.get("close") if row.get("close") is not None else row.get("last")
    pct_change = (
        row.get("pct_change") if row.get("pct_change") is not None else row.get("change_pct")
    )
    amount = row.get("amount") if row.get("amount") is not None else row.get("turnover")
    return {
        "code": str(row.get("code") or row.get("symbol") or row.get("thscode") or ""),
        "name": str(row.get("name") or row.get("display_name") or row.get("code") or "未命名"),
        "close": close,
        "close_display": _format_number(close),
        "pct_change": _number(pct_change),
        "pct_change_display": _format_number(pct_change),
        "amount": amount,
        "amount_display": _format_number(amount, grouped=True),
        "rank": row.get("rank") or row.get("pure_rank"),
        "category": row.get("category") or row.get("sector_type") or row.get("type"),
        "raw": row,
    }

def _find_items(facts: Mapping[str, Any], *keys: str) -> list[Any]:
    for key in keys:
        if facts.get(key) is not None:
            return _as_items(facts.get(key))
    return []


def _normalise_charts(value: Any) -> list[dict[str, Any]]:
    raw = _as_mapping(value)
    items = raw.get("charts") if raw else value
    charts: list[dict[str, Any]] = []
    market_index_codes = {"000001.SH", "000300.SH", "000688.SH", "399001.SZ", "399006.SZ"}
    for item in _as_items(items):
        row = _as_mapping(item)
        if not row:
            continue
        code = str(row.get("code") or row.get("symbol") or "")
        source_group = str(row.get("group") or row.get("category") or "").strip()
        # Historical mock snapshots may retain an invalid legacy group label.
        # Infer a stable, readable label instead of rendering that placeholder.
        chart_group = (
            source_group
            if source_group and "?" not in source_group
            else ("市场指数" if code in market_index_codes else "强弱板块")
        )
        bars = row.get("ohlcv") or row.get("data") or row.get("bars") or []
        charts.append(
            {
                "code": code,
                "name": str(row.get("name") or row.get("title") or "K线图"),
                "group": chart_group,
                "asset_url": _safe_asset_url(
                    row.get("asset_path") or row.get("url") or row.get("png_path")
                ),
                "ohlcv": json_snapshot(bars) if isinstance(bars, list) else [],
            }
        )
    return charts


def _normalise_validation(value: Any) -> dict[str, Any]:
    raw = _as_mapping(value)
    report = _as_mapping(raw.get("report"))
    issues = _strings(raw.get("issues") or report.get("issues"))
    errors = _strings(raw.get("errors") or report.get("errors"))
    warnings = _strings(raw.get("warnings") or report.get("warnings"))
    is_valid = raw.get("is_valid")
    if is_valid is None:
        is_valid = report.get("is_valid")
    if is_valid is True:
        status = "已通过"
    elif is_valid is False:
        status = "未通过"
    else:
        status = "未提供"
    return {
        "is_valid": is_valid is True,
        "status": status,
        "issues": issues,
        "errors": errors,
        "warnings": warnings,
    }


def _normalise_sources(report: Mapping[str, Any], facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates = (
        report.get("source_references") or facts.get("news") or facts.get("news_items") or []
    )
    sources: list[dict[str, Any]] = []
    for item in _as_items(candidates):
        row = _as_mapping(item)
        url = _safe_external_url(row.get("source_url") or row.get("url"))
        if not row or not url:
            continue
        sources.append(
            {
                "id": str(row.get("source_id") or row.get("news_id") or ""),
                "title": str(row.get("title") or "未命名来源"),
                "source": str(row.get("source") or row.get("publisher") or ""),
                "published_at": str(row.get("published_at") or row.get("time") or ""),
                "url": url,
            }
        )
    return sources


def review_view(record: ReviewRecord) -> dict[str, Any]:
    """Create a stable template contract from intentionally flexible JSON facts."""

    version = record.version
    review = record.review
    facts = _as_mapping(version.facts_snapshot or review.facts)
    report = _as_mapping(
        version.report_json or version.deterministic_report_json or version.llm_report_json
    )
    ranking = _as_mapping(
        facts.get("ranking") or facts.get("sector_ranking") or facts.get("rankings")
    )
    gainers = _find_items(ranking, "top_gainers", "gainers") or _find_items(
        facts, "top_gainers", "gainers"
    )
    decliners = _find_items(ranking, "top_losers", "top_decliners", "decliners") or _find_items(
        facts, "top_losers", "top_decliners", "decliners"
    )
    markets = _find_items(
        facts, "market", "core_indices", "market_indicators", "markets", "indices"
    )
    assets = _as_mapping(version.assets_snapshot)
    return {
        "date": review.review_date.isoformat(),
        "status": version.status,
        "review_status": review.status,
        "version": version.version,
        "title": str(
            report.get("title") or review.title or f"{review.review_date.isoformat()} 每日市场复盘"
        ),
        "subtitle": str(report.get("subtitle") or "基于当日快照的市场复盘"),
        "is_mock": review.is_mock,
        "updated_at": review.data_updated_at or review.updated_at,
        "summary": _strings(report.get("executive_summary")),
        "sections": _normalise_sections(report),
        "markets": [_normalise_card(item) for item in markets],
        "gainers": [_normalise_card(item) for item in gainers][:3],
        "decliners": [_normalise_card(item) for item in decliners][:3],
        "selected_sectors": [
            _normalise_card(item) for item in _find_items(facts, "selected_sectors", "sectors")
        ],
        "breadth": _as_mapping(facts.get("market_breadth") or facts.get("breadth")),
        "heatmap": _find_items(facts, "market_heatmap", "heatmap"),
        "charts": _normalise_charts(version.charts_snapshot),
        "technical_levels": _find_items(facts, "technical_levels", "key_levels"),
        "risk_warnings": _strings(report.get("risk_warnings") or facts.get("risk_warnings")),
        "watchlist": _strings(report.get("next_day_watchlist") or facts.get("next_day_watchlist")),
        "sources": _normalise_sources(report, facts),
        "validation": _normalise_validation(version.validation_snapshot),
        "data_quality": _as_mapping(_as_mapping(version.source_snapshot).get("data_quality")),
        "facts": facts,
        "deterministic_report": _as_mapping(version.deterministic_report_json),
        "llm_report": _as_mapping(version.llm_report_json),
        "report_text": version.report_text or "",
        "assets": {
            "docx": _safe_export_url(assets.get("docx") or assets.get("word")),
            "pdf": _safe_export_url(assets.get("pdf")),
        },
    }



def _read_agent_document(path: Path) -> dict[str, Any] | None:
    """Read one redacted Agent audit document without exposing arbitrary files."""

    try:
        resolved = path.resolve()
        resolved.relative_to(AGENT_RUNS_DIR)
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    return _as_mapping(redact_sensitive_data(payload))


def _agent_run_view(document: Mapping[str, Any]) -> dict[str, Any]:
    checks = [_as_mapping(item) for item in _as_items(document.get("checks"))]
    counts = {
        name: sum(item.get("status") == name for item in checks)
        for name in ("pass", "warn", "fail", "skip")
    }
    pipeline = _as_mapping(document.get("pipeline_result"))
    assets = _as_mapping(pipeline.get("assets"))
    return {
        "agent_version": str(document.get("agent_version") or "—"),
        "review_date": str(document.get("review_date") or "—"),
        "checked_at": str(document.get("checked_at") or "—"),
        "mode": str(document.get("mode") or "unknown"),
        "preflight_only": bool(document.get("preflight_only")),
        "strict_overseas": bool(document.get("strict_overseas")),
        "status": str(document.get("status") or "failed"),
        "checks": checks,
        "counts": counts,
        "error": str(document.get("error") or ""),
        "pipeline": pipeline,
        "assets": {
            "docx": _safe_export_url(assets.get("docx") or assets.get("word")),
            "pdf": _safe_export_url(assets.get("pdf")),
        },
    }


def _agent_run_index() -> list[dict[str, Any]]:
    if not AGENT_RUNS_DIR.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for directory in sorted(AGENT_RUNS_DIR.iterdir(), reverse=True):
        if not directory.is_dir() or not _AGENT_DATE_PATTERN.fullmatch(directory.name):
            continue
        document = _read_agent_document(directory / "agent_report.json")
        if document:
            rows.append(_agent_run_view(document))
    return rows


@router.get("/agent-runs", name="agent_runs")
def agent_runs(request: Request, _: None = Depends(require_admin)) -> Response:
    runs = _agent_run_index()
    return _render(request, "agent_runs.html", runs=runs, selected=runs[0] if runs else None)


@router.get("/agent-runs/{review_date}", name="agent_run_detail")
def agent_run_detail(
    request: Request, review_date: str, _: None = Depends(require_admin)
) -> Response:
    if not _AGENT_DATE_PATTERN.fullmatch(review_date):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run was not found")
    document = _read_agent_document(AGENT_RUNS_DIR / review_date / "agent_report.json")
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent run was not found")
    return _render(
        request,
        "agent_runs.html",
        runs=_agent_run_index(),
        selected=_agent_run_view(document),
    )

def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review was not found")


@router.get("/", name="home")
def home(
    request: Request, message: str | None = None, session: Session = Depends(get_session)
) -> Response:
    repository = ReviewRepository(session)
    admin = _admin_allowed(request)
    record = repository.latest_published()
    preview = False
    if record is None and admin:
        # Local/development operators need to inspect the generated draft before
        # publishing it. Production visitors still see published snapshots only.
        record = repository.latest()
        preview = record is not None

    settings = request.app.state.settings
    recent_reviews = repository.list(page_size=6, published_only=not admin).items
    return _render(
        request,
        "index.html",
        review=review_view(record) if record else None,
        preview=preview,
        recent_reviews=recent_reviews,
        settings=settings,
        morning_run=_morning_run_state() if admin else {"running": False},
        message=message,
    )


@router.get("/reviews", name="review_archive")
def review_archive(
    request: Request,
    review_date: str | None = None,
    q: str | None = None,
    status_filter: str | None = None,
    page: int = 1,
    session: Session = Depends(get_session),
) -> Response:
    admin = _admin_allowed(request)
    selected_status = status_filter if admin else "published"
    items = ReviewRepository(session).list(
        review_date=review_date,
        keyword=q,
        status=selected_status,
        page=page,
        published_only=not admin,
    )
    return _render(
        request,
        "archive.html",
        page_data=items,
        selected_date=review_date or "",
        selected_query=q or "",
        selected_status=selected_status or "all",
        statuses=sorted(REVIEW_STATUSES),
    )


@router.get("/reviews/{review_date}", name="review_detail")
def review_detail(
    request: Request,
    review_date: str,
    version: int | None = None,
    session: Session = Depends(get_session),
) -> Response:
    repository = ReviewRepository(session)
    try:
        record = (
            repository.get(review_date, version=version)
            if _admin_allowed(request) and version
            else repository.get_published(review_date)
        )
    except (ReviewNotFoundError, ValueError):
        raise _not_found() from None
    return _render(
        request, "review.html", review=review_view(record), public_view=not _admin_allowed(request)
    )


def _lookup_sector(view: Mapping[str, Any], code: str) -> dict[str, Any] | None:
    candidates = [
        *view.get("selected_sectors", []),
        *view.get("gainers", []),
        *view.get("decliners", []),
    ]
    for sector in candidates:
        if isinstance(sector, Mapping) and str(sector.get("code")) == code:
            return _as_mapping(sector)
    return None


@router.get("/sectors/{code}", name="sector_detail")
def sector_detail(
    request: Request,
    code: str,
    review_date: str | None = None,
    session: Session = Depends(get_session),
) -> Response:
    repository = ReviewRepository(session)
    try:
        record = (
            repository.get_published(review_date) if review_date else repository.latest_published()
        )
    except (ReviewNotFoundError, ValueError):
        record = None
    if record is None:
        raise _not_found()
    view = review_view(record)
    sector = _lookup_sector(view, code)
    if sector is None:
        raise _not_found()
    related_charts = [chart for chart in view["charts"] if chart["code"] == code]
    return _render(request, "sector.html", review=view, sector=sector, charts=related_charts)


@router.get("/markets/{code}", name="market_detail")
def market_detail(request: Request, code: str, session: Session = Depends(get_session)) -> Response:
    record = ReviewRepository(session).latest_published()
    if record is None:
        raise _not_found()
    view = review_view(record)
    market = next((item for item in view["markets"] if item["code"] == code), None)
    if market is None:
        raise _not_found()
    charts = [chart for chart in view["charts"] if chart["code"] == code]
    return _render(request, "market.html", review=view, market=market, charts=charts)


@router.get("/jobs", name="jobs")
def jobs(request: Request, session: Session = Depends(get_session)) -> Response:
    return _render(request, "jobs.html", jobs=JobRepository(session).recent())




@router.get("/admin/reviews/{review_date}", name="admin_review")
def admin_review(
    request: Request,
    review_date: str,
    version: int | None = None,
    message: str | None = None,
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Response:
    try:
        record = ReviewRepository(session).get(review_date, version=version)
    except (ReviewNotFoundError, ValueError):
        raise _not_found() from None
    return _render(
        request,
        "admin.html",
        review=review_view(record),
        versions=sorted(record.review.versions, key=lambda item: item.version, reverse=True),
        message=message,
    )


def _redirect_admin(review_date: str, message: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"/admin/reviews/{review_date}?message={message}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/admin/morning-review", name="start_morning_review")
def start_morning_review(_: None = Depends(require_admin)) -> Response:
    """Launch one local 07:30-style report generation from the web console."""

    try:
        started = _start_morning_review()
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to start the local morning report process",
        ) from exc
    message = (
        "\u5df2\u542f\u52a8\u76d8\u524d\u62a5\u544a\u4efb\u52a1\uff1b\u5b8c\u6210\u540e\u5237\u65b0\u672c\u9875\u6216\u67e5\u770b Agent \u5ba1\u8ba1\u3002"
        if started
        else "\u76d8\u524d\u62a5\u544a\u4efb\u52a1\u6b63\u5728\u8fd0\u884c\uff0c\u8bf7\u52ff\u91cd\u590d\u542f\u52a8\u3002"
    )
    return RedirectResponse(url="/?" + urlencode({"message": message}), status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/reviews/{review_date}/publish", name="publish_review")
async def publish_review(
    request: Request,
    review_date: str,
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Response:
    form = await _form_values(request)
    version = int(form["version"]) if form.get("version") else None
    try:
        ReviewRepository(session).publish(review_date, version=version)
    except (ReviewNotFoundError, ReviewStateError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _redirect_admin(review_date, "版本已发布")


@router.post("/admin/reviews/{review_date}/withdraw", name="withdraw_review")
async def withdraw_review(
    request: Request,
    review_date: str,
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Response:
    form = await _form_values(request)
    version = int(form["version"]) if form.get("version") else None
    try:
        ReviewRepository(session).withdraw(review_date, version=version)
    except (ReviewNotFoundError, ReviewStateError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _redirect_admin(review_date, "版本已撤回")


@router.post("/admin/reviews/{review_date}/versions", name="new_review_version")
async def new_review_version(
    request: Request,
    review_date: str,
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Response:
    form = await _form_values(request)
    source_version = int(form["version"]) if form.get("version") else None
    try:
        record = ReviewRepository(session).create_new_version(
            review_date, from_version=source_version
        )
    except (ReviewNotFoundError, ValueError):
        raise _not_found() from None
    return RedirectResponse(
        url=f"/admin/reviews/{review_date}?version={record.version.version}&message=已创建待审核新版本",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/admin/reviews/{review_date}/report", name="edit_review_report")
async def edit_review_report(
    request: Request,
    review_date: str,
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
) -> Response:
    form = await _form_values(request)
    selected_version = int(form["version"]) if form.get("version") else None
    repository = ReviewRepository(session)
    try:
        record = repository.get(review_date, version=selected_version)
        if record.version.status in {"published", "withdrawn"}:
            record = repository.create_new_version(review_date, from_version=record.version.version)
        record = repository.update_draft_text(
            review_date,
            str(form.get("report_text") or ""),
            version=record.version.version,
            editor_note=str(form.get("editor_note") or "") or None,
        )
    except (ReviewNotFoundError, ReviewStateError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return RedirectResponse(
        url=f"/admin/reviews/{review_date}?version={record.version.version}&message=已保存为待审核版本",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/admin/reviews/{review_date}/regenerate", name="regenerate_review")
def regenerate_review(
    review_date: str, _: None = Depends(require_admin), session: Session = Depends(get_session)
) -> Response:
    try:
        JobRepository(session).queue_regeneration(review_date)
    except ValueError:
        raise _not_found() from None
    return _redirect_admin(review_date, "已创建报告再生成任务")


def _health_payload(request: Request, session: Session) -> dict[str, Any]:
    database_status = "ok"
    try:
        session.execute(text("SELECT 1"))
    except Exception:
        database_status = "unavailable"
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        redis_status = "not_configured"
    else:
        try:
            redis_client.ping()
            redis_status = "ok"
        except Exception:
            redis_status = "unavailable"
    latest = ReviewRepository(session).latest()
    metadata = _as_mapping(latest.version.source_snapshot) if latest else {}
    health = _as_mapping(metadata.get("provider_health"))
    recent_job = JobRepository(session).recent(limit=1)
    job_provider_health = (
        _as_mapping(_as_mapping(recent_job[0].details).get("provider_health")) if recent_job else {}
    )
    if not health and job_provider_health:
        available = job_provider_health.get("available")
        health["ifind"] = (
            "ok" if available is True else "unavailable" if available is False else "not_checked"
        )
    if not health.get("deepseek"):
        health["deepseek"] = "not_checked"
    return {
        "web": "ok",
        "database": database_status,
        "redis": redis_status,
        "latest_market_time": metadata.get("data_updated_at")
        or (
            latest.review.data_updated_at.isoformat()
            if latest and latest.review.data_updated_at
            else None
        ),
        "ifind": health.get("ifind", "not_checked"),
        "deepseek": health.get("deepseek", "not_checked"),
        "recent_job": recent_job[0] if recent_job else None,
    }


@router.get("/health", name="health")
def health(
    request: Request, format: str | None = None, session: Session = Depends(get_session)
) -> Response:
    payload = _health_payload(request, session)
    if format == "json":
        return JSONResponse(
            {
                key: value if key != "recent_job" else (value.job_id if value else None)
                for key, value in payload.items()
            }
        )
    return _render(request, "health.html", health=payload)


@router.get("/api/health", name="api_health")
def api_health(request: Request, session: Session = Depends(get_session)) -> JSONResponse:
    payload = _health_payload(request, session)
    return JSONResponse(
        {
            **{key: value for key, value in payload.items() if key != "recent_job"},
            "recent_job": (
                {"job_id": payload["recent_job"].job_id, "status": payload["recent_job"].status}
                if payload["recent_job"]
                else None
            ),
        }
    )


__all__ = ["get_session", "require_admin", "review_view", "router", "templates"]
