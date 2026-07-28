"""Guardrail: the review terminal must not carry data-warehouse bootstrap code.

The product rule is that every market fact comes from the 同花顺 iFind Quant API,
never from a SQL/Hive/Spark/MapReduce pre-step.  This test fails closed if such a
dependency or keyword ever reappears in the application package, so the rule cannot
be silently regressed.  The relational application database (SQLAlchemy over
SQLite/PostgreSQL) that persists reviews is explicitly *not* a data warehouse and is
allowed; we assert on distributed-compute imports/keywords rather than on the word
"sql" in general.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "market_review"

# Whole-word, case-insensitive.  These are the distributed-compute / warehouse
# bootstrap technologies the product deliberately excludes.
_FORBIDDEN = re.compile(
    r"(?i)\b(pyspark|sparksession|spark_session|hive|hiveql|hql|mapreduce|hadoop|hdfs|"
    r"sqoop|oozie|beeline)\b"
)


def _python_sources() -> list[Path]:
    return [
        path
        for path in _PACKAGE_ROOT.rglob("*.py")
        if "__pycache__" not in path.parts
    ]


def test_application_package_has_python_sources() -> None:
    # Guards the guard: a bad glob that finds nothing must not read as "all clean".
    assert _python_sources(), "no application Python sources were discovered"


@pytest.mark.parametrize("path", _python_sources(), ids=lambda path: path.name)
def test_source_file_is_free_of_data_warehouse_bootstrap(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    offending = sorted({match.group(0) for match in _FORBIDDEN.finditer(text)})
    assert not offending, (
        f"{path.relative_to(_PACKAGE_ROOT.parent)} references forbidden data-warehouse "
        f"technology {offending}; market data must come from iFind, not a SQL/Spark/Hive/"
        "MapReduce pre-step"
    )
