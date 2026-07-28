"""Professional, fact-bound A-share daily market review rendering service.

The service deliberately separates deterministic market facts from optional LLM
interpretation.  Tables, levels, rankings, and risk conditions are generated
from the dated FactsSnapshot; the optional DeepSeek brief is displayed as an
attributable research paragraph rather than being allowed to overwrite facts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date, datetime
from hashlib import sha256
from html import escape
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from .facts import FactSnapshotService, FactsSnapshot, canonical_json

_INDEX_LABELS = {
    "000001.SH": "上证指数",
    "000300.SH": "沪深300",
    "000688.SH": "科创50",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "DJI.GI": "道琼斯工业平均",
    "NDX.GI": "纳斯达克100",
    "SOX.GI": "费城半导体指数",
    "SPX.GI": "标普500",
    "HSTECH.HI": "恒生科技指数",
}

_OVERNIGHT_OVERSEAS_INDEX_CODES = frozenset({"SPX.GI", "DJI.GI", "NDX.GI", "SOX.GI"})
_SAME_DAY_OVERSEAS_INDEX_CODES = frozenset({"HSTECH.HI"})
_OVERSEAS_INDEX_CODES = _OVERNIGHT_OVERSEAS_INDEX_CODES | _SAME_DAY_OVERSEAS_INDEX_CODES


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if is_dataclass(value):
        return _plain(asdict(cast(Any, value)))
    if hasattr(value, "to_dict"):
        return _plain(value.to_dict())
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump())
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    if hasattr(value, "__dict__"):
        return _plain(vars(value))
    return str(value)


def _rows(value: Any) -> list[dict[str, Any]]:
    plain = _plain(value)
    if isinstance(plain, Mapping):
        return [dict(plain)]
    return [dict(item) for item in plain] if isinstance(plain, list) else []


def _mapping(value: Any) -> dict[str, Any]:
    plain = _plain(value)
    return dict(plain) if isinstance(plain, Mapping) else {}


def _format_number(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None or value == "":
        return "--"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return str(value)


def _format_percent(value: Any) -> str:
    return _format_number(value, 2, "%") if value is not None else "--"


def _format_amount(value: Any) -> str:
    """Use a concise but traceable display for a raw trading-amount fact."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return "--"
    if abs(number) >= 1_000_000_000_000:
        return f"{number / 1_000_000_000_000:.2f}万亿元"
    if abs(number) >= 100_000_000:
        return f"{number / 100_000_000:.2f}亿元"
    if abs(number) >= 10_000:
        return f"{number / 10_000:.2f}万元"
    return _format_number(number, 2)


def _chinese_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value[:10])
        return f"{parsed.year}年{parsed.month}月{parsed.day}日"
    except ValueError:
        return value


def _clean_paragraphs(value: str) -> list[str]:
    return [" ".join(block.split()).strip() for block in value.split("\n\n") if block.strip()]


def _report_source_url(value: Any) -> str:
    """Return a display-safe source URL for rendered reports.

    The exact captured URL remains in ``facts.json`` for audit.  Rendered report
    artifacts use a query-free form so raw HTML/Markdown stays visually clean
    and does not contain stray question marks from RSS tracking parameters.
    """

    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw.replace("?", "")
    cleaned = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return cleaned.replace("?", "")


def _markdown_table(headers: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    header = list(headers)
    body = [list(row) for row in rows]
    if not header:
        return ""
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines.extend("| " + " | ".join(str(item) for item in row) + " |" for row in body)
    return "\n".join(lines)


def _html_table(headers: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    head = "".join(f"<th>{escape(str(item))}</th>" for item in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _paragraph_html(paragraphs: Iterable[str]) -> str:
    return "".join(f"<p>{escape(item)}</p>" for item in paragraphs if item)


@dataclass(frozen=True)
class ReportSection:
    title: str
    markdown: str
    html: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class GeneratedReport:
    review_date: str
    facts_version: str
    report_version: str
    title: str
    subtitle: str
    markdown: str
    html: str
    sections: tuple[ReportSection, ...] = field(default_factory=tuple)
    deterministic: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_date": self.review_date,
            "facts_version": self.facts_version,
            "report_version": self.report_version,
            "title": self.title,
            "subtitle": self.subtitle,
            "markdown": self.markdown,
            "html": self.html,
            "sections": [section.to_dict() for section in self.sections],
            "deterministic": self.deterministic,
        }


class ReportService:
    """Build a professional, review-first report from one immutable facts snapshot."""

    def build(
        self,
        facts: FactsSnapshot | Mapping[str, Any],
        *,
        title_prefix: str = "每日市场复盘",
        investment_manager_brief: Mapping[str, Any] | None = None,
    ) -> GeneratedReport:
        snapshot = FactSnapshotService().ensure(facts)
        payload = snapshot.to_dict()
        review_date = str(payload.get("review_date") or "")
        title = self._title(review_date, title_prefix)
        subtitle = (
            f"收盘数据截至 {review_date or '--'} ｜ 事实快照 {snapshot.facts_version[:12]} ｜ "
            "专业版复盘"
        )
        sections = (
            self._core_judgment(payload),
            self._market_overview(payload),
            self._manager_view(payload, investment_manager_brief=investment_manager_brief),
            self._market_structure(payload),
            self._technical_watch(payload),
            self._sector_analysis(payload),
            self._overseas_market(payload),
            self._news_mapping(payload),
            self._strategy_and_watchlist(payload),
            self._sources_and_risk(payload),
        )
        markdown = "\n\n".join(
            [f"# {title}", subtitle, *[section.markdown for section in sections if section.markdown]]
        )
        html = "\n".join(
            [
                f'<article class="market-review professional" data-facts-version="{escape(snapshot.facts_version)}">',
                '<header class="report-cover">',
                f"<h1>{escape(title)}</h1>",
                f'<p class="subtitle">{escape(subtitle)}</p>',
                "</header>",
                *[section.html for section in sections if section.html],
                "</article>",
            ]
        )
        report_payload = {
            "facts_version": snapshot.facts_version,
            "title": title,
            "subtitle": subtitle,
            "markdown": markdown,
            "sections": [section.to_dict() for section in sections],
        }
        version = sha256(canonical_json(report_payload).encode("utf-8")).hexdigest()
        return GeneratedReport(
            review_date=review_date,
            facts_version=snapshot.facts_version,
            report_version=version,
            title=title,
            subtitle=subtitle,
            markdown=markdown,
            html=html,
            sections=sections,
            deterministic=not bool(investment_manager_brief),
        )

    @staticmethod
    def _title(review_date: str, title_prefix: str) -> str:
        if title_prefix == "每日市场复盘" and review_date:
            return f"{_chinese_date(review_date)} A股市场复盘报告"
        return f"{title_prefix}｜{review_date}" if review_date else title_prefix

    @staticmethod
    def _ranking(facts: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ranking = _mapping(facts.get("ranking"))
        return _rows(ranking.get("top_gainers")), _rows(ranking.get("top_losers"))

    @staticmethod
    def _market_rows(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
        rows = _rows(facts.get("market"))
        for row in rows:
            code = str(row.get("code") or "")
            row["display_name"] = str(row.get("name") or _INDEX_LABELS.get(code) or code or "--")
        return rows

    def _core_judgment(self, facts: Mapping[str, Any]) -> ReportSection:
        gainers, losers = self._ranking(facts)
        leaders = "、".join(str(item.get("name") or item.get("code") or "--") for item in gainers[:3])
        laggards = "、".join(str(item.get("name") or item.get("code") or "--") for item in losers[:3])
        market = self._market_rows(facts)
        positive = [row["display_name"] for row in market if self._number(row.get("pct_change")) > 0]
        negative = [row["display_name"] for row in market if self._number(row.get("pct_change")) < 0]
        if len(positive) >= len(negative) + 2:
            stance = "维持中性偏积极的风险预算，但不把单日强势直接上调为趋势仓位"
        elif len(negative) >= len(positive) + 2:
            stance = "维持防御性中性仓位，优先控制回撤而非在弱势结构中扩张风险暴露"
        else:
            stance = "维持中性仓位，以结构性配置替代对市场方向的单边押注"
        positive_text = "、".join(positive[:3]) or "上涨标的不足"
        negative_text = "、".join(negative[:3]) or "承压标的不足"
        viewpoints = [
            f"投资经理结论｜{stance}。盘面仍以结构分化为主，组合决策以可验证的量价与基本面线索为优先。",
            f"配置取舍｜强势观察集中在{leaders or positive_text}；承压方向以{laggards or negative_text}为代表。对强势方向只在回踩承接、量能延续或公开催化得到验证后提高关注度，对弱势方向保持风险敞口约束。",
            "执行纪律｜不追逐单日涨幅，也不因短期回撤机械否定中期逻辑；以技术位置、结构扩散和已归档新闻事实作为调整优先级的共同依据。",
            "风险边界｜若核心指数走弱、强势板块扩散不足或外部市场扰动加大，组合应先降低高波动暴露并回到事实复核，而非用主观叙事替代风控。",
        ]
        markdown = "\n\n".join(["## 核心观点", *[f"> {item}" for item in viewpoints]])
        html = '<section class="core-judgment"><h2>核心观点</h2><div class="callout">'
        html += "".join(f"<p>{escape(item)}</p>" for item in viewpoints)
        html += "</div></section>"
        return ReportSection("核心观点", markdown, html)

    def _market_overview(self, facts: Mapping[str, Any]) -> ReportSection:
        market = self._market_rows(facts)
        rows = [
            (
                str(item["display_name"]),
                str(item.get("code") or "--"),
                _format_number(item.get("close"), 2),
                _format_percent(item.get("pct_change")),
                _format_amount(item.get("amount")),
            )
            for item in market
        ]
        index_description = "；".join(
            f"{name} {change}" for name, _, _, change, _ in rows if change != "--"
        )
        gainers, losers = self._ranking(facts)
        leader = str(gainers[0].get("name") or gainers[0].get("code")) if gainers else "--"
        laggard = str(losers[0].get("name") or losers[0].get("code")) if losers else "--"
        paragraphs = [
            f"当日核心市场标的表现为：{index_description or '可用指数涨跌数据不足'}。"
            "指数表现仅用于观察市场方向，成交额按各指数或标的自身口径展示，不能直接相加解释为全市场成交额。",
            f"行业横截面中，{leader}位于涨幅前列，{laggard}位于跌幅前列。"
            "盘面解读以结构轮动为主线，后续需结合资金、量价和公开信息持续复核。",
        ]
        markdown = "\n".join(
            ["## 一、市场全景与交易特征", "", *paragraphs, "", _markdown_table(["标的", "代码", "收盘", "涨跌幅", "成交额"], rows)]
        )
        html = "<section><h2>一、市场全景与交易特征</h2>" + _paragraph_html(paragraphs)
        html += _html_table(["标的", "代码", "收盘", "涨跌幅", "成交额"], rows) + "</section>"
        return ReportSection("一、市场全景与交易特征", markdown, html)

    def _manager_view(
        self,
        facts: Mapping[str, Any],
        *,
        investment_manager_brief: Mapping[str, Any] | None,
    ) -> ReportSection:
        gainers, losers = self._ranking(facts)
        top_gainer = str(gainers[0].get("name") or gainers[0].get("code")) if gainers else "强势方向"
        top_loser = str(losers[0].get("name") or losers[0].get("code")) if losers else "弱势方向"
        conclusions = [
            "仓位判断：风险预算保持中性，只有市场内部强弱由单日表现延续为连续量价确认后，才评估提高风险暴露。",
            f"方向选择：对{top_gainer}等强势方向，重点跟踪回踩承接与公开信息的后续验证，不以单日涨幅作为追价依据。",
            f"风险控制：对{top_loser}等承压方向，控制集中暴露；若技术位置继续走弱，先执行风险管理与事实复核。",
        ]
        candidate = _mapping(investment_manager_brief)
        brief_paragraphs = _clean_paragraphs(str(candidate.get("paragraph") or ""))
        source_urls = [
            str(url).strip()
            for url in candidate.get("source_urls", [])
            if isinstance(url, str) and url.strip()
        ]
        news_by_url = {
            str(item.get("url") or "").strip(): item
            for item in _rows(facts.get("news"))
            if str(item.get("url") or "").strip()
        }
        source_records: list[tuple[str, str, str, str]] = []
        for url in source_urls:
            item = news_by_url.get(url, {})
            title = str(item.get("title") or "参考资料")
            source = str(item.get("source") or item.get("provider") or "公开来源")
            published = str(item.get("published_at") or "")[:10]
            display_url = _report_source_url(url)
            if display_url:
                source_records.append((title, source, published, display_url))

        section_title = "二、策略研究与市场研判"
        markdown_lines = [f"## {section_title}", "", *[f"- {item}" for item in conclusions]]
        html = [f"<section><h2>{section_title}</h2><ul>"]
        html.extend(f"<li>{escape(item)}</li>" for item in conclusions)
        html.append("</ul>")
        if brief_paragraphs:
            markdown_lines.extend(
                [
                    "",
                    "### 模型辅助深度复盘",
                    "",
                    "以下研判由 DeepSeek 基于本次事实快照和已采集新闻生成，模型负责归纳与情景推演，行情数值仍以 iFind 事实快照为准。",
                    "",
                    "\n\n".join(brief_paragraphs),
                ]
            )
            if source_records:
                markdown_lines.extend(
                    [
                        "",
                        f"参考来源：共 {len(source_records)} 条，完整链接见网页版；报告正文不直接铺排长网址。",
                        *[
                            f"- {title}｜{source}"
                            + (f"｜{published}" if published else "")
                            for title, source, published, _ in source_records
                        ],
                    ]
                )
            html.append('<div class="ai-brief"><h3>模型辅助深度复盘</h3>')
            html.append(
                '<p class="data-note">以下研判由 DeepSeek 基于本次事实快照和已采集新闻生成；行情数值仍以 iFind 事实快照为准。</p>'
            )
            html.append(_paragraph_html(brief_paragraphs))
            if source_records:
                links = "".join(
                    f'<li><a href="{escape(url, quote=True)}" rel="noopener noreferrer">{escape(title)}</a>'
                    f'｜{escape(source)}{("｜" + escape(published)) if published else ""}</li>'
                    for title, source, published, url in source_records
                )
                html.append(
                    f'<p class="source-label">参考来源（共 {len(source_records)} 条）</p>'
                    f'<ul class="source-links">{links}</ul>'
                )
            html.append("</div>")
        else:
            note = "本次未取得可用的 DeepSeek 深度研判，正式模式应视为阻断项并重新运行，不得以确定性底稿冒充模型输出。"
            markdown_lines.extend(["", note])
            html.append(f'<p class="data-note">{escape(note)}</p>')
        html.append("</section>")
        return ReportSection(section_title, "\n".join(markdown_lines), "".join(html))

    def _market_structure(self, facts: Mapping[str, Any]) -> ReportSection:
        gainers, losers = self._ranking(facts)
        gain_rows = [
            (
                str(item.get("name") or item.get("code") or "--"),
                _format_percent(item.get("change_pct")),
                _format_amount(item.get("amount")),
                str(item.get("category") or "--"),
            )
            for item in gainers
        ]
        loss_rows = [
            (
                str(item.get("name") or item.get("code") or "--"),
                _format_percent(item.get("change_pct")),
                _format_amount(item.get("amount")),
                str(item.get("category") or "--"),
            )
            for item in losers
        ]
        strong_names = "、".join(str(item.get("name") or item.get("code") or "--") for item in gainers[:5])
        weak_names = "、".join(str(item.get("name") or item.get("code") or "--") for item in losers[:5])
        paragraphs = [
            "当日结构并非简单的普涨或普跌。上涨端以"
            + (strong_names or "可用强势方向不足")
            + "为代表；下跌端则主要集中在"
            + (weak_names or "可用弱势方向不足")
            + "。排行反映的是单日横截面强弱，不应直接等同于基本面变化，也不应据此形成单一因果解释。",
            "从交易结构看，强势方向后续是否能够维持成交活跃度、相对强度与技术位置的同步改善，是判断其持续性的关键；弱势方向则需观察承压是否继续扩散，还是在关键支撑附近出现止跌与分化。板块成交额按各自口径展示，只用于比较活跃度，不宜跨板块简单相加为全市场成交额。",
        ]
        headers = ["方向", "涨跌幅", "成交额", "分类"]
        markdown = "\n".join(
            [
                "## 三、当日结构拆解",
                "",
                *paragraphs,
                "",
                "### 涨幅前五",
                "",
                _markdown_table(headers, gain_rows) if gain_rows else "当日未提供可用涨幅排行。",
                "",
                "### 跌幅前五",
                "",
                _markdown_table(headers, loss_rows) if loss_rows else "当日未提供可用跌幅排行。",
            ]
        )
        html = ["<section><h2>三、当日结构拆解</h2>", _paragraph_html(paragraphs), "<h3>涨幅前五</h3>"]
        html.append(_html_table(headers, gain_rows) if gain_rows else "<p>当日未提供可用涨幅排行。</p>")
        html.append("<h3>跌幅前五</h3>")
        html.append(_html_table(headers, loss_rows) if loss_rows else "<p>当日未提供可用跌幅排行。</p>")
        html.append("</section>")
        return ReportSection("三、当日结构拆解", markdown, "".join(html))

    def _technical_watch(self, facts: Mapping[str, Any]) -> ReportSection:
        technicals = _mapping(facts.get("technicals"))
        rows: list[tuple[str, str, str, str, str, str]] = []
        for code, raw in technicals.items():
            item = _mapping(raw)
            if item.get("close") is None:
                continue
            ma = _mapping(item.get("moving_averages"))
            supports = "、".join(_format_number(value, 2) for value in item.get("supports", [])[:2])
            resistances = "、".join(_format_number(value, 2) for value in item.get("resistances", [])[:2])
            rows.append(
                (
                    str(item.get("name") or code),
                    str(item.get("trend") or "--"),
                    _format_number(item.get("close"), 2),
                    _format_number(ma.get("ma_20"), 2),
                    supports or "--",
                    resistances or "--",
                )
            )
        headers = ["重点方向", "趋势", "收盘", "MA20", "支撑区", "压力区"]
        paragraph = (
            "技术点位用于识别价格所处位置与后续观察区间，不构成预测或交易指令。"
            "若数据未覆盖宽基指数，将仅展示已纳入重点板块历史跟踪的标的。"
        )
        markdown = "\n".join(
            [
                "## 四、重点方向技术观察",
                "",
                paragraph,
                "",
                _markdown_table(headers, rows) if rows else "当日未提供可用技术指标。",
            ]
        )
        html = "<section><h2>四、重点方向技术观察</h2>" + _paragraph_html([paragraph])
        html += _html_table(headers, rows) if rows else "<p>当日未提供可用技术指标。</p>"
        html += "</section>"
        return ReportSection("四、重点方向技术观察", markdown, html)

    def _sector_analysis(self, facts: Mapping[str, Any]) -> ReportSection:
        selected = _rows(facts.get("selected_sectors"))
        technicals = _mapping(facts.get("technicals"))
        gainers, losers = self._ranking(facts)
        gain_codes = {str(item.get("code") or "") for item in gainers}
        loss_codes = {str(item.get("code") or "") for item in losers}
        rows: list[tuple[str, str, str, str, str]] = []
        for item in selected:
            code = str(item.get("code") or "")
            technical = _mapping(technicals.get(code))
            if code in gain_codes:
                positioning = "涨幅前列"
            elif code in loss_codes:
                positioning = "跌幅前列"
            else:
                positioning = "重点跟踪"
            support = "、".join(_format_number(value, 2) for value in technical.get("supports", [])[:1])
            resistance = "、".join(_format_number(value, 2) for value in technical.get("resistances", [])[:1])
            rows.append(
                (
                    str(item.get("name") or code or "--"),
                    positioning,
                    _format_percent(item.get("change_pct")),
                    support or "--",
                    resistance or "--",
                )
            )
        headers = ["方向", "当日定位", "涨跌幅", "观察支撑", "观察压力"]
        paragraphs = [
            "重点板块以当日横截面排名和已有技术指标筛选。"
            "板块表现、技术位置和新闻事实需要同时满足，才可作为后续持续性观察的依据。",
            "对于没有对应可归档新闻的板块，报告会保留“事实待补充”的状态，而不会由模型补写催化逻辑。",
        ]
        markdown = "\n".join(
            ["## 五、领涨与弱势方向", "", *paragraphs, "", _markdown_table(headers, rows) if rows else "当日未提供重点板块。"]
        )
        html = "<section><h2>五、领涨与弱势方向</h2>" + _paragraph_html(paragraphs)
        html += _html_table(headers, rows) if rows else "<p>当日未提供重点板块。</p>"
        html += "</section>"
        return ReportSection("五、领涨与弱势方向", markdown, html)

    def _overseas_market(self, facts: Mapping[str, Any]) -> ReportSection:
        market = [
            row for row in self._market_rows(facts)
            if str(row.get("code") or "") in _OVERSEAS_INDEX_CODES
        ]
        extras = _mapping(facts.get("extras"))
        review_date = str(facts.get("review_date") or "--")
        overseas_as_of = str(
            facts.get("overseas_market_as_of")
            or extras.get("overseas_market_as_of")
            or "--"
        )
        hong_kong_as_of = str(
            extras.get("hong_kong_market_as_of")
            or _mapping(_mapping(facts.get("data_quality")).get("overseas")).get(
                "hong_kong_as_of"
            )
            or review_date
        )
        headers = ["\u6d77\u5916\u6807\u7684", "\u4ee3\u7801", "\u6536\u76d8\u65e5\u671f", "\u6536\u76d8", "\u6da8\u8dcc\u5e45", "\u6210\u4ea4\u989d"]
        rows = [
            (
                str(item["display_name"]),
                str(item.get("code") or "--"),
                str(item.get("date") or item.get("trade_date") or overseas_as_of),
                _format_number(item.get("close"), 2),
                _format_percent(item.get("pct_change")),
                _format_amount(item.get("amount")),
            )
            for item in market
        ]
        heading = "\u516d\u3001\u6d77\u5916\u5e02\u573a\u4e0e\u8de8\u5e02\u573a\u89c2\u5bdf"
        overnight_rows = [
            item
            for item in market
            if str(item.get("code") or "") in _OVERNIGHT_OVERSEAS_INDEX_CODES
        ]
        hong_kong_rows = [
            item
            for item in market
            if str(item.get("code") or "") in _SAME_DAY_OVERSEAS_INDEX_CODES
        ]
        method_parts: list[str] = []
        if overnight_rows:
            if overseas_as_of == review_date:
                method_parts.append(
                    f"\u672c\u62a5\u544a\u4e8e\u5317\u4eac\u65f6\u95f4\u76d8\u524d\u751f\u6210\uff0c{review_date} \u7684\u7f8e\u80a1\u4ea4\u6613\u5df2\u5b8c\u6210\u6536\u76d8\uff0c\u56e0\u6b64\u7f8e\u80a1\u6307\u6570\u4f7f\u7528 {overseas_as_of} \u7684\u540c\u65e5\u5df2\u9a8c\u8bc1 OHLC \u6570\u636e\u4f5c\u4e3a\u9694\u591c\u53c2\u7167\u3002"
                )
            else:
                method_parts.append(
                    f"\u7f8e\u80a1\u5e02\u573a\u5c1a\u672a\u5728 {review_date} A\u80a1\u6536\u76d8\u65f6\u5b8c\u6210\u5f53\u65e5\u4ea4\u6613\uff0c\u56e0\u6b64\u7f8e\u80a1\u6307\u6570\u91c7\u7528 {overseas_as_of} \u7684\u4e0a\u4e00\u5b8c\u6210\u6536\u76d8\u6570\u636e\u4f5c\u4e3a\u9694\u591c\u53c2\u7167\u3002"
                )
        if hong_kong_rows:
            method_parts.append(
                f"\u6052\u751f\u79d1\u6280\u6307\u6570\u91c7\u7528 {hong_kong_as_of} \u7684\u6e2f\u80a1\u5f53\u65e5\u6536\u76d8\u6570\u636e\uff0c\u5355\u72ec\u6309\u5f53\u65e5\u4ea4\u6613\u53e3\u5f84\u5c55\u793a\u3002"
            )
        method_note = "".join(method_parts) or "\u6d77\u5916\u5e02\u573a\u6570\u636e\u6309\u5404\u81ea\u4ea4\u6613\u6240\u7684\u5df2\u5b8c\u6210\u6536\u76d8\u65f6\u70b9\u5c55\u793a\u3002"
        overseas_quality = _mapping(_mapping(facts.get("data_quality")).get("overseas"))
        raw_missing_codes = _plain(overseas_quality.get("chart_history_missing_codes"))
        missing_codes = (
            [str(code) for code in raw_missing_codes if str(code) in _OVERSEAS_INDEX_CODES]
            if isinstance(raw_missing_codes, list)
            else []
        )
        unavailable_labels = [_INDEX_LABELS.get(code, code) for code in missing_codes]
        separator = "\u3001"
        no_coverage_label = "\u65e0"
        insufficient_change_label = "\u6da8\u8dcc\u6570\u636e\u4e0d\u8db3"
        covered_labels = separator.join(str(item["display_name"]) for item in market)
        unavailable_joined = separator.join(unavailable_labels)
        coverage_note = (
            f"\u672c\u6b21\u5feb\u7167\u8986\u76d6\uff1a{covered_labels or no_coverage_label}\u3002"
            + (
                f"{unavailable_joined}\u672a\u53d6\u5f97\u53ef\u7528\u4e8eK\u7ebf\u56fe\u7684\u6709\u6548\u5386\u53f2 OHLC \u884c\u60c5\uff0c\u7cfb\u7edf\u672a\u5c55\u793a\u7a7a\u767d\u56fe\u8868\u6216\u4ee5\u4f30\u7b97\u503c\u66ff\u4ee3\u3002"
                if unavailable_labels
                else "\u5df2\u8986\u76d6\u6807\u7684\u7684K\u7ebf\u56fe\u5747\u57fa\u4e8e\u53d6\u5f97\u7684\u6709\u6548\u5386\u53f2\u884c\u60c5\u751f\u6210\u3002"
            )
        )
        if not rows:
            unavailable = "\u4e8b\u5b9e\u5feb\u7167\u672a\u8986\u76d6\u53ef\u7528\u6d77\u5916\u5e02\u573a\u884c\u60c5\uff0c\u6682\u4e0d\u636e\u6b64\u4f5c\u8de8\u5e02\u573a\u5224\u65ad\u3002"
            markdown = f"## {heading}\n\n{method_note}\n\n{unavailable}"
            html = f"<section><h2>{heading}</h2>" + _paragraph_html([method_note, unavailable]) + "</section>"
            return ReportSection(heading, markdown, html)

        change_summary = "\uff1b".join(
            f"{name} {change}" for name, _, _, _, change, _ in rows if change != "--"
        )
        positive = [str(item["display_name"]) for item in market if self._number(item.get("pct_change")) > 0]
        negative = [str(item["display_name"]) for item in market if self._number(item.get("pct_change")) < 0]
        next_day_reference = "\u9694\u591c\u7f8e\u80a1\u79d1\u6280\u6307\u6570\u7684\u5ef6\u7eed\u6027" if overnight_rows else "\u6e2f\u80a1\u79d1\u6280\u6307\u6570\u4e0eA\u80a1\u79d1\u6280\u65b9\u5411\u7684\u8054\u52a8\u60c5\u51b5"
        paragraphs = [
            method_note,
            coverage_note,
            f"\u672c\u6b21\u5feb\u7167\u7eb3\u5165\u7684\u6d77\u5916\u89c2\u5bdf\u6807\u7684\u8868\u73b0\u4e3a\uff1a{change_summary or insufficient_change_label}\u3002\u6d77\u5916\u6807\u7684\u6309\u5176\u81ea\u8eab\u4ea4\u6613\u53e3\u5f84\u5c55\u793a\uff0c\u4e0d\u4e0e A \u80a1\u6210\u4ea4\u989d\u76f4\u63a5\u76f8\u52a0\uff0c\u4e5f\u4e0d\u636e\u5355\u65e5\u6da8\u8dcc\u63a8\u65ad\u5168\u7403\u8d44\u91d1\u7684\u786e\u5b9a\u65b9\u5411\u3002",
            (f"{separator.join(positive)}\u8d70\u5f3a" if positive else "\u90e8\u5206\u6d77\u5916\u6807\u7684\u8d70\u5f3a")
            + (f"\uff1b{separator.join(negative)}\u627f\u538b\u3002" if negative else "\u3002")
            + "\u5176\u4e2d\u79d1\u6280\u76f8\u5173\u6307\u6570\u53ef\u4f5c\u4e3a\u98ce\u9669\u504f\u597d\u4e0e\u884c\u4e1a\u4f30\u503c\u73af\u5883\u7684\u5916\u90e8\u89c2\u5bdf\u53d8\u91cf\uff0c\u4f46\u4e0d\u540c\u5e02\u573a\u7684\u65f6\u533a\u3001\u6210\u5206\u3001\u653f\u7b56\u4e0e\u4f30\u503c\u57fa\u7840\u5e76\u4e0d\u76f8\u540c\uff0c\u4e0d\u80fd\u628a\u540c\u6b65\u6ce2\u52a8\u76f4\u63a5\u89e3\u91ca\u4e3a\u56e0\u679c\u4f20\u5bfc\u3002",
            f"\u4e0b\u4e00\u4ea4\u6613\u65e5\u5b9c\u5c06{next_day_reference}\uff0c\u4e0e A \u80a1\u79d1\u6280\u3001\u534a\u5bfc\u4f53\u7b49\u65b9\u5411\u7684\u91cf\u4ef7\u3001\u884c\u4e1a\u6392\u540d\u53ca\u65b0\u589e\u65b0\u95fb\u5206\u522b\u6838\u5bf9\uff1b\u82e5\u5185\u5916\u5e02\u573a\u4fe1\u53f7\u5206\u5316\uff0c\u5e94\u4f18\u5148\u4fdd\u7559\u5206\u5316\u672c\u8eab\uff0c\u800c\u975e\u5f3a\u884c\u5f52\u7eb3\u4e3a\u5355\u4e00\u7ed3\u8bba\u3002",
        ]
        markdown = "\n".join([f"## {heading}", "", *paragraphs, "", _markdown_table(headers, rows)])
        html = f"<section><h2>{heading}</h2>" + _paragraph_html(paragraphs)
        html += _html_table(headers, rows) + "</section>"
        return ReportSection(heading, markdown, html)

    def _news_mapping(self, facts: Mapping[str, Any]) -> ReportSection:
        news = _rows(facts.get("news"))
        china_news = [
            item for item in news if str(item.get("region") or "").strip().lower() == "china"
        ]
        other_news = [item for item in news if item not in china_news]
        selected_news = [*china_news[:5], *other_news[:3]]
        for item in news:
            if len(selected_news) >= 8:
                break
            if item not in selected_news:
                selected_news.append(item)
        headers = ["事件", "来源", "发布时间", "市场映射 / 待验证项"]
        rows: list[tuple[str, str, str, str]] = []
        markdown_lines = ["## 七、新闻与市场映射", ""]
        for item in selected_news:
            title = str(item.get("title") or "--")
            source = str(item.get("source") or item.get("provider") or "--")
            published = str(item.get("published_at") or "--")
            summary = " ".join(str(item.get("summary") or "").split())
            note = summary[:180] + ("…" if len(summary) > 180 else "") if summary else "以原文为准。"
            rows.append((title, source, published, note))
            url = str(item.get("url") or "").strip()
            markdown_lines.append(f"- {title}｜{source}｜{published}")
        if not rows:
            markdown_lines.append("当日未提供可归档新闻；相关事件逻辑须待人工补充。")
        markdown_lines.extend(
            [
                "",
                "新闻仅用于记录已经采集的公开信息。事件与价格表现之间并不自动构成因果关系，"
                "需要结合原文、时间顺序和后续数据验证。",
            ]
        )
        html = ["<section><h2>七、新闻与市场映射</h2>"]
        html.append(_html_table(headers, rows) if rows else "<p>当日未提供可归档新闻；相关事件逻辑须待人工补充。</p>")
        if rows:
            html.append('<ul class="news-links">')
            for item in news[:8]:
                url = _report_source_url(item.get("url"))
                title = str(item.get("title") or "--")
                if url:
                    html.append(
                        f'<li><a href="{escape(url, quote=True)}" rel="noopener noreferrer">{escape(title)}</a></li>'
                    )
            html.append("</ul>")
        html.append(
            "<p>新闻仅用于记录已经采集的公开信息。事件与价格表现之间并不自动构成因果关系，"
            "需要结合原文、时间顺序和后续数据验证。</p></section>"
        )
        return ReportSection("七、新闻与市场映射", "\n".join(markdown_lines), "".join(html))

    def _strategy_and_watchlist(self, facts: Mapping[str, Any]) -> ReportSection:
        technicals = _mapping(facts.get("technicals"))
        gainers, losers = self._ranking(facts)
        gain_codes = {str(item.get("code") or "") for item in gainers}
        loss_codes = {str(item.get("code") or "") for item in losers}
        rows: list[tuple[str, str, str, str]] = []
        for code, raw in technicals.items():
            item = _mapping(raw)
            name = str(item.get("name") or code)
            supports = "、".join(_format_number(value, 2) for value in item.get("supports", [])[:1])
            resistances = "、".join(_format_number(value, 2) for value in item.get("resistances", [])[:1])
            if str(code) in gain_codes:
                positioning = "回踩后观察"
                add_condition = f"回踩支撑区{supports or '--'}后，量价表现保持稳定"
                reduce_condition = f"跌破支撑区或无法突破压力区{resistances or '--'}"
            elif str(code) in loss_codes:
                positioning = "控制集中度"
                add_condition = f"先观察是否站回压力区{resistances or '--'}"
                reduce_condition = f"跌破支撑区{supports or '--'}或弱势延续"
            else:
                positioning = "中性跟踪"
                add_condition = f"收复压力区{resistances or '--'}并获得后续确认"
                reduce_condition = f"跌破支撑区{supports or '--'}"
            rows.append((name, positioning, add_condition, reduce_condition))
        headers = ["资产 / 方向", "建议定位", "增配或跟踪条件", "减配或风险条件"]
        paragraphs = [
            "下表为观察框架，不是自动交易指令。条件以既有技术指标为锚点，"
            "实际决策仍应纳入组合约束、流动性、估值、公告和风险承受能力。",
            "次日优先观察：强势方向能否在关键支撑区上方稳定，弱势方向是否出现进一步扩散，"
            "以及新闻事实是否有新增、修订或失效。",
        ]
        markdown = "\n".join(
            ["## 八、组合策略与次日观察", "", *paragraphs, "", _markdown_table(headers, rows) if rows else "技术条件不足，暂不生成策略表。"]
        )
        html = "<section><h2>八、组合策略与次日观察</h2>" + _paragraph_html(paragraphs)
        html += _html_table(headers, rows) if rows else "<p>技术条件不足，暂不生成策略表。</p>"
        html += "</section>"
        return ReportSection("八、组合策略与次日观察", markdown, html)

    def _sources_and_risk(self, facts: Mapping[str, Any]) -> ReportSection:
        quality = _mapping(facts.get("data_quality"))
        issues = quality.get("issues") if isinstance(quality.get("issues"), list) else []
        status = "数据质量校验未发现错误。" if quality.get("is_valid") is True else (
            f"数据质量校验记录 {len(issues)} 项问题；发布前需要人工复核。" if issues else "数据质量状态未提供；发布前需要人工复核。"
        )
        provenance = _mapping(facts.get("provenance"))
        provider = str(provenance.get("market_provider") or "--")
        review_date = str(facts.get("review_date") or "--")
        rows = [
            ("行情与技术指标", provider, f"截至 {review_date} 的事实快照"),
            ("行业横截面", provider, "按当日可用行业/概念指数数据排序"),
            ("新闻", str(_mapping(provenance.get("news")).get("provider") or "--"), "标题、时间、摘要与原始链接以采集快照为准"),
        ]
        headers = ["信息类别", "来源", "使用口径"]
        risk = "本报告不构成任何投资建议；历史表现不代表未来表现。"
        markdown = "\n".join(
            [
                "## 九、信息来源与风险提示",
                "",
                _markdown_table(headers, rows),
                "",
                f"- 数据质量：{status}",
                f"- {risk}",
            ]
        )
        html = "<section><h2>九、信息来源与风险提示</h2>" + _html_table(headers, rows)
        html += f"<ul><li>数据质量：{escape(status)}</li><li>{escape(risk)}</li></ul></section>"
        return ReportSection("九、信息来源与风险提示", markdown, html)

    @staticmethod
    def _number(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    generate = build


DeterministicReportService = ReportService


def build_deterministic_report(
    facts: FactsSnapshot | Mapping[str, Any], **kwargs: Any
) -> GeneratedReport:
    return ReportService().build(facts, **kwargs)


