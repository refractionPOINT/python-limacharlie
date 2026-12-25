"""Shared CLI output helpers for LimaCharlie command modules."""

from __future__ import annotations

from typing import Any

import click

from ..errors import policy_warnings
from ..output import detect_output_format, format_output


def command_output(ctx: click.Context, data: Any) -> None:
    """Format and echo data according to the CLI's output settings.

    Respects the --quiet flag and the configured output format
    (json, yaml, table, etc.). Used by all command modules to
    produce consistent output.

    Args:
        ctx: Click context carrying obj.output_format and obj.quiet.
        data: The data structure to format and display.
    """
    fmt = ctx.obj.output_format or detect_output_format()
    if not ctx.obj.quiet:
        click.echo(format_output(data, fmt))


def note_warnings(ctx: click.Context, answer: Any) -> None:
    """Say on STDERR what a workflow policy that was accepted cannot do"""
    for warning in policy_warnings(answer):
        note(ctx, f"Warning: {warning['message']}")


def note(ctx: click.Context, text: str) -> None:
    """Narrate one line to STDERR, suppressed by --quiet.

    The counterpart to :func:`command_output`, and the reason it exists is the
    split: a command that makes several calls and prints each of them emits
    several documents where ``--output json`` promises one. Progress, warnings
    and the handle for a job that is still running belong beside the operator on
    stderr; the result belongs in the pipe.

    Args:
        ctx: Click context carrying obj.quiet.
        text: The line to narrate.
    """
    if not ctx.obj.quiet:
        click.echo(text, err=True)
