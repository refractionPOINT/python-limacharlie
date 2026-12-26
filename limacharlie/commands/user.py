"""User commands for LimaCharlie CLI v2.

Commands for listing, inviting, and removing organization users.
"""

from __future__ import annotations

import shlex
from http.client import HTTPException
from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..sdk.organization import Organization
from ..errors import AuthenticationError, LimaCharlieError, PermissionDeniedError, ValidationError
from ..sdk.users import ROLES, Users, is_email_address
from ..output import format_output, detect_output_format
from ..discovery import register_explain


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _output(ctx: click.Context, data: Any) -> None:
    fmt = ctx.obj.output_format or detect_output_format()
    if not ctx.obj.quiet:
        click.echo(format_output(data, fmt))


def _get_org(ctx: click.Context) -> Organization:
    client = Client(oid=ctx.obj.oid, environment=ctx.obj.environment, print_debug_fn=ctx.obj.debug_fn, debug_full_response=ctx.obj.debug_full, debug_curl=ctx.obj.debug_curl, debug_verbose=ctx.obj.debug_verbose)
    return Organization(client)


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------

@click.group("user")
def group() -> None:
    """Manage organization users.

    Invite, list, and remove users who have access to the organization.
    """


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

_EXPLAIN_PERM_LIST = """\
List all user permissions in the organization.  Returns a mapping of
user emails to their granted permissions.

Example:
  limacharlie user permissions list
"""
register_explain("user.permissions.list", _EXPLAIN_PERM_LIST)


@group.command("list")
@pass_context
def list_users(ctx) -> None:
    org = _get_org(ctx)
    users = Users(org)
    data = users.list()
    _output(ctx, data)


# ---------------------------------------------------------------------------
# invite
# ---------------------------------------------------------------------------

_EXPLAIN_INVITE = """\
Invite one or more people to the organization by email.  For each email:

  1. A LimaCharlie account is created if the person has none, and they
     are emailed a link to set their password.  This needs user
     credentials ('limacharlie auth login' or a user API key).  Nothing is
     created or sent if the account exists or if the email domain
     enforces SSO.
  2. The email is added to the organization with the given role.

The role is applied only when the person is newly added.  For someone
already in the organization it is ignored; change it with
'limacharlie user permissions set-role'.

Each email is reported with an outcome:
  added           - now a member (the role granted is shown)
  already_member  - was already a member, nothing changed
  invite_sent     - no account could be created, so the person was
                    emailed a request to sign up.  The note says why
                    (SSO domain, or credentials that cannot create
                    accounts).  Run the invite again after they signed in.

An email whose organization add fails is reported on stderr, the
other emails are still processed, and the exit code is 1.  The
exception is a refusal (401/403: you may not add users, or no
organization is selected): the run
stops there, since the same refusal would hit every email and each
would still get an account created first.

Roles: Owner, Administrator, Operator, Viewer, Basic (default Basic).
Use 'limacharlie user permissions' commands to manage fine-grained
permissions afterwards.

Examples:
  limacharlie user invite --email user@example.com
  limacharlie user invite --email a@example.com,b@example.com --role Operator
  limacharlie user invite --file emails.txt --role Viewer
"""
register_explain("user.invite", _EXPLAIN_INVITE)


def parse_emails(emails: tuple[str, ...], file_path: str | None) -> list[str]:
    """Collect the emails from ``--email`` values (comma-separated) and ``--file`` (one per line).

    Blank lines and lines starting with ``#`` in the file are ignored, and
    duplicates (case-insensitive) are dropped, keeping the first.

    Raises:
        click.UsageError: If there is no email, or an entry is not an email.
    """
    found: list[str] = []
    for value in emails:
        found.extend(part.strip() for part in value.split(","))
    if file_path:
        try:
            with open(file_path, encoding="utf-8-sig") as f:
                lines = f.read().splitlines()
        except OSError as e:
            raise click.UsageError(f"Cannot read --file {file_path}: {e.strerror or e}")
        except UnicodeDecodeError:
            raise click.UsageError(f"Cannot read --file {file_path}: it is not UTF-8 text.")
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#"):
                found.append(line)
    found = [e for e in found if e]
    if not found:
        raise click.UsageError("Provide at least one email with --email or --file.")
    bad = [e for e in found if not is_email_address(e)]
    if bad:
        raise click.UsageError(f"Not an email address: {', '.join(bad)}")
    seen: set[str] = set()
    unique: list[str] = []
    for e in found:
        if e.lower() not in seen:
            seen.add(e.lower())
            unique.append(e)
    return unique


@group.command()
@click.option("--email", "emails", multiple=True,
              help="Email address to invite; several can be comma-separated or the option repeated.")
@click.option("--file", "file_path", type=click.Path(dir_okay=False),
              help="File with one email address per line.")
@click.option("--role", type=click.Choice(ROLES, case_sensitive=False),
              help="Role to grant to newly added users (default Basic).")
@pass_context
def invite(ctx, emails, file_path, role) -> None:
    targets = parse_emails(emails, file_path)
    role = next((r for r in ROLES if r.lower() == role.lower()), None) if role else None
    org = _get_org(ctx)
    users = Users(org)
    results: list[dict[str, Any]] = []
    failed = 0
    for i, email in enumerate(targets):
        try:
            results.append(users.invite(email, role=role))
        except (LimaCharlieError, OSError, HTTPException) as e:
            failed += 1
            created = " An account was created for it and its set-password email sent." if getattr(e, "account_created", False) else ""
            click.echo(f"Error: could not invite '{email}': {e}{created}", err=True)
            if isinstance(e, ValidationError) or (
                isinstance(e, (AuthenticationError, PermissionDeniedError)) and e.status_code in (401, 403)
            ):
                # The same refusal would hit every other email, and each one
                # would still get an account created first.
                rest = targets[i + 1:]
                if rest:
                    click.echo(
                        f"Stopping: these were not processed, nothing was created for them: {', '.join(rest)}",
                        err=True,
                    )
                break
    _output(ctx, results)
    if failed:
        ctx.exit(1)


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------

_EXPLAIN_PERM_REMOVE = """\
Revoke a specific permission from a user.  The permission is removed
immediately.  If the user does not have the specified permission, the
operation succeeds silently.

Example:
  limacharlie user permissions remove --email user@example.com --permission dr.set
"""
register_explain("user.permissions.remove", _EXPLAIN_PERM_REMOVE)


@group.command()
@click.option("--email", required=True, help="Email address of the user to remove.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm removal (required).")
@pass_context
def remove(ctx, email, confirm) -> None:
    if not confirm:
        click.echo(
            "Error: Destructive operation requires --confirm flag.\n"
            "Suggestion: Re-run with --confirm to remove the user.",
            err=True,
        )
        ctx.exit(4)
        return

    org = _get_org(ctx)
    users = Users(org)
    data = users.remove(email)
    if not ctx.obj.quiet:
        click.echo(f"User '{email}' removed.")
    _output(ctx, data)


# ---------------------------------------------------------------------------
# permissions subgroup
# ---------------------------------------------------------------------------

@group.group("permissions")
def permissions() -> None:
    """Manage user permissions.

    Grant, revoke, and list fine-grained permissions for organization
    users.  Use 'set-role' to replace a user's permissions with those of
    a predefined role.  No role includes the opt-in permissions (such as
    'workflow.*'): grant those with 'add'.
    """


# ---------------------------------------------------------------------------
# permissions list
# ---------------------------------------------------------------------------

@permissions.command("list")
@pass_context
def perm_list(ctx) -> None:
    org = _get_org(ctx)
    users = Users(org)
    data = users.list_permissions()
    _output(ctx, data)


# ---------------------------------------------------------------------------
# permissions add
# ---------------------------------------------------------------------------

_EXPLAIN_PERM_ADD = """\
Grant one or more permissions to a user, on top of the ones they have.
Separate several with commas or repeat --permission.  They are granted one
by one: if one fails, the ones before it stay granted and stderr says which
were granted and which were not.  Granting a permission that the user
already has changes nothing.

Opt-in permissions, such as workflow.*, are in no role.  This command is
the way to grant them.

Permissions use the category.action convention.  Common permission strings:

  org.get, org.conf.get, org.conf.set, org.del
  sensor.list, sensor.get, sensor.task, sensor.del, sensor.tag
  dr.list, dr.set, dr.del
  dr.list.managed, dr.set.managed, dr.del.managed
  fp.list, fp.set, fp.del
  output.list, output.set, output.del
  ikey.list, ikey.set, ikey.del
  apikey.ctrl, user.ctrl, billing.ctrl
  audit.get, hive.get, hive.set, hive.del

Examples:
  limacharlie user permissions add --email user@example.com --permission dr.set
  limacharlie user permissions add --email user@example.com --permission workflow.get,workflow.set,workflow.exec
"""
register_explain("user.permissions.add", _EXPLAIN_PERM_ADD)


@permissions.command()
@click.option("--email", required=True, help="Email address of the user.")
@click.option("--permission", "values", required=True, multiple=True,
              help="Permission to grant (e.g. 'dr.set'); several can be comma-separated or the option repeated.")
@pass_context
def add(ctx, email, values) -> None:
    # dict.fromkeys drops duplicates and keeps the order.
    perms = list(dict.fromkeys(p.strip() for value in values for p in value.split(",") if p.strip()))
    if not perms:
        raise click.UsageError("Provide at least one permission with --permission.")
    org = _get_org(ctx)
    users = Users(org)
    data: Any = None
    for i, permission in enumerate(perms):
        try:
            data = users.add_permission(email, permission)
        except (LimaCharlieError, OSError, HTTPException):
            if len(perms) > 1:
                click.echo(f"Failed on '{permission}' for '{email}'.", err=True)
                click.echo(f"Granted: {', '.join(perms[:i]) or 'none'}", err=True)
                if perms[i + 1:]:
                    click.echo(f"Not tried: {', '.join(perms[i + 1:])}", err=True)
            raise
        if not ctx.obj.quiet:
            click.echo(f"Permission '{permission}' granted to '{email}'.")
    _output(ctx, data)


# ---------------------------------------------------------------------------
# permissions remove
# ---------------------------------------------------------------------------

@permissions.command("remove")
@click.option("--email", required=True, help="Email address of the user.")
@click.option("--permission", required=True, help="Permission string to revoke (e.g. 'dr.set').")
@pass_context
def perm_remove(ctx, email, permission) -> None:
    org = _get_org(ctx)
    users = Users(org)
    data = users.remove_permission(email, permission)
    if not ctx.obj.quiet:
        click.echo(f"Permission '{permission}' revoked from '{email}'.")
    _output(ctx, data)


# ---------------------------------------------------------------------------
# permissions set-role
# ---------------------------------------------------------------------------

_EXPLAIN_PERM_SET_ROLE = """\
Set a predefined role for a user.  This REPLACES all the permissions that
were granted to the user directly with those of the role.  Permissions that
the user has through a group are not touched.

No role, not even Owner, includes the opt-in permissions, such as
workflow.*.  Setting a role removes them, also when the user already has
that role.  Grant them (again) afterwards with
'limacharlie user permissions add'.

The permissions that the user lost are named in a warning on stderr.  The
exit code and stdout are the same with and without a warning.

Valid roles (most to least privileged):
  - Owner: The default permissions of an organization's owner, including
    apikey.ctrl and billing.ctrl
  - Administrator: Most of Owner, without apikey.ctrl and billing.ctrl
  - Operator: Operational access, no user/billing/apikey control
  - Viewer: Read-only access
  - Basic: Minimal access (org.get, sensor.list)

Examples:
  limacharlie user permissions set-role --email user@example.com --role Operator
  limacharlie user permissions add --email user@example.com --permission workflow.get,workflow.exec
"""
register_explain("user.permissions.set-role", _EXPLAIN_PERM_SET_ROLE)


def _direct_permissions(users: Users, email: str) -> set[str] | None:
    """Return the permissions granted directly to a user, or None if they could not be read."""
    try:
        listed = users.list_permissions() or {}
    except (LimaCharlieError, OSError, HTTPException):
        return None
    if not isinstance(listed, dict):
        return None
    wanted = email.strip().lower()
    return {p for member, perms in listed.items() if member.lower() == wanted for p in perms or []}


def _warn_unknown_result(email: str, before: set[str]) -> None:
    click.echo(
        f"Warning: it is not known which permissions '{email}' has now. "
        f"Before this command: {', '.join(sorted(before))}",
        err=True,
    )


@permissions.command("set-role")
@click.option("--email", required=True, help="Email address of the user.")
@click.option(
    "--role", required=True,
    type=click.Choice(["Owner", "Administrator", "Operator", "Viewer", "Basic"], case_sensitive=False),
    help="Predefined role to assign. Replaces all current permissions, including opt-in ones that no role has.",
)
@pass_context
def set_role(ctx, email, role) -> None:
    org = _get_org(ctx)
    users = Users(org)
    # The API tells what a role contains only in its answer to the change, so
    # the permissions are read before it and compared after it.
    before = _direct_permissions(users, email)
    try:
        data = users.set_role(email, role)
    except BaseException as e:
        # A 4xx is a refusal: nothing changed.  After anything else the role
        # may be set, and nothing but this read still knows the old list.
        refused = isinstance(e, LimaCharlieError) and 400 <= (e.status_code or 0) < 500
        if before and not refused:
            _warn_unknown_result(email, before)
        raise
    # On stderr and before the output, so it is shown even if stdout is closed.
    after = data.get("permissions") if isinstance(data, dict) else None
    if before is None:
        click.echo(
            f"Warning: the permissions '{email}' had before could not be read, so the ones "
            "lost with this change cannot be named. No role includes opt-in permissions such as workflow.*.",
            err=True,
        )
    elif not isinstance(after, list):
        if before:
            _warn_unknown_result(email, before)
    else:
        lost = sorted(before - set(after))
        if lost:
            click.echo(
                f"Warning: '{email}' lost {len(lost)} permission{'s' if len(lost) > 1 else ''} "
                f"that the role {role} does not include: {', '.join(lost)}\n"
                f"To grant them again: limacharlie user permissions add --email {shlex.quote(email)} "
                f"--permission {','.join(lost)}",
                err=True,
            )
    if not ctx.obj.quiet:
        click.echo(f"Role '{role}' set for '{email}'.")
    _output(ctx, data)
