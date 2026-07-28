"""Safe ECharts candlestick generation and an explicit renderer fallback contract."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from html import escape
from pathlib import Path
from typing import Any


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        try:
            rows = value.to_dict(orient="records")
            if isinstance(rows, list):
                return [dict(row) for row in rows]
        except (TypeError, ValueError):
            pass
    if isinstance(value, Mapping):
        return [dict(value)]
    return [dict(row) if isinstance(row, Mapping) else dict(vars(row)) for row in value]


def _pick(row: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name in row:
            return row[name]
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _date_text(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value or "")[:10]


def _float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


@dataclass(frozen=True)
class ChartRenderResult:
    rendered: bool
    html_path: Path
    png_path: Path | None = None
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["html_path"] = str(self.html_path)
        result["png_path"] = str(self.png_path) if self.png_path else None
        return result


class ChartService:
    """Generates charts from raw OHLCV bars; it never reads visual pixels as data."""

    ECHARTS_CDN = "https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"

    def build_option(
        self,
        rows: Any,
        *,
        title: str = "K-line chart",
        technical: Mapping[str, Any] | Any | None = None,
    ) -> dict[str, Any]:
        bars: list[tuple[str, float, float, float, float, float]] = []
        for row in _records(rows):
            open_, close, low, high = (
                _float(_pick(row, "open", "open_price")),
                _float(_pick(row, "close", "close_price", "last")),
                _float(_pick(row, "low", "low_price")),
                _float(_pick(row, "high", "high_price")),
            )
            volume = _float(_pick(row, "volume", "vol")) or 0.0
            when = _date_text(_pick(row, "date", "trade_date", "datetime", "time"))
            if not when or any(value is None for value in (open_, close, low, high)):
                continue
            assert open_ is not None
            assert close is not None
            assert low is not None
            assert high is not None
            bars.append((when, open_, close, low, high, volume))
        bars.sort(key=lambda item: item[0])
        dates = [item[0] for item in bars]
        values = [[item[1], item[2], item[3], item[4]] for item in bars]
        volumes = [item[5] for item in bars]
        closes = [item[2] for item in bars]
        has_volume = len([value for value in volumes if value > 0]) >= min(5, len(volumes))

        raw_technical: Any = technical
        if technical is not None and hasattr(technical, "to_dict"):
            raw_technical = technical.to_dict()
        technical_data = dict(raw_technical) if isinstance(raw_technical, Mapping) else {}

        latest_close = values[-1][1] if values else None
        latest_date = dates[-1] if dates else None
        latest_return = (
            ((closes[-1] / closes[-2]) - 1.0) * 100.0
            if len(closes) >= 2 and closes[-2] > 0
            else None
        )
        levels: list[dict[str, Any]] = []
        selected_levels: dict[str, float] = {}
        for kind, label, color in (
            ("supports", "支撑位", "#2f855a"),
            ("resistances", "压力位", "#c53030"),
        ):
            candidates = [
                value
                for value in (_float(value) for value in technical_data.get(kind, []) or [])
                if value is not None
            ]
            if candidates:
                parsed = (
                    min(candidates, key=lambda value: abs(value - latest_close))
                    if latest_close is not None
                    else candidates[0]
                )
                selected_levels[kind] = parsed
                levels.append(
                    {
                        "name": f"{label} {parsed:.2f}",
                        "yAxis": parsed,
                        "lineStyle": {"type": "dashed", "color": color, "width": 1.2},
                        "label": {
                            "show": True,
                            "formatter": "{b}",
                            "color": color,
                            "fontSize": 10,
                            "position": "end",
                        },
                    }
                )

        # Annotations are deliberately kept out of the candle area.  The latest
        # close uses a thin reference line, while the high/low range is shown in
        # the right-hand information rail below.
        if latest_close is not None and latest_date is not None:
            levels.append(
                {
                    "name": f"\u6700\u65b0\u6536\u76d8 {latest_close:.2f}",
                    "yAxis": latest_close,
                    "lineStyle": {"type": "dotted", "color": "#2b6cb0", "width": 1.4},
                    "label": {
                        "show": True,
                        "formatter": "{b}",
                        "position": "end",
                        "color": "#1f4f78",
                        "backgroundColor": "#f5f9ff",
                        "borderColor": "#9cc4ed",
                        "borderWidth": 1,
                        "borderRadius": 3,
                        "padding": [3, 5],
                        "fontSize": 9,
                    },
                }
            )
        recent = bars[-60:]
        recent_high = max(recent, key=lambda item: item[4]) if recent else None
        recent_low = min(recent, key=lambda item: item[3]) if recent else None

        def moving_average(window: int) -> list[float | None]:
            result: list[float | None] = []
            running = 0.0
            for index, value in enumerate(closes):
                running += value
                if index >= window:
                    running -= closes[index - window]
                result.append(round(running / window, 4) if index + 1 >= window else None)
            return result

        def moving_average_volume(values: list[float], window: int) -> list[float | None]:
            result: list[float | None] = []
            running = 0.0
            for index, value in enumerate(values):
                running += value
                if index >= window:
                    running -= values[index - window]
                result.append(round(running / window, 2) if index + 1 >= window else None)
            return result

        series: list[dict[str, Any]] = [
            {
                "name": "K线",
                "type": "candlestick",
                "data": values,
                "xAxisIndex": 0,
                "yAxisIndex": 0,
                "itemStyle": {
                    "color": "#d14a61",
                    "color0": "#3b9c9c",
                    "borderColor": "#d14a61",
                    "borderColor0": "#3b9c9c",
                },
                "markLine": {
                    "silent": True,
                    "symbol": "none",
                    "data": levels,
                }
                if levels
                else None,
            }
        ]
        moving_average_colors = {
            5: "#ef6c00",
            10: "#7b1fa2",
            20: "#1976d2",
            60: "#00897b",
        }
        for window in (5, 10, 20, 60):
            if len(closes) < window:
                continue
            series.append(
                {
                    "name": f"MA{window}",
                    "type": "line",
                    "data": moving_average(window),
                    "xAxisIndex": 0,
                    "yAxisIndex": 0,
                    "showSymbol": False,
                    "smooth": False,
                    "lineStyle": {"width": 1.05, "color": moving_average_colors[window]},
                    "itemStyle": {"color": moving_average_colors[window]},
                    "connectNulls": False,
                    "z": 3,
                }
            )
        volume_ratio: float | None = None
        if has_volume:
            prior_volumes = [value for value in volumes[-6:-1] if value > 0]
            if prior_volumes and volumes[-1] > 0:
                volume_ratio = volumes[-1] / (sum(prior_volumes) / len(prior_volumes))
            volume_data = [
                {
                    "value": round(volume, 2),
                    "itemStyle": {
                        "color": "#d14a61" if values[index][1] >= values[index][0] else "#3b9c9c"
                    },
                }
                for index, volume in enumerate(volumes)
            ]
            series.append(
                {
                    "name": "成交量",
                    "type": "bar",
                    "data": volume_data,
                    "xAxisIndex": 1,
                    "yAxisIndex": 1,
                    "barWidth": "60%",
                }
            )
            series.append(
                {
                    "name": "VMA5",
                    "type": "line",
                    "data": moving_average_volume(volumes, 5),
                    "xAxisIndex": 1,
                    "yAxisIndex": 1,
                    "showSymbol": False,
                    "lineStyle": {"width": 1.1, "color": "#f59e0b"},
                    "itemStyle": {"color": "#f59e0b"},
                    "connectNulls": False,
                    "z": 3,
                }
            )

        trend = str(technical_data.get("trend") or "")
        trend_label = {
            "up": "上行",
            "down": "下行",
            "range": "震荡",
            "insufficient_data": "数据不足",
        }.get(trend, trend or "未判定")
        subtitle_parts = [f"趋势：{trend_label}"]
        if latest_date and latest_close is not None:
            subtitle_parts.append(f"截至 {latest_date}，收盘 {latest_close:.2f}")
        if "supports" in selected_levels:
            subtitle_parts.append(f"支撑 {selected_levels['supports']:.2f}")
        if "resistances" in selected_levels:
            subtitle_parts.append(f"压力 {selected_levels['resistances']:.2f}")
        signals: list[str] = []
        if len(closes) >= 21:
            prior_high = max(item[4] for item in bars[-21:-1])
            prior_low = min(item[3] for item in bars[-21:-1])
            if closes[-1] > prior_high:
                signals.append("收盘突破 20 日高点")
            elif closes[-1] < prior_low:
                signals.append("收盘跌破 20 日低点")
        ma20 = moving_average(20)
        if len(closes) >= 21 and ma20[-1] is not None and ma20[-2] is not None:
            if closes[-2] <= ma20[-2] < closes[-1]:
                signals.append("收盘上穿 MA20")
            elif closes[-2] >= ma20[-2] > closes[-1]:
                signals.append("收盘下穿 MA20")
        if volume_ratio is not None and volume_ratio >= 1.8:
            signals.append(f"当日成交量为 5 日均量的 {volume_ratio:.1f} 倍")
        if not signals:
            signals.append("未触发重大突破或收盘穿越信号")

        sidebar_items: list[tuple[str, str, str]] = []
        if latest_close is not None:
            change_text = f"{latest_return:+.2f}%" if latest_return is not None else "--"
            change_color = "#c53030" if (latest_return or 0) >= 0 else "#087f5b"
            sidebar_items.append(("最新收盘", f"{latest_close:.2f}  {change_text}", change_color))
        if recent_high is not None and recent_low is not None:
            sidebar_items.append(
                ("60 日区间", f"{recent_low[3]:.2f} - {recent_high[4]:.2f}", "#334e68")
            )
        if volume_ratio is not None:
            sidebar_items.append(("量能比", f"今日 / 5日均量 {volume_ratio:.2f}x", "#9a6700"))
        sidebar_items.append(("观察信号", "\n".join(signals[:2]), "#334e68"))
        graphic: list[dict[str, Any]] = []
        for index, (label, value, color) in enumerate(sidebar_items):
            graphic.append(
                {
                    "type": "group",
                    "right": 20,
                    "top": 106 + index * 74,
                    "silent": True,
                    "children": [
                        {
                            "type": "rect",
                            "shape": {"x": 0, "y": 0, "width": 205, "height": 58, "r": 5},
                            "style": {"fill": "#f8fafc", "stroke": "#d9e2ec", "lineWidth": 1},
                        },
                        {
                            "type": "text",
                            "style": {
                                "x": 10,
                                "y": 10,
                                "text": label,
                                "fill": "#627d98",
                                "font": "11px sans-serif",
                            },
                        },
                        {
                            "type": "text",
                            "style": {
                                "x": 10,
                                "y": 29,
                                "text": value,
                                "fill": color,
                                "font": "600 12px sans-serif",
                                "lineHeight": 16,
                            },
                        },
                    ],
                }
            )
        start = max(0.0, (len(dates) - 180) / len(dates) * 100) if dates else 0.0
        x_axes: list[dict[str, Any]] = [
            {
                "type": "category",
                "data": dates,
                "boundaryGap": True,
                "axisLine": {"onZero": False, "lineStyle": {"color": "#9aa7b8"}},
                "axisLabel": {"fontSize": 9, "color": "#5d6b82"},
                "splitLine": {"show": False},
                "min": "dataMin",
                "max": "dataMax",
            }
        ]
        y_axes: list[dict[str, Any]] = [
            {
                "scale": True,
                "splitArea": {"show": True},
                "axisLabel": {"formatter": "{value}", "fontSize": 9},
                "splitLine": {"lineStyle": {"color": "#e6ebf1"}},
            }
        ]
        grids: list[dict[str, Any]] = [
            {"left": "7%", "right": "20%", "top": 88, "height": "60%"}
        ]
        data_zoom_axis = [0]
        if has_volume:
            x_axes.append(
                {
                    "type": "category",
                    "gridIndex": 1,
                    "data": dates,
                    "boundaryGap": True,
                    "axisLabel": {"show": False},
                    "axisLine": {"show": False},
                    "axisTick": {"show": False},
                }
            )
            y_axes.append(
                {
                    "gridIndex": 1,
                    "scale": True,
                    "axisLabel": {"show": False},
                    "axisLine": {"show": False},
                    "axisTick": {"show": False},
                    "splitLine": {"show": False},
                }
            )
            grids.append({"left": "7%", "right": "20%", "top": "76%", "height": "10%"})
            data_zoom_axis.append(1)
        return {
            "animation": False,
            "backgroundColor": "#ffffff",
            "title": {
                "text": title,
                "subtext": " | ".join(subtitle_parts),
                "left": "2%",
                "top": 8,
                "textStyle": {"fontSize": 18, "fontWeight": 700, "color": "#17324d"},
                "subtextStyle": {"fontSize": 10, "color": "#5d6b82", "lineHeight": 16},
            },
            "legend": {
                "data": [
                    item["name"]
                    for item in series
                    if item["name"] not in {"成交量", "VMA5"}
                ],
                "top": 52,
                "right": "10%",
                "itemWidth": 18,
                "itemHeight": 8,
                "textStyle": {"fontSize": 9, "color": "#5d6b82"},
            },
            "tooltip": {"trigger": "axis", "axisPointer": {"type": "cross"}},
            "grid": grids,
            "xAxis": x_axes,
            "yAxis": y_axes,
            "dataZoom": [
                {"type": "inside", "xAxisIndex": data_zoom_axis, "start": start, "end": 100},
                {
                    "show": True,
                    "type": "slider",
                    "xAxisIndex": data_zoom_axis,
                    "start": start,
                    "end": 100,
                    "bottom": 8,
                    "height": 18,
                },
            ],
            "series": series,
            "graphic": graphic,
            "meta": {
                "data_source": "OHLCV",
                "observations": len(values),
                "renderer": "Apache ECharts",
            },
        }

    def render_html(
        self,
        option: Mapping[str, Any],
        path: str | Path,
        *,
        title: str = "Market review chart",
        echarts_url: str | None = None,
    ) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(option, ensure_ascii=False, separators=(",", ":")).replace(
            "</", "<\\/"
        )
        if echarts_url:
            source = echarts_url
        else:
            # Renderer jobs open a local HTML file.  Prefer the checked-in static
            # vendor bundle so PNG generation does not depend on a CDN/network.
            vendor_bundle = (
                Path(__file__).resolve().parents[1] / "static" / "vendor" / "echarts.min.js"
            )
            source = vendor_bundle.as_uri() if vendor_bundle.exists() else self.ECHARTS_CDN
        document = f"""<!doctype html>
<html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">
<title>{escape(title)}</title><style>html,body,#chart{{width:100%;height:100%;margin:0}}body{{min-height:720px;background:#fff}}</style>
</head><body><div id=\"chart\" role=\"img\" aria-label=\"{escape(title)}\"></div>
<script id=\"chart-option\" type=\"application/json\">{payload}</script>
<script src=\"{escape(source, quote=True)}\"></script>
<script>const raw=document.getElementById('chart-option').textContent;const option=JSON.parse(raw);if(window.echarts){{const chart=echarts.init(document.getElementById('chart'));chart.setOption(option);window.addEventListener('resize',()=>chart.resize());}}else{{document.getElementById('chart').textContent='ECharts failed to load; chart data remains embedded in this file.';}}</script>
</body></html>"""
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(document, encoding="utf-8")
        temp.replace(target)
        return target

    def render_png(
        self,
        html_path: str | Path,
        png_path: str | Path,
        *,
        width: int = 1600,
        height: int = 720,
        timeout_ms: int = 15_000,
    ) -> ChartRenderResult:
        """Use Playwright only when installed; return a clear HTML fallback otherwise."""
        html_target, png_target = Path(html_path), Path(png_path)
        if not html_target.exists():
            return ChartRenderResult(False, html_target, None, "chart_html_not_found")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return ChartRenderResult(
                False,
                html_target,
                None,
                "playwright_not_installed; open the generated HTML chart instead",
            )
        try:
            png_target.parent.mkdir(parents=True, exist_ok=True)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(
                    viewport={"width": width, "height": height}, device_scale_factor=1
                )
                page.goto(
                    html_target.resolve().as_uri(), wait_until="networkidle", timeout=timeout_ms
                )
                page.locator("#chart").screenshot(path=str(png_target))
                browser.close()
            if png_target.exists() and png_target.stat().st_size > 0:
                return ChartRenderResult(True, html_target, png_target)
            return ChartRenderResult(False, html_target, None, "renderer_returned_no_png")
        except Exception as exc:  # Rendering must never be represented as successful on failure.
            return ChartRenderResult(
                False, html_target, None, f"playwright_render_failed: {type(exc).__name__}"
            )

    build_candlestick_option = build_option


def build_candlestick_option(rows: Any, **kwargs: Any) -> dict[str, Any]:
    return ChartService().build_option(rows, **kwargs)
