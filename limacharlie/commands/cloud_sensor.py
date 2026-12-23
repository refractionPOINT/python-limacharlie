"""Cloud sensor commands for LimaCharlie CLI v2."""

from __future__ import annotations

import click

from ._hive_shortcut import PAGING_HELP, make_hive_group
from ._adapter_types import add_list_types, add_schema, add_sensors
from ._output_helpers import command_output
from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..sdk.hive import Hive
from ..sdk.organization import Organization

group = make_hive_group("cloud-adapter", "cloud_sensor", "cloud adapter")
add_list_types(group, "cloud-adapter.list-types", "cloud_sensor")
add_schema(group, "cloud-adapter.schema", "cloud_sensor")
add_sensors(group, "cloud-adapter.sensors", "cloud_sensor")


def _hive(ctx: click.Context) -> Hive:
    client = Client(
        oid=ctx.obj.oid, environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn, debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl, debug_verbose=ctx.obj.debug_verbose,
    )
    return Hive(Organization(client), "cloud_sensor")


@group.command("lease")
@click.option("--key", required=True, help="Adapter record key.")
@pass_context
def lease(ctx, key) -> None:
    """Show whether a host runs a cloud adapter now, and since when.

    Example:
        limacharlie cloud-adapter lease --key my-webhook
    """
    command_output(ctx, _hive(ctx).get_lease(key))


@group.command("restart")
@click.option("--key", required=True, help="Adapter record key.")
@pass_context
def restart(ctx, key) -> None:
    """Restart a cloud adapter without disabling it.

    Example:
        limacharlie cloud-adapter restart --key my-webhook
    """
    command_output(ctx, _hive(ctx).restart(key))


register_explain("cloud-adapter.lease", """\
Show who runs a cloud adapter now.  is_held says whether a host runs it,
held_since since when.  holder is an opaque name, a new one at every start
of the adapter, so a change of holder means that it started again.

Needs the permission cloudsensor.get.mtd.

Example:
  limacharlie cloud-adapter lease --key my-webhook
""")

register_explain("cloud-adapter.restart", """\
Restart a cloud adapter: the host that runs it lets go of it, and a host
takes it again.  The adapter stays enabled and its configuration does not
change.  A few events may arrive twice.  Cloud adapters only: an external
adapter runs on your own machine.

The answer says that the restart was asked for.  It is done once
'cloud-adapter lease' shows is_held with another holder than holder_before,
usually within a minute.

It is refused for an adapter that is disabled, that has just started, or
that runs once and ends.  A refusal leaves the adapter alone.  When no clear
answer comes, do not send it again: look at the lease.

Needs the permissions cloudsensor.get.mtd and cloudsensor.set.mtd.

Example:
  limacharlie cloud-adapter restart --key my-webhook
""")

# Override the generic hive explains with cloud adapter documentation.

register_explain("cloud-adapter.list", """\
List all cloud adapter configurations.  Cloud adapters run in
LimaCharlie's infrastructure (as opposed to external adapters which
run on-prem).  They ingest data from cloud services like webhooks,
S3 buckets, GCS, PubSub, and SaaS APIs.
""" + "\n" + PAGING_HELP)

register_explain("cloud-adapter.get", """\
Get a specific cloud adapter configuration by key.  Returns the full
record including sensor_type, connection settings, and metadata.
""")

register_explain("cloud-adapter.set", """\
Create or update a cloud adapter configuration.  Cloud adapters run
in LimaCharlie infrastructure and pull data from cloud services.

Webhook adapter example:

  sensor_type: webhook
  webhook:
    client_options:
      hostname: my-webhook
      identity:
        installation_key: <your-installation-key>
        oid: <your-oid>
      platform: json
      sensor_seed_key: my-webhook
    secret: my-webhook-secret

S3 adapter example:

  sensor_type: s3
  s3:
    client_options:
      hostname: s3-logs
      identity:
        installation_key: <your-installation-key>
        oid: <your-oid>
      platform: json
      sensor_seed_key: s3-logs
    bucket_name: my-log-bucket
    access_key: AKIA...
    secret_key: hive://secret/s3-creds
    prefix: logs/

Palo Alto SaaS Security (Prisma SaaS) adapter example:

  sensor_type: prisma_saas
  prisma_saas:
    client_options:
      hostname: prisma-saas
      identity:
        installation_key: <your-installation-key>
        oid: <your-oid>
      platform: prisma_saas
      sensor_seed_key: prisma-saas
    client_id: <api-client-id>
    client_secret: hive://secret/prisma-saas-client-secret
    region: us

The structure is the same as external adapters.  The top-level
sensor_type selects the adapter kind, and client_options are shared
across all types.

Supported cloud adapter types include: webhook, s3, gcs, pubsub,
office365, 1password, crowdstrike, duo, sophos, threatlocker, prisma_saas,
okta, google_workspace, sentinelone, mimecast, and more.  Run
'limacharlie cloud-adapter list-types' for the full, up-to-date list.

Secrets can be referenced with hive://secret/name syntax to avoid
storing credentials inline.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie cloud-adapter set --key my-webhook --input-file cloud.yaml
""")

register_explain("cloud-adapter.delete", """\
Delete a cloud adapter configuration.  The cloud adapter will stop
ingesting data.  Requires --confirm.
""")
