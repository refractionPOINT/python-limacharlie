from __future__ import annotations

"""Output formatting for LimaCharlie CLI v2.

Supports multiple output formats: json, yaml, toon, csv, table, jsonl.
Handles field selection, jmespath filtering, sorting, and auto-detection
of output mode based on whether stdout is a TTY.
"""

import csv
import io
import json
import re
import shutil
import sys
import unicodedata
from typing import Any

import yaml

from .json_compat import dumps as _json_dumps, dumps_pretty as _json_dumps_pretty

try:
    import jmespath
except ImportError:
    jmespath = None

try:
    from tabulate import tabulate
except ImportError:
    tabulate = None

try:
    import toon_format as _toon_format
except ImportError:
    _toon_format = None

# Raised wherever TOON output is requested without the 'toon' extra. uv before
# 0.12 resolves toon_format's pre-release only when toon-format is named as a
# direct requirement, so asking those versions for the extra is not enough;
# uv 0.12 and later need only the pip form.
_MISSING_TOON_MESSAGE = (
    "toon_format is required for --output toon. "
    "Install with: pip install 'limacharlie[toon]'\n"
    "On uv older than 0.12: uv tool install limacharlie --with 'toon-format>=0.9.0b1'"
)

# Module-level flags set by the CLI before any command runs.
_wide_mode: bool = False
_filter_expr: str | None = None
_fields: list[str] | None = None
_sort_by: str | None = None
_reverse: bool = False



def set_wide_mode(enabled: bool) -> None:
    """Enable or disable wide (no-truncation) mode for table output."""
    global _wide_mode
    _wide_mode = enabled


def set_filter_expr(expr: str | None) -> None:
    """Set a JMESPath filter expression applied to all output."""
    global _filter_expr
    _filter_expr = expr


def set_fields(fields: list[str] | None) -> None:
    """Set the list of fields to project, applied to all output."""
    global _fields
    _fields = fields


def set_sort_by(sort_by: str | None) -> None:
    """Set the field name to sort list output by, applied to all output."""
    global _sort_by
    _sort_by = sort_by


def set_reverse(reverse: bool) -> None:
    """Set whether sorted list output is reversed, applied to all output."""
    global _reverse
    _reverse = reverse


def detect_output_format() -> str:
    """Auto-detect the output format based on whether stdout is a TTY.

    Returns:
        'table' if stdout is a TTY, 'json' otherwise.
    """
    if sys.stdout.isatty():
        return "table"
    return "json"


def ensure_format_available(fmt: str | None) -> None:
    """Raise ImportError if fmt needs an optional dependency that is missing.

    Formats whose encoder ships in an extra can only fail once there is
    something to render, which is after the command has already done its work:
    a search would run to completion, bill the organization, and buffer every
    page before `--output toon` discovered it had no encoder. Calling this as
    the format is selected turns that into an up-front refusal.

    Only 'toon' is optional; every other format is satisfied by a default
    install, so any other value (including None) is a no-op.
    """
    if fmt == "toon" and _toon_format is None:
        raise ImportError(_MISSING_TOON_MESSAGE)


def format_output(
    data: Any,
    fmt: str | None = None,
    fields: list[str] | None = None,
    filter_expr: str | None = None,
    sort_by: str | None = None,
    reverse: bool = False,
) -> str:
    """Format data for output.

    Args:
        data: The data to format (dict, list, or primitive).
        fmt: Output format ('json', 'yaml', 'toon', 'csv', 'table', 'jsonl').
             None means auto-detect.
        fields: List of field names to include (for list-of-dicts data).
        filter_expr: JMESPath expression for filtering.
        sort_by: Field name to sort by.
        reverse: Reverse sort order.

    Returns:
        str: Formatted output string.
    """
    if fmt is None:
        fmt = detect_output_format()

    # Fall back to module-level projection state if none passed explicitly.
    # Mirrors the set_filter_expr/_filter_expr mechanism so the global
    # --filter/--fields/--sort-by/--reverse flags flow into every command's
    # output without each command needing to thread them through.
    if filter_expr is None:
        filter_expr = _filter_expr
    if fields is None:
        fields = _fields
    if sort_by is None:
        sort_by = _sort_by
    if not reverse:
        reverse = _reverse

    # Apply jmespath filter
    if filter_expr and data is not None:
        if jmespath is None:
            raise ImportError("jmespath is required for --filter. Install with: pip install jmespath")
        data = jmespath.search(filter_expr, data)

    # Apply field selection
    if fields and isinstance(data, list):
        data = [_select_fields(item, fields) for item in data if isinstance(item, dict)]
    elif fields and isinstance(data, dict):
        data = _select_fields(data, fields)

    # Apply sorting
    if sort_by and isinstance(data, list):
        try:
            data = sorted(data, key=lambda x: x.get(sort_by, "") if isinstance(x, dict) else x, reverse=reverse)
        except TypeError:
            pass

    if fmt == "json":
        return format_json(data)
    elif fmt == "yaml":
        return format_yaml(data)
    elif fmt == "toon":
        return format_toon(data)
    elif fmt == "csv":
        return format_csv(data)
    elif fmt == "table":
        return format_table(data)
    elif fmt == "jsonl":
        return format_jsonl(data)
    else:
        return format_json(data)


def format_json(data: Any) -> str:
    """Format data as pretty-printed JSON."""
    return _escape_json(_json_dumps_pretty(data))


class _YamlDumper(yaml.Dumper):
    """PyYAML escapes every control character except U+0085, which it takes for a line break
    and prints raw. A double-quoted string has an escape for it."""


def _represent_str(dumper: yaml.Dumper, data: str) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"' if "\x85" in data else None)


_YamlDumper.add_representer(str, _represent_str)


def format_yaml(data: Any) -> str:
    """Format data as YAML."""
    # Only the newline: PyYAML writes a string that ends in a no-break space without quotes.
    return yaml.dump(data, Dumper=_YamlDumper, default_flow_style=False, allow_unicode=True).rstrip("\n")


class _ReadingDumper(_YamlDumper):
    """Shows a text of several lines as lines. PyYAML quotes it all the same when it has a character to escape."""


def _invisible(text: str) -> bool:
    return not text.isascii() and any(unicodedata.category(c) == "Cf" for c in text)


def _escape_invisible(text: str) -> str:
    return "".join(f"\\U{ord(c):08X}" if unicodedata.category(c) == "Cf" else c for c in text)


def _represent_lines(dumper: yaml.Dumper, data: str) -> yaml.Node:
    if _invisible(data):
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"')
    if "\n" in data and "\x85" not in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return _represent_str(dumper, data)


_ReadingDumper.add_representer(str, _represent_lines)


def format_for_reading(data: Any) -> str:
    """Format nested data for a person: YAML in the order of the data, where nothing is cut or folded.

    Invisible characters are escaped: some turn the direction of the text around them, so that it reads as another one.
    """
    shown = yaml.dump(
        data, Dumper=_ReadingDumper, default_flow_style=False, allow_unicode=True, sort_keys=False, width=float("inf")
    ).rstrip("\n")
    if _invisible(shown):
        # Every text that has one is in double quotes, where YAML knows the escape.
        shown = _escape_invisible(shown)
    return shown


def format_line_for_reading(text: str) -> str:
    """Format a text for a person on one line, with its control and invisible characters escaped"""
    return _escape_invisible(escape_control_chars(text))


def format_toon(data: Any) -> str:
    """Format data as TOON (Token-Oriented Object Notation).

    TOON is a compact, LLM-friendly serialization format that combines
    YAML-style indentation with CSV-style tabular arrays for uniform data.
    Useful for feeding CLI output into LLM prompts with ~30-60% fewer
    tokens than equivalent JSON.

    See https://toonformat.dev for the spec.
    """
    if _toon_format is None:
        raise ImportError(_MISSING_TOON_MESSAGE)
    # NOT control-character escaped, and that is a documented limitation rather than an
    # oversight.  toon is a machine format reached only by an explicit `--output toon` (the
    # TTY default is `table`), and unlike json and yaml it has no escape mechanism of its own:
    # its structure is carried by newlines, so escaping the encoded document corrupts it and
    # escaping the values before encoding would silently change the data a consumer parses
    # back.  A caller who asks for toon and renders it in a terminal gets the sender's
    # characters.  Use json, yaml or the default table if that matters.
    return _toon_format.encode(data)


def format_csv(data: Any) -> str:
    """Format data as CSV with headers."""
    if not data:
        return ""

    if isinstance(data, dict):
        data = [data]

    if not isinstance(data, list):
        return escape_control_chars(str(data))

    # Collect all keys for headers
    all_keys = []
    for item in data:
        if isinstance(item, dict):
            for k in item.keys():
                if k not in all_keys:
                    all_keys.append(k)

    if not all_keys:
        return escape_control_chars(str(data))

    # The header row is data too -- see the column-name note in format_table. The map keeps
    # the ORIGINAL key for row lookup while the file gets the escaped name.
    safe_keys = {k: escape_control_chars(str(k)) for k in all_keys}
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=[safe_keys[k] for k in all_keys], extrasaction="ignore")
    writer.writeheader()
    for item in data:
        if isinstance(item, dict):
            writer.writerow({safe_keys.get(k, escape_control_chars(str(k))): _csv_value(v)
                             for k, v in item.items()})
    return output.getvalue().rstrip()


def format_table(data: Any) -> str:
    """Format data as a table using tabulate."""
    if data is None:
        return "No data"

    if isinstance(data, str):
        return escape_control_chars(data)

    if isinstance(data, dict):
        if _is_list_of_dicts(data):
            # Dict-of-dicts → flatten to list-of-dicts for columnar display.
            # The dict key is added as a "name" column when not already present.
            rows_data = []
            for k, v in data.items():
                row = dict(v)
                if "name" not in row:
                    row = {"name": k, **row}
                rows_data.append(row)
            data = rows_data
            # Fall through to list-of-dicts handling below
        else:
            # Single record - show as key/value pairs
            # Keys are escaped too: for a dict-of-fields the key column IS data (an
            # email header name, an event field name from an adapter-ingested body).
            rows = [[escape_control_chars(str(k)), _table_value(v)] for k, v in data.items()]
            if tabulate is not None:
                return tabulate(rows, headers=["Field", "Value"], tablefmt="simple")
            return "\n".join(f"{escape_control_chars(str(k))}: {v}" for k, v in rows)

    if isinstance(data, list):
        if not data:
            return "No results"

        if all(isinstance(item, dict) for item in data):
            # List of dicts - show as table
            all_keys = []
            for item in data:
                for k in item.keys():
                    if k not in all_keys:
                        all_keys.append(k)

            selected_keys, rows = _fit_columns(all_keys, data)
            dropped = len(all_keys) - len(selected_keys)

            # Column NAMES are data too. For a mailsec message they are our schema, but for a
            # `limacharlie search` row they are the keys of an adapter-ingested event body,
            # which the sender chose. Escaping only the cells would leave the header as the
            # one unescaped row on the screen.
            selected_keys = [escape_control_chars(str(k)) for k in selected_keys]
            if tabulate is not None:
                tbl = tabulate(rows, headers=selected_keys, tablefmt="simple")
            else:
                header = "  ".join(str(k) for k in selected_keys)
                lines = [header]
                for row in rows:
                    lines.append("  ".join(str(v) for v in row))
                tbl = "\n".join(lines)
            if dropped > 0:
                tbl += f"\n({dropped} more field{'s' if dropped != 1 else ''} hidden, use -W to show all or --output json for full data)"
            return tbl

        # List of primitives.  This is the sharpest of the table paths: `--filter
        # 'messages[].subject'` puts one attacker-chosen string on each line with no
        # column, no truncation and nothing between it and the terminal.
        return "\n".join(escape_control_chars(str(item)) for item in data)

    return escape_control_chars(str(data))


def format_jsonl(data: Any) -> str:
    """Format data as newline-delimited JSON."""
    if isinstance(data, list):
        return "\n".join(json_line(item) for item in data)
    return json_line(data)


def json_line(data: Any) -> str:
    """Encode one value, a list too, as one line of JSON for output."""
    return _escape_json(_json_dumps(data))


def _select_fields(item: Any, fields: list[str]) -> Any:
    """Select specific fields from a dict."""
    if not isinstance(item, dict):
        return item
    return {k: item[k] for k in fields if k in item}


def _csv_value(v: Any) -> Any:
    """Convert a value for CSV output.

    A CSV written to a terminal is read by a terminal, so the same control-character
    rule applies as for the table.  Dicts and lists go through JSON, which escapes
    them already.
    """
    if isinstance(v, (dict, list)):
        return _safe_json(v)
    if isinstance(v, str):
        return escape_control_chars(v)
    return v


def _max_value_width() -> int:
    """Return the max width for a table value based on terminal size."""
    try:
        cols = shutil.get_terminal_size().columns
    except Exception:
        cols = 80
    return max(40, cols - 20)


def _term_width() -> int:
    """Return the current terminal width."""
    try:
        return shutil.get_terminal_size().columns
    except Exception:
        return 80


def _fit_columns(
    keys: list[str],
    rows_raw: list[dict[str, Any]],
) -> tuple[list[str], list[list[str]]]:
    """Select and truncate columns to fit the terminal width.

    Returns (selected_keys, formatted_rows) where columns that
    would push the table past the terminal width are dropped,
    preferring to drop the sparsest (most-empty) columns first.
    """
    term = _term_width()
    num_rows = len(rows_raw)

    if _wide_mode or num_rows == 0:
        # No column dropping in wide mode.
        rows = []
        for item in rows_raw:
            rows.append([_table_value(item.get(k, "")) for k in keys])
        return keys, rows

    # Per-cell max: reasonable cap so one column can't eat all space.
    cell_max = max(20, min(60, term // 3))

    # Pre-compute cell strings and actual widths per column.
    col_cells: dict[str, list[str]] = {}
    col_width: dict[str, int] = {}
    col_fill: dict[str, int] = {}  # number of non-empty cells
    for k in keys:
        cells = [_table_value(item.get(k, ""), width=cell_max) for item in rows_raw]
        col_cells[k] = cells
        # Column display width: tabulate uses max(header + MIN_PADDING, content).
        max_cell = max((len(c) for c in cells), default=0)
        col_width[k] = max(len(k) + 2, max_cell)
        col_fill[k] = sum(1 for c in cells if c != "")

    # Greedily select columns that fit.  Sort candidates so the
    # sparsest columns are dropped first (lowest fill count last).
    # Among equal fill, keep original key order.
    priority = sorted(keys, key=lambda k: (-col_fill[k], keys.index(k)))

    selected: list[str] = []
    used = 0
    for k in priority:
        # 2-char separator between columns
        needed = col_width[k] + (2 if selected else 0)
        if used + needed <= term:
            selected.append(k)
            used += needed

    # Restore original key order for display.
    selected_set = set(selected)
    selected = [k for k in keys if k in selected_set]

    rows = []
    for i in range(num_rows):
        rows.append([col_cells[k][i] for k in selected])
    return selected, rows


def cuts_column(rows: list[dict[str, Any]], column: str) -> bool:
    """Whether a table of these rows leaves out a column, or cuts one of its values, at this terminal width.

    For a command that prints the whole values below the table then, such as
    IDs that the next command needs.
    """
    keys = list(dict.fromkeys(k for row in rows for k in row))
    if column not in keys:
        return False
    selected, cells = _fit_columns(keys, rows)
    if column not in selected:
        return True
    at = selected.index(column)
    return any(shown[at] != escape_control_chars(str(row.get(column, ""))) for shown, row in zip(cells, rows))


_CONTROL_CHARS = {
    c: "\\x{:02x}".format(c)
    for c in range(0x20)
    if c not in (0x09,)  # TAB is the one C0 character a table legitimately contains.
}
_CONTROL_CHARS[0x7F] = "\\x7f"  # DEL
# C1 (0x80-0x9F). These are what a terminal decodes as 8-bit CSI/OSC introducers, so
# stripping only ESC would leave the same capability behind in a different encoding.
_CONTROL_CHARS.update({c: "\\x{:02x}".format(c) for c in range(0x80, 0xA0)})

# Half of a surrogate pair, which "\ud800" in a JSON document is after parsing. It has no
# UTF-8 form, so printing one raw ends the command with an encoding error.
_CONTROL_CHARS.update({c: "\\u{:04x}".format(c) for c in range(0xD800, 0xE000)})

_CONTROL_TRANSLATION = str.maketrans(_CONTROL_CHARS)

_JSON_RAW_CONTROLS = re.compile("[\x7f-\x9f]")


def _escape_json(document: str) -> str:
    r"""Escape the control characters that an encoder left raw in a JSON document.

    ``json_compat`` escapes C0 but emits DEL and C1 verbatim. They occur only inside strings, so a
    ``\uXXXX`` escape is always valid there and parses back to the same data. A pattern,
    because ``str.translate`` is many times slower on text that is not all ASCII.
    """
    return _JSON_RAW_CONTROLS.sub(lambda m: "\\u{:04x}".format(ord(m[0])), document)


def escape_control_chars(s: str) -> str:
    r"""Render terminal control characters visibly instead of executing them.

    The CLI prints values it did not author.  ``limacharlie mailsec message list``
    renders email subjects, sender display names, attachment filenames and URLs --
    every one of them chosen by whoever sent the mail -- and ``limacharlie search``
    renders event fields the same way.  A terminal treats ESC-[ sequences in that
    text as commands, not data, which lets a sender repaint the screen, erase the
    lines above their row, or hide text behind a colour change.  Carriage return is
    enough on its own: a subject ending in ``\r`` plus a fabricated row overwrites
    the line the real values were on.

    JSON and YAML output escape these in their own syntax (``\u001b`` and ``\e``,
    see also ``_escape_json`` and ``_YamlDumper``), so this is what brings the table
    and CSV renderers up to the same standard rather than a new policy.

    Tab survives because a table legitimately contains one.  Newline does not: a
    single cell that spans lines breaks the row alignment that makes the table
    readable, which is the same reason it is worth neutralising.
    """
    if not isinstance(s, str):
        return s
    return s.translate(_CONTROL_TRANSLATION)


def _safe_json(v: Any) -> str:
    r"""JSON-encode a value for a TERMINAL cell.

    ``_json_dumps`` is not sufficient on its own.  JSON escapes C0 as ``\uXXXX``,
    but ``json_compat`` keeps other text as it is, **C1** (U+0080-U+009F)
    included, and a terminal decodes 0x9B as an 8-bit CSI introducer.  That is the
    same capability ``escape_control_chars`` covers C1 for in the first place, so
    a dict or list cell that skipped this step would be the documented bypass of
    the documented fix.

    JSON's own ``\uXXXX`` escapes are plain ASCII and pass through untouched.
    """
    return escape_control_chars(_json_dumps(v))


def _truncate(s: str, width: int) -> str:
    """Truncate a string to *width* characters, adding '...' if needed."""
    if len(s) <= width:
        return s
    return s[:width - 3] + "..."


def _table_value(v: Any, width: int | None = None) -> str:
    """Convert a value for table display.

    Args:
        v: The value to convert.
        width: Max character width for this cell.  When None, falls back
               to the terminal-based default from _max_value_width().
    """
    if _wide_mode:
        if isinstance(v, dict):
            return _safe_json(v)
        if isinstance(v, list):
            return escape_control_chars(", ".join(str(x) for x in v))
        if v is None:
            return ""
        return escape_control_chars(str(v))
    if width is None:
        width = _max_value_width()
    if isinstance(v, dict):
        s = _safe_json(v)
        if len(s) <= width:
            return s
        return f"{{{len(v)} keys}}"
    if isinstance(v, list):
        if len(v) <= 3:
            s = escape_control_chars(", ".join(str(x) for x in v))
            if len(s) <= width:
                return s
        return f"[{len(v)} items]"
    if v is None:
        return ""
    return _truncate(escape_control_chars(str(v)), width)


def _is_list_of_dicts(data: Any) -> bool:
    """Check if data is a dict-of-dicts that should render as a table.

    Returns True when all values are dicts (e.g. payloads keyed by name),
    so we can flatten them into rows instead of showing key/JSON pairs.
    Requires more than one entry to avoid treating single-record responses
    as tables.
    """
    if not isinstance(data, dict) or len(data) <= 1:
        return False
    return all(isinstance(v, dict) for v in data.values())


def print_output(data: Any, fmt: str | None = None, fields: list[str] | None = None, filter_expr: str | None = None,
                 sort_by: str | None = None, reverse: bool = False, file: Any = None) -> None:
    """Format and print data to stdout (or specified file).

    Convenience function that calls format_output and prints the result.
    """
    result = format_output(
        data,
        fmt=fmt,
        fields=fields,
        filter_expr=filter_expr,
        sort_by=sort_by,
        reverse=reverse,
    )
    print(result, file=file or sys.stdout)
