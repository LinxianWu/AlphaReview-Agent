# AlphaReview-Agent｜A股盘前复盘智能投研 Agent

这是一个本地运行、可审计的 A 股每日复盘 Agent。它以 **iFind** 为国内行情、交易日历、板块与主行情来源，结合中文财经新闻元数据和 **DeepSeek** 研究研判，统一导出网页、DOCX 及中文 K 线图。

> 正式生成请使用 `scripts\run_review_agent.py`。它在生成前后都会进行数据、模型、文件与乱码检查，比普通流水线入口更适合日常使用。

## 核心能力

- 真实检查 iFind 登录、历史行情、日期序列、交易日历和板块池；
- 生成 A 股指数、板块涨跌、市场宽度、关键点位、中文新闻与海外市场观察；
- DeepSeek 真实调用并生成详细、中文分段的研究研判；正式目标为约 1600–2400 字，事实充分时可更长；
- 生成 HTML、DOCX；DOCX 含可用的中文 K 线图；
- DOCX 封面依次展示全球主流市场热力和行业/概念强弱热力，颜色与数据日期均明确标注；
- 海外市场使用报告日对应的上一已完成交易时段，避免把旧数据误当作当日行情；
- 海外指数仅通过 iFind 获取；iFind 缺少完整 OHLC 时只做明确披露，不调用第三方行情补图；
- 对没有真实、完整且日期匹配的 OHLC 的品种，明确披露并省略 K 线，绝不使用模拟、前值复制或替代指数；
- 网页端提供报告归档、下载、系统健康状态及 Agent 审计页。

## 运行效果

以下截图来自本地真实运行界面，仅展示工作台与报告排版；不包含账号、密钥或其他本地配置。

**统一工作台：** 可查看最新报告、校验状态、盘前自动任务和历史归档。

![AlphaReview-Agent 工作台](docs/images/workbench.png)

**报告详情：** 以核心观点、市场全景、DeepSeek 研判、结构拆解和技术图为主线，并提供 DOCX 导出。

![AlphaReview-Agent 报告详情](docs/images/report-preview.png)

## 在其他 Windows 电脑首次部署

新电脑需先安装 **64 位 Python 3.11**，并取得可用的 iFind 量化接口权限和 DeepSeek API Key。将代码解压到一个之后不再移动的固定目录，例如 `C:\AlphaReview-Agent`，再执行：

```powershell
$projectPath = 'C:\AlphaReview-Agent'
Set-Location -LiteralPath $projectPath
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install iFinDAPI==0.0.8

.\scripts\configure_live_credentials.ps1 -EnableThinking
.\.venv\Scripts\python.exe scripts\verify_ifind.py --real
.\.venv\Scripts\python.exe scripts\verify_deepseek.py --real --allow-network
.\scripts\install_morning_schedule.ps1
```

凭据必须由接收者在新电脑上重新输入，不能复制或发送原电脑的 `.env`。安装成功后项目目录不要移动；如确需移动，必须在新位置重新执行 `install_morning_schedule.ps1`。定时任务不要求终端或网页工作台常驻，但要求 Windows 用户保持登录，电脑处于开机或睡眠状态且网络可用。

## 日常运行（推荐）

打开 Windows PowerShell，复制以下命令；把日期替换成需要复盘的交易日：

```powershell
$projectPath = 'C:\AlphaReview-Agent'  # 改成实际项目目录
Set-Location -LiteralPath $projectPath
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

# 生成完整真实日报；例如复盘 2026 年 7 月 24 日
.\.venv\Scripts\python.exe scripts\run_review_agent.py --date 2026-07-24 --real --force
```

首次或配置变更后，建议先做预检：

```powershell
.\.venv\Scripts\python.exe scripts\run_review_agent.py --date 2026-07-24 --real --preflight-only
```

启动网页界面：

```powershell
.\.venv\Scripts\python.exe -m uvicorn market_review.app.main:app --host 127.0.0.1 --port 8000
```

然后在浏览器打开 `http://127.0.0.1:8000`。网页进程运行期间不要关闭该 PowerShell 窗口；停止服务时按 `Ctrl + C`。

## 运行结果与审计

每次 Agent 运行都会生成：

```text
data\agent_runs\YYYY-MM-DD\ifind_capabilities.json
data\agent_runs\YYYY-MM-DD\agent_report.json
data\agent_runs\YYYY-MM-DD\agent_summary.md
```

状态说明：

- `completed`：所有必需项通过；
- `completed_with_warnings`：报告、导出和必需检查均已完成，但有非阻断告警（常见原因是部分海外指数当日没有可验证的 OHLC）；
- `failed`：存在阻断性失败，需要查看 `agent_report.json` 的 `checks` 和 `error`。

最终文件位置：

```text
data\exports\YYYY-MM-DD\review.html
data\exports\YYYY-MM-DD\review.docx 或 review_新版_*.docx
data\reports\YYYY-MM-DD\facts.json
data\reports\YYYY-MM-DD\assets.json
```

如 `review.docx` 正被 Word 打开，系统会自动新建 `review_新版_*.docx`，不影响本次日报完成；以 `assets.json` 中记录的实际路径为准。

## 海外行情与 K 线规则

海外指数代码映射如下：

```text
SPX.GI    → SPX.GI（优先）    → 标普500
DJI.GI    → DJI.GI（优先）    → 道琼斯工业平均
NDX.GI    → NDX.GI（优先）    → 纳斯达克100
SOX.GI    → SOX.GI（优先）    → 费城半导体指数
HSTECH.HI → HSTECH.HK（优先） → 恒生科技指数
```

- iFind 始终是主数据源；A 股、板块、交易日和海外指数均不使用外部备用行情。
- 海外指数仅通过 iFind 获取；`THS_DS` 无完整 OHLC 时，部分海外指数会使用 iFind 问财 `index` 域补取目标日真实 OHLC；若仍未返回目标交易日的完整 OHLC，系统会明确标记缺失，不使用替代指数、ETF、旧行情或第三方行情补图。

截至 **2026 年 7 月 27 日** 的直接 iFind SDK 实测，纳斯达克100（`NDX.GI`）、费城半导体（`SOX.GI`）和恒生科技（供应商代码 `HSTECH.HK`，报告内仍显示 `HSTECH.HI`）可通过 `THS_DS` 返回目标日完整 OHLC；标普500（`SPX.GI`）和道琼斯工业平均（`DJI.GI`）的标准代码由 iFind 问财确认，当前账户下 `THS_DS` 对二者返回空 OHLC，但 iFind 问财 `index` 域可返回目标日开、高、低、收、前收和涨跌幅。系统因此仅在 iFind 内部补取，不引入任何第三方行情。

## 详细中文文档

凭据配置、网页使用、报告目录、海外缺失处理、故障排查与清理规则，请阅读：

```text
使用说明.md
```

## 安全要求

## 盘前自动生成（推荐）

盘前任务在每个工作日早上 **07:30（Asia/Shanghai）** 运行。它只在当天是中国交易日时执行，并生成**上一个 A 股交易日**的报告；美股部分会使用该报告日已在北京时间凌晨完成收盘的同日美股数据。中国市场休市时任务会安全跳过，不会把旧报告重新生成。任务允许唤醒处于睡眠状态的电脑；运行失败后每 10 分钟重试一次，最多重试 3 次。

首次仅需安装一次 Windows 定时任务：

```powershell
$projectPath = 'C:\AlphaReview-Agent'  # 改成实际项目目录
Set-Location -LiteralPath $projectPath
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
.\scripts\install_morning_schedule.ps1
```

日常只需打开统一网页工作台：

```powershell
.\scripts\open_review_console.ps1 -Restart
```

浏览器会打开 `http://127.0.0.1:8000`。本地管理模式下可点击“立即生成盘前报告”；生成过程与自动任务使用同一条真实 iFind、新闻、DeepSeek、图表和 DOCX 导出链路。

如需取消定时任务：

```powershell
.\scripts\install_morning_schedule.ps1 -Remove
```

每次盘前任务都会保存无凭据的运行日志至 `data\runtime\morning-review-YYYYMMDD-HHMMSS.log`，最新一次日志为 `data\runtime\morning_review_latest.log`。安装任务时会尝试启用 Windows 任务历史；若系统提示权限不足，请以管理员身份执行一次安装命令。任务不要求 PowerShell、Python 或网页工作台常驻；电脑不能关机，Windows 用户必须保持登录，但可以锁屏或让电脑睡眠。

凭据只能保存在项目根目录、已被 Git 忽略的 `.env` 中。不要把账号、密码、API Key、Token 写入代码、README、命令行参数、截图、聊天、报告或日志。任何已经暴露到聊天或终端历史中的凭据都应尽快轮换。
