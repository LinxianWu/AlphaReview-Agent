"""可审计的每日市场复盘 Agent。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Settings
from ..logging_config import redact_sensitive_data
from ..pipeline import DailyReviewPipeline, PipelineResult
from .ifind_capability import IFindCapabilityReport, IFindCapabilityService

_BAD_TEXT_MARKERS = ("???", "�", "µ±", "ÎÞÈ¨")
_CRITICAL_CAPABILITIES = ("history_quotes", "date_series", "trading_calendar", "sector_universe")
_OVERSEAS_CAPABILITIES = (
    ("sp500_history", "\u6807\u666e500"),
    ("dow_jones_history", "\u9053\u743c\u65af\u5de5\u4e1a\u5e73\u5747"),
    ("nasdaq100_history", "\u7eb3\u65af\u8fbe\u514b100"),
    ("phlx_semiconductor_history", "\u8d39\u57ce\u534a\u5bfc\u4f53"),
    ("hang_seng_tech_history", "\u6052\u751f\u79d1\u6280"),
)


@dataclass(frozen=True)
class AgentCheck:
    name: str
    status: str
    message: str
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class ReviewAgent:
    """运行前预检、生成日报并审计产物；任何情况下都不补造行情。"""

    def __init__(self, settings: Settings, *, root_dir: str | Path = ".") -> None:
        self.settings = settings
        self.root_dir = Path(root_dir).resolve()

    def _run_dir(self, review_date: date) -> Path:
        return self.root_dir / "data" / "agent_runs" / review_date.isoformat()

    @staticmethod
    def _capability_checks(
        report: IFindCapabilityReport, *, require_real: bool, strict_overseas: bool
    ) -> list[AgentCheck]:
        if not require_real:
            return [AgentCheck("ifind_preflight", "skip", "模拟模式不要求登录或实测 iFind。")]
        results = {item.key: item for item in report.capabilities}
        checks = [
            AgentCheck(
                "ifind_login",
                "pass" if report.login_success else "fail",
                "iFind 登录成功。"
                if report.login_success
                else (report.login_reason or "iFind 登录失败。"),
            )
        ]
        for key in _CRITICAL_CAPABILITIES:
            item = results.get(key)
            verified = bool(item and item.verified)
            checks.append(
                AgentCheck(
                    key,
                    "pass" if verified else "fail",
                    "已通过真实最小调用。"
                    if verified
                    else ((item.reason if item else None) or "能力未通过真实验证。"),
                )
            )
        overseas_status = "fail" if strict_overseas else "warn"
        for key, label in _OVERSEAS_CAPABILITIES:
            item = results.get(key)
            verified = bool(item and item.verified)
            checks.append(
                AgentCheck(
                    key,
                    "pass" if verified else overseas_status,
                    f"{label} 已取得可验证 OHLC。"
                    if verified
                    else (
                        (item.reason if item else None) or f"{label} OHLC 不可用；不会生成假 K 线。"
                    ),
                    {"strict": strict_overseas},
                )
            )
        return checks

    def _configuration_checks(self, *, real: bool, skip_llm: bool) -> list[AgentCheck]:
        if skip_llm:
            return [AgentCheck("deepseek_configuration", "skip", "已显式跳过大模型调用。")]
        if not real:
            return [AgentCheck("deepseek_configuration", "skip", "模拟模式不校验 DeepSeek 密钥。")]
        configured = self.settings.deepseek_configured
        return [
            AgentCheck(
                "deepseek_configuration",
                "pass" if configured else "fail",
                "DeepSeek API 已配置。" if configured else "缺少 DEEPSEEK_API_KEY。",
                {
                    "model": self.settings.deepseek_model_report,
                    "thinking": self.settings.deepseek_report_thinking,
                    "reasoning_effort": self.settings.deepseek_reasoning_effort,
                    "max_tokens": self.settings.deepseek_report_max_tokens,
                },
            )
        ]

    @staticmethod
    def _artifact_checks(
        result: PipelineResult,
        *,
        real: bool,
        skip_llm: bool,
        skip_charts: bool,
        strict_overseas: bool,
    ) -> list[AgentCheck]:
        checks: list[AgentCheck] = []
        required = (
            "facts.json",
            "report.json",
            "report.md",
            "generated.json",
            "validation.json",
            "assets.json",
        )
        missing_files = [name for name in required if not (result.output_dir / name).is_file()]
        checks.append(
            AgentCheck(
                "required_artifacts",
                "pass" if not missing_files else "fail",
                "日报核心审计文件齐全。" if not missing_files else "日报核心审计文件不完整。",
                {"missing_files": missing_files},
            )
        )
        if missing_files:
            return checks
        try:
            generated = json.loads(
                (result.output_dir / "generated.json").read_text(encoding="utf-8")
            )
            report_text = (result.output_dir / "report.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            checks.append(AgentCheck("artifact_readability", "fail", f"无法读取审计文件：{exc}"))
            return checks
        parsed = generated.get("parsed_json") or {}
        manager_brief = parsed.get("investment_manager_brief") or {}
        brief = str(manager_brief.get("paragraph") or "").strip()
        brief_chars = len(re.sub(r"\s+", "", brief))
        paragraphs = len([part for part in re.split(r"\n\s*\n", brief) if part.strip()])
        llm_is_real = bool(
            brief
            and generated.get("is_mock") is False
            and generated.get("model")
            and "mock" not in str(generated.get("model")).lower()
        )
        if skip_llm:
            checks.extend(
                (
                    AgentCheck("deepseek_real_call", "skip", "已显式跳过大模型调用。"),
                    AgentCheck("deepseek_length", "skip", "已显式跳过大模型篇幅检查。"),
                )
            )
        elif real:
            checks.extend(
                (
                    AgentCheck(
                        "deepseek_real_call",
                        "pass" if llm_is_real else "fail",
                        "已确认报告使用真实 DeepSeek 输出。"
                        if llm_is_real
                        else "未发现可验证的真实 DeepSeek 输出。",
                        {"model": generated.get("model")},
                    ),
                    AgentCheck(
                        "deepseek_length",
                        "pass" if brief_chars >= 600 else "fail",
                        "DeepSeek 复盘研判不少于 600 字。"
                        if brief_chars >= 600
                        else f"DeepSeek 研判仅 {brief_chars} 字。",
                        {"brief_chars": brief_chars, "minimum": 600},
                    ),
                    AgentCheck(
                        "deepseek_paragraphs",
                        "pass" if paragraphs >= 2 else "warn",
                        "DeepSeek 研判已分段。"
                        if paragraphs >= 2
                        else "DeepSeek 研判建议至少分为两个自然段。",
                        {"paragraph_count": paragraphs},
                    ),
                )
            )
        else:
            checks.extend(
                (
                    AgentCheck("deepseek_real_call", "skip", "模拟模式不要求真实 DeepSeek 调用。"),
                    AgentCheck("deepseek_length", "skip", "模拟模式不验收真实模型篇幅。"),
                )
            )
        checks.append(
            AgentCheck(
                "overseas_section",
                "pass" if "海外市场" in report_text else "fail",
                "报告包含海外市场章节。" if "海外市场" in report_text else "报告缺少海外市场章节。",
            )
        )
        text_paths = [
            result.output_dir / name
            for name in (
                "report.md",
                "report.json",
                "generated.json",
                "validation.json",
                "assets.json",
            )
        ]
        matched: dict[str, list[str]] = {}
        for path in text_paths:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                matched[str(path)] = ["UTF-8读取失败"]
                continue
            markers = [marker for marker in _BAD_TEXT_MARKERS if marker in text]
            if markers:
                matched[str(path)] = markers
        checks.append(
            AgentCheck(
                "text_encoding",
                "pass" if not matched else "fail",
                "文本产物未发现常见乱码。" if not matched else "文本产物存在乱码或编码错误。",
                {"matched": matched},
            )
        )
        overseas = (result.data_quality or {}).get("overseas") or {}
        available = list(overseas.get("chart_history_available_codes") or [])
        missing = list(overseas.get("chart_history_missing_codes") or [])
        if skip_charts:
            chart_status, chart_message = "skip", "已显式跳过 K 线图生成。"
        elif available:
            chart_status = "fail" if strict_overseas and missing else "pass"
            chart_message = "已使用真实 OHLC 生成海外市场 K 线。"
        else:
            chart_status = "fail" if strict_overseas else "warn"
            chart_message = "海外 OHLC 不可用；系统已拒绝生成空白或模拟 K 线。"
        checks.append(
            AgentCheck(
                "overseas_charts",
                chart_status,
                chart_message,
                {"available_codes": available, "missing_codes": missing, "strict": strict_overseas},
            )
        )
        export_failures = [
            name
            for name, asset in result.assets.items()
            if not isinstance(asset, dict) or not bool(asset.get("success"))
        ]
        checks.append(
            AgentCheck(
                "document_exports",
                "pass" if not export_failures else "fail",
                "HTML、DOCX 导出均成功。" if not export_failures else "部分报告格式导出失败。",
                {"failed_formats": export_failures},
            )
        )
        validation_ok = bool((result.validation or {}).get("is_valid"))
        quality_ok = bool((result.data_quality or {}).get("is_valid"))
        checks.append(
            AgentCheck(
                "pipeline_validation",
                "pass" if validation_ok and quality_ok else "fail",
                "事实与数据质量校验均通过。"
                if validation_ok and quality_ok
                else "事实或数据质量校验未通过。",
                {
                    "validation": validation_ok,
                    "data_quality": quality_ok,
                    "pipeline_status": result.status,
                },
            )
        )
        return checks

    @staticmethod
    def _write_summary(path: Path, document: dict[str, Any]) -> None:
        labels = {"pass": "通过", "fail": "失败", "warn": "警告", "skip": "跳过"}
        lines = [
            f"# {document['review_date']} 复盘 Agent 审计摘要",
            "",
            f"- 运行模式：{document['mode']}",
            f"- 总体状态：{document['status']}",
            f"- 检查时间：{document['checked_at']}",
            "",
            "## 检查结果",
            "",
        ]
        for item in document["checks"]:
            label = labels.get(str(item["status"]), str(item["status"]))
            lines.append(f"- **{label}** {item['name']}：{item['message']}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(
        self,
        review_date: date,
        *,
        real: bool,
        preflight_only: bool = False,
        force: bool = False,
        skip_news: bool = False,
        skip_llm: bool = False,
        skip_charts: bool = False,
        strict_overseas: bool = False,
        include_same_day_us: bool = False,
    ) -> dict[str, Any]:
        run_dir = self._run_dir(review_date)
        run_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now(ZoneInfo(self.settings.app_timezone)).date()
        checks = [
            AgentCheck(
                "review_date",
                "pass" if review_date <= today else "fail",
                "复盘日期有效。"
                if review_date <= today
                else f"复盘日期晚于当前日期 {today.isoformat()}。",
            )
        ]
        service = IFindCapabilityService(self.settings)
        capability = service.probe(login=real, as_of=review_date)
        capability_path = service.write_report(capability, run_dir / "ifind_capabilities.json")
        checks.extend(
            self._capability_checks(capability, require_real=real, strict_overseas=strict_overseas)
        )
        checks.extend(self._configuration_checks(real=real, skip_llm=skip_llm))
        pipeline_result: PipelineResult | None = None
        error: str | None = None
        if not preflight_only and not any(item.status == "fail" for item in checks):
            try:
                runtime_settings = self.settings.model_copy(update={"mock_mode": not real})
                pipeline_result = DailyReviewPipeline(
                    settings=runtime_settings, root_dir=self.root_dir
                ).run(
                    review_date,
                    force=force,
                    skip_news=skip_news,
                    skip_llm=skip_llm,
                    skip_charts=skip_charts,
                    mock=not real,
                    include_same_day_us=include_same_day_us,
                )
                checks.extend(
                    self._artifact_checks(
                        pipeline_result,
                        real=real,
                        skip_llm=skip_llm,
                        skip_charts=skip_charts,
                        strict_overseas=strict_overseas,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {str(redact_sensitive_data(str(exc)))[:500]}"
                checks.append(AgentCheck("pipeline", "fail", error))
        elif preflight_only:
            checks.append(AgentCheck("pipeline", "skip", "仅执行预检，未生成日报。"))
        else:
            checks.append(AgentCheck("pipeline", "skip", "存在阻断性预检失败，未启动日报流水线。"))
        statuses = {item.status for item in checks}
        status = (
            "failed"
            if "fail" in statuses
            else ("completed_with_warnings" if "warn" in statuses else "completed")
        )
        document: dict[str, Any] = {
            "agent_version": "1.1",
            "review_date": review_date.isoformat(),
            "checked_at": datetime.now(UTC).isoformat(),
            "mode": "real" if real else "mock",
            "preflight_only": preflight_only,
            "strict_overseas": strict_overseas,
            "status": status,
            "checks": [item.to_dict() for item in checks],
            "capability_report": str(capability_path),
            "pipeline_result": pipeline_result.to_dict() if pipeline_result else None,
            "error": error,
        }
        safe_document = redact_sensitive_data(document)
        destination = run_dir / "agent_report.json"
        destination.write_text(
            json.dumps(safe_document, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        summary_path = run_dir / "agent_summary.md"
        self._write_summary(summary_path, safe_document)
        document["agent_report"] = str(destination)
        document["agent_summary"] = str(summary_path)
        return document


__all__ = ["AgentCheck", "ReviewAgent"]
