"""LineScope.

Author: Mavs
Description: Verify statement excerpts, ranges, and source navigation.

"""

from textwrap import indent

import pytest

from linescope.model import (
    BackendCapabilities,
    GPUStats,
    LineStats,
    MemorySample,
    ProcessMemoryStats,
    ProfileResult,
    ProfileRun,
    SourceLocation,
    SourceUnit,
    SparkExecution,
)
from linescope.render import render_html
from linescope.render.cell import render_cell_summary
from linescope.render.statements import _Statements
from tests.test_render import ReportDOM


def test_statement_excerpts_share_the_opening_anchor_across_report_views():
    """Show full escaped statements even for measurements on a continuation.

    Check that the full location label links to the opening line. Display
    relative indentation in summaries and preserve the captured indentation
    on the source page. Give Overview AI actions the displayed range.

    """
    code = 'readings.append(\n    Reading(\n        "<tag>&")\n)'
    captured = indent(code, "    ")
    unit = SourceUnit(
        "script",
        "project/script_example.py",
        "\n" * 81 + "if ready:\n" + captured + "\nother_work()\n",
    )
    location = SourceLocation(unit.id, 85)
    result = ProfileResult(
        ProfileRun(
            lines=[
                LineStats(
                    location,
                    wall_time_ns=1_000_000,
                    ram=ProcessMemoryStats(delta_bytes=10, peak_bytes=100),
                    gpu=GPUStats(time_ns=1_000),
                ),
            ],
            memory_samples=[MemorySample(1_000_000, 100, location)],
            spark_executions=[SparkExecution("action", "collect", location)],
        ),
        {unit.id: unit},
        "sampled-backend",
        BackendCapabilities(sampled=True, memory=True, gpu=True),
    )
    document = ReportDOM(render_html(result)).root
    physical_rows = document.find_all("tr", css="source-row")
    assert [row.find_all("code")[0].text() for row in physical_rows[82:87]] == [
        *captured.splitlines(),
        "other_work()",
    ]
    href = f"#{physical_rows[82].attributes['id']}"
    label = "script_example.py:83-86"
    overview = document.find_all("section", id="overview")[0]
    memory = document.find_all("table", css="memory-growth")[0]
    gpu = document.find_all("section", id="gpu")[0]
    spark = document.find_all("table", css="spark-action-summary")[0]
    detail = document.find_all("p", css="spark-trigger")[0]

    for view in (overview, memory, gpu, spark, detail):
        link = view.find_all("a", href=href)[0]
        assert link.text() == label
        assert view.find_all("code", css="statement-code")[0].text() == code
    assert not document.find_all("tag")
    timeline = document.find_all("svg", css="memory-chart")[0]
    assert timeline.find_all("a", href=href)[0].attributes["data-source-label"] == label
    for button in overview.find_all("button", css="ai-source-action"):
        assert button.attributes["data-ai-line"] == "83"
        assert button.attributes["data-ai-end-line"] == "86"

    compact = ReportDOM(render_cell_summary(result, cell=unit)).root
    rows = compact.find_all("tbody")[0].find_all("tr")
    assert [row.find_all("td")[0].text() for row in rows] == ["82", "83-86", "87"]
    assert rows[1].find_all("code")[0].text() == code
    assert rows[1].attributes["data-line"] == "85"
    assert rows[1].find_all("td")[1].text() == "1.00 ms"
    assert not compact.find_all("tr", css="ls-cell-gap")


@pytest.mark.parametrize(
    ("source", "number", "start", "end"),
    [
        ("if (\n    ready\n):\n    run()\n", 2, 1, 3),
        ("if (\n    ready\n):\n    run()\n", 4, 4, 4),
        ("total = 1 + \\\n    2", 2, 1, 2),
        ("value = (\r\n    1\r\n)\r\nbroken = (\r\n", 2, 1, 3),
        ("value = (\r\n    1\r\n)\r\nbroken = (\r\n", 4, 4, 4),
    ],
)
def test_statement_boundaries_keep_headers_and_incomplete_source_local(
    source: str,
    number: int,
    start: int,
    end: int,
):
    """Resolve completed continuations and retain incomplete lines as-is.

    Parameters
    ----------
    source : str
        Captured text with an explicit continuation, header, or partial code.

    number : int
        One-based physical line to resolve.

    start : int
        Expected opening line of the excerpt.

    end : int
        Expected inclusive end line of the excerpt.

    """
    unit = SourceUnit("script", "script.py", source)
    statement = _Statements({unit.id: unit}).get(SourceLocation(unit.id, number))
    assert statement is not None
    assert (statement.start, statement.end, statement.text) == (
        start,
        end,
        "\n".join(source.splitlines()[start - 1 : end]),
    )
