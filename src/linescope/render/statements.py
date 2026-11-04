"""LineScope.

Author: Mavs
Description: Resolve report excerpts to complete logical source statements.

"""

from dataclasses import dataclass
from io import StringIO
import tokenize

from linescope.model import SourceLocation, SourceUnit


@dataclass(frozen=True)
class _Statement:
    """Describe a source excerpt and its inclusive physical line range.

    Attributes
    ----------
    unit : [SourceUnit]
        Immutable snapshot containing the excerpt.

    start : int
        One-based line that opens the statement and anchors navigation.

    end : int
        One-based last line of the statement.

    text : str
        Captured code with original indentation and internal line breaks.

    line_range : str
        Display label for the inclusive range.

    display_text : str
        Excerpt aligned to its opening line for display in a summary.

    """

    unit: SourceUnit
    start: int
    end: int
    text: str

    @property
    def line_range(self) -> str:
        """Format the inclusive line range for a location label.

        Use a single line number when the excerpt has no continuations.

        Returns
        -------
        str
            One-based line number or hyphenated line range.

        """
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"

    @property
    def display_text(self) -> str:
        """Remove the opening line's outer indentation from multiline excerpts.

        Retain indentation within the statement and keep lines that have less
        indentation than its opening line as captured.

        Returns
        -------
        str
            Excerpt aligned to the start of the source column.

        """
        if self.start == self.end:
            return self.text
        first = self.text.partition("\n")[0]
        indent = first[: len(first) - len(first.lstrip(" \t"))]
        return "\n".join(line.removeprefix(indent) for line in self.text.split("\n"))


def _statement_spans(source: SourceUnit, lines: list[str]) -> dict[int, _Statement]:
    """Index physical lines that belong to a multiline logical statement.

    Python's tokenizer distinguishes a statement's terminating newline from
    continuations, including compound headers and multiline literals. Retain
    completed spans when a snapshot ends with incomplete or invalid syntax.

    Parameters
    ----------
    source : [SourceUnit]
        Captured source, potentially including notebook syntax.

    lines : list[str]
        Physical lines used by the source view and its anchors.

    Returns
    -------
    dict[int, _Statement]
        One-based continuation and opening lines mapped to shared excerpts.

    """
    spans = {}
    start = None
    stream = StringIO(source.source, newline=None)
    text = stream.getvalue()
    if len(lines) != text.count("\n") + int(bool(text) and not text.endswith("\n")):
        # The source view also splits on characters Python treats as inline.
        return spans

    ignored = {tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.COMMENT}
    try:
        for token in tokenize.generate_tokens(stream.readline):
            if token.type == tokenize.NEWLINE:
                end = token.start[0]
                if start is not None and start < end <= len(lines):
                    statement = _Statement(source, start, end, "\n".join(lines[start - 1 : end]))
                    spans.update(dict.fromkeys(range(start, end + 1), statement))
                start = None
            elif start is None and token.type not in ignored:
                start = token.start[0]
    except (SyntaxError, tokenize.TokenError):
        pass  # Unrecognized or incomplete source still has physical line excerpts.
    return spans


class _Statements:
    """Look up statement excerpts from the snapshots used by one report.

    Attributes
    ----------
    _sources : dict[str, [SourceUnit]]
        Available snapshots keyed by opaque source identifier.

    _indices : dict[str, tuple[list[str], dict[int, _Statement]]]
        Physical lines and multiline spans cached only for the current report.

    """

    def __init__(self, sources: dict[str, SourceUnit]):
        """Initialize a lazily populated index for captured source.

        Parameters
        ----------
        sources : dict[str, [SourceUnit]]
            Snapshots that own the requested measurement locations.

        """
        self._sources = sources
        self._indices: dict[str, tuple[list[str], dict[int, _Statement]]] = {}

    def get(self, location: SourceLocation | None) -> _Statement | None:
        """Find the logical statement containing a captured line.

        Fall back to the physical line when no completed multiline statement
        contains it.

        Parameters
        ----------
        location : [SourceLocation] | None
            Measured physical line, or None when no location was recorded.

        Returns
        -------
        _Statement | None
            The source excerpt, if the snapshot and requested line exist.

        """
        if location is None or (unit := self._sources.get(location.source_id)) is None:
            return None
        if unit.id not in self._indices:
            lines = unit.source.splitlines()
            self._indices[unit.id] = lines, _statement_spans(unit, lines)
        lines, spans = self._indices[unit.id]
        number = location.line
        if not 0 < number <= len(lines):
            return None
        return spans.get(number) or _Statement(unit, number, number, lines[number - 1])
