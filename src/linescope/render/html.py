"""LineScope.

Author: Mavs
Description: Self-contained, escaped, accessible source profiling reports.

"""

from __future__ import annotations

from base64 import b64encode
from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from html import escape, unescape
from importlib.resources import files
from io import StringIO
from itertools import pairwise
import json
import keyword
from math import isfinite, log1p
from pathlib import Path, PurePath
import re
import tokenize
from typing import Any

from linescope.ai.connections import browser_connections
from linescope.ai.context import build_context
from linescope.enums import Backend, NotebookCollection, SourceKind
from linescope.model import (
    BackendCapabilities,
    LineStats,
    ProfileResult,
    ProfileRun,
    SourceUnit,
    SparkExecution,
    SparkOperator,
)
from linescope.render.statements import _Statement, _Statements
from linescope.spark.steps import (
    _operator_cost,
    _spark_steps,
    _SparkCost,
    _SparkPipeline,
    _SparkStep,
    _StepKind,
)


def _key(prefix: str, identity: str) -> str:
    """Create a stable report element identifier from an opaque identity.

    Hash the identity so paths and metadata do not become raw HTML identifiers.

    Parameters
    ----------
    prefix : str
        Prefix used to construct an identifier or nested display label.

    identity : str
        Opaque source or run identity used to derive a stable anchor.

    Returns
    -------
    str
        Stable HTML identifier derived from the opaque input identity.

    """
    return f"{prefix}-{sha256(identity.encode()).hexdigest()[:20]}"


def _source_link(identity: str, line: int = 1) -> str:
    """Create an internal link to a captured source line.

    Use the same stable source anchor format as rendered source pages.

    Parameters
    ----------
    identity : str
        Opaque source or run identity used to derive a stable anchor.

    line : int, default=1
        One-based source line used by the report link.

    Returns
    -------
    str
        Internal anchor pointing to the requested source line.

    """
    return f"#{_key('source', identity)}-L{line}"


def _spark_operator_id(execution_id: str, operator_id: str) -> str:
    """Identify a physical operator within its owning Spark action.

    Scope operator IDs to the action so repeated plans and child notebook
    executions retain independent navigation targets.

    Parameters
    ----------
    execution_id : str
        Opaque action identity owning the physical plan.

    operator_id : str
        Spark operator identity within that action's physical plan.

    Returns
    -------
    str
        Stable report anchor derived from the two opaque identities.

    """
    return f"{_key('spark', execution_id)}-{_key('operator', operator_id)}"


def _statement_label(statement: _Statement) -> str:
    """Format a captured statement's filename and inclusive line range.

    Parameters
    ----------
    statement : _Statement
        Excerpt with its owning snapshot and physical line boundaries.

    Returns
    -------
    str
        Plain location label for display or sorting.

    """
    return f"{_source_name(statement.unit)}:{statement.line_range}"


def _statement_link(statement: _Statement, measured_line: int | None = None) -> str:
    """Link a statement's complete location label to its opening line.

    Parameters
    ----------
    statement : _Statement
        Excerpt from the source page that owns the anchor.

    measured_line : int | None, default=None
        Actual line of the measurement, shown on hover for a continuation.

    Returns
    -------
    str
        Escaped link markup containing the complete location label.

    """
    href = _source_link(statement.unit.id, statement.start)
    label = _statement_label(statement)
    title = (
        f' title="Measured on line {measured_line}"'
        if measured_line is not None and measured_line != statement.start
        else ""
    )
    return f'<a href="{href}"{title}>{escape(label)}</a>'


def _statement_code(statement: _Statement, *, spark: bool = False) -> str:
    """Render an escaped excerpt aligned to the start of its source column.

    Parameters
    ----------
    statement : _Statement
        Captured source text and its physical line boundaries.

    spark : bool, default=False
        Whether to use the Spark trigger's block layout.

    Returns
    -------
    str
        Code element containing the complete statement.

    """
    css = "statement-code spark-source" if spark else "statement-code"
    text = statement.display_text if statement.end > statement.start else statement.text.strip()
    return f'<code class="{css}">{escape(text)}</code>'


def _spark_source_link(statement: _Statement | None) -> str:
    """Link the captured trigger or show the unavailable source label.

    Parameters
    ----------
    statement : _Statement | None
        Captured trigger, if its source is available.

    Returns
    -------
    str
        Escaped source link or an unavailable trigger label.

    """
    return _statement_link(statement) if statement is not None else "Trigger source unavailable"


def _time(value: int | None) -> str:
    """Format nanoseconds with readable time units.

    Display unavailable measurements distinctly from measured zero.

    Parameters
    ----------
    value : int | None
        Measurement or serialized value to normalize or display.

    Returns
    -------
    str
        Formatted duration or the unavailable marker.

    """
    if value is None:
        return "—"

    if value < 1000:
        return "<1 µs" if value else "0 µs"

    if value < 1_000_000:
        return f"{value / 1000:,.1f} µs"

    if value < 1_000_000_000:
        return f"{value / 1_000_000:,.2f} ms"

    return f"{value / 1_000_000_000:,.2f} s"


def _percentage(value: int | None, elapsed_ns: int) -> float | None:
    """Calculate a duration's share of the profiled elapsed wall time.

    Preserve unknown measurements and unavailable denominators. Keep values
    above 100 percent when collected work overlaps across threads or runs.

    Parameters
    ----------
    value : int | None
        Attributed duration in nanoseconds, or None when unavailable.

    elapsed_ns : int
        Elapsed wall time of the root profiling scope in nanoseconds.

    Returns
    -------
    float | None
        Percentage of elapsed time, or None when no valid ratio is available.

    """
    return 100 * value / elapsed_ns if value is not None and elapsed_ns > 0 else None


def _percent(value: float | None) -> str:
    """Format a runtime percentage without hiding small positive costs.

    Distinguish unavailable percentages from measured zero and preserve small
    positive shares with a less-than label.

    Parameters
    ----------
    value : float | None
        Percentage of the profiled elapsed wall time, or None if unavailable.

    Returns
    -------
    str
        Percentage with one decimal place, an upper-bound label, or a dash.

    """
    if value is None:
        return "—"
    if 0 < value < 0.1:
        return "&lt;0.1%"
    return f"{value:,.1f}%"


def _elapsed_time(value: int) -> str:
    """Format elapsed wall time with minutes for runs lasting a minute or more.

    Preserve smaller time units for shorter runs. Round to hundredths before
    splitting minutes and seconds so a rounded remainder cannot reach sixty.
    Omit a `.00` fractional part when the displayed value is whole.

    Parameters
    ----------
    value : int
        Main profiling run's elapsed wall time in nanoseconds.

    Returns
    -------
    str
        Duration with `m` and `s` suffixes from one minute onward, or the
        ordinary time-unit format for shorter runs.

    """
    if value < 60_000_000_000:
        return _time(value).replace(".00 ", " ")

    minutes, hundredths = divmod(round(value / 10_000_000), 6000)
    seconds = f"{hundredths / 100:.2f}".removesuffix(".00")
    return f"{minutes}m {seconds}s"


def _total(values: list[int | None]) -> int | None:
    """Sum available measurements without inventing a value for unknown data.

    Return None when every supplied measurement is unavailable.

    Parameters
    ----------
    values : list[int | None]
        Measurements whose unavailable entries must remain distinguishable.

    Returns
    -------
    int | None
        Sum of available values, or None when no value is known.

    """
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _count(value: int | None) -> str:
    """Format an available execution or sampling count for display.

    Keep unavailable counts distinct from measured zero.

    Parameters
    ----------
    value : int | None
        Measurement or serialized value to normalize or display.

    Returns
    -------
    str
        Formatted count or the unavailable marker.

    """
    return "—" if value is None else f"{value:,}"


def _bytes(value: int | None, *, signed: bool = False) -> str:
    """Format a byte measurement using decimal size units.

    Use 1,000 bytes per KB and 1,000,000 bytes per MB. Preserve unknown values
    and optionally show a positive sign for byte changes.

    Parameters
    ----------
    value : int | None
        Measurement or serialized value to normalize or display.

    signed : bool, default=False
        Whether positive byte changes receive an explicit sign.

    Returns
    -------
    str
        Formatted byte measurement or the unavailable marker.

    """
    if value is None:
        return "—"

    sign = "+" if signed and value > 0 else ""

    for unit, size in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if abs(value) >= size:
            return f"{sign}{value / size:,.1f} {unit}"

    return f"{sign}{value:,} B"


def _walk(run: ProfileRun) -> list[ProfileRun]:
    """Flatten a profiling run tree in parent-first order.

    Include separate child runs and inline references for report navigation.

    Parameters
    ----------
    run : [ProfileRun]
        Profiling scope whose child runs are traversed.

    Returns
    -------
    list[ProfileRun]
        Profiling scopes in parent-first traversal order.

    """
    return [run, *[child for item in run.children for child in _walk(item)]]


def _tokens(source: str) -> dict[int, list[tuple[int, int, str]]]:
    """Collect source token spans for syntax highlighting.

    Preserve partial notebook source when tokenization cannot parse magic
    syntax.

    Parameters
    ----------
    source : str
        Source text or snapshot being inspected.

    Returns
    -------
    dict[int, list[tuple[int, int, str]]]
        Highlight spans grouped by one-based source line number.

    """
    spans: dict[int, list[tuple[int, int, str]]] = {}

    try:
        for token in tokenize.generate_tokens(StringIO(source).readline):
            kind = ""

            if token.type == tokenize.STRING:
                kind = "string"
            elif token.type == tokenize.COMMENT:
                kind = "comment"
            elif token.type == tokenize.NUMBER:
                kind = "number"
            elif token.type == tokenize.NAME and keyword.iskeyword(token.string):
                kind = "keyword"

            if kind:
                for number in range(token.start[0], token.end[0] + 1):
                    start = token.start[1] if number == token.start[0] else 0
                    end = token.end[1] if number == token.end[0] else 10**9
                    spans.setdefault(number, []).append((start, end, kind))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # Notebook magics are not Python syntax; preserve the complete raw cell.
        pass

    return spans


def _code(text: str, spans: list[tuple[int, int, str]], stats: LineStats | None) -> str:
    """Render one escaped source line with token colors and resolved links.

    Split at token and symbol boundaries to preserve the original source
    spelling.

    Parameters
    ----------
    text : str
        Original text to escape, render, or mask.

    spans : list[tuple[int, int, str]]
        Character spans and token kinds used for source highlighting.

    stats : [LineStats] | None
        Available measurements and references for this source line.

    Returns
    -------
    str
        Escaped source HTML preserving token boundaries and links.

    """
    links = [] if stats is None else stats.calls
    boundaries = {0, len(text)}

    for start, end, _ in spans:
        boundaries.update((max(0, min(start, len(text))), max(0, min(end, len(text)))))

    for link in links:
        boundaries.update(
            (max(0, min(link.column, len(text))), max(0, min(link.end_column, len(text))))
        )

    ordered = sorted(boundaries)
    result = []

    for start, end in pairwise(ordered):
        part = escape(text[start:end])
        kind = next((kind for first, last, kind in spans if first <= start < last), None)

        if kind:
            part = f'<span class="tok-{kind}">{part}</span>'

        link = next((link for link in links if link.column <= start < link.end_column), None)

        if link:
            part = (
                f'<a class="symbol"'
                f' href="{_source_link(link.target.source_id, link.target.line)}" title="Go to'
                f' {escape(link.name, quote=True)}">{part}</a>'
            )

        result.append(part)

    return "".join(result) or " "


def _profile_headers(count_header: str | None = None, *, source: bool = True) -> list[str]:
    """Order shared profiling columns before table-specific measurements.

    Keep the same labels for line, function, file, and notebook costs. Omit
    counts and source text only when those fields do not apply to the table.

    Parameters
    ----------
    count_header : str | None, default=None
        Available count label, such as Samples or Calls.

    source : bool, default=True
        Whether the table includes source text or a function name.

    Returns
    -------
    list[str]
        Shared headings in time, percentage, location, count, and source order.

    """
    return [
        "Time",
        "Time %",
        "Location",
        *([count_header] if count_header else []),
        *(["Source"] if source else []),
    ]


def _table(
    headers: list[str],
    rows: list[list[str]],
    values: Sequence[Sequence[str | int | float | None]],
    *,
    numeric_columns: tuple[int, ...] = (),
    active_column: int | None = None,
    ascending_columns: tuple[int, ...] = (),
    css: str = "",
) -> str:
    """Render prepared HTML cells with sortable column headers.

    Preserve the supplied initial row order and compare numeric measurements
    in their original units. Unknown values stay last in either direction.

    Parameters
    ----------
    headers : list[str]
        Column labels escaped before rendering.

    rows : list[list[str]]
        Prepared HTML cells in their initial display order.

    values : Sequence[Sequence[str | int | float | None]]
        Raw sort values aligned with each row and column. Use `None` for
        unavailable measurements rather than the displayed dash.

    numeric_columns : tuple[int, ...], default=()
        Zero-based column indices compared numerically, descending initially.
        Other columns compare text alphabetically, ascending initially.

    active_column : int | None, default=None
        Zero-based column describing the supplied initial row order, if any.

    ascending_columns : tuple[int, ...], default=()
        Numeric columns that initially sort ascending, such as step numbers.

    css : str, default=''
        CSS classes applied to the rendered table.

    Returns
    -------
    str
        Table markup or an empty-state message.

    """
    if not rows:
        return '<p class="empty">No measurements available in this run.</p>'

    head = "".join(
        _sort_header(
            header,
            f"column-{index}",
            numeric=index in numeric_columns,
            active=index == active_column,
            descending=index in numeric_columns and index not in ascending_columns,
        )
        for index, header in enumerate(headers)
    )
    body = "".join(
        f"<tr{_sort_values({f'column-{index}': value for index, value in enumerate(raw)})}>"
        + "".join(f"<td>{cell}</td>" for cell in row)
        + "</tr>"
        for row, raw in zip(rows, values, strict=True)
    )
    return (
        f'<div class="table-scroll"><table class="sortable-table {css}"><thead><tr>{head}</tr>'
        "</thead>"
        f"<tbody>{body}</tbody></table></div>"
    )


def _sort_header(
    label: str,
    key: str,
    *,
    numeric: bool = True,
    active: bool = False,
    descending: bool = True,
    title: str = "",
    css: str = "",
) -> str:
    """Render a keyboard-accessible column sorter with a direction arrow.

    Keep the visible label separate from the arrow and expose the current
    direction through the column's `aria-sort` attribute.

    Parameters
    ----------
    label : str
        Visible column name, escaped before rendering. An empty name uses the
        tooltip or sort key as its accessible name.

    key : str
        Row data attribute containing the raw sortable value.

    numeric : bool, default=True
        Whether to compare raw numbers rather than alphabetical text.

    active : bool, default=False
        Whether this column describes the initially rendered row order.

    descending : bool, default=True
        Initial direction when this column is selected.

    title : str, default=''
        Measurement explanation retained on the heading.

    css : str, default=''
        Heading class used to size a narrow line-number column.

    Returns
    -------
    str
        Heading markup with an accessible button and sorting metadata.

    """
    if label == "Time %" and not title:
        title = "Time as a percentage of total profiled elapsed wall time"
    direction = "descending" if descending else "ascending"
    next_direction = ("ascending" if descending else "descending") if active else direction
    state = f' aria-sort="{direction}"' if active else ""
    tooltip = f' title="{escape(title, quote=True)}"' if title else ""
    heading_class = f' class="{escape(css, quote=True)}"' if css else ""
    name = label or title or key
    heading_label = f' aria-label="{escape(name, quote=True)}"' if not label else ""
    return (
        f'<th scope="col"{heading_class}{state}{tooltip}{heading_label}>'
        '<button type="button" class="table-sort"'
        f' data-sort="{escape(key, quote=True)}"'
        f' data-sort-type="{"number" if numeric else "text"}"'
        f' data-sort-direction="{direction}"'
        f' data-sort-label="{escape(name, quote=True)}"'
        f' aria-label="Sort by {escape(name, quote=True)}, {next_direction}">'
        f'<span class="table-sort-label">{escape(label)}</span>'
        '<svg class="table-sort-icon" viewBox="0 0 12 12" fill="none"'
        ' stroke="currentColor" stroke-width="1.2" stroke-linecap="round"'
        ' stroke-linejoin="round" aria-hidden="true" focusable="false">'
        '<path class="sort-neutral" d="M3 10V2m-2 2 2-2 2 2M9 2v8m-2-2 2 2 2-2"></path>'
        '<path class="sort-ascending" d="M6 10V2M3 5l3-3 3 3"></path>'
        '<path class="sort-descending" d="M6 2v8M3 7l3 3 3-3"></path>'
        "</svg></button></th>"
    )


def _sort_values(values: Mapping[str, str | int | float | None]) -> str:
    """Encode raw row values without turning missing measurements into zero.

    Parameters
    ----------
    values : Mapping[str, str | int | float | None]
        Sort keys and values in original units; `None` becomes an empty value.

    Returns
    -------
    str
        Escaped HTML data attributes for numeric and alphabetical sorting.

    """
    return "".join(
        f' data-{escape(key, quote=True)}="'
        f'{escape(str(value), quote=True) if value is not None else ""}"'
        for key, value in values.items()
    )


def _heat_controls(*, memory: bool = False, enabled: bool = True) -> str:
    """Render the heatmap selector with the page's initial selection.

    Parameters
    ----------
    memory : bool, default=False
        Whether process-memory growth is available for these source lines.

    enabled : bool, default=True
        Whether to select Time initially instead of disabling row heat.

    Returns
    -------
    str
        Right-aligned heat selector with available measurement choices.

    """
    memory_heat = (
        '<button type="button" class="source-heat" data-heat="memory" aria-pressed="false"'
        ' title="Color by positive accumulated process memory change">Mem Growth</button>'
        if memory
        else ""
    )
    return (
        '<div class="source-controls"><div class="source-toolbar"><span>Heatmap by</span>'
        '<div class="source-heat-controls" role="group" aria-label="Color table rows">'
        '<button type="button" class="source-heat" data-heat="none"'
        f' aria-pressed="{str(not enabled).lower()}"'
        ' title="Disable heatmap">None</button>'
        '<button type="button" class="source-heat" data-heat="time"'
        f' aria-pressed="{str(enabled).lower()}"'
        f' title="Color by time">Time</button>{memory_heat}</div></div></div>'
    )


def _average_time(duration: int | None, count: int | None) -> int | None:
    """Average a known total over positive recorded invocation counts.

    Parameters
    ----------
    duration : int | None
        Total measured time in nanoseconds, or None when unavailable.

    count : int | None
        Exact recorded count. Zero or unavailable counts have no average.

    Returns
    -------
    int | None
        Average nanoseconds, retaining zero duration with positive counts.

    """
    return duration // count if duration is not None and count is not None and count > 0 else None


def _summary_table(
    headers: list[tuple[str, str]],
    rows: list[list[str]],
    values: Sequence[Mapping[str, str | int | float | None]],
) -> str:
    """Render sortable summary rows with independently selectable time heat.

    Scale heat against the largest duration in this table. Preserve stable
    order for ties and keep unavailable times below measured zeroes. Leave
    rows uncolored until time heat is selected.

    Parameters
    ----------
    headers : list[tuple[str, str]]
        Visible column labels paired with their row data keys.

    rows : list[list[str]]
        Prepared HTML cells for each function or source snapshot.

    values : Sequence[Mapping[str, str | int | float | None]]
        Raw measurements and names aligned with the prepared rows.

    Returns
    -------
    str
        Scrollable table or an empty-state message when no rows are available.

    """
    if not rows:
        return '<p class="empty">No measurements available in this run.</p>'

    head = "".join(
        _sort_header(
            label,
            key,
            numeric=key not in {"name", "kind"},
            active=key == "time",
            descending=key not in {"name", "kind", "line"},
        )
        for label, key in headers
    )
    maximum = max((int(value["time"] or 0) for value in values), default=0)
    ordered = sorted(
        zip(rows, values, strict=True),
        key=lambda item: (item[1]["time"] is None, -int(item[1]["time"] or 0)),
    )
    body = []
    for row, value in ordered:
        duration = int(value["time"]) if value["time"] is not None else None
        intensity = _heat(duration, maximum)
        body.append(
            '<tr class="heat-row" style="--heat:0.00000"'
            f' data-heat-time="{intensity:.5f}"'
            f"{_sort_values(value)}>{''.join(f'<td>{cell}</td>' for cell in row)}</tr>"
        )
    return (
        '<div class="table-scroll"><table class="sortable-table summary-table">'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _metric_value(value: Any, unit: str = "") -> str:
    """Format a metric while respecting its reported measurement unit.

    Preserve unknown values and handle sequence-valued distributions
    consistently.

    Parameters
    ----------
    value : Any
        Measurement or serialized value to normalize or display.

    unit : str, default=''
        Captured source snapshot being inspected.

    Returns
    -------
    str
        Readable metric value with its reported units.

    """
    if value is None or (isinstance(value, float) and not isfinite(value)):
        return "—"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if unit == "ns":
            return _time(int(value))

        if unit == "bytes":
            return _bytes(int(value))

        return f"{value:,}"

    if isinstance(value, (list, tuple)):
        return ", ".join(_metric_value(item, unit) for item in value) or "—"

    return str(value)


def _metadata_rows(metadata: dict[str, Any], prefix: str = "", unit: str = "") -> list[list[str]]:
    """Flatten nested metadata into escaped label and value cells.

    Infer nanosecond and byte units from explicitly named metric suffixes.

    Parameters
    ----------
    metadata : dict[str, Any]
        Available context values or nested measurement metadata.

    prefix : str, default=''
        Prefix used to construct an identifier or nested display label.

    unit : str, default=''
        Captured source snapshot being inspected.

    Returns
    -------
    list[list[str]]
        Escaped detail labels and formatted value cells.

    """
    rows = []

    for key, value in metadata.items():
        key = str(key)
        value_unit = "ns" if key.endswith("_ns") else "bytes" if key.endswith("_bytes") else unit
        label = key.removesuffix("_ns").removesuffix("_bytes").replace("_", " ")
        label = f"{prefix} · {label}" if prefix else label[:1].upper() + label[1:]

        if isinstance(value, dict) and value:
            rows.extend(_metadata_rows(value, label, value_unit))
        else:
            rows.append([escape(label), escape(_metric_value(value, value_unit))])

    return rows


def _metadata(metadata: dict[str, Any]) -> str:
    """Render available context metadata as a detail table.

    Escape values through the shared metadata row formatter.

    Parameters
    ----------
    metadata : dict[str, Any]
        Available context values or nested measurement metadata.

    Returns
    -------
    str
        Rendered metadata detail table.

    """
    rows = _metadata_rows(metadata)
    values: list[list[str | int | None]] = [
        [unescape(cell) if cell != "—" else None for cell in row] for row in rows
    ]
    return _table(["Detail", "Value"], rows, values)


def _operator_metrics(metrics: dict[str, Any]) -> str:
    """Render available operator metrics with their reported names and units.

    Keep unknown metrics unavailable and omit unsupported low-level counters.

    Parameters
    ----------
    metrics : dict[str, Any]
        Available operator metrics with retained measurement metadata.

    Returns
    -------
    str
        Rendered metric table or an unavailable message.

    """
    rows = []

    for key, metric in metrics.items():
        structured = isinstance(metric, dict)
        name = str(metric.get("name") or key) if structured else str(key).replace("_", " ")
        kind = str(metric.get("type", "")).lower() if structured else ""
        category = f"{key} {name}".lower()

        # Spark's merge/block/chunk counters obscure the useful SQL operator metrics.
        if any(word in category for word in ("block", "chunk", "merge")):
            continue

        if (
            structured
            and kind not in ("size", "timing", "nstiming")
            and not any(
                word in category
                for word in (
                    "row",
                    "byte",
                    "size",
                    "file",
                    "partition",
                    "shuffle",
                    "memory",
                    "spill",
                    "time",
                    "duration",
                )
            )
        ):
            continue

        value = metric.get("value") if structured else metric

        if kind in ("timing", "nstiming"):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                value *= 1_000_000 if kind == "timing" else 1

            name = f"Reported operator time · {name}"
            formatted = _metric_value(value, "ns")
        elif kind == "size" or (
            not structured and ("byte" in category or str(key).endswith("_bytes"))
        ):
            formatted = _metric_value(value, "bytes")
        else:
            formatted = _metric_value(value)

        rows.append([escape(name), escape(formatted)])

    return (
        _table(
            ["Operator metric", "Value"],
            rows,
            [[unescape(cell) if cell != "—" else None for cell in row] for row in rows],
        )
        if rows
        else '<p class="muted">Operator metrics unavailable.</p>'
    )


def _spark_operators(operators: list[SparkOperator]) -> list[tuple[SparkOperator, _SparkCost]]:
    """Flatten operations while retaining measured fused-pipeline costs.

    Internal wrappers with no cost stay out of the ranking. Measured
    wrappers retain their own row; their time is never assigned to a child.

    """
    rows = []
    seen: set[str] = set()

    def visit(operator: SparkOperator):
        """Visit each operator once and retain meaningful ranking rows.

        Preserve measured wrapper costs without assigning them to logical
        children.

        Parameters
        ----------
        operator : [SparkOperator]
            Observed physical operator whose costs or children are inspected.

        """
        if operator.id in seen:
            return

        seen.add(operator.id)
        cost = _operator_cost(operator)
        wrapper = operator.name.startswith(
            ("WholeStageCodegen", "InputAdapter", "ResultQueryStage", "ShuffleQueryStage")
        )
        if not wrapper or any(
            value is not None for value in (cost.time_ns, cost.peak_memory_bytes, cost.spill_bytes)
        ):
            rows.append((operator, cost))

        for child in operator.children:
            visit(child)

    for operator in operators:
        visit(operator)

    return rows


def _spark_trigger(statement: _Statement | None) -> str:
    """Render an action's trigger link and complete captured statement.

    Leave unavailable trigger snapshots explicitly unavailable.

    Parameters
    ----------
    statement : _Statement | None
        Captured trigger, if its source is available.

    Returns
    -------
    str
        Trigger link and escaped captured source, when available.

    """
    link = _spark_source_link(statement)
    return link + _statement_code(statement, spark=True) if statement is not None else link


def _spark_cost_cells(cost: _SparkCost) -> list[str]:
    """Format comparable operator timing, peak memory, and spill cells.

    Explain the selected timing metric without implying cumulative action
    duration.

    Parameters
    ----------
    cost : _SparkCost
        Selected comparable operator cost values.

    Returns
    -------
    list[str]
        Formatted timing, peak memory, and spill cells.

    """
    label = f"Largest reported timing: {cost.time_label}" if cost.time_label else "Unavailable"
    return [
        (
            f'<strong class="hot-time" title="{escape(label, quote=True)}">'
            f"{_time(cost.time_ns)}</strong>"
        ),
        _bytes(cost.peak_memory_bytes),
        _bytes(cost.spill_bytes),
    ]


def _spark_cost_table(
    title: str,
    headers: list[str],
    rows: list[tuple[list[str], list[str | int | None]]],
    *,
    numeric_columns: tuple[int, ...],
    css: str,
    show_title: bool = True,
) -> str:
    """Render a Spark cost ranking with sortable column headers.

    Put known larger timings first while retaining missing metric values.

    Parameters
    ----------
    title : str
        Escaped title displayed above the ranking.

    headers : list[str]
        Column labels escaped before rendering.

    rows : list[tuple[list[str], list[str | int | None]]]
        Prepared row cells paired with raw sort values in original units.

    numeric_columns : tuple[int, ...]
        Zero-based numeric columns, starting with the initial time ranking.

    css : str
        CSS classes applied to the rendered table.

    show_title : bool, default=True
        Display the ranking heading. Hide it when the enclosing disclosure
        already names the ranking.

    Returns
    -------
    str
        Ranking markup with arrows on each sortable column.

    """
    heading = f"<h2>{escape(title)}</h2>" if show_title else ""
    if not rows:
        return f'{heading}<p class="muted">Operator details unavailable.</p>'

    # Render the initial ranking in Python so the costs are readable without JS.
    time_column = numeric_columns[0]
    rows = sorted(
        rows,
        key=lambda row: (row[1][time_column] is None, -int(row[1][time_column] or 0)),
    )
    table = _table(
        headers,
        [cells for cells, _ in rows],
        [values for _, values in rows],
        numeric_columns=numeric_columns,
        active_column=time_column,
        css=css,
    ).replace('class="table-scroll"', 'class="table-scroll spark-cost-scroll"', 1)
    heading = f'<div class="spark-cost-heading">{heading}</div>' if heading else ""
    return f'<div class="spark-cost-section">{heading}{table}</div>'


def _spark_operator_rows(
    executions: list[SparkExecution],
    statements: _Statements,
    *,
    context: bool = False,
) -> list[tuple[list[str], list[str | int | None]]]:
    """Build ranked operator rows from observed action plans.

    Include action context when requested and preserve each metric's measurement
    domain.

    Parameters
    ----------
    executions : list[SparkExecution]
        Observed actions whose physical operators are rendered.

    statements : _Statements
        Captured source used to resolve action triggers.

    context : bool, default=False
        Context or display option used by the operation.

    Returns
    -------
    list[tuple[list[str], list[str | int | None]]]
        Prepared operator cells paired with raw names and selected costs.

    """
    rows = []
    for execution in executions:
        trigger = statements.get(execution.location) if context else None
        for operator, cost in _spark_operators(execution.operators):
            name = (
                f"Fused pipeline · {operator.name}"
                if operator.name.startswith("WholeStageCodegen")
                else operator.name
            )
            cells = [
                (
                    f'<a class="spark-operator-link"'
                    f' href="#{_spark_operator_id(execution.id, operator.id)}"'
                    f' title="{escape(operator.description, quote=True)}">'
                    f"{escape(name)}"
                    f'<small class="spark-secondary">#{escape(operator.id)}</small></a>'
                )
            ]
            values: list[str | int | None] = [name]
            if context:
                cells.append(
                    f'<a href="#{_key("spark", execution.id)}">{escape(execution.name)} '
                    f'#{escape(execution.id[:8])}</a><small class="spark-secondary">'
                    f"Action trigger: "
                    f"{_spark_source_link(trigger)}</small>"
                )

                values.append(
                    f"{execution.name} #{execution.id[:8]} "
                    f"{_statement_label(trigger) if trigger is not None else ''}"
                )

            values.extend([cost.time_ns, cost.peak_memory_bytes, cost.spill_bytes])
            rows.append(([*cells, *_spark_cost_cells(cost)], values))

    return rows


def _spark_action_cost(execution: SparkExecution) -> _SparkCost:
    """Select each action's largest reported operator or pipeline cost.

    Keep metric domains independent and preserve missing values rather than
    substituting executor totals or adding overlapping counters.

    Parameters
    ----------
    execution : [SparkExecution]
        Captured action with its measured physical operators.

    Returns
    -------
    _SparkCost
        Independent timing, peak-memory, and disk-spill maxima.

    """
    steps, pipelines = _spark_steps(execution.operators)
    costs = [step.cost for step in steps] + [pipeline.cost for pipeline in pipelines]
    timing = max(
        (cost for cost in costs if cost.time_ns is not None),
        key=lambda cost: cost.time_ns or 0,
        default=_SparkCost(),
    )
    return _SparkCost(
        timing.time_ns,
        max(
            (cost.peak_memory_bytes for cost in costs if cost.peak_memory_bytes is not None),
            default=None,
        ),
        max((cost.spill_bytes for cost in costs if cost.spill_bytes is not None), default=None),
        timing.time_label,
    )


def _spark_summary(executions: list[SparkExecution]) -> str:
    """Summarize captured job records and the largest measured Spark costs.

    Match the action table's operator scope and include child notebook actions.
    Count job records associated with captured actions rather than assuming
    numeric job identifiers are unique across separate Spark runtimes.

    Parameters
    ----------
    executions : list[[SparkExecution]]
        Captured actions from the main run and child notebooks.

    Returns
    -------
    str
        Summary cards with unknown cost measurements displayed as dashes.

    """
    costs = [_spark_action_cost(execution) for execution in executions]
    cards = (
        (
            "Max wall time",
            _time(
                max(
                    (
                        execution.stats.wall_time_ns
                        for execution in executions
                        if execution.stats.wall_time_ns is not None
                    ),
                    default=None,
                )
            ),
        ),
        (
            "Max operator time",
            _time(max((cost.time_ns for cost in costs if cost.time_ns is not None), default=None)),
        ),
        (
            "Peak memory",
            _bytes(
                max(
                    (
                        cost.peak_memory_bytes
                        for cost in costs
                        if cost.peak_memory_bytes is not None
                    ),
                    default=None,
                )
            ),
        ),
        (
            "Max disk spill",
            _bytes(
                max(
                    (cost.spill_bytes for cost in costs if cost.spill_bytes is not None),
                    default=None,
                )
            ),
        ),
        ("Captured Spark jobs", _count(sum(len(execution.jobs) for execution in executions))),
    )
    return (
        '<div class="stats overview-stats spark-summary">'
        + "".join(_stat_card(label, value) for label, value in cards)
        + "</div>"
    )


def _spark_action_table(executions: list[SparkExecution], statements: _Statements) -> str:
    """Summarize each action's wall time and largest reported plan costs.

    Use the same steps and shared pipelines as the action detail findings.
    Select each maximum independently without adding overlapping counters or
    substituting executor totals for missing operator measurements.

    Parameters
    ----------
    executions : list[[SparkExecution]]
        Captured actions, including actions from child notebook runs.

    statements : _Statements
        Captured source used to resolve each action's trigger statement.

    Returns
    -------
    str
        Sortable overview with action links and unknown costs left as dashes.

    """
    rows = []
    for execution in executions:
        trigger = statements.get(execution.location)
        cost = _spark_action_cost(execution)
        status = (
            f'<small class="spark-secondary">{escape(execution.status)}</small>'
            if execution.status != "success"
            else ""
        )
        rows.append(
            (
                [
                    (
                        f'<a class="spark-action-link" href="#{_key("spark", execution.id)}">'
                        f"{escape(execution.name)} <small>#{escape(execution.id[:8])}</small>"
                        f"</a>{_ai_spark_button(execution)}{status}"
                    ),
                    _spark_trigger(trigger),
                    f'<strong class="hot-time">{_time(execution.stats.wall_time_ns)}</strong>',
                    *_spark_cost_cells(cost),
                ],
                [
                    execution.name,
                    _statement_label(trigger) if trigger is not None else None,
                    execution.stats.wall_time_ns,
                    cost.time_ns,
                    cost.peak_memory_bytes,
                    cost.spill_bytes,
                ],
            )
        )

    return _spark_cost_table(
        "Actions",
        [
            "Action",
            "Source",
            "Wall time",
            "Operator time",
            "Peak memory",
            "Disk spill",
        ],
        rows,
        numeric_columns=(2, 3, 4, 5),
        css="spark-action-summary",
        show_title=False,
    )


def _spark_step_label(step: _SparkStep) -> tuple[str, str]:
    """Explain a main operation and the work it performs.

    Parameters
    ----------
    step : _SparkStep
        Main physical operation with its captured description.

    Returns
    -------
    tuple[str, str]
        Plain-language title and brief explanation, without HTML markup.

    """
    explanations = {
        _StepKind.READ: "Load rows from a source or cached data.",
        _StepKind.GENERATE: "Create the input rows inside Spark.",
        _StepKind.FILTER: "Discard rows that do not match the condition.",
        _StepKind.JOIN: "Match rows from the separate inputs shown here.",
        _StepKind.AGGREGATE: "Combine rows into groups and calculate totals or other summaries.",
        _StepKind.SORT: "Put rows in order; large inputs can require memory or disk.",
        _StepKind.SHUFFLE: "Redistribute rows so related data reaches the same worker.",
        _StepKind.BROADCAST: "Send this input to workers so they can join it locally.",
        _StepKind.PYTHON: "Transfer data to Python workers and run Python code.",
        _StepKind.WINDOW: "Calculate values using a group or sequence of related rows.",
        _StepKind.UNION: "Append the rows from each input.",
        _StepKind.LIMIT: "Keep only the requested portion of the result.",
        _StepKind.WRITE: "Save the output to its destination.",
        _StepKind.PROJECT: "Select or calculate columns for each row.",
        _StepKind.OTHER: "Inspect the captured operator for this operation's details.",
    }
    title = str(step.kind)
    explanation = explanations[step.kind]
    if step.kind == _StepKind.OTHER:
        title = step.operator.name
    elif step.kind == _StepKind.AGGREGATE and "partial_" in step.operator.description.lower():
        title = "Summarize within each worker"
        explanation = "Reduce the input before combining summaries across workers."
    elif step.kind == _StepKind.LIMIT and "takeordered" in step.operator.name.lower():
        title = "Sort and take a limited result"
    return title, explanation


def _spark_group_label(pipeline: _SparkPipeline) -> str:
    """Describe which main steps share a fused measurement.

    Parameters
    ----------
    pipeline : _SparkPipeline
        Measured fused group and the main steps inside its boundary.

    Returns
    -------
    str
        Step references or an honest label for unavailable group members.

    """
    numbers = ", ".join(str(number) for number in pipeline.steps)
    if len(pipeline.steps) == 1:
        return f"Step {numbers} pipeline"
    return f"Steps {numbers} together" if numbers else "Combined pipeline"


def _spark_findings(steps: list[_SparkStep], pipelines: list[_SparkPipeline]) -> str:
    """Point to measured costs and row multiplication.

    Compare independent reported counters rather than adding overlapping
    costs or calculating percentages of action wall time.

    Parameters
    ----------
    steps : list[_SparkStep]
        Main operations in dependency order.

    pipelines : list[_SparkPipeline]
        Shared measurements whose work cannot be split into step timings.

    Returns
    -------
    str
        Metric cards to include in the unified action overview.

    """
    costs = [(f"Step {step.number} · {_spark_step_label(step)[0]}", step.cost) for step in steps]
    costs.extend((_spark_group_label(pipeline), pipeline.cost) for pipeline in pipelines)
    cards = []
    for title, attribute, formatter, missing in (
        ("Operator time", "time_ns", _time, "Separate step timings unavailable."),
        (
            "Peak memory",
            "peak_memory_bytes",
            _bytes,
            "Peak-memory counters unavailable.",
        ),
        ("Disk spill", "spill_bytes", _bytes, "Disk-spill counters unavailable."),
    ):
        known = [(label, getattr(cost, attribute)) for label, cost in costs]
        known = [(label, value) for label, value in known if value is not None]
        label, value = max(known, key=lambda item: item[1]) if known else (missing, None)
        if attribute == "spill_bytes" and value == 0:
            label = "Measured counters report no disk spill."
        cards.append((title, formatter(value), label))

    growth = []
    for step in steps:
        if step.kind != _StepKind.JOIN or step.rows is None or len(step.inputs) < 2:
            continue

        counts = [steps[number - 1].rows for number in step.inputs]
        if all(count is not None and count > 0 for count in counts):
            largest = max(count for count in counts if count is not None)
            if step.rows > largest:
                growth.append((step.rows / largest, step.number))

    if growth:
        factor, number = max(growth)
        cards.append(
            (
                "Rows multiplied at a join",
                f"{factor:,.1f}x",
                f"Step {number} · versus its largest input",
            )
        )

    return "".join(
        f'<div class="stat spark-finding"><span>{escape(title)}</span>'
        f"<strong>{escape(value)}</strong>"
        f"<small>{escape(label)}</small></div>"
        for title, value, label in cards
    )


def _spark_plan_overview(execution: SparkExecution) -> str:
    """Show main data-flow steps, row counts, and separately scoped costs.

    Keep parallel input branches explicit and hide implementation plumbing.
    Missing row counts remain unknown unless an operation preserves a known
    input count. Shared pipeline costs are never assigned to children.

    Parameters
    ----------
    execution : [SparkExecution]
        Captured action whose physical plan is summarized.

    Returns
    -------
    str
        Main-step overview with links to original physical-plan details.

    """
    steps, pipelines = _spark_steps(execution.operators)
    if not steps and not pipelines:
        return '<p class="empty">Main plan steps unavailable in this environment.</p>'

    maximum = max((step.cost.time_ns or 0 for step in steps), default=0)
    rows = []
    for step in steps:
        title, explanation = _spark_step_label(step)
        group = next((pipeline for pipeline in pipelines if step.number in pipeline.steps), None)
        timing = _spark_cost_cells(step.cost)[0]
        if step.cost.time_ns is None and group is not None and group.cost.time_ns is not None:
            group_label = escape(_spark_group_label(group), quote=True)
            timing = f'<span class="spark-shared" title="{group_label}">Shared timing</span>'
        elif maximum and step.cost.time_ns is not None:
            timing += (
                f'<span class="spark-cost-bar" aria-hidden="true"><span'
                f' style="width:{100 * step.cost.time_ns / maximum:.1f}%"></span></span>'
            )

        count = f"<strong>{_count(step.rows)}</strong>"
        if step.cost.time_ns is not None and step.cost.time_label:
            timing += f'<small class="spark-secondary">{escape(step.cost.time_label)}</small>'
        if step.rows is not None:
            count += (
                '<small class="spark-secondary">From input · unchanged</small>'
                if step.rows_from_input
                else '<small class="spark-secondary">Measured output</small>'
            )
        hints = []
        if step.cost.spill_bytes:
            hints.append(f"{_bytes(step.cost.spill_bytes)} spilled to disk")
        if step.rows is not None and len(step.inputs) == 1 and not step.rows_from_input:
            previous = steps[step.inputs[0] - 1].rows
            if previous and previous != step.rows:
                fraction = step.rows / previous
                percentage = "<0.1%" if 0 < fraction < 0.001 else f"{fraction:,.1%}"
                hints.append(f"{percentage} of input row count")

        hint = (
            f'<small class="spark-step-hint">{escape(" · ".join(hints))}</small>' if hints else ""
        )
        inputs = " + ".join(f'<span class="spark-input">{number}</span>' for number in step.inputs)
        cells = [
            (
                f'<div class="spark-step-title"><span class="spark-step-number">{step.number}'
                f'</span><a class="spark-step-link"'
                f' href="#{_spark_operator_id(execution.id, step.operator.id)}"'
                f' title="{escape(step.operator.description or step.operator.name, quote=True)}">'
                f"{escape(title)}</a></div>"
                f'<small class="spark-step-description">{escape(explanation)}</small>{hint}'
            ),
            inputs or '<span class="muted">Source</span>',
            timing,
            _bytes(step.cost.peak_memory_bytes),
            count,
        ]
        rows.append(cells)

    shared = ""
    if pipelines:
        shared_rows = [
            [
                (
                    f'<a href="#{_spark_operator_id(execution.id, pipeline.operator.id)}">'
                    f"{escape(_spark_group_label(pipeline))}</a>"
                ),
                *_spark_cost_cells(pipeline.cost),
            ]
            for pipeline in pipelines
        ]
        shared = (
            '<div class="spark-shared-costs"><div class="section-heading">'
            "<h2>Operations measured together</h2></div>"
            + _table(
                ["Shared steps", "Reported time", "Peak memory", "Spill"],
                shared_rows,
                [
                    [
                        _spark_group_label(pipeline),
                        pipeline.cost.time_ns,
                        pipeline.cost.peak_memory_bytes,
                        pipeline.cost.spill_bytes,
                    ]
                    for pipeline in pipelines
                ],
                numeric_columns=(1, 2, 3),
            )
            + "</div>"
        )

    provenance = ""
    if str(execution.metadata.get("plan_origin", "")).startswith("input DataFrame"):
        provenance = (
            '<p class="spark-limitation">Input DataFrame plan only. This may differ from the'
            " plan used by the action.</p>"
        )
    elif execution.metadata.get("aqe_final_plan") is False:
        provenance = '<p class="spark-limitation">The final adaptive plan was unavailable.</p>'

    step_table = _table(
        ["Step", "From step", "Reported time", "Peak memory", "Rows after"],
        rows,
        [
            [
                step.number,
                " + ".join(str(number) for number in step.inputs) or "Source",
                step.cost.time_ns,
                step.cost.peak_memory_bytes,
                step.rows,
            ]
            for step in steps
        ],
        numeric_columns=(0, 2, 3, 4),
        active_column=0,
        ascending_columns=(0,),
        css="spark-steps",
    )
    return (
        f'<div class="spark-plan-overview">{provenance}'
        '<div class="section-heading"><h2>Main plan steps</h2></div>'
        f"{step_table}"
        f"{shared}"
        "</div>"
    )


def _operator(operator: SparkOperator, execution_id: str) -> str:
    """Render an escaped physical operator tree and its available metrics.

    Flatten unmeasured internal wrappers while preserving measured pipeline
    nodes.

    Parameters
    ----------
    operator : [SparkOperator]
        Observed physical operator whose costs or children are inspected.

    execution_id : str
        Owning action identity used to scope operator navigation targets.

    Returns
    -------
    str
        Escaped operator markup.

    """
    children = "".join(_operator(child, execution_id) for child in operator.children)

    if (
        operator.name.startswith(
            ("WholeStageCodegen", "InputAdapter", "ResultQueryStage", "ShuffleQueryStage")
        )
        and _operator_cost(operator) == _SparkCost()
    ):
        return children

    metrics = _operator_metrics(operator.metrics)
    return (
        f'<li><details id="{_spark_operator_id(execution_id, operator.id)}"'
        f' class="spark-operator"><summary><span class="operator-dot"></span>'
        f"{escape(operator.name)} "
        f'<small>#{escape(operator.id)}</small></summary><div class="operator-detail">'
        f"<pre>{escape(operator.description)}</pre>{metrics}</div>"
        f"</details>{'<ul>' + children + '</ul>' if children else ''}</li>"
    )


def _heat(value: int | None, maximum: int) -> float:
    """Scale positive measurements so smaller hotspots remain visible.

    Leave unknown, zero, and negative measurements uncolored. Use a shared
    maximum to keep heat comparable across source files.

    Parameters
    ----------
    value : int | None
        Line duration in nanoseconds or process-memory growth in bytes.

    maximum : int
        Largest positive measurement for the selected metric in the report.

    Returns
    -------
    float
        Logarithmic heat intensity between zero and one.

    """
    return log1p(999 * max(value or 0, 0) / maximum) / log1p(999) if maximum else 0


def _notebook_path(unit: SourceUnit) -> str:
    """Identify the notebook shared by its captured cell snapshots.

    Prefer the canonical notebook URI so display labels cannot merge different
    notebooks. Preserve path characters before the final cell fragment.

    Parameters
    ----------
    unit : [SourceUnit]
        Notebook snapshot whose identity or cell label supplies its path.

    Returns
    -------
    str
        Notebook path without a cell or snapshot suffix.

    """
    if unit.id.startswith("notebook://"):
        identity = unit.id.removeprefix("notebook://")
        path, separator, fragment = identity.rpartition("#")
        return path if separator and fragment.startswith(("cell-", "snapshot-")) else identity

    return re.split(r" · (?:cell |execution )", unit.path, maxsplit=1)[0]


def _source_name(unit: SourceUnit, *, include_cell: bool = True) -> str:
    """Display a source filename while retaining its canonical identity.

    Strip directories using either platform's path separator. Notebook names
    come from their canonical paths, so identically named notebooks remain
    separate source groups and keep their original navigation targets.

    Parameters
    ----------
    unit : [SourceUnit]
        Captured source whose filename is displayed.

    include_cell : bool, default=True
        Whether to retain the captured notebook cell label for line links.

    Returns
    -------
    str
        Filename with its extension and optional notebook cell label.

    """
    notebook = unit.kind == SourceKind.NOTEBOOK
    path = _notebook_path(unit) if notebook else unit.path
    name = PurePath(path.replace("\\", "/")).name
    if notebook and include_cell:
        if unit.cell_number is not None:
            name += f" · cell {unit.cell_number}"
        else:
            label = unit.path.partition(" · ")[2]
            if label:
                name += f" · {label}"
    return name


def _source_groups(sources: list[SourceUnit]) -> list[list[SourceUnit]]:
    """Group notebook cells while retaining independent Python snapshots.

    Keep notebook groups in capture order and sort known cell positions into
    notebook order. Unknown positions retain capture order after known cells.
    Measurements and navigation continue to use each snapshot's identity.

    Parameters
    ----------
    sources : list[[SourceUnit]]
        Display snapshots in their original capture order.

    Returns
    -------
    list[list[[SourceUnit]]]
        One group per notebook or individual Python source snapshot.

    """
    groups: dict[tuple[SourceKind, str], list[SourceUnit]] = {}
    for unit in sources:
        identity = _notebook_path(unit) if unit.kind == SourceKind.NOTEBOOK else unit.id
        groups.setdefault((SourceKind(unit.kind), identity), []).append(unit)
    for (kind, _identity), units in groups.items():
        if kind == SourceKind.NOTEBOOK:
            units.sort(key=lambda unit: (_cell_number(unit) is None, _cell_number(unit) or 0))
    return list(groups.values())


def _cell_number(unit: SourceUnit) -> int | None:
    """Read a notebook position without interpreting execution counts as cells.

    Parameters
    ----------
    unit : [SourceUnit]
        Snapshot with explicit metadata or a legacy numeric cell label.

    Returns
    -------
    int | None
        One-based notebook position, or None when it is unavailable.

    """
    if unit.cell_number is not None:
        return unit.cell_number
    match = re.search(r" · cell (\d+)$", unit.path)
    return int(match.group(1)) if match else None


def _cell_label(unit: SourceUnit, position: int) -> str:
    """Read a captured cell label without exposing its source digest.

    Preserve known notebook positions. Label executions and opaque frontend
    identifiers explicitly when notebook positions are unavailable.

    Parameters
    ----------
    unit : [SourceUnit]
        Notebook snapshot whose cell identity is displayed.

    position : int
        One-based position within the notebook's captured snapshots.

    Returns
    -------
    str
        Cell label or a label for an unsplit notebook snapshot.

    """
    if unit.cell_number is not None:
        return f"Cell {unit.cell_number}"
    _, separator, execution = unit.path.rpartition(" · execution ")
    if separator:
        return f"Execution {execution}"
    _, separator, label = unit.path.rpartition(" · cell ")
    if separator:
        return f"Cell {label}"

    fragment = unit.id.rpartition("#")[2]
    if fragment.startswith("snapshot-"):
        return f"Snapshot {position}"
    if fragment.startswith("cell-"):
        identity = fragment.removeprefix("cell-")
        cell, separator, digest = identity.rpartition("-")
        if separator and len(digest) == 12 and all(char in "0123456789abcdef" for char in digest):
            identity = cell
        return f"Cell {identity}"
    return f"Cell {position}"


def _display_sources(sources: list[SourceUnit]) -> list[SourceUnit]:
    """Copy concise filename labels while preserving notebook cell identities.

    Keep original positions, execution labels, identities, and source text for
    exact navigation without mutating the collected result.

    Parameters
    ----------
    sources : list[[SourceUnit]]
        Original snapshots in report capture order.

    Returns
    -------
    list[[SourceUnit]]
        Snapshots with filename labels and original notebook cell positions.

    """
    return [replace(unit, path=_source_name(unit)) for unit in sources]


def _ai_icon() -> str:
    """Draw the shared AI action mark without adding copyable source text.

    Buttons supply their own accessible names; this decorative SVG is the
    same in the report header and beside each captured source line.

    Returns
    -------
    str
        Inline sparkle icon inheriting its button's foreground color.

    """
    return (
        '<svg class="ai-icon" viewBox="0 0 24 24" width="20" height="20"'
        ' fill="none" stroke="currentColor" stroke-width="1.7"'
        ' stroke-linecap="round" stroke-linejoin="round"'
        ' aria-hidden="true" focusable="false">'
        '<path d="m10 4 2.4 6.6L19 13l-6.6 2.4L10 22l-2.4-6.6L1 13l6.6-2.4Z"/>'
        '<path d="m19 1 1.1 2.9L23 5l-2.9 1.1L19 9l-1.1-2.9L15 5l2.9-1.1Z"/>'
        "</svg>"
    )


def _ai_quick_icon() -> str:
    """Draw a lightning mark for an immediate code suggestion.

    Returns
    -------
    str
        Decorative SVG whose accessible name belongs to its button.

    """
    return (
        '<svg class="ai-icon" viewBox="0 0 24 24" width="20" height="20"'
        ' fill="none" stroke="currentColor" stroke-width="1.7"'
        ' stroke-linecap="round" stroke-linejoin="round"'
        ' aria-hidden="true" focusable="false">'
        '<path d="m13 2-9 12h7l-1 8 10-13h-8Z"/></svg>'
    )


def _ai_button(unit: SourceUnit, line: int, end_line: int | None = None) -> str:
    """Attach detailed and quick actions to an exact captured source range.

    Keep the button text empty so table text and source copies retain only
    the captured code. The shared icon supplies its visual mark and its
    accessible name describes the action independently.

    Parameters
    ----------
    unit : [SourceUnit]
        Snapshot supplying the immutable source identity and display label.

    line : int
        One-based line within this snapshot, including notebook cell lines.

    end_line : int | None, default=None
        Inclusive end of a multiline statement, when shown in the overview.

    Returns
    -------
    str
        Escaped button markup, revealed by row hover or keyboard focus
        after an AI connection is configured.

    """
    label = f"{_source_name(unit)}:{line}"
    target = f' data-ai-source="{_key("source", unit.id)}" data-ai-line="{line}"'
    kind = "line"
    if end_line is not None and end_line > line:
        label += f"-{end_line}"
        target += f' data-ai-end-line="{end_line}"'
        kind = "statement"
    return (
        '<button type="button" class="ai-line-button ai-source-action" hidden'
        f"{target}"
        f' data-ai-label="{escape(label, quote=True)}"'
        f' aria-label="Ask AI to improve {escape(label, quote=True)}"'
        f' title="Ask AI to improve this {kind}">{_ai_icon()}</button>'
        '<button type="button" class="ai-quick-button ai-source-action" hidden'
        ' data-ai-quick="true"'
        f"{target}"
        f' data-ai-label="{escape(label, quote=True)}"'
        f' aria-label="Quick AI code for {escape(label, quote=True)}"'
        f' title="Quick AI code suggestion">{_ai_quick_icon()}</button>'
    )


def _ai_spark_button(execution: SparkExecution) -> str:
    """Offer a review of a captured Spark action.

    Once a connection is configured, offer the review even when source
    correlation is unavailable. The opaque anchor identifies the execution.

    Parameters
    ----------
    execution : [SparkExecution]
        Captured action to inspect.

    Returns
    -------
    str
        Accessible icon button hidden until an AI connection is configured.

    """
    label = escape(execution.name, quote=True)
    return (
        '<button type="button" class="ai-spark-button" hidden data-ai-scope="spark"'
        f' data-ai-execution="{_key("spark", execution.id)}" data-ai-label="{label}"'
        f' aria-label="Ask AI to improve {label}"'
        f' title="Ask AI to improve {label}">{_ai_icon()}</button>'
    )


def _source_page(
    units: list[SourceUnit],
    data: dict[tuple[str, int], LineStats],
    maximum: int,
    maximum_memory: int,
    capabilities: dict[str, BackendCapabilities],
    default_capabilities: BackendCapabilities,
    total_time: int | None,
    elapsed_ns: int,
) -> str:
    """Render complete captured source with line metrics and navigation.

    Show total measured line time beside the source count and each line's
    percentage of root elapsed time beside its duration. Keep unknown metrics,
    heat scaling, and optional memory or GPU columns consistent.

    Parameters
    ----------
    units : list[[SourceUnit]]
        Captured notebook cells or one Python source snapshot.

    data : dict[tuple[str, int], LineStats]
        Normalized or serialized values used by this operation.

    maximum : int
        Largest visible line duration used to scale source heat.

    maximum_memory : int
        Largest visible positive process-memory change, in bytes, used to
        scale memory-growth heat.

    capabilities : dict[str, [BackendCapabilities]]
        Collector capabilities indexed by individual snapshot identity.

    default_capabilities : [BackendCapabilities]
        Collector capabilities for snapshots without their own entry.

    total_time : int | None
        Sum of available line times in nanoseconds across this source group,
        matching the Files summary; None when no line time is available.

    elapsed_ns : int
        Root run's elapsed wall time in nanoseconds, used for all percentages.

    Returns
    -------
    str
        Complete source page markup with available measurements.

    """
    page = _key("source", units[0].id)
    notebook = units[0].kind == SourceKind.NOTEBOOK
    title = _source_name(units[0], include_cell=False)
    spans = {unit.id: _tokens(unit.source) for unit in units}
    collectors = {unit.id: capabilities.get(unit.id, default_capabilities) for unit in units}
    memory = any(item.memory for item in collectors.values())
    gpu = any(item.gpu for item in collectors.values())
    source_lines = [
        (unit, number, text, data.get((unit.id, number)))
        for unit in units
        for number, text in enumerate(unit.source.splitlines() or [""], 1)
    ]
    source_stats = [stats for _, _, _, stats in source_lines]
    # Preserve known counts on sources shared by collectors with different capabilities.
    hit_counts = any(item.hit_counts for item in collectors.values()) or any(
        stats is not None and stats.hits is not None for stats in source_stats
    )
    sample_counts = any(item.sample_counts for item in collectors.values()) or any(
        stats is not None and stats.samples is not None for stats in source_stats
    )
    context = any(
        stats is not None and (stats.spark_executions or stats.notebook_runs)
        for stats in source_stats
    )
    rows: dict[str, list[str]] = {unit.id: [] for unit in units}

    for unit, number, text, stats in source_lines:
        collector = collectors[unit.id]
        anchor = _key("source", unit.id)
        duration = stats.wall_time_ns if stats else None
        percentage = _percentage(duration, elapsed_ns)
        ram = stats.ram if collector.memory and stats else None
        delta = ram.delta_bytes if ram else None
        hits = stats.hits if stats else (0 if collector.hit_counts else None)

        if hits is None and collector.hit_counts and duration is None:
            hits = 0

        average = None if duration is None or not hits else duration // hits
        samples = stats.samples if stats else None
        if samples is None and collector.sample_counts and (stats is None or duration is None):
            samples = 0
        hit_cells = (
            f'<td class="metric">{_count(hits)}</td><td class="metric">{_time(average)}</td>'
            if hit_counts
            else ""
        )
        sample_cell = f'<td class="metric">{_count(samples)}</td>' if sample_counts else ""
        intensity = _heat(duration, maximum)
        memory_intensity = _heat(delta, maximum_memory)
        refs = []

        if stats:
            refs.extend(
                (
                    f'<a class="badge spark" href="#{_key("spark", value)}" title="Open Spark'
                    f' execution">Spark #{escape(value[:8])}</a>'
                )
                for value in stats.spark_executions
            )
            refs.extend(
                (
                    f'<a class="badge" href="#{_key("run", value)}" title="Open notebook'
                    f' invocation">Notebook</a>'
                )
                for value in stats.notebook_runs
            )

        context_cell = f'<td class="references">{"".join(refs)}</td>' if context else ""
        memory_cells = ""
        allocation = None
        peak = None

        if memory:
            peak = ram.peak_bytes if ram else None
            allocation = stats.memory.delta_bytes if stats and stats.memory else None
            memory_cells = (
                f'<td class="metric">{_bytes(delta, signed=True)}</td>'
                f'<td class="metric">{_bytes(peak)}</td>'
            )
        gpu_cells = ""
        gpu_time = stats.gpu.time_ns if collector.gpu and stats and stats.gpu else None
        gpu_memory = stats.gpu.peak_memory_bytes if collector.gpu and stats and stats.gpu else None
        if gpu:
            gpu_cells = (
                f'<td class="metric">{_time(gpu_time)}</td>'
                f'<td class="metric">{_bytes(gpu_memory)}</td>'
            )

        values: dict[str, str | int | float | None] = {
            "line": number,
            "time": duration,
            "time-percent": percentage,
            "hits": hits,
            "average": average,
            "samples": samples,
            "memory": delta,
            "peak": peak,
            "gpu-time": gpu_time,
            "gpu-memory": gpu_memory,
            "allocation": allocation,
            "context": (
                " ".join(
                    [f"Spark #{value[:8]}" for value in stats.spark_executions]
                    + ["Notebook" for _ in stats.notebook_runs]
                )
                if stats
                else ""
            ),
        }
        rows[unit.id].append(
            f'<tr id="{anchor}-L{number}" class="source-row heat-row"'
            f' style="--heat:{intensity:.5f}"'
            f' data-heat-time="{intensity:.5f}" data-heat-memory="{memory_intensity:.5f}"'
            f"{_sort_values(values)}>"
            f'<td class="line-number"><a href="#{anchor}-L{number}" aria-label="Line'
            f' {number}" title="Shift-click another line number to select a range">'
            f"{number}</a></td>"
            f'<td class="metric">{_time(duration)}</td>'
            f'<td class="metric">{_percent(percentage)}</td>{sample_cell}'
            f"{hit_cells}{memory_cells}{gpu_cells}{context_cell}<td"
            f' class="source-code"><code>{_code(text, spans[unit.id].get(number, []), stats)}'
            f"</code>{_ai_button(unit, number)}</td></tr>"
        )

    memory_head = (
        _sort_header(
            "Mem Change", "memory", title="Process memory changes across executions of this line"
        )
        + _sort_header(
            "Peak Mem", "peak", title="Highest process memory observed during this line"
        )
        if memory
        else ""
    )
    gpu_head = (
        _sort_header("GPU time", "gpu-time") + _sort_header("GPU peak memory", "gpu-memory")
        if gpu
        else ""
    )
    hit_head = (
        _sort_header("Hits", "hits") + _sort_header("Avg / hit", "average") if hit_counts else ""
    )
    sample_head = _sort_header("Samples", "samples") if sample_counts else ""
    context_head = (
        _sort_header("Context", "context", numeric=False, descending=False) if context else ""
    )
    timing = (
        "Sampled estimates of Python line time"
        if any(item.sampled for item in collectors.values())
        else "Python line time"
    )
    line_head = '<th scope="col" class="line-number" aria-label="Line number"></th>'
    source_head = _sort_header(
        "Source", "line", active=True, descending=False, title="Sort by line number"
    )
    time_head = _sort_header("Time", "time", title=timing)
    percent_head = _sort_header("Time %", "time-percent")
    bodies = []
    labels = [_cell_label(unit, index) for index, unit in enumerate(units, 1)] if notebook else []
    label_counts = Counter(labels)
    revisions: dict[str, int] = {}
    columns = 4 + sample_counts + 2 * hit_counts + 2 * memory + 2 * gpu + context
    for index, unit in enumerate(units):
        heading = ""
        if notebook:
            label = labels[index]
            revisions[label] = revisions.get(label, 0) + 1
            if label_counts[label] > 1:
                label += f" · version {revisions[label]}"
            heading = (
                f'<tr class="source-cell-heading"><th scope="rowgroup" colspan="{columns}">'
                f"{escape(label)}</th></tr>"
            )
        bodies.append(f"<tbody>{heading}{''.join(rows[unit.id])}</tbody>")
    count = f"{len(source_lines)} lines"
    if notebook:
        count = f"{len(units)} cells · {count}"
    return (
        f'<section id="{page}" class="page source-page" hidden><div class="source-header">'
        f'<h1 id="{page}-title" class="path-title">{escape(title)}</h1>'
        f'<div class="source-summary"><p class="muted">{count} · '
        f'<span title="{timing}">Total time: {_time(total_time)}</span></p>'
        f"{_heat_controls(memory=memory)}</div></div>"
        f'<div class="source-scroll" tabindex="0" role="region"'
        f' aria-labelledby="{page}-title"><table'
        f' class="source-table sortable-table"><thead><tr>{line_head}{time_head}{percent_head}'
        f"{sample_head}"
        f"{hit_head}{memory_head}{gpu_head}{context_head}"
        f"{source_head}</tr></thead>"
        f"{''.join(bodies)}</table></div></section>"
    )


def _combined_lines(runs: list[ProfileRun]) -> dict[tuple[str, int], LineStats]:
    """Combine repeated source locations across runs without inventing counts.

    Keep hit and sample totals unknown if a contributing run lacks counts.

    """
    output: dict[tuple[str, int], LineStats] = {}

    for run in runs:
        for line in run.lines:
            key = (line.location.source_id, line.location.line)

            if key not in output:
                output[key] = deepcopy(line)
                continue

            merged = output[key]
            merged.wall_time_ns = _total([merged.wall_time_ns, line.wall_time_ns])
            # A sampled child cannot establish a complete execution count,
            # even when the other contributing runs counted their hits.
            merged.hits = (
                merged.hits + line.hits
                if merged.hits is not None and line.hits is not None
                else None
            )
            merged.samples = (
                merged.samples + line.samples
                if merged.samples is not None and line.samples is not None
                else None
            )

            if merged.ram is None:
                merged.ram = deepcopy(line.ram)
            elif line.ram is not None:
                # Different runs may belong to different processes. Absolute
                # RAM and changes cannot be summed into one execution step.
                merged.ram.rss_bytes = None
                merged.ram.delta_bytes = None
                peaks = [
                    value
                    for value in (merged.ram.peak_bytes, line.ram.peak_bytes)
                    if value is not None
                ]
                merged.ram.peak_bytes = max(peaks) if peaks else None

            if merged.memory is None:
                merged.memory = deepcopy(line.memory)
            elif line.memory is not None:
                merged.memory.delta_bytes = _total(
                    [merged.memory.delta_bytes, line.memory.delta_bytes]
                )
                peaks = [
                    value
                    for value in (merged.memory.peak_bytes, line.memory.peak_bytes)
                    if value is not None
                ]
                merged.memory.peak_bytes = max(peaks) if peaks else None
            if merged.gpu is None:
                merged.gpu = deepcopy(line.gpu)
            elif line.gpu is not None:
                merged.gpu.time_ns = _total([merged.gpu.time_ns, line.gpu.time_ns])
                gpu_peaks = [
                    value
                    for value in (merged.gpu.peak_memory_bytes, line.gpu.peak_memory_bytes)
                    if value is not None
                ]
                merged.gpu.peak_memory_bytes = max(gpu_peaks) if gpu_peaks else None

            for name in ("calls", "spark_executions", "notebook_runs"):
                existing = getattr(merged, name)
                existing.extend(value for value in getattr(line, name) if value not in existing)

    return output


def _source_capabilities(
    result: ProfileResult,
    runs: list[ProfileRun],
) -> dict[str, BackendCapabilities]:
    """Keep merged child sampling and memory semantics visible per source page.

    Use each child's recorded capabilities when sources span several
    backends.

    """
    collected: dict[str, list[BackendCapabilities]] = {}
    inherited = {id(result.root_run): result.capabilities}

    for run in runs:
        values = run.metadata.get("child_capabilities")
        capability = (
            BackendCapabilities(**values)
            if isinstance(values, dict)
            else inherited.get(id(run), result.capabilities)
        )

        for child in run.children:
            inherited[id(child)] = capability

        ids = {line.location.source_id for line in run.lines}
        ids.update(run.metadata.get("child_source_ids", []))

        if run.source:
            ids.add(run.source.id)

        for source_id in ids:
            collected.setdefault(source_id, []).append(capability)

    return {
        source_id: BackendCapabilities(
            sampled=any(item.sampled for item in values),
            memory=any(item.memory for item in values),
            gpu=any(item.gpu for item in values),
            hit_counts=all(item.hit_counts for item in values),
            sample_counts=all(item.sample_counts for item in values),
        )
        for source_id, values in collected.items()
    }


def _notebook_icon() -> str:
    """Render a notebook outline for decorative source navigation.

    Returns
    -------
    str
        Embedded SVG inheriting the surrounding navigation text color.

    """
    return (
        '<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"'
        ' stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="5" y="3" width="15" height="18" rx="2"></rect>'
        '<path d="M9 3v18M3 7h4m-4 5h4m-4 5h4M12 8h5m-5 4h5'
        'm-5 4h3"></path></svg>'
    )


def _memory_location(statement: _Statement | None, line: int) -> str:
    """Link a RAM observation to valid snapshotted source.

    Parameters
    ----------
    statement : _Statement | None
        Captured statement, or None for an unlinked reading.

    line : int
        Physical line where the observation was recorded.

    Returns
    -------
    str
        Escaped source link or an unlinked observation label.

    """
    return _statement_link(statement, line) if statement is not None else "No linked project line"


def _memory_badges(run: ProfileRun, statements: _Statements) -> str:
    """Summarize observed RAM peaks and accumulated line changes for one run.

    Keep missing readings distinct from zero and use each run's own samples
    and line measurements so separate processes retain independent summaries.

    Parameters
    ----------
    run : [ProfileRun]
        Run owning the process RAM readings and accumulated line changes.

    statements : _Statements
        Captured source used to link the largest line change.

    Returns
    -------
    str
        Peak-memory value and largest line change with its source link.

    """
    peak = max(
        (sample for sample in run.memory_samples if sample.rss_bytes is not None),
        key=lambda sample: sample.rss_bytes or 0,
        default=None,
    )
    change = max(
        (line for line in run.lines if line.ram is not None and line.ram.delta_bytes is not None),
        key=lambda line: (line.ram.delta_bytes or 0) if line.ram is not None else 0,
        default=None,
    )
    change_detail = (
        _memory_location(statements.get(change.location), change.location.line)
        if change is not None
        else "No available line changes"
    )
    peak_value = _bytes(peak.rss_bytes if peak is not None else None)
    change_value = _bytes(
        change.ram.delta_bytes if change is not None and change.ram is not None else None,
        signed=True,
    )
    return (
        '<dl class="stats memory-stats"><div class="stat">'
        '<dt title="Highest observed physical RAM used by the whole Python process">'
        "Peak memory</dt>"
        f"<dd><strong>{peak_value}</strong></dd></div>"
        '<div class="stat"><dt title="Highest accumulated process-memory change on a single '
        'source line; repeated executions are summed">Largest line change</dt>'
        f"<dd><strong>{change_value}</strong><small>{change_detail}</small></dd></div></dl>"
    )


def _memory_timeline(run: ProfileRun, statements: _Statements) -> str:
    """Render a run's RAM timeline without combining separate processes.

    Parameters
    ----------
    run : [ProfileRun]
        Run containing chronological process RAM observations.

    statements : _Statements
        Captured source available for point and hover navigation.

    Returns
    -------
    str
        Interactive SVG chart with exact readings and source links on hover.

    """
    samples = run.memory_samples
    known = [item.rss_bytes for item in samples if item.rss_bytes is not None]
    if not known:
        return '<p class="empty">Process RAM readings unavailable for this run.</p>'
    peak = max(known)
    scale = max(1, peak)
    duration = max(1, samples[-1].elapsed_ns)
    peak_index = next(index for index, item in enumerate(samples) if item.rss_bytes == peak)
    points = []
    segments: list[str] = []
    segment: list[str] = []
    for index, sample in enumerate(samples):
        statement = statements.get(sample.location)
        x = 125 + 835 * sample.elapsed_ns / duration
        seconds, nanoseconds = divmod(sample.elapsed_ns, 1_000_000_000)
        elapsed = f"{seconds}.{nanoseconds:09d}".rstrip("0").rstrip(".") + " s"
        ram = (
            f"{_bytes(sample.rss_bytes)} ({sample.rss_bytes:,} bytes)"
            if sample.rss_bytes is not None
            else "Unavailable"
        )
        label = f"Time: {elapsed} · RAM: {ram}"
        point = ""
        if sample.rss_bytes is None:
            if segment:
                segments.append(" ".join(segment))
                segment = []
        else:
            y = 260 - 225 * sample.rss_bytes / scale
            segment.append(f"{x:.2f},{y:.2f}")
            point = (
                f'<circle class="memory-point" cx="{x:.2f}" cy="{y:.2f}" r="3">'
                f"<title>{escape(label)}</title></circle>"
            )
        if statement is not None:
            source_label = _statement_label(statement)
            point = (
                f'<a href="{_source_link(statement.unit.id, statement.start)}"'
                f' data-source-label="{escape(source_label, quote=True)}" tabindex="-1"'
                f' aria-label="{escape(source_label + " · " + label, quote=True)}">{point}</a>'
            )
        points.append(
            f'<g class="memory-observation" data-index="{index}" data-x="{x:.6f}"'
            f' data-time="{elapsed}" data-ram="{ram}"'
            f' data-label="{escape(label, quote=True)}">{point}</g>'
        )
    if segment:
        segments.append(" ".join(segment))
    gradient_id = _key("memory-fill", run.id)
    areas = "".join(
        f'<polygon points="{segment.split()[0].split(",")[0]},260 {segment} '
        f'{segment.split()[-1].split(",")[0]},260" fill="url(#{gradient_id})"/>'
        for segment in segments
    )
    plot = "".join(f'<polyline points="{segment}"/>' for segment in segments)
    ticks = "".join(
        f'<text x="110" y="{y + 4}" text-anchor="end">{_bytes(round(scale * fraction))}</text>'
        f'<line x1="125" y1="{y}" x2="960" y2="{y}"/>'
        for fraction in (1, 0.75, 0.5, 0.25, 0)
        for y in (260 - 225 * fraction,)
    )
    ticks += "".join(
        f'<text x="{x}" y="285" text-anchor="{anchor}">{_time(value)}</text>'
        for x, value, anchor in (
            (125, 0, "start"),
            (542.5, duration // 2, "middle"),
            (960, duration, "end"),
        )
    )
    tooltip_id = _key("memory-tooltip", run.id)
    return (
        '<div class="memory-inspector"><div class="memory-chart-heading">'
        "<h2>Memory Usage</h2></div>"
        '<div class="memory-chart-scroll">'
        f'<svg class="memory-chart" viewBox="0 0 1000 320" role="group" tabindex="0"'
        f' data-initial-index="{peak_index}" aria-describedby="{tooltip_id}"'
        f' aria-label="RAM over elapsed time; observed peak {_bytes(peak)}. '
        'Use the arrow keys to inspect readings and Enter to open linked source.">'
        f'<defs><linearGradient id="{gradient_id}" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#22d3ee" stop-opacity=".28"/>'
        '<stop offset="100%" stop-color="#22d3ee" stop-opacity=".02"/>'
        f'</linearGradient></defs><g class="memory-axis">{ticks}'
        '<text class="memory-axis-title" x="960" y="311" text-anchor="end">'
        "Elapsed time</text></g>"
        f'<g class="memory-area">{areas}</g><g class="memory-plot">{plot}</g>'
        '<line class="memory-guide" x1="125" x2="125" y1="35" y2="260"/>'
        f"{''.join(points)}</svg>"
        f'<div id="{tooltip_id}" class="memory-tooltip" role="status" hidden></div>'
        "</div></div>"
    )


def _memory_page(runs: list[ProfileRun], statements: _Statements) -> str:
    """Render process RAM growth and a separate timeline for each run.

    Parameters
    ----------
    runs : list[ProfileRun]
        Profiling scopes, including separately executed child notebooks.

    statements : _Statements
        Captured source used for links and excerpts.

    Returns
    -------
    str
        Memory report page with source-linked growth rankings and timelines.

    """
    sections = []
    measured_runs = [run for run in runs if run.memory_samples]
    for run in measured_runs:
        growth = sorted(
            (
                line
                for line in run.lines
                if line.ram is not None and line.ram.delta_bytes is not None
            ),
            key=lambda line: (line.ram.delta_bytes or 0) if line.ram is not None else 0,
            reverse=True,
        )
        rows = []
        values: list[list[str | int | None]] = []
        for line in growth[:10]:
            if line.ram is None:
                continue
            statement = statements.get(line.location)
            rows.append(
                [
                    _bytes(line.ram.delta_bytes, signed=True),
                    _bytes(line.ram.peak_bytes),
                    _memory_location(statement, line.location.line),
                    _statement_code(statement) if statement is not None else "—",
                ]
            )
            values.append(
                [
                    line.ram.delta_bytes,
                    line.ram.peak_bytes,
                    _statement_label(statement) if statement is not None else None,
                    statement.text.strip() if statement is not None else None,
                ]
            )
        heading = ""
        if len(measured_runs) > 1 or run is not runs[0]:
            heading = f"<h2>{'Main run' if run is runs[0] else escape(run.name)}</h2>"
        table = _table(
            ["Mem Change", "Peak Mem", "Location", "Source"],
            rows,
            values,
            numeric_columns=(0, 1),
            active_column=0,
            css="memory-growth",
        )
        sections.append(
            f'<section class="memory-run" id="{_key("memory-run", run.id)}">{heading}'
            f"{_memory_badges(run, statements)}{_memory_timeline(run, statements)}"
            f"<h3>Largest accumulated memory growth</h3>"
            f"{table}</section>"
        )
    return (
        '<section id="memory" class="page" hidden><h1>Memory</h1>'
        '<p class="intro">Track process memory over time and find the lines with the'
        " largest growth.</p>" + "".join(sections) + "</section>"
    )


def _gpu_summary(lines: list[LineStats]) -> list[tuple[str, str]]:
    """Format available device estimates independently of driver measurements.

    Sum available line estimates and take the largest sampled memory value.
    Preserve unknown totals and peaks instead of substituting zero.

    Parameters
    ----------
    lines : list[[LineStats]]
        Source-linked lines collected by GPU-capable backends.

    Returns
    -------
    list[tuple[str, str]]
        GPU card labels and formatted measurements for the overview and page.

    """
    measurements = [line.gpu for line in lines if line.gpu is not None]
    duration = _total([measurement.time_ns for measurement in measurements])
    peaks = [
        measurement.peak_memory_bytes
        for measurement in measurements
        if measurement.peak_memory_bytes is not None
    ]
    return [
        ("Attributed GPU time", _time(duration)),
        ("GPU peak memory", _bytes(max(peaks) if peaks else None)),
    ]


def _gpu_memory_reason(lines: list[LineStats], warnings: list[str]) -> str | None:
    """Explain an unavailable GPU memory peak using recorded diagnostics.

    Suppress the notice when any captured line has a known memory reading,
    including zero. Use a collection-only explanation when no reason was
    recorded rather than guessing a device or driver limitation.

    Parameters
    ----------
    lines : list[[LineStats]]
        Source-linked GPU measurements used for the peak-memory card.

    warnings : list[str]
        Collector and integration diagnostics saved with the result.

    Returns
    -------
    str | None
        Recorded memory limitation or fallback explanation, or None when the
        report contains a known peak-memory value.

    """
    if any(line.gpu and line.gpu.peak_memory_bytes is not None for line in lines):
        return None
    return next(
        (warning for warning in warnings if "gpu memory" in warning.casefold()),
        "No GPU memory measurements were recorded for the captured source.",
    )


def _stat_card(label: str, value: str, *, unavailable_reason: str | None = None) -> str:
    """Render a metric card with an escaped reason below an unknown value.

    Keep the notification inside its owning widget so it remains adjacent to
    the measurement on Overview and dedicated metric pages.

    Parameters
    ----------
    label : str
        Human-readable metric name to escape for display.

    value : str
        Formatted and escaped measurement text.

    unavailable_reason : str | None, default=None
        Recorded collection limitation to display beneath the value, or None
        when no notification belongs to this card.

    Returns
    -------
    str
        Metric widget containing its label, value, and optional notification.

    """
    notice = (
        f'<small class="metric-unavailable">{escape(unavailable_reason)}</small>'
        if unavailable_reason is not None
        else ""
    )
    return f'<div class="stat"><span>{escape(label)}</span><strong>{value}</strong>{notice}</div>'


def _gpu_page(
    lines: list[LineStats],
    statements: _Statements,
    *,
    memory_unavailable_reason: str | None = None,
) -> str:
    """Expose sampled GPU work alongside driver time and exact source links.

    Rank device estimates independently of Python timing. Keep memory-only
    observations visible and missing measurements distinct from sampled zero.

    Parameters
    ----------
    lines : list[[LineStats]]
        GPU-capable measurements with valid snapshotted source locations.

    statements : _Statements
        Captured project source used for excerpts and navigation.

    memory_unavailable_reason : str | None, default=None
        Recorded reason for an unavailable memory peak to show in its widget.

    Returns
    -------
    str
        GPU view with device summaries and sortable lines.

    """
    rows = []
    values: list[dict[str, str | int | None]] = []
    for line in lines:
        if line.gpu is None or (line.gpu.time_ns is None and line.gpu.peak_memory_bytes is None):
            continue
        statement = statements.get(line.location)
        if statement is None:
            continue
        rows.append(
            [
                _time(line.gpu.time_ns),
                _bytes(line.gpu.peak_memory_bytes),
                _time(line.wall_time_ns),
                _statement_link(statement, line.location.line),
                _statement_code(statement),
            ]
        )
        values.append(
            {
                "time": line.gpu.time_ns,
                "gpu-memory": line.gpu.peak_memory_bytes,
                "driver-time": line.wall_time_ns,
                "name": _statement_label(statement),
                "kind": statement.text.strip(),
            }
        )
    cards = "".join(
        _stat_card(
            label,
            value,
            unavailable_reason=memory_unavailable_reason if label == "GPU peak memory" else None,
        )
        for label, value in _gpu_summary(lines)
    )
    headers = [
        ("GPU time", "time"),
        ("GPU peak memory", "gpu-memory"),
        ("Driver time", "driver-time"),
        ("Location", "name"),
        ("Source", "kind"),
    ]
    return (
        '<section id="gpu" class="page" hidden><h1>GPU</h1>'
        '<p class="intro">Sampled device work, separate from Python driver time.</p>'
        f'<div class="stats gpu-stats">{cards}</div>'
        "<h2>GPU measurements by source line</h2>"
        f"{_summary_table(headers, rows, values)}</section>"
    )


def render_html(result: ProfileResult, *, root: str | Path | None = None) -> str:
    """Render an offline report without exposing backend-specific structures.

    Source and metadata are escaped. AI requests require explicit opt-in
    through the local viewer; ordinary reports perform no network requests.
    Unknown values use an em dash; sampled estimates never invent hit counts.

    Parameters
    ----------
    result : [ProfileResult]
        Normalized measurements and exact source snapshots.

    root : str | [Path] | None, default=None
        Launch directory retained for existing callers. Python source labels
        always show the filename.

    Returns
    -------
    str
        A single HTML document containing all source, styles, and navigation.

    """
    runs = _walk(result.root_run)
    elapsed_ns = result.root_run.elapsed_ns
    data = _combined_lines(runs)
    lines = list(data.values())
    lines_by_source: dict[str, list[LineStats]] = {}
    for line in lines:
        lines_by_source.setdefault(line.location.source_id, []).append(line)
    capabilities = _source_capabilities(result, runs)
    has_gpu = result.capabilities.gpu or any(item.gpu for item in capabilities.values())
    gpu_lines = [
        line
        for line in lines
        if capabilities.get(line.location.source_id, result.capabilities).gpu
        and line.location.source_id in result.sources
        and 0
        < line.location.line
        <= len(result.sources[line.location.source_id].source.splitlines())
    ]
    mixed = any(
        run.metadata.get("child_backend", result.backend) != result.backend for run in runs
    )
    sampled = result.capabilities.sampled or any(item.sampled for item in capabilities.values())
    count_header = "Samples" if sampled else None
    functions = [function for run in runs for function in run.functions]
    executions = [execution for run in runs for execution in run.spark_executions]
    measured = [
        line for line in lines if line.wall_time_ns is not None or line.hits or line.samples
    ]
    maximum = max((line.wall_time_ns or 0 for line in lines), default=0)
    source_lengths = {unit.id: len(unit.source.splitlines()) for unit in result.sources.values()}
    maximum_memory = max(
        (
            max(line.ram.delta_bytes or 0, 0)
            for line in lines
            if line.ram is not None
            and capabilities.get(line.location.source_id, result.capabilities).memory
            and 0 < line.location.line <= source_lengths.get(line.location.source_id, 0)
        ),
        default=0,
    )
    # Presentation copies retain identities for attribution and exact links.
    del root
    sources = _display_sources(list(result.sources.values()))
    statements = _Statements({unit.id: unit for unit in sources})
    source_names = {unit.id: unit.path for unit in sources}
    source_groups = _source_groups(sources)
    has_notebooks = any(unit.kind == SourceKind.NOTEBOOK for unit in sources) or len(runs) > 1
    contexts = ["function"]
    if has_notebooks:
        contexts.append("notebook")
    if executions:
        contexts.append("Spark plan")

    intro = f"Follow the work from a source line to its {' or '.join(contexts)}."
    cards = [
        ("Elapsed wall time", _elapsed_time(result.root_run.elapsed_ns)),
        ("Source snapshots", str(len(source_groups))),
        ("Functions", str(len(functions))),
        (
            "Observed lines" if sampled else "Executed lines",
            str(len(measured)),
        ),
    ]
    if executions:
        cards.append(("Spark executions", str(len(executions))))
    if sampled:
        total_samples = _total([line.samples for line in lines])
        sampling_capabilities = [item for item in capabilities.values() if item.sampled]
        if total_samples is None and all(
            item.sample_counts for item in sampling_capabilities or [result.capabilities]
        ):
            total_samples = 0
        cards.append(("Samples", _count(total_samples)))
    if result.capabilities.sampled:
        # Match the main run's observations to its own elapsed time; child
        # processes can overlap and must not inflate this measured rate.
        sample_counts = [
            line.samples
            for line in result.root_run.lines
            if line.samples is not None or line.wall_time_ns is not None
        ]
        main_samples = _total(sample_counts)
        if not sample_counts and result.capabilities.sample_counts:
            main_samples = 0
        elapsed = result.root_run.elapsed_ns
        rate_label = (
            f"{main_samples * 1_000_000_000 / elapsed:,.1f}"
            if main_samples is not None
            and all(count is not None for count in sample_counts)
            and elapsed > 0
            else "—"
        )
        cards.append(("Measured samples / sec", rate_label))

    card_html = "".join(_stat_card(label, value) for label, value in cards)
    slowest = sorted(measured, key=lambda line: line.wall_time_ns or 0, reverse=True)[:10]
    hot_rows = []
    hot_values = []

    for line in slowest:
        statement = statements.get(line.location)
        if statement is not None:
            label = _statement_label(statement)
            link = _statement_link(statement, line.location.line)
            source = _statement_code(statement) + _ai_button(
                statement.unit, statement.start, statement.end
            )
        else:
            filename = source_names.get(line.location.source_id, line.location.source_id)
            label = f"{filename}:{line.location.line}"
            link = escape(label)
            source = ""
        hot_rows.append(
            [
                _time(line.wall_time_ns),
                _percent(_percentage(line.wall_time_ns, elapsed_ns)),
                link,
                *([_count(line.samples)] if sampled else []),
                source,
            ]
        )
        hot_values.append(
            [
                line.wall_time_ns,
                _percentage(line.wall_time_ns, elapsed_ns),
                label,
                *([line.samples] if sampled else []),
                statement.text.strip() if statement is not None else None,
            ]
        )

    function_rows = [
        [
            _time(item.total_time_ns),
            _percent(_percentage(item.total_time_ns, elapsed_ns)),
            _count(item.calls),
            _time(_average_time(item.total_time_ns, item.calls)),
            (
                f'<a href="{_source_link(item.source_id, item.first_line)}">'
                f"{escape(source_names.get(item.source_id, item.source_id))}:{item.first_line}</a>"
            ),
            _count(item.line_count),
            (
                f'<a href="{_source_link(item.source_id, item.first_line)}'
                f'">{escape(item.qualified_name)}()</a>'
            ),
        ]
        for item in functions
    ]
    function_values: list[dict[str, str | int | float | None]] = [
        {
            "name": item.qualified_name,
            "line": item.first_line,
            "lines": item.line_count,
            "time": item.total_time_ns,
            "time-percent": _percentage(item.total_time_ns, elapsed_ns),
            "count": item.calls,
            "average": _average_time(item.total_time_ns, item.calls),
        }
        for item in functions
    ]
    hot_table = _table(
        _profile_headers(count_header),
        hot_rows,
        hot_values,
        numeric_columns=(0, 1, 3) if sampled else (0, 1),
        active_column=0,
        css="hot-lines",
    )
    gpu_link = (
        '<p class="gpu-overview-link"><a href="#gpu">'
        "Inspect GPU measurements and source lines ↗</a></p>"
        if has_gpu
        else ""
    )
    pages = [
        (
            f'<section id="overview" class="page"><h1>Overview</h1>'
            f'<p class="intro">{intro}</p><div'
            f' class="stats overview-stats">{card_html}</div>{gpu_link}'
            '<div class="section-heading">'
            f"<h2>Most expensive"
            f' lines</h2><a href="#files">Explore all sources <span aria-hidden="true">↗</span>'
            f"</a></div>"
            f"{hot_table}"
            f"</section>"
        )
    ]
    has_memory = any(run.memory_samples for run in runs)
    if has_memory:
        pages.append(_memory_page(runs, statements))
    if has_gpu:
        pages.append(
            _gpu_page(
                gpu_lines,
                statements,
                memory_unavailable_reason=_gpu_memory_reason(gpu_lines, result.warnings),
            )
        )
    file_rows = []
    file_values: list[dict[str, str | int | float | None]] = []
    source_times: dict[str, int | None] = {}
    for units in source_groups:
        unit = units[0]
        label = _source_name(unit, include_cell=False)
        unit_lines = [line for item in units for line in lines_by_source.get(item.id, [])]
        duration = _total([line.wall_time_ns for line in unit_lines])
        source_times[unit.id] = duration
        samples = _total(
            [
                (
                    sum(line.samples or 0 for line in lines_by_source.get(item.id, []))
                    if capabilities.get(item.id, result.capabilities).sample_counts
                    else _total([line.samples for line in lines_by_source.get(item.id, [])])
                )
                for item in units
            ]
        )
        kind = "Notebook" if unit.kind == SourceKind.NOTEBOOK else "Python"
        length = sum(len(item.source.splitlines()) for item in units)
        file_rows.append(
            [
                _time(duration),
                _percent(_percentage(duration, elapsed_ns)),
                f'<a href="{_source_link(unit.id)}">{escape(label)}</a>',
                *([_count(samples)] if sampled else []),
                kind,
                str(length),
            ]
        )
        file_values.append(
            {
                "name": label,
                "kind": kind,
                "lines": length,
                "time": duration,
                "time-percent": _percentage(duration, elapsed_ns),
                "samples": samples,
            }
        )
    file_headers = [*_profile_headers(count_header, source=False), "Kind", "Lines"]
    file_columns = list(
        zip(
            file_headers,
            ["time", "time-percent", "name", *(["samples"] if sampled else []), "kind", "lines"],
            strict=True,
        )
    )
    child_rows = [
        [
            f'<a href="#{_key("run", run.id)}">{escape(run.name)}</a>',
            _time(run.metadata.get("parent_wait_time_ns", run.elapsed_ns)),
            escape(run.status),
        ]
        for run in runs[1:]
    ]
    invocations = (
        "<h2>Notebook invocations</h2>"
        + _table(
            ["Notebook", "Parent wait", "Status"],
            child_rows,
            [
                [run.name, run.metadata.get("parent_wait_time_ns", run.elapsed_ns), run.status]
                for run in runs[1:]
            ],
            numeric_columns=(1,),
            css="notebook-invocations",
        )
        if child_rows
        else ""
    )
    pages.append(
        f'<section id="files" class="page" hidden><div class="summary-header"><h1>Files</h1>'
        f"{_heat_controls(enabled=False)}</div>"
        f'<p class="muted">Source snapshots stay'
        f" readable even after your code changes."
        f"</p>{_summary_table(file_columns, file_rows, file_values)}"
        f"{invocations}</section>"
    )
    function_columns = [
        ("Time", "time"),
        ("Time %", "time-percent"),
        ("Calls", "count"),
        ("Avg / call", "average"),
        ("Location", "line"),
        ("Lines", "lines"),
        ("Source", "name"),
    ]
    pages.append(
        f'<section id="functions" class="page" hidden><div class="summary-header">'
        f"<h1>Functions</h1>"
        f"{_heat_controls(enabled=False)}</div>"
        '<p class="muted">Time totals all calls on each function\'s own lines, excluding'
        " other project functions it calls. Avg / call is Time divided by Calls."
        f"</p>{_summary_table(function_columns, function_rows, function_values)}</section>"
    )
    for run in runs[1:]:
        source = (
            f'<a href="{_source_link(run.source.id)}">Open captured notebook source ↗</a>'
            if run.source
            else ""
        )
        wait_time = run.metadata.get("parent_wait_time_ns", run.elapsed_ns)
        child_note = (
            (
                "Child profile merged. Its captured sources and measurements are included in"
                " this report."
            )
            if run.metadata.get("collection") == NotebookCollection.MERGED
            else (
                "Child source is included. Line measurements were unavailable; see the report"
                " warnings for the collection limitation."
                if run.metadata.get("collection") == NotebookCollection.SOURCE_ONLY
                else "Child line measurements require instrumentation in that child environment."
            )
        )
        pages.append(
            f'<section id="{_key("run", run.id)}" class="page" hidden>'
            f"<h1>{escape(run.name)}</h1>"
            f"<p>Parent wait: <strong>{_time(wait_time)}</strong> · {escape(run.status)}"
            f'</p><p>{source}</p>{_metadata(run.metadata)}<p class="muted">{child_note}'
            f"</p></section>"
        )

    if executions:
        operator_table = _spark_cost_table(
            "Most expensive operators",
            ["Operation", "Action / source", "Operator time", "Peak memory", "Disk spill"],
            _spark_operator_rows(executions, statements, context=True),
            numeric_columns=(2, 3, 4),
            css="spark-operators",
            show_title=False,
        )
        pages.append(
            '<section id="spark" class="page" hidden><div class="summary-header">'
            "<h1>Spark</h1></div>"
            '<p class="intro">Compare captured actions and their largest reported operator costs.'
            "</p>"
            f"{_spark_summary(executions)}"
            f"{_spark_action_table(executions, statements)}"
            f'<details class="execution-details">'
            f"<summary>All operator costs</summary>"
            f"{operator_table}</details></section>"
        )

    for execution in executions:
        trigger = _spark_trigger(statements.get(execution.location))
        plan_views = []
        plan_buttons = []

        plans = [
            ("Executed plan", execution.executed_plan),
            ("Initial plan", execution.initial_plan),
            ("Optimized logical plan", execution.optimized_plan),
            ("Parsed logical plan", execution.parsed_plan),
            ("Analyzed logical plan", execution.analyzed_plan),
        ]
        plans = [
            (label, plan) for label, plan in plans if plan is not None or label == "Executed plan"
        ]
        selected_plan = next(
            (index for index, (_, plan) in enumerate(plans) if plan is not None), 0
        )

        for index, (label, plan) in enumerate(plans):
            plan_buttons.append(
                f'<button type="button" class="plan-tab" data-tab="{index}"'
                f' aria-pressed="{"true" if index == selected_plan else "false"}">{label}</button>'
            )
            plan_views.append(
                f'<pre class="plan-view" data-tab-panel="{index}'
                f'"{"" if index == selected_plan else " hidden"}'
                f">{escape(plan or 'Executed plan unavailable in this environment.')}"
                f"</pre>"
            )

        operators = (
            '<ul class="operator-tree">'
            + "".join(_operator(operator, execution.id) for operator in execution.operators)
            + "</ul>"
            if execution.operators
            else '<p class="muted">Operator details unavailable.</p>'
        )
        stats = execution.stats
        metrics = {
            "Rows": stats.rows,
            "Read": _bytes(stats.bytes_read),
            "Shuffle read": _bytes(stats.shuffle_read_bytes),
            "Shuffle write": _bytes(stats.shuffle_write_bytes),
            "Spill": _bytes(stats.spill_bytes),
        }
        metrics = {
            key: value for key, value in metrics.items() if value is not None and value != "—"
        }
        action_metrics = (
            '<details class="execution-details"><summary>Action metrics</summary>'
            f"{_metadata(metrics)}</details>"
            if metrics
            else ""
        )
        details = (
            "".join(
                (
                    f"<details><summary>Stage {escape(str(stage.get('id', index)))}"
                    f"</summary>{_metadata(stage)}</details>"
                )
                for index, stage in enumerate(execution.stages)
            )
            or '<p class="muted">Stage and task statistics unavailable.</p>'
        )
        notes = "".join(f'<p class="notice">{escape(note)}</p>' for note in execution.warnings)
        collection = dict(execution.metadata)

        if "query_wall_time_ns" in collection:
            collection["Query wall time (JVM listener)"] = _time(
                collection.pop("query_wall_time_ns")
            )

        collection_notes = (
            (
                f'<details class="execution-details spark-collection-notes">'
                f"<summary>Plan provenance and collection notes"
                f"</summary>{notes}{_metadata(collection)}</details>"
            )
            if collection or notes
            else ""
        )
        steps, pipelines = _spark_steps(execution.operators)
        cost_cards = "".join(
            _stat_card(label, value)
            for label, value in (
                ("Wall time", _time(stats.wall_time_ns)),
                ("Cumulative executor time", _time(stats.executor_time_ns)),
                ("Executor peak memory", _bytes(stats.peak_memory_bytes)),
            )
        )
        cost_cards += _spark_findings(steps, pipelines)
        operator_table = _spark_cost_table(
            "Most expensive operators",
            ["Operation", "Operator time", "Peak memory", "Disk spill"],
            _spark_operator_rows([execution], statements),
            numeric_columns=(1, 2, 3),
            css="spark-operators",
            show_title=False,
        )
        pages.append(
            f'<section id="{_key("spark", execution.id)}" class="page" hidden>'
            '<div class="summary-header">'
            f"<h1>{escape(execution.name)}</h1>{_ai_spark_button(execution)}</div>"
            f'<p class="spark-trigger">{trigger}</p><div class="stats overview-stats spark-stats">'
            f"{cost_cards}</div>"
            f"{_spark_plan_overview(execution)}"
            f'<details class="execution-details spark-plans"><summary>Query plans</summary>'
            f'<div class="plan-tabs"'
            f' role="group" aria-label="Plan views">{"".join(plan_buttons)}'
            f"</div>{''.join(plan_views)}</details>"
            f'<details class="execution-details"><summary>Physical Operator Tree and metrics'
            f"</summary>{operators}</details>{action_metrics}"
            f"{collection_notes}<details"
            f' class="execution-details"><summary>Stage and task details'
            f"</summary>{details}</details>"
            f'<details class="execution-details"><summary>Operator cost ranking</summary>'
            f"{operator_table}</details></section>"
        )

    pages.extend(
        _source_page(
            units,
            data,
            maximum,
            maximum_memory,
            capabilities,
            result.capabilities,
            source_times[units[0].id],
            elapsed_ns,
        )
        for units in source_groups
    )
    source_items = []
    for units in source_groups:
        unit = units[0]
        label = _source_name(unit, include_cell=False)
        icon = _notebook_icon() if unit.kind == SourceKind.NOTEBOOK else "⌘"
        source_items.append(
            f'<a class="source-item" href="{_source_link(unit.id)}"'
            f' title="{escape(label, quote=True)}"><span'
            f' class="file-icon" aria-hidden="true">{icon}'
            f"</span>{escape(label)}</a>"
        )
    source_nav = "".join(source_items)
    views = [
        ("overview", "◈", "Overview"),
        ("files", "▤", "Files"),
        ("functions", "ƒ", "Functions"),
    ]
    if has_memory:
        views.append(
            (
                "memory",
                (
                    '<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor"'
                    ' stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
                    '<rect x="5" y="7" width="14" height="10" rx="2"></rect>'
                    '<path d="M8 4v3m4-3v3m4-3v3M8 17v3m4-3v3m4-3v3'
                    'M2 10h3m-3 4h3m14-4h3m-3 4h3M9 10h6v4H9z"></path></svg>'
                ),
                "Memory",
            ),
        )
    if executions:
        views.append(("spark", "✧", "Spark"))
    if has_gpu:
        views.append(("gpu", "▦", "GPU"))

    navigation = "".join(
        f'<a href="#{page}" class="nav-link"><span aria-hidden="true">{icon}</span>{label}</a>'
        for page, icon, label in views
    )
    css = files("linescope.render").joinpath("assets/styles.css").read_text(encoding="utf-8")
    javascript = files("linescope.render").joinpath("assets/app.js").read_text(encoding="utf-8")
    ai_javascript = "\n".join(
        files("linescope.render").joinpath(f"assets/{name}").read_text(encoding="utf-8")
        for name in (
            "ai-context.js",
            "ai-transport.js",
            "ai-selection.js",
            "ai-answer.js",
            "ai.js",
        )
    )
    ai_dialogs = files("linescope.render").joinpath("assets/ai.html").read_text(encoding="utf-8")
    ai_dialogs = ai_dialogs.replace("__AI_REVIEW_ICON__", _ai_icon()).replace(
        "__AI_QUICK_ICON__", _ai_quick_icon()
    )
    ai_catalog = escape(json.dumps(browser_connections(), separators=(",", ":")), quote=True)
    ai_payload = build_context(result)
    ai_payload["source_anchors"] = {
        _key("source", identity): identity for identity in ai_payload["sources"]
    }
    ai_payload["spark_anchors"] = {
        _key("spark", execution.id): execution.id for execution in executions
    }
    ai_context = (
        json.dumps(ai_payload, ensure_ascii=True, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("/", "\\u002f")
    )
    logo = b64encode(files("linescope.render").joinpath("assets/icon.svg").read_bytes()).decode(
        "ascii"
    )
    mode = "Sampling" if result.capabilities.sampled else "Tracing"

    if mixed:
        mode = "Mixed collection"

    guide = "https://tvdboom.github.io/linescope/latest/user_guide"
    backend_section = (
        str(result.backend)
        if result.backend in {Backend.TRACE, Backend.SCALENE, Backend.TACHYON}
        else "custom-backends"
    )
    header_details = "".join(
        f'<a class="header-detail" href="{guide}/{path}" target="_blank"'
        f' rel="noopener noreferrer" title="Read about {label.lower()} in the user guide'
        f' (opens in a new tab)"><span class="header-label">{label}</span>'
        f'<span class="header-value">{value}</span></a>'
        for label, value, path in (
            (
                "Run status",
                (
                    '<span class="status-dot" aria-hidden="true"></span>'
                    f"{escape(result.root_run.status.title())}"
                ),
                "reports/#run-status",
            ),
            ("Backend", escape(result.backend), f"backends/#{backend_section}"),
            ("Collection method", mode, "reports/#collection-method"),
        )
    )

    # Standalone API requests need connect-src permission. The transport only
    # accepts HTTP for loopback hosts; the viewer adds a self-only CSP header.
    return (
        f"""<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta"""
        f""" name="viewport" content="width=device-width, initial-scale=1"><meta"""
        f""" http-equiv="Content-Security-Policy" content="default-src 'none'; style-src"""
        f""" 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src 'none';"""
        f""" connect-src 'self' https: http:; base-uri 'none'; form-action 'none'">"""
        f'<meta name="linescope-ai-catalog" content="{ai_catalog}">'
        "<title>LineScope · Source profile"
        '</title><link rel="icon" type="image/svg+xml" sizes="any"'
        f""" href="data:image/svg+xml;base64,{logo}"><style>{css}</style></head>\n"""
        f"""<body><a class="skip-link\""""
        f""" href="#main">Skip to report</a><aside class="sidebar"><a class="brand\""""
        f""" href="#overview"><img class="brand-mark\""""
        f""" src="data:image/svg+xml;base64,{logo}" alt=""><span>Line<span"""
        f""" class="brand-accent">Scope</span></span></a><div class="run-label">REPORT"""
        f""" NAVIGATION</div><nav aria-label="Report views">{navigation}</nav><div"""
        f""" class="source-nav"><label for="source-search">SOURCE SNAPSHOTS</label><input"""
        f""" id="source-search" type="search" placeholder="Find a source…\""""
        f""" autocomplete="off">{source_nav or '<p class="muted">No source captured</p>'}"""
        f"""</div></aside><div class="workspace"><header class="topbar"><div"""
        f' class="header-details">{header_details}</div><button id="ai-settings-toggle"'
        ' class="icon-button"'
        ' type="button" aria-label="Configure AI suggestions" aria-haspopup="dialog"'
        ' data-ai-ready="false" title="Configure AI suggestions">'
        f'{_ai_icon()}</button><button id="theme-toggle" class="icon-button"'
        ' type="button" aria-label="Switch color theme" title="Switch color theme">'
        f'◐</button></header><main id="main"'
        f""" tabindex="-1">{"".join(pages)}</main></div>{ai_dialogs}"""
        f"""<script>{javascript}</script><script>{ai_javascript}</script>"""
        '<script id="linescope-ai-context" type="application/json">'
        f"{ai_context}</script>"
        f"""</body></html>"""
    )
