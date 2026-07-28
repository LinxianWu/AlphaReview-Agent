# iFind Quant API — verified usage notes

Ground-truth captured against the live `iFinDPy` SDK and the authorised account on
2026-07-22/23. Every entry below was observed to return `errorcode=0` with real data
unless noted. Do **not** paste credentials into this file.

## SDK surface

`iFinDPy` (single-module SDK) exposes 70 `THS_*` functions. Return objects are
`iFinDPy.THSData` with `.errorcode`, `.errmsg`, `.data` (a pandas DataFrame).

| Purpose | Function | Status |
| --- | --- | --- |
| Login / logout | `THS_iFinDLogin(user, pw)` / `THS_iFinDLogout()` | verified (login returns `0`) |
| History quotes (OHLCV) | `THS_HQ(code, indicators, param, start, end)` | verified |
| Realtime quotes | `THS_RQ` / `THS_RealtimeQuotes` | function present; probed by capability service |
| Data pool (block constituents) | `THS_DP(pool, param, fields)` | verified |
| Natural-language query (问财) | `THS_WC(query, domain)` | verified (index enumeration) |
| Trading calendar | `THS_DateQuery(exchange, params, start, end)` | verified |
| Announcements / reports | `THS_ReportQuery` | present, NOT yet shape-verified |
| News / events | `THS_iEvent(name, paramname, funOption)` | present, NOT yet shape-verified |
| Macro (EDB) | `THS_EDB` / `THS_EDBQuery` | present, NOT yet shape-verified |
| Error decode | `THS_GetErrorInfo(errorcode)` | verified |

## Indicator names — canonical vs. vendor (IMPORTANT)

`THS_HQ` indicator identifiers are camelCase and differ from this project's snake_case
field names. Requesting an unknown name returns a NULL column (it does not error the
request). Verified remaps (see `_IFIND_REQUEST_INDICATORS` in `ifind_sdk.py`):

- `pre_close` → **`preClose`**  (snake_case yielded an all-null column → broke ranking)
- `pct_change` → **`changeRatio`**
- `open/high/low/close/volume/amount` are accepted verbatim.

## Sector / index universe — the key mechanism

Wind-style `801010.SI` codes are rejected (`errorcode=-4210`). iFind's own indices use
the `.TI` suffix and are enumerated through 问财:

```python
THS_WC("同花顺行业指数", "zhishu")   # 407 rows, cols: 指数代码, 指数简称, 指数@同花顺行业指数
THS_WC("同花顺概念指数", "zhishu")   # 389 rows (concept, 885xxx.TI e.g. 智能电网/物联网)
```

- Domain `"zhishu"` (指数) is the 问财 domain for index lists.
- The level-scoped queries `同花顺一/二级行业指数` and `申万一级行业指数` return NO rows for
  this account, so `DEFAULT_SECTOR_QUERIES` uses the unscoped `同花顺行业指数` +
  `同花顺概念指数`; dedup by code keeps multi-level industry rows from double-counting.
- Loaded universe = **410 industry + 389 concept = 799** rows (`code, name, sector_type`).
- `.TI` index OHLCV via `THS_HQ` is verified incl. `preClose`/`amount`/`volume` (foreign
  benchmarks like `NDX.GI`/`SOX.GI` legitimately carry no volume/amount → treated as
  optional, only a negative value is a quality error).

## Block constituents (板块成分股)

```python
THS_DP("block", "YYYY-MM-DD;<blockID>", "date:Y,thscode:Y,security_name:Y")
# -> DataFrame[DATE, THSCODE, SECURITY_NAME]; 001005010 returned 5527 A-share rows
```

## Capability probe results (`data/reference/ifind_capabilities.json`, 2026-07-22)

- verified: history_quotes, realtime_quotes, sector_constituents, trading_calendar, iwencai_special
- available but unverified: announcements, basic_data, date_series, macro_economic, news,
  overseas_quotes, report_query, sector_universe

## Still open

- `THS_iEvent` (general financial news) returns `-209 params error` for the tried
  invocations — parameter contract not yet cracked, so `IFindNewsProvider` stays fail-closed.
- Overseas / commodity / bond entitlements for the non-CN `CORE_INSTRUMENTS`
  (`SPX.GI`, `HSTECH.HI`, `AU.SHF`, `TL.CFE`); only `NDX.GI`/`SOX.GI` returned on 2026-07-22.

## Announcements (公告) — verified

`THS_ReportQuery(thscode, "beginDate:YYYY-MM-DD,endDate:YYYY-MM-DD",
"thscode:Y,reportDate:Y,reportTitle:Y,pdfURL:Y,ctime:Y")` returns a DataFrame with those
columns; `pdfURL` is the filing link (`http://ft.10jqka.com.cn/...`), `ctime` the publish
timestamp. Wired as `make_ifind_announcement_fetcher` (news/ifind_fetchers.py) → injectable
into `IFindAnnouncementProvider`. `reportType:901` returned no rows; omit it.
