"""Pricing commands for LimaCharlie CLI v2.

Commands for reading LimaCharlie prices and estimating monthly cost through
the Pricing API. The public view needs no credentials.
"""

from __future__ import annotations

import math
from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..config import resolve_credentials
from ..sdk.pricing import Pricing
from .. import output as _out
from ..output import format_output, detect_output_format, escape_control_chars
from ..discovery import register_explain


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client_kwargs(ctx: click.Context) -> dict[str, Any]:
    return dict(
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )


def _has_user_credentials(ctx: click.Context) -> bool:
    """True when user credentials (a login or a user API key) are configured.

    An organization API key is not a user token, so it does not count: the
    API would answer it with list prices anyway.
    """
    creds = resolve_credentials(oid=ctx.obj.oid, environment=ctx.obj.environment)
    return bool(creds.get("oauth") or (creds.get("api_key") and creds.get("uid")))


def _pricing(ctx: click.Context, mode: str) -> Pricing:
    if mode == "public":
        return Pricing.anonymous(**_client_kwargs(ctx))
    return Pricing(Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    ))


def _mode(ctx: click.Context, org: bool, public: bool) -> str:
    """Pick the audience: --org, --public, else the user's own prices when
    credentials exist and the public list prices when none are configured."""
    if org and public:
        raise click.UsageError("--org and --public cannot be used together.")
    if org:
        return "org"
    if public:
        return "public"
    return "user" if _has_user_credentials(ctx) else "public"


def _table(rows: list[dict[str, Any]]) -> str:
    """Render rows as a table that keeps every column.

    The generic table drops columns that do not fit the terminal; here the
    price columns are the point, so none may go. ``--output json`` has the
    rest of the data.
    """
    previous = _out._wide_mode
    _out.set_wide_mode(True)
    try:
        return format_output(rows, "table")
    finally:
        _out.set_wide_mode(previous)


def _money(value: Any) -> str:
    return f"${value}" if value not in (None, "") else ""


def _free_text(free: dict[str, Any] | None) -> str:
    if not free:
        return ""
    qty = free.get("quantity")
    unit = free.get("unit", "")
    text = f"first {qty} {unit}" if free.get("mode") == "included" else f"up to {qty} {unit}"
    for limit in free.get("limits") or []:
        text += f" + {limit.get('quantity')} {limit.get('unit', '')}"
    if free.get("free_tier_only"):
        text += " (free tier only)"
    return text.strip()


def _context_line(data: dict[str, Any]) -> str:
    ctx_ = data.get("context") or {}
    parts = [f"{ctx_.get('kind', '?')} prices", f"region {ctx_.get('region', '?')}", data.get("currency", "USD")]
    if ctx_.get("oid"):
        parts.insert(1, f"org {ctx_['oid']}")
    program = ctx_.get("program")
    if program:
        parts.append(f"Builder Program {program.get('tier', '')}".strip())
    if ctx_.get("custom_pricing"):
        parts.append("custom pricing")
    return escape_control_chars(" | ".join(str(p) for p in parts))


def _product_rows(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for p in products:
        notes = sorted({c.get("note") for c in p.get("components") or [] if c.get("note")})
        row = {
            "product": p.get("key", ""),
            "unit": p.get("unit", ""),
            "price": _money(p.get("price")),
            "list price": _money(p.get("list_price")),
            "free allowance": _free_text(p.get("free")),
        }
        if notes:
            row["note"] = ", ".join(notes)
        rows.append(row)
    return rows


def _render_show(data: dict[str, Any]) -> str:
    out = [_context_line(data), "", _table(_product_rows(data.get("products") or []))]
    discounts = data.get("discounts") or []
    if discounts:
        out += ["", "Active discounts (not applied to the prices above):"]
        for d in discounts:
            size = f"{d['percent_off']}% off" if d.get("percent_off") else f"${d.get('amount_off')} off"
            out.append(escape_control_chars(f"  {d.get('name', '')}: {size}, {d.get('duration', '')}"))
    out += ["", "Use --output json for components, notes, Builder Program tiers and billing notes."]
    return "\n".join(out)


def _render_estimate(data: dict[str, Any]) -> str:
    rows = [
        {
            "product": line.get("product_key", ""),
            "quantity": line.get("quantity", ""),
            "unit": line.get("unit", ""),
            "unit price": _money(line.get("unit_price")),
            "amount": _money(line.get("amount")),
            "free applied": "yes" if line.get("free_applied") else "",
            "note": line.get("note", ""),
        }
        for line in data.get("lines") or []
    ]
    out = [_context_line(data), "", _table(rows), ""]
    out.append(f"Subtotal: {_money(data.get('subtotal'))}")
    for d in data.get("discounts") or []:
        out.append(escape_control_chars(f"Discount ({d.get('name', '')}): {d.get('amount', '')}"))
    out.append(f"Total per month: {_money(data.get('total'))}")
    if data.get("monthly_minimum"):
        out.append(f"Monthly minimum: {_money(data['monthly_minimum'])}")
    if data.get("disclaimer"):
        out += ["", escape_control_chars(str(data["disclaimer"]))]
    return "\n".join(out)


def _output(ctx: click.Context, data: Any, table_renderer: Any = None) -> None:
    if ctx.obj.quiet:
        return
    fmt = ctx.obj.output_format or detect_output_format()
    if fmt == "table" and table_renderer is not None and isinstance(data, dict):
        click.echo(table_renderer(data))
    else:
        click.echo(format_output(data, fmt))


def _parse_quantities(values: tuple[str, ...]) -> dict[str, int | float]:
    if not values:
        raise click.UsageError("At least one --quantity KEY=NUMBER is required (for example --quantity edr=500).")
    result: dict[str, int | float] = {}
    for item in values:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise click.UsageError(f"Invalid --quantity {item!r}: expected KEY=NUMBER, for example edr=500.")
        if key in result:
            raise click.UsageError(f"--quantity {key} given more than once.")
        try:
            number: int | float = int(raw)
        except ValueError:
            try:
                number = float(raw)
            except ValueError:
                raise click.UsageError(f"Invalid --quantity {item!r}: {raw!r} is not a number.")
        if isinstance(number, float) and not math.isfinite(number):
            raise click.UsageError(f"Invalid --quantity {item!r}: the number must be finite.")
        if number < 0:
            raise click.UsageError(f"Invalid --quantity {item!r}: the number cannot be negative.")
        result[key] = number
    return result


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------

@click.group("pricing")
def group() -> None:
    """View LimaCharlie prices and estimate monthly cost.

    Reads the Pricing API: public list prices (no credentials needed), the
    prices that apply to you, or the prices an organization pays.
    """


_AUDIENCE = """\

Audience: --public sends no credentials and shows list prices.  --org shows
what the selected organization pays today (needs org.get and billing.ctrl).
With neither, the prices that apply to you (your Builder Program tier or
custom plan) are shown when user credentials are configured (a login or a
user API key), and list prices when they are not.  An organization API key
is not a user token, so it gets list prices."""


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------

_EXPLAIN_SHOW = """\
Show LimaCharlie prices: one row per product with its unit, price, public
list price and free allowance.  The prices come from the billing system, so
they are never out of date.  Use --output json for the full response
(components, notes, Builder Program tiers, discounts, billing notes).
""" + _AUDIENCE + """

Examples:
  limacharlie pricing show --public
  limacharlie pricing show --region europe
  limacharlie --oid <OID> pricing show --org
"""
register_explain("pricing.show", _EXPLAIN_SHOW)


@group.command()
@click.option("--region", default=None, help="Datacenter region: usa (default), europe, canada, india, uk or australia. Not used with --org.")
@click.option("--org", "org", is_flag=True, default=False, help="Show the prices the selected organization pays (needs org.get and billing.ctrl).")
@click.option("--public", "public", is_flag=True, default=False, help="Show public list prices; sends no credentials.")
@pass_context
def show(ctx, region, org, public) -> None:
    mode = _mode(ctx, org, public)
    if mode == "org" and region:
        raise click.UsageError("--region does not apply to --org: the organization's own region is used.")
    pricing = _pricing(ctx, mode)
    if mode == "org":
        data = pricing.get_org()
    elif mode == "user":
        data = pricing.get_user(region)
    else:
        data = pricing.get_public(region)
    _output(ctx, data, _render_show)


# ---------------------------------------------------------------------------
# estimate
# ---------------------------------------------------------------------------

_EXPLAIN_ESTIMATE = """\
Estimate the monthly cost of a deployment.  Give --quantity KEY=NUMBER once
per product; keys are the product keys shown by 'pricing show' (edr,
telemetry, email_security, ...).  Free allowances follow their rules and
organization estimates apply active discounts.  The estimate covers one
month and excludes taxes.
""" + _AUDIENCE + """

Examples:
  limacharlie pricing estimate --quantity edr=500 --quantity telemetry=200
  limacharlie pricing estimate --public --region europe --quantity edr=50
  limacharlie --oid <OID> pricing estimate --org --quantity edr=500
"""
register_explain("pricing.estimate", _EXPLAIN_ESTIMATE)


@group.command()
@click.option("--quantity", "quantities", multiple=True, metavar="KEY=NUMBER", help="Monthly quantity of a product, such as edr=500 or telemetry=200 (repeatable).")
@click.option("--region", default=None, help="Datacenter region: usa (default), europe, canada, india, uk or australia.")
@click.option("--org", "org", is_flag=True, default=False, help="Estimate at the selected organization's prices (needs org.get and billing.ctrl).")
@click.option("--public", "public", is_flag=True, default=False, help="Estimate at public list prices; sends no credentials.")
@pass_context
def estimate(ctx, quantities, region, org, public) -> None:
    parsed = _parse_quantities(quantities)
    mode = _mode(ctx, org, public)
    pricing = _pricing(ctx, mode)
    if mode == "org":
        data = pricing.estimate_org(parsed, region)
    elif mode == "user":
        data = pricing.estimate_user(parsed, region)
    else:
        data = pricing.estimate_public(parsed, region)
    _output(ctx, data, _render_estimate)
