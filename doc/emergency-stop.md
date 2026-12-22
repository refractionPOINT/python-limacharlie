# Emergency stop

`scripts/org_emergency_stop.py` turns off the endpoint sensors of one or many
organizations, and turns them back on. It is for the day you need every sensor
out of the way at once: a suspected bad sensor version, a suspected compromise of
your LimaCharlie credentials, or an outage you must rule the sensor out of.

It is a standalone script and not a CLI command on purpose, so that nobody runs
it by mistake. It uses the SDK, and it is not part of the installed package: get
it from this repository.

> **It turns endpoint protection off.** While stopped, there is no telemetry, no
> detection and no response on those endpoints.

If the LimaCharlie cloud itself is what you do not trust or cannot reach, this
script is the wrong tool: block the sensors' network access instead. See
[Emergency Stop](https://docs.limacharlie.io/2-sensors-deployment/endpoint-agent/emergency-stop/)
in the platform documentation.

## What it does

The sensor has a small agent on disk, and components that the cloud loads into it:
the ones that collect telemetry and respond, and the kernel component.
`stop` makes the cloud unload those components:

1. It sets the sensor version of each organization to sleep, which is what
   `limacharlie sensor set-version --sleep` does for one organization.
2. It looks for the endpoints whose tags would keep them running, and changes
   those tags:
   - Endpoints that follow their own version (`lc:stable`, `lc:latest`,
     `lc:experimental`, `latest`, `experimental`, `lc:version:...`) get
     `lc:sleeper`.
   - Endpoints with `lc:limit-update` lose that tag, because it keeps the running
     components loaded until the sensor restarts.

Online endpoints unload at their next check-in with the cloud, within about 10 to
20 minutes. Offline ones unload when they reconnect. The agent on disk stays
installed and connected. No reboot is needed to stop or to resume.

`resume` sets each organization back to the version it had, and restores the tags.

## Before you need it

Install the SDK (`pip install limacharlie`), get the script, and set up
[credentials](authentication.md). User credentials (`limacharlie auth login`, or a
user API key) can cover many organizations; an organization API key covers its own.

The script needs these permissions in every organization: `org.get`,
`module.update`, `sensor.list` and `sensor.tag`.

Without `--execute`, `stop` is a dry run. Use it as a drill: it shows what each
organization runs, which endpoints need a tag change, and where a permission is
missing.

```bash
python scripts/org_emergency_stop.py stop --all-orgs
```

## Stop

```bash
# Some organizations
python scripts/org_emergency_stop.py stop --oid OID1 --oid OID2 --execute

# Every organization of an organization group you own
python scripts/org_emergency_stop.py stop --group GID --execute

# Every organization you can access, except one
python scripts/org_emergency_stop.py stop --all-orgs --exclude-oid OID --execute
```

The script lists the organizations and asks you to type a phrase with their
number, like `STOP 12 ORGS`. It needs an interactive terminal, and no option skips
the prompt.

Before it changes anything, it writes a **state file**
(`emergency-stop-<time>.json`, or the path in `--state`) with the versions and tags
to restore. Keep that file: `resume` needs it.

If some organizations fail, the exit code is 1 and the script lists them. Run the
same command again with `--state` and the same file. That is always safe: it never
replaces a recorded version with the sleep that it set itself.

To follow the progress, run the dry run again: for a stopped organization, it shows
how many endpoints still run.

## Resume

```bash
python scripts/org_emergency_stop.py resume --state emergency-stop-<time>.json --execute
```

Without `--execute`, it only shows what it would do. Two options help you come back
carefully:

- `--oid OID` (repeatable) resumes only these organizations. Start with one.
- `--version 5.3.24` wakes the endpoints on that version, and not on the one from
  before the stop. Use it if you stopped because of a bad version. Endpoints with a
  version tag, like `lc:latest`, go back to following their tag.

`resume` leaves some things as they are:

- An organization that was already asleep before the stop stays asleep.
- An organization that somebody has since set to another version keeps that version.

If you lost the state file, set the version of each organization with
`limacharlie --oid OID sensor set-version --version VERSION`, then remove the
`lc:sleeper` tag from the endpoints that got it.

## Limits

- **Adapters, browser sensors and extensions keep running.** Only Windows, macOS
  and Linux endpoint sensors are stopped. The dry run counts the others.
- **Contained endpoints can get their network back.** The components that `stop`
  unloads are also the ones that enforce network isolation. The dry run counts the
  isolated endpoints. Contain them another way first, or leave their organization
  out with `--exclude-oid`.
- **It does not uninstall.** A sleeping sensor cannot run commands, and
  `uninstall` is one. To remove sensors from the cloud, uninstall them before you
  stop, or wake them first.
- **Endpoints can come back.** An endpoint that enrolls or gets a version tag after
  the stop (from an installation key or a D&R rule, for example) runs again. So
  can one that got its tag in the minute before the stop, because the list of tags
  can be that old. The dry run shows how many endpoints still run. Run `stop` again
  with the same state file to catch them.
- **It does not lock anybody out.** Anyone with `module.update` can wake the
  sensors. If you suspect stolen credentials, revoke them too.
- **Automatic sensor upgrades pause.** If the organization upgrades automatically,
  setting a version by hand, as `stop` and `resume` both do, holds it on that
  version until the next release of its channel.
- **A temporary `lc:limit-update` tag comes back as a permanent one.** The API does
  not show when a tag expires.
- **Many organizations take time.** The API allows 500 requests per minute. A stop
  takes about three requests per organization, plus one or two per endpoint
  with a tag to change. The script waits when it reaches the limit. All organizations
  are put to sleep first, and tags come after.
