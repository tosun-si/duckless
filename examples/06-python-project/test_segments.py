"""The rule is tested like any Python code: no GCS, no VM.

cd runtime && uv run --with pytest pytest ../examples
"""

import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).with_name("src")))  # what --code src does on the job's VM

from shop.segments import segment_case, segment_of


class TestSegments:
    @pytest.mark.parametrize(("spent", "segment"), [(5e6, "gold"), (4e6, "gold"), (2.5e6, "silver"), (10.0, "bronze")])
    def test_given_a_spend_when_segmenting_then_the_highest_threshold_reached(self, spent: float, segment: str) -> None:
        # when / then
        assert segment_of(spent) == segment

    def test_given_the_sql_rule_when_run_by_duckdb_then_same_segments_as_python(self) -> None:
        # given
        spends = [0.0, 1_999_999.0, 2_000_000.0, 3_999_999.0, 4_000_000.0]

        # when
        rows = duckdb.sql(f"SELECT {segment_case('spent')} FROM unnest({spends}) AS t(spent)").fetchall()

        # then
        assert [r[0] for r in rows] == [segment_of(s) for s in spends]
