"""LineScope.

Author: Mavs
Description: Verify runtime percentages use the profiled wall-time scope.

"""

from copy import deepcopy

import pytest

from linescope.model import (
    BackendCapabilities,
    FunctionStats,
    LineStats,
    ProfileResult,
    ProfileRun,
    SourceLocation,
    SourceUnit,
)
from linescope.render import render_html
from linescope.render.cell import render_cell_summary
from tests.test_render import ReportDOM, cell_values


@pytest.mark.parametrize("sampled", [False, True])
def test_time_percentages_use_elapsed_wall_time_in_every_profile_view(*, sampled: bool):
    """Keep line, file, function, and compact percentages on the same scale.

    Use a run with unattributed elapsed time so normalizing by measured line
    totals, the hottest line, or the current file would produce wrong shares.
    Preserve unknown line time even when execution counts are available.

    Parameters
    ----------
    sampled : bool
        Whether line times are estimates accompanied by sample counts.

    """
    unit = SourceUnit("main", "main.py", "work()\npass\nunmeasured()\n")
    helper = SourceUnit("helper", "helper.py", "help_work()\n")
    result = ProfileResult(
        ProfileRun(
            elapsed_ns=60_000_000_000,
            lines=[
                LineStats(SourceLocation(unit.id, 1), 12_000_000_000, hits=1, samples=1),
                LineStats(SourceLocation(unit.id, 2), 0, hits=0, samples=0),
                LineStats(SourceLocation(unit.id, 3), hits=1, samples=1),
                LineStats(SourceLocation(helper.id, 1), 3_000_000_000, hits=1, samples=1),
            ],
            functions=[FunctionStats(unit.id, "work", 1, 12_000_000_000, calls=1)],
        ),
        {unit.id: unit, helper.id: helper},
        "scalene" if sampled else "trace",
        BackendCapabilities(sampled=sampled, sample_counts=sampled, hit_counts=not sampled),
    )
    before = deepcopy(result)
    document = ReportDOM(render_html(result)).root
    for page_id, expected in (
        ("overview", ["20.0%", "5.0%", "0.0%", "—"]),
        ("files", ["20.0%", "5.0%"]),
        ("functions", ["20.0%"]),
    ):
        table = document.find_all("section", id=page_id)[0].find_all("table")[0]
        assert [header.text() for header in table.find_all("th")][:2] == ["Time", "Time %"]
        rows = table.find_all("tbody")[0].find_all("tr")
        assert [cell_values(row)[1] for row in rows] == expected
        heading = table.find_all("th")[1]
        assert "total profiled elapsed wall time" in heading.attributes["title"]
        assert heading.find_all("button")[0].attributes["data-sort-type"] == "number"
    overview = document.find_all("table", css="hot-lines")[0]
    assert [
        row.attributes["data-column-1"] for row in overview.find_all("tbody")[0].find_all("tr")
    ] == [
        "20.0",
        "5.0",
        "0.0",
        "",
    ]
    source_rows = document.find_all("tr", css="source-row")
    assert [cell_values(row)[2] for row in source_rows] == ["20.0%", "0.0%", "—", "5.0%"]
    assert [row.attributes["data-time-percent"] for row in source_rows] == [
        "20.0",
        "0.0",
        "",
        "5.0",
    ]
    compact = ReportDOM(render_cell_summary(result, cell=unit)).root
    compact_rows = compact.find_all("tbody")[0].find_all("tr")
    assert [cell_values(row)[2] for row in compact_rows] == ["20.0%", "0.0%", "—", "5.0%"]
    assert (
        "this cell's profiled elapsed wall time" in compact.find_all("th")[2].attributes["title"]
    )
    assert result == before


@pytest.mark.parametrize(
    ("duration", "elapsed", "expected", "raw"),
    [
        (None, 1000, "—", ""),
        (0, 1000, "0.0%", "0.0"),
        (100, 0, "—", ""),
        (0, 0, "—", ""),
        (100, -1000, "—", ""),
        (1, 10_000, "<0.1%", "0.01"),
        (1, 1000, "0.1%", "0.1"),
        (1, 3, "33.3%", str(100 / 3)),
        (1500, 1000, "150.0%", "150.0"),
    ],
)
@pytest.mark.parametrize("status", ["success", "failed"])
def test_time_percentages_preserve_unknowns_small_costs_and_overlap(
    duration: int | None, elapsed: int, expected: str, raw: str, status: str
):
    """Display honest ratios for completed and interrupted profiling scopes.

    Keep unavailable denominators blank in sorting data, avoid rounding small
    positive durations to zero, and retain ratios above 100 percent.

    Parameters
    ----------
    duration : int | None
        Attributed line time in nanoseconds, or unavailable.

    elapsed : int
        Root scope's elapsed wall time in nanoseconds.

    expected : str
        Visible percentage or unavailable marker.

    raw : str
        Unrounded numeric sort value, or empty for an unavailable ratio.

    status : str
        Successful or failed run whose collected metrics remain visible.

    """
    unit = SourceUnit("main", "main.py", "work()\n")
    result = ProfileResult(
        ProfileRun(
            elapsed_ns=elapsed,
            lines=[LineStats(SourceLocation(unit.id, 1), duration, hits=1)],
            status=status,
        ),
        {unit.id: unit},
        "trace",
        BackendCapabilities(hit_counts=True),
    )
    full = ReportDOM(render_html(result)).root
    source_row = full.find_all("tr", css="source-row")[0]
    compact = ReportDOM(render_cell_summary(result, cell=unit)).root
    compact_row = compact.find_all("tbody")[0].find_all("tr")[0]
    for row in (source_row, compact_row):
        assert cell_values(row)[2] == expected
        assert row.attributes["data-time-percent"] == raw
    overview_row = (
        full.find_all("table", css="hot-lines")[0].find_all("tbody")[0].find_all("tr")[0]
    )
    assert cell_values(overview_row)[1] == expected
    assert overview_row.attributes["data-column-1"] == raw


def test_merged_child_percentages_use_root_elapsed_once():
    """Measure combined source costs against the enclosing program duration.

    Child wall time already overlaps the parent scope and must not inflate
    the denominator. Repeated source locations retain their combined time.

    """
    unit = SourceUnit("shared", "shared.py", "work()\n")
    result = ProfileResult(
        ProfileRun(
            elapsed_ns=60_000_000_000,
            lines=[LineStats(SourceLocation(unit.id, 1), 12_000_000_000)],
            children=[
                ProfileRun(
                    elapsed_ns=5_000_000_000,
                    lines=[LineStats(SourceLocation(unit.id, 1), 3_000_000_000)],
                )
            ],
        ),
        {unit.id: unit},
        "trace",
        BackendCapabilities(),
    )
    document = ReportDOM(render_html(result)).root
    row = document.find_all("tr", css="source-row")[0]
    assert cell_values(row)[1:3] == ["15.00 s", "25.0%"]
    assert row.attributes["data-time-percent"] == "25.0"
    for page_id in ("overview", "files"):
        row = document.find_all("section", id=page_id)[0].find_all("tbody")[0].find_all("tr")[0]
        assert cell_values(row)[:2] == ["15.00 s", "25.0%"]
