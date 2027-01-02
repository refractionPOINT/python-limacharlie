# Workflows

Build and test a locked Python project, publish it and deploy two plain
Hive records. The draft holds profiles. Writing the enabled policy selects
the release. Review is optional.

## Build and test offline

Use Linux, or macOS 13 or later, with CPython 3.13 installed. The compiler
runs in it. The CLI itself can run on another Python version. On Windows, use
WSL (Windows Subsystem for Linux) with a Python 3.13: the toolchain does not run
on Windows itself, and `init`, `lock`, `build`, `test` and `publish` need it.

```bash
limacharlie workflow init demo
limacharlie workflow lock --project demo
limacharlie workflow validate --project demo --locked
limacharlie workflow stubs --project demo --out demo/workflow_types.pyi
limacharlie workflow build --project demo --locked --out demo.json
limacharlie workflow digest --package demo.json
limacharlie --output json workflow test --package demo.json --junit report.xml
limacharlie workflow simulate --package demo.json --case decision/then
```

### The toolchain

The first command that needs the toolchain (the compiler and simulator)
downloads the one that the project is locked for, about 7 MB, and
says so in one line on stderr. That line is plain text also with `--output
json`, and comes before the JSON of an error. Later commands use it from
`~/.limacharlie.d/workflow-tool` and need no network. There is no account
lookup and no hosted fallback.

The package holds the SHA-256 of the toolchain's manifest for each platform,
and the manifest holds the SHA-256 of the executable. Both are checked before
anything runs, so the host of the files cannot change what is installed. The
download is https only, sends no credentials and uses the proxy settings of
the environment. A firewall has to allow `storage.googleapis.com`, where the
LimaCharlie sensors and adapters are downloaded from too. The licences of the
software in the toolchain are in `workflow-tool-licenses.txt` beside its files.

The compiler uses the first safe CPython 3.13 it finds: the Python that runs
limacharlie, then `python3.13` in the directories of `PATH`, then in the usual
places. To choose one, or to install the toolchain ahead of time, for example
in a container image, run:

```bash
limacharlie workflow tool install
limacharlie workflow tool install --python /usr/bin/python3.13
limacharlie workflow tool verify
```

A Python that other users of the machine can change is refused, and the message
names it. In GitHub Actions that is the Python of `actions/setup-python`. Run
the job in the container `python:3.13` there, or install another Python with
`uv python install 3.13`.

After an upgrade of that Python the next command refreshes the installation
from the local copy. If that Python is gone, it uses the next safe one it
finds. `tool verify` does the same, and the line on stderr names the Python
that is now used. It checks the toolchain of every generation that is
installed (`generations`), and `missing` has the generations that are not.

An upgrade of limacharlie does not remember a Python that you chose when it
needs another toolchain: run `tool install --python` again.

#### Generations

A generation is a runtime, a compiler and a catalog of operations that belong
together. `workflow.lock` names these three. New generations come with new
versions of limacharlie. One limacharlie can have several, each with its own
toolchain.

A project keeps the generation of its lock, as long as limacharlie has that one:
it builds and tests as before, to the same package. Nothing but `lock` changes
the lock:

```bash
limacharlie workflow lock --project DIR            # Follow a change in the project. The generation stays.
limacharlie workflow lock --project DIR --upgrade  # Move to the newest generation.
```

A new project gets the newest generation. When `lock` changes the generation, it
says so on stderr, also with `--quiet`. Run `lock --upgrade` when the project
wants something newer, such as a new argument of a step, or when the service no
longer builds with its generation: the refusal of `publish` says so.

This limacharlie has only the newest generation, and so do the regions. A lock
of an older one is refused: run `lock --upgrade`, then publish again. The same
goes for a package: build it again. If somebody locked the project with a newer
limacharlie, upgrade yours first. A damaged lock is refused too: restore it, or
run `lock --upgrade`.

#### Without downloads

Set `LC_NO_TOOLCHAIN_DOWNLOAD=1` to turn every download off, for example in CI.
Install the toolchain from its files instead: the `workflow-tool` executable
and the manifest of your platform, and the SHA-256 of that manifest from a
source you trust independently of those files.

```bash
limacharlie workflow tool install --binary "$BINARY" --manifest "$MANIFEST" \
  --sha256 "$TRUSTED_SHA256" --python /usr/bin/python3.13
```

This never downloads or searches `PATH`. The files are for one generation: run
it once for each generation that your projects are locked for. It comes before
the downloaded toolchain of that generation until `tool install` runs without
files. A machine that can download once can run `tool install` without files
instead: it gets the toolchains of all generations of this limacharlie, and
needs no network after that.

A version of limacharlie for which no toolchain was published can only be used
this way, and says so. 5.25.0 is one: upgrade it.

When the service refuses a lock as made for another version, `publish` says what
to do: lock again for a generation that the service has, or update
limacharlie first, when it has none of those, and then run
`workflow lock --upgrade`.

#### What is checked

The platform manifest is the canonical (RFC 8785) JSON object with exactly
`platform` (for example `linux-amd64`), `version` (that of the compiler), the binary's
`sha256` and `pins` conforming to `limacharlie --output json workflow schema
Lock`. Before running anything, the SDK checks the manifest's own digest, the
platform, the binary digest and that the runtime, compiler and catalog pins are
those of a generation embedded in this SDK. The manifest names no paths and nothing in it is
executed.

The Python is not covered by the manifest's digest. Use a trusted Python
installation, outside the project, including its shared libraries and standard
library. The SDK pins only the interpreter executable. Changes to a shared
`libpython` or Python modules can change compiler behavior even when that
digest matches.

The SDK resolves links on installation. It checks that the resolved executable
and its parent directories belong to you or root. The executable must have
execute permission. Public write permission is refused, and so is group write
permission, except for your own group when the system lists no other user in it
and for the group `admin` of macOS, whose members can become root. A directory
service may not list every user: with one, keep Python in a directory that no
group can write. Sticky directories such as `/tmp` are
accepted, where each child is also checked. The SDK repeats these checks before
use and rejects a redirected path. It runs the interpreter once with `-I -S`,
in an empty private directory and with no environment, to confirm CPython 3.13.
The resolved path, SHA-256 and version are kept in a private receipt next to
the verified manifest, one for each generation. Every later command rechecks the receipt and the digests
of the executable and the interpreter. After an installation from files a
change is refused: run `tool install` with the files again after upgrading
Python. A failed install keeps the previous working installation. `tool verify`
also repeats the version check and reports the distributor values
(`manifest_sha256`, `sha256`, `platform`, compiler and catalog digests)
separately from the local `python` values. A hash supplied by a project does
not establish trust.

### The project

`template list` shows the templates that `init --template` takes. Two are
built in and need no account: `decision@1`, the default, and `activity@1`,
which separates an ordinary Python decision helper from its activity entry
point. With an organization and its credentials the list also has the templates
of the service (`"source": "service"`), with what each is for and what it needs.
Reading them needs `workflow.get`. `template list --offline` never contacts the
service. A template of the service becomes a project like any other: `init`
leaves its lock out, and `workflow lock` locks it for the newest generation.

```bash
limacharlie workflow template list
limacharlie workflow init sample --template NAME
```

Use `--template-sha256` to check the template's files before creation. The hash
is the `project_sha256` that an earlier `init` of the template returned, and
`template list` has it for the built-in ones. The default project includes an async
`@workflow` function, closed JSON schemas and a version 3 suite with both
branch outcomes. The compiler parses source without importing it. Use
literal step IDs and aliases and the named operations on `Flow`. Generate
`ProjectFlow`, `Inputs`, `Config` and `Outputs` hints with `stubs` after
editing schemas or aliases. The compiler checks the supported syntax.

### Python packages

```bash
limacharlie workflow deps add pydantic 'pandas>=2' --project demo
limacharlie workflow deps add -r requirements.txt --project demo
```

`deps add` chooses exact versions, with everything that the packages need, writes
them to `pyproject.toml`, `pylock.toml` and `workflow.lock`, and puts the wheels in
the folder `wheels` of the project. A workflow runs on CPython 3.13 on Linux
x86_64, and the packages are for that, also when you work on a Mac.

- **Versions:** you may give a range. The files get the exact version that was
  chosen, because the service takes nothing else: `lock` refuses a range in
  `pyproject.toml`. Name a package again to change its version. The others keep
  their version and their wheel. When they do not fit with the new one, the message
  says so: name them too, or let every package get its newest version with `--upgrade`.
- **Hashes:** when a requirements file has them (`pip-compile --generate-hashes`), the
  wheel of such a package must have one of them. stderr names the packages that were
  chosen and are not in the file. Compile it for Linux, not for a Mac.
- **Extras:** `requests[socks]` adds `requests` and the packages of its extra
  `socks`, as dependencies of their own.
- **Where they come from:** the index that pip on this computer is set to, or
  `--index-url`, `--extra-index-url`, `--find-links` and `--no-index`, as in pip.
  Nothing goes through LimaCharlie, and no package runs. A user name and password
  in an address are never written to a file or shown. pip chooses and downloads.
  Without pip in this Python, `uv` provides it.
- **Your own code as a wheel:** `deps add shared-code --no-index --find-links dist`.
  Without `--no-index` pip also asks the index, and takes a package that a stranger
  published there under the same name with a higher version. If your package needs
  others from the index, name its version, such as `shared-code==1.0.0`. A line on
  stderr says when a package came from an index and the folder has another wheel of it.
- `deps remove NAME` removes a package and what only it needed.

An activity has no network and writes no files. A client library such as `requests`
or `boto3` installs, and cannot connect there: use `http.get@1`, `http.query@1` or
`http.send@1` with a connection. An activity can draw with `matplotlib` from version 3.11 on. An earlier version starts a
thread when it is imported, which the sandbox refuses. A local test may pass all the same, when `matplotlib` has kept its
list of fonts on this computer. Version 3.11 needs Python 3.11 or later here too.

When something fails, the files of the project stay as they were. The service
builds no source code, so each package needs a wheel for the sandbox. The message
names a package that has only source code or only wheels for other systems, and one
that has something that the service refuses: a file over 128 MiB, a path over 256
bytes, a `.pth` file, or a module that another package or the project has too, or
that hides one of them. `workflow validate` says this too. All wheels together
may have 128 MiB, 384 MiB unpacked, and 128 packages.

The service leaves the folders named `tests` of these packages out of what it builds, because each file makes every
step start later. Your own folders stay, and so does one that the rest of its package imports from. The build then has
the warning `tests_left_out`. A step that needs a file from such a folder passes here and fails on the platform with the
`detail_code` `not_in_package`: copy what your code needs into the project. The warning `not_compiled` names large packages
whose steps start later. They work as they are.

**Git:** commit `pyproject.toml`, `pylock.toml` and `workflow.lock`, and not
`wheels`. After a clone, and in CI, this gets the same wheels again:

```bash
limacharlie workflow deps fetch --project demo
```

It takes only a wheel with the SHA-256 of `pylock.toml`, whatever the index
sends. For a wheel that no index has, name its folder with `--find-links DIR`: it
looks there first.

`lock`, `test`, `validate --strict`, `render`, `publish` and `package-sha256` find
the folder `wheels` in the project. It is no part of the source. For another folder,
give each of them, and `deps`, `--wheels-dir DIR`. `vendor --project demo --out NEW`
copies the locked wheels to a new folder.

Activities in `workflow test` run in the Python of this computer, with the versions
that are locked. There is nothing to install: see [Test locally with pytest](#test-locally-with-pytest).

You can also write `pylock.toml` yourself, with one entry for each package, sorted
by name, and the names of the packages that it needs:

```toml
lock-version = "1.0"

[[packages]]
name = "shared-code"
version = "1.0.0"
wheels = [{name = "shared_code-1.0.0-py3-none-any.whl", size = 1234, hashes = {sha256 = "64 hex digits"}}]
dependencies = [{name = "requests"}]
```

The file that `pip lock` writes has another form, which the service does not read.

### Test locally with pytest

`limacharlie workflow test [--project .] [-- PYTEST_ARGS]` runs the project's
pytest tests with the `limacharlie.workflow.testing` plugin, then every case
of the project's JSON suite. The flow runs in the installed `workflow-tool`
simulator, the one the regional build uses, on a virtual clock. Activities
run in your interpreter, so coverage, fixtures and `monkeypatch` work. Reads,
effects, approvals, signals, keyed events and tables come from in-memory
fakes; an unfaked read or effect fails the test with its step ID. Nothing is
uploaded and nothing reaches the network. Run it only on code you trust: it
imports your activity modules.

The code of an activity meets the limits of the sandbox here too: it cannot open
a connection, look up a host name, write a file, or start a thread or another
program. The errors are those that it gets on the platform, so code that catches
them goes on in the same way. When one of them made the step fail, the failure says what to
use instead. Fakes, fixtures and the test itself can do all of this.

The tests run with the packages of `pylock.toml`, in the versions of the lock. When your
Python doesn't have exactly these, the first test after a change of the lock installs them into
a folder of their own under `~/.limacharlie.d/workflow-packages`. Only the tests see it, and the
packages of limacharlie stay as they are.

- The wheels come from the folder `wheels`, or from the index by their hash, and nothing is
  built from source. On a Mac, or with another Python than 3.13, some packages need another
  wheel of the same version. The command names these, because the lock has no hash of them.
  It takes one only from an index that has the wheel of the lock too.
  For a package of your own that has only a wheel for the platform, install a wheel for your
  computer into your Python yourself.
- A folder that no test used for 30 days is removed.
- `--no-install` tests with what your Python has. It stops when a package there has another
  version than the lock, and a package that is missing fails where it is imported.
- The test runner is the one of your Python. When the lock has `pytest`, `pluggy` or `iniconfig`
  in another version, the command stops and says what to install.

When you start `pytest` yourself, or in an editor, it doesn't see the folder. `workflow test`
prints it as `packages_dir`. It is another one after each change of the lock.

```
pytest -p limacharlie.workflow.testing.plugin --workflow-packages PACKAGES_DIR
```

Give an editor the same folder as one more place to search for modules, in VS Code with
`python.analysis.extraPaths`.

```python
from limacharlie.workflow.testing import Fakes, project

wf = project(".")

def test_low_priority_waits_then_scores():
    fakes = Fakes()
    fakes.events.at(60_000, {"detect_id": "d2", "priority": 1})
    fakes.tables["runtime_config"]["flags"] = {"shadow": False}
    run = wf.run("score", inputs={"detect_id": "d1", "priority": 1},
                 trigger={"kind": "dr", "key": "ws1", "delay_seconds": 900}, fakes=fakes)
    assert run.state == "completed", run
    assert run.step("batch").output == [{"detect_id": "d2", "priority": 1}]
```

- `--case SUITE/CASE` runs one JSON suite case, `--no-suite` only pytest,
  `--junit FILE` writes a report. Options after `--` go to pytest, and a test
  path there runs only that path. The pytest report is printed on stderr; stdout carries the result.
- A child workflow (`w.subflow`) runs when you give its project:
  `workflow test --child ../enrich`, or `project(".", children=["../enrich"])`
  in pytest. Repeat it for more children, also for the children of a child. The
  child must build exactly the package that the parent's lock pins, and any other is
  refused: a test with another version would prove nothing. If the parent or a
  child locks wheels, put the wheels of all of them in one directory and add
  `--wheels-dir /path/to/wheels`: `project(".")` in the tests uses it too. Without the option each project has its own folder `wheels`. In pytest a child can also have a
  directory of its own: `children=[project("../enrich", wheels_dir=...)]`. The child gets its config
  from `workflow.test-children.json`, as in the regional build, and its reads,
  effects and tables use the same fakes as the parent, by the same names. Its
  steps are in the run too: `run.step("score")`, or with
  `path=[{"scope": "<w.subflow step>", "key": "<alias>"}]`.
- To test only the parent, answer the
  call with `fakes.children["alias"] = output`, a callable, or a raised
  `Fault("failed")` to test what the parent does when the child fails. In a
  JSON suite case, answer it with an observation of kind `subflow`. A fake in a
  case also wins in the regional build, which checks the call's inputs and the
  fake output against the schemas of the pinned child.
- A suite case that calls a child with neither a fake nor its project is reported as `not decided
  locally`: neither passed nor failed. The command then exits 4 and its JSON result
  has `"not_decided_locally": true` when nothing else failed (pytest itself
  exits 10). A JUnit report has no such state: it shows the case as a failure
  that says so. The regional build runs the real child for that case. Keep at
  least one such case: only it proves that parent and child fit together.
- A regional build starts at most 64 activities for the whole suite. Every attempt
  counts, also those of children, and a test build with a config runs the suite twice.
  `workflow test` counts them and says so: more than 64 fail the run, more than 32
  give a warning. It does not count with `--case`. Test the rest of the code with pytest.
- A parent always needs its locked children published first, and
  `workflow.test-children.json` in its project source, even when every case
  fakes them (see "Publish once and apply"). `workflow package test` can run the suite of an
  uploaded package again later.
- `run.step(id)` returns a step that ran, and raises `KeyError` for one that did
  not. `run.ran(id)` says whether it ran, for example a step of a branch that was
  not taken. A step that had started when the run ended, such as an effect that
  was sent, counts as run. The exceptions are an unfinished sleep, `collect` or
  `join`, and a map whose items all wait in one. Both refuse a step ID that the
  flow does not have, so a misspelled one never passes. They don't check the item
  keys of `path`.
- An activity that raises in a suite case fails its step, in `workflow test` and in
  the regional build. A `read` observation with a failure as its result ends the
  attempt. A `fault` observation is for what the platform does, such as a lost
  attempt.
- `trigger` of a test or a suite case takes `rule`, the D&R rule of a start of
  kind `dr`.
- When a suite case fails, the output has a line for each difference between what
  its `expect` says and what the run gave, such as `output /score: expected 5, got
  2`. Values that look like a credential are shown as `[redacted]`.
- `run.to_case("suite/case")` or `write_case("tests/workflow.json", run,
  "suite/case")` turns a test into a version 3 suite case for the build gate,
  and checks it with the tool. A run that replaced an activity's code with a
  fake is refused, because the build runs the real code. When the tests change the
  suite, `workflow test` runs everything once more, with the new cases, and its
  result is that of the second run. So one `workflow test` also brings back a suite
  that a newer environment refuses.
- `project(".").run(...)` does not read the JSON suite, so it works while the suite
  is still behind the flow. Everything else does: `workflow test`, `build` and
  `publish` refuse a suite that does not fit the flow, or that has no case yet.
  `workflow validate` checks the flow without a case too, and says that one is missing.
- `fakes.ok("cases.create@1", case_number=7)` answers an effect as the platform
  does when it worked. Each write has such an answer, and `help(Fakes.ok)` lists the
  fields that a test can choose. An effect with a callback has none: set
  `fakes.effects[operation]` to what the service calls back with.
- A read or effect fake returns the operation's full result, as `workflow
  schema cases.get@1` shows it. One that the platform could not give is refused with
  the field that is wrong. The flow and its activities see only the declared
  projection. Raise `Fault(status, code)` from a fake to fail its step, or set
  `fakes.table_faults[step_id]` for a table step.
- No local run asks a real AI: `fakes.asks["alias"]` answers a `w.ask`, and must fit the answer schema of the
  question. `run.subject`, `run.about` and `run.step("ask").approval_reason` are what people read of the run, and
  `run.changes` what it changed outside.
- A JSON suite case with activities runs them in your Python and answers
  everything else from the case. A case that cancels a run with activities
  runs only in the regional build.
- The table fake applies the engine's TTL, preconditions, `merge`, `incr` and
  `max_records` and passes the shared table vectors. For two runs with the same
  records: `later = Fakes(); later.tables = first.tables`.
- Activities run in your Python. A version different from the runtime's 3.13
  is allowed for local tests. Local results never satisfy a hosted gate.

Compile errors are shown as `flow.py:12:9: error[await_required]: ...`
with the source line, a caret under the span and a hint, in human output.
JSON output keeps the same diagnostics with byte spans. A build that passes can have
warnings, which are shown the same way.
`limacharlie workflow graph [--project .] [--package FILE] --format mermaid|json`
renders the compiled plan offline, for example into a pull request. Each step has an edge to the
one that comes next. In the JSON, a step
that runs a function of yours has its `description`: the first line of the docstring.
`limacharlie workflow skill install [--dir .claude/skills]` installs an AI
agent skill for writing, testing and shipping flows, versioned with this
SDK.

### Ask an AI agent in a flow

`w.ask` sends one question to an AI agent record of your organization, and the flow gets an answer in the form
of a schema of the project. The question uses the provider, the key and the model of that record, and your provider
bills you for it. `workflow.toml` declares the question:

```toml
[asks.verdict]
agent = "analyst"
instructions = "prompts/verdict.md"
answer = "schemas/verdict.json"
max_output_tokens = 400
```

```python
said = await w.ask("judge", "verdict", data={"command": event["command"]})
```

The profile names the record, and the policy allows it. `limits.ai_tokens` is the most that one run may use:

```json
{"agents": {"analyst": "soc-analyst"}}
{"ai_agents": ["soc-analyst"], "limits": {"ai_tokens": 40000}, "identity": "hive://secret/workflow-key"}
```

The key in `identity` needs `ai_agent.exec`. `policy draft` writes these fields, with a limit that is enough to ask
each question once, and `validate` says what is missing. The answer is an opinion, and the data can hold text that
tries to steer it: put an approval before an action that matters. The `reference.md` of the skill has every limit
and every reason for which a question can fail.

`run events` lists each question of a run below its table, also one that failed or was asked again: the agent, the
model and the tokens. It says "at most" when the provider did not say how many. In JSON this is `ask` of an event,
with `estimated`. `run jobs` shows the last question of the step that a job is at. Neither has the data, the
instructions or the answer.

### Project inputs and outputs

- `workflow.toml` declares the entry, runtime, target, include patterns,
  schemas, suite and capabilities. Use narrow project-relative POSIX paths.
  Hidden files, deployments, captures, caches, builds and wheel stores are
  excluded. Links, path escapes and case collisions are refused. Inspect the
  source list before publishing. Keep credentials and generated bundles out
  of included files.
- `pyproject.toml` names the Python packages of the project with exact versions,
  and `pylock.toml` pins one wheel for each package. `workflow deps add` writes
  both: see [Python packages](#python-packages).
- `[schedule]` is checked as the service does: five numeric cron fields, an IANA
  time zone and inputs that fit the input schema. `lock` and `validate` print the
  next three starts on stderr. Without time zone data on the computer
  (`pip install tzdata`) they say that this part is not checked.
- `lock` records exact dependency inputs and the runtime, compiler, catalog and
  adapter pins of one [generation](#generations) in `workflow.lock`. Validation and builds always
  enforce the lock. Commit both lock files. Keep source bytes unchanged
  across systems, including line endings.
- `build` writes a Bundle containing exact source, suite, plan, source map
  and lock blobs. The artifact ID is SHA-256 over the RFC 8785 manifest.
  Wheel bytes travel separately. The project blob is the exact
  `workflow.toml`. The tree blob is the canonical manifest source array,
  sorted by UTF-8 path. Identical bytes share one upload slot across kinds.
- `test` uses the packaged suite. Select `--case SUITE/CASE` for diagnosis
  or pass `--suite FILE` to `simulate` for a working suite. JSON includes
  diagnostics with source spans when available. JUnit omits private values.
  Refusals and unsuccessful reports return a nonzero exit status.
- `replay --package demo.json --evidence export.json [--candidate next.json]`
  compares a baseline and optional candidate offline. It refuses mismatched
  artifacts and incomplete exports, and names the steps whose value the export
  leaves out (the first 20), with the reason. A replay runs the code again and never answers
  from a recorded activity output. The local tool cannot run activities: for
  such a run the result lists the steps in `recorded_activities`; use
  `run replay` instead.

```python
from limacharlie.workflow import WorkflowProject

project = WorkflowProject("demo")
result = project.build()
if result["ok"]:
    report = project.test(result["package"])
    assert report["ok"], report["diagnostics"]
```

## Publish and deploy with Hive

The package identifies the source bytes, both locks, the authored suite and
every locked wheel. The regional service builds and tests that package once
per verification environment. The compiled artifact has a separate digest.
Use the **package** digest in both Hive records. Use the **artifact** digest
for downloads and optional diagnostic tests.

### Check the policy, the profile and the rules offline

The service refuses a policy that grants less than the package uses. To know it before:

```bash
limacharlie workflow policy draft --project demo --profile-file profile.json --out grants.json
limacharlie workflow validate --project demo --profile-file profile.json --policy-file grants.json --rules ./rules
```

- `policy draft` writes the smallest policy with which the package runs: what
  `workflow.toml` declares, and nothing else. On stderr it lists what only you
  know, such as the hosts of an HTTP connection and the permissions of the API key.
  With `--rules`, `dr_rules` has the rules there that start the workflow. A file in the form of `dr set` has no
  rule name: give it with `--rule-name my-rule`, or `--rule-name managed.my-rule`.
- `policy draft` does not let anybody see what the steps of a run take and return. For that,
  add `inspect_step_values: true` and `inspect_seconds` to the policy.
- `validate` prints `ok` and the `diagnostics`, and on stderr the rules here or in `--rules` that start the
  workflow. The plan is in `workflow graph`. It fails for each missing operation, extension, activity class, table,
  connection and target, and for a profile whose config does not fit its schema.
  `render` writes its file and reports the same as warnings, in `diagnostics`.
- Both compare the policy with the steps of the flow. A name in `monitor.questions` that no `w.signal` waits for is
  an error (`question_unknown`), and `render` then writes nothing. A setting that is valid and does nothing is a warning
  (`no_effect`): messages without a channel, a reminder or an escalation after the end of the longest approval, more
  votes than `approvers` has people, or a run limit that ends before a step stops waiting.
- `validate` refuses a fixed value in a `cases.create@1` request that Cases refuses: another `severity` than
  `critical`, `high`, `medium`, `low` or `info`, or a `detection` without its `detect_id` (1 to 128 bytes). A local run
  refuses the same.
- `validate` warns about code of your activities that a sandbox stops (`sandbox_limit`), with file and line:
  - a call that opens a connection, such as `requests.get` or `boto3.client`. A step has no network: use an HTTP step with
    a connection.
  - a call that starts a thread or a process, such as `threading.Thread` or `subprocess.run`. Do the work in the step
    itself, or start one activity for each item with `w.map`.
  - a search with `search.query@1`. In an activity it waits 2 minutes at most for its turn, and a step `w.read` of the
    flow waits as long as the run has time.

  An import alone gives no warning, and a file that no activity uses gives none.
- With the records of its connections beside the project, or in a `--rules PATH`, `validate` also says what the service
  will refuse about a connection to AWS or Google and about the calls that use it.
- `--strict` makes every warning an error, on `validate` and on `render`, except `sandbox_limit`, because code can catch
  what a sandbox stops and go on. Use it in CI. `validate --strict` also counts
  the activities that the test suite starts, because a build refuses a suite that starts more than 64. The suite runs only
  when the flow could start more than that: stderr says so, and the project's code runs then. When the toolchain or pytest
  is missing, a note says that nobody counted.
- Both read the YAML files of the project, and of each `--rules PATH`, for D&R rules
  with `action: start workflow` and this workflow's name (`validate` takes the `name` of
  `workflow.toml`), and warn when their `inputs` do not fit the input schema. A template
  (`"{{ .event.X }}"`) always gives a text. The value of `{$path: event/X}` is known only
  when an event comes, so it is not compared.
- `validate --rules` and `render` also warn when `inputs`, `key`, `delay` or `flush` of such a rule read a field at the top
  that no live alert (`target: detection`) or live event has (`field_not_live`). `ts` and `namespace` are the usual ones:
  they are added when the alert is stored, so a rule that you test on stored alerts passes, and live the value is missing.
  Use `gen_time`, or `routing/event_time`. It is a warning, and an error with `--strict`. Rules with another target are
  not checked for this.
- They also warn when the service would refuse such a rule because it does not name its events (`rule_refused`). A rule
  without a `target`, or with `target: edr`, needs `event` or `events` at the top of `detect`, for example `event: json`
  for the events of a webhook adapter. It can also start with `op: is tagged` or `path: routing/investigation_id`, itself
  or as the first of the `rules` of an `and` or an `or`.
- No finding does not mean that a rule is accepted. The service checks the whole rule, and what you may do, when you save
  it, and it has the last word.
- `limacharlie workflow schema cases.create@1` has the permissions and the extension
  that one operation needs, what is missing without a permission that it can do without, its
  limits, and why it can fail. Without a version it is the
  newest. `limacharlie workflow catalog --offline` lists every operation. Neither needs an account.

### Render offline

From the parent of the locked project above, create a non-secret profile.
`workflow init` made `demo/deployment/grants.json`, a policy with the first
grants and controls. It is not a part of the package.

```json
{
  "allow_manual": true,
  "identity": "hive://secret/change-me",
  "extensions": ["ext-feedback/send_notification"],
  "monitor": {"failures": true, "approvals": true, "channel": "change-me"}
}
```

With `monitor`, one message goes to a feedback channel when a run fails, is
blocked or waits for a person. Without it nobody is told. Set `identity` to the
secret with the workflow's API key and `channel` to one of your feedback
channels, or delete the three fields. `render` refuses the placeholders.

```bash
echo '{}' > profile.json
$EDITOR demo/deployment/grants.json
limacharlie workflow package-sha256 --project demo
limacharlie workflow profile-sha256 --file profile.json
limacharlie workflow render demo --project demo --profile default \
  --profile-file profile.json --policy-file demo/deployment/grants.json --out deploy.yaml
```

These commands need no credentials or installed compiler. Provide the same
`--wheels-dir DIR` to hashing, rendering and publication for locked wheels.
Keep deployment files outside the project's source includes. Rendering writes
one sync YAML document with two enabled version 3 records under `hives`.

- `workflow/demo` contains `package_sha256` and a map of named profiles.
  Each profile can include `config`, `connections`, `tables`, `targets` and
  `children`. Use references and provision Secrets separately.
- `workflow_policy/demo` selects the package, `profile` and
  `profile_sha256`. The profile digest ignores empty top-level maps and
  preserves nested values, including false and zero. The renderer supplies
  these fields and the version. Omit `--policy-file` to grant nothing.
  Add `"require_review": true` to the grants to require a second identity.
  An operation that writes through an extension also needs a grant in `extensions`:
  `ext-cases/create_case` for `cases.create@1`, `ext-cases/add_case_note` for
  `cases.note@2`, and `ext-feedback/send_notification` for `notify.person@1` and `notify.person@2`. Without
  it the policy is refused with `GRANT_EXCEEDED`.

#### Many organizations with values of their own

Most organizations share one policy. Where one needs its own channel, limit or approvers, do not copy the policy: a copy
keeps its old `package_sha256`, so that organization stays on the old release, and nothing reports an error. Write only
what differs, in one file per organization, named by its ID:

```json
{"max_active": 50, "monitor": {"channel": "soc-emea"}, "profile": {"config": {"threshold": 80}}}
```

```bash
limacharlie workflow render demo --project demo --profile-file profile.json --policy-file grants.json \
  --out shared/workflow-demo.yaml \
  --org-values values/ --org-out 'orgs/{oid}/workflow-demo.yaml'
```

- An object is merged with that of the shared policy, a list or a value replaces it, and `null` removes it. `profile` is
  merged with `--profile-file` in the same way.
- One command renders the shared file and one file for each `values/<organization ID>.json`, all with the same package.
  When one of them is wrong, nothing is written. Leave `--out` out if every organization has values of its own.
- Push the shared file to the organizations without values, and the file of an organization to that one only.
- The command also looks into the folders that `--org-out` names, for a policy of this workflow on another package: one
  that somebody copied, or of an organization whose values were removed. It warns (`other_package`).
- In CI, run the same command with `--check`. It writes nothing, and fails when a file is not what the command would
  write (`not_rendered`) or such a policy is there.

After the rollout, `fleet status --workflow demo --expect PACKAGE_SHA256` says which organizations run another
package. See [Work in many organizations](#work-in-many-organizations).

In Python, `limacharlie.workflow` exports `package_sha256` and
`profile_sha256`. The SDK renderer returns a dictionary for `Configs.push`.

```python
from limacharlie.sdk.workflows import Workflows, render
from limacharlie.sdk.configs import Configs

config = render("demo", "demo", {}, policy={"allow_manual": True})
service = Workflows(org)
build = service.publish("demo", idempotency_key=publication_key)
if build.get("ok") is False:
    raise RuntimeError(build["build_id"])
if build["package_sha256"] != config["hives"]["workflow"]["demo"]["data"]["package_sha256"]:
    raise RuntimeError("project changed after rendering")
changes, errors = Configs(org).push(config, sync_hives={"workflow": True, "workflow_policy": True})
if errors:
    raise RuntimeError(errors)
status = service.get_activation_status(workflow="demo")
```

### Publish once and apply

Publishing needs no upload settings. The API answers with signed URLs, and the
SDK uploads only to `https://storage.googleapis.com`. Workflows API requests
and signed uploads require direct access to that host and to the API, and
refuse redirects. Signed PUTs carry no API credentials. Keep signed URLs,
inputs and evidence private.

To allow only one bucket, set `WORKFLOWS_UPLOAD_BUCKET` to its name. A URL for
any other bucket is then refused before anything is sent. The variable, like
`WORKFLOWS_UPLOAD_ORIGIN`, can only narrow what is accepted. For a local stack
only, set `WORKFLOWS_LOCAL_UPLOAD_ORIGIN=scheme://host:port`.

```bash
limacharlie --oid "$OID" --output json workflow publish --project demo \
  --idempotency-key "$KEY" --wait 600
limacharlie --oid "$OID" sync push --config-file deploy.yaml \
  --hive-workflow --hive-workflow-policy
limacharlie --oid "$OID" workflow status get --workflow demo
limacharlie --oid "$OID" workflow status list --limit 50
limacharlie --oid "$OID" workflow status list --expired   # only the workflows whose policy expired
```

When a pushed file has a draft and a policy of one workflow on different packages, `sync push` says so. The policy is
the one that runs.

Check that publication succeeds and the reported `package_sha256` matches
the rendered file before pushing. Publishing requires `workflow.get` and
`workflow.set`. Omit `--target` to publish to your organization alone.
Otherwise repeat `--target OID` for **every** recipient, including your
organization if it needs the package. Select up to 2,048 distinct targets
in one region. Each needs `workflow.set`, so use a user API key or a login: an
API key of an organization works in that organization only. When one target is
refused, nothing is uploaded, and the refusal names the organizations without
the permission. Upload once per region, including
all bytes even when the regional build can be reused. For child calls,
include `workflow.test-children.json` in the project's source with a fixture
config per child alias. Publish the locked children first to the submitting
organization and every recipient. Otherwise the build is refused with
`CHILD_PACKAGE_MISSING`, and `field` names the child as `children.<alias>`. The
refusal does not say which organization lacks the package.

**`--idempotency-key` names the publication, and the command adds the content to it.** So the
same command can stay in a script:

- For the same project and recipients it publishes once, also when it runs twice at the same time.
- After a change of the project it publishes the new content.
- When the build failed because of the service, and not because of your project, the error says so, and the
  same command starts another build. With `--wait 0` the command doesn't wait for the end of the build, so
  the next one does this.

`Workflows.publish` of the SDK takes the key as it is: use another one for other content, and after a build that failed.

Before the upload, the command counts the activities of the test suite as `validate --strict` does. With more than 64
it uploads nothing, because the region would refuse the build. `limacharlie workflow test` shows the number for any suite.

Publishing leaves Hive unchanged. The default wait ends on `completed`
once the regional suite has passed and grants have been delivered. You can
then write the policy once. With `--wait 0`, publication returns the build
receipt immediately. The command polls the build every second at first, and less
often the longer it takes: every 15 to 19 seconds after two and a half minutes. So
many builds can wait at the same time within the hourly limit for reads. A poll that
gets no answer, a 408, a 429 or a 5xx is repeated with backoff, and not before the
service wants it, until the wait is over. Then the command exits 4 with the
`build_id` and a `reason`: `wait_timeout`, `unavailable` when the last polls got no
answer, or `limit_reached` when the service refused them because of too many requests
(`message` names the limit). The build goes on, so do not publish again: resume
polling with `builds get --build-id ID --wait 120`.

When the service has no room for another build, or refuses with a 429 that says when
to come back, `publish` sends the same request again by itself, until `--wait` is over:
for at least 2 and at most 12 minutes, and for 12 minutes with `--wait 0`. The time to
send the files does not count. A terminal says so once. When there was no room all the
time, the command exits 1, or 5 after a 429, and says how to go on. An upload and its key
are good for 15 minutes. After that, run the same command again. To publish many
projects, run at most 8 of these commands at the same time. A request to upload
or to build that got no clear answer, or any other refusal, is never repeated for
you. To resume an interrupted upload, use the identical project, target set and
key while the slots are valid. The service verifies the size and digest of
each uploaded object. A 202 response acknowledges submission only.

When a connection, a Secret or an AI agent that a workflow uses changes, you don't have to save its policy. The next
start, or the next look at its status, makes a new release that uses the changed record. With `require_review` that
release waits for an approval first, and nothing starts until then. A run under way keeps what it started with: it ends
`blocked` at its next call through a changed connection, and nothing goes out. A release that somebody denied or revoked
is not replaced.

Save the policy again when a table was made again or lost a column that the workflow uses, when a child workflow got a
new policy or new code, or when a record changed after a rollback.

Any Hive client can write the draft followed by the policy. Editing the
draft alone leaves the active selection unchanged. **Writing an enabled
policy activates it.** Reapplying unchanged intent keeps the same release,
author and review state. Inspect `status get` or page through `status list`
with `workflow_policy.get`. States include `ready`, `awaiting_review`,
`paused`, `disabled`, `denied`, `revoked` and `blocked`. Check the reason
on blocked records. On `PROFILE_MISMATCH`, render the matching profile
again. Investigate a refused write before submitting another one.

For conditional data writes, `save demo --package-sha256 HASH
--bindings-file profiles.json --etag 0 --expected-version ''` takes a
**map** of profiles such as `{"default":{}}`. Use `policy set demo
--file policy.json --etag 0 --expected-version ''` with the full policy
data object. These create-only examples preserve Hive metadata on edits
when you supply the observed `sys_mtd.etag` and `sys_mtd.write_version`
from `get demo` or `policy get demo` in place of the creation values.

A policy can be accepted although something in it has no effect, for example when `monitor.channel` names a channel
that Feedback does not have, or when a step may wait as long as a run may take (`limits.run_seconds`, 24 hours without
it): the run then ends before the step does. Then the answer has `warnings`, stderr says each one, and the exit status
is still 0.
`hive set` and `hive validate` for `workflow_policy` say them too, and `sync push` says them with the name of the
record: `Warning: workflow_policy/triage: monitor.channel: ...`. Only the push that writes the policy says them: the
next one and `--dry-run` write nothing. No warning does not prove that the channel exists, because the service cannot
always look.

To change one setting of a live policy, use `policy update`. It reads the policy, changes only what
you name, and writes it conditionally. The release stays the same and needs no new review:

```bash
# Messages about failed runs and waiting approvals, in the feedback channel soc.
limacharlie workflow policy update demo --monitor-channel soc --monitor-failures --monitor-approvals
# How late a run may still begin after the service was away. 0 is for never late.
limacharlie workflow policy update demo --max-start-delay 30m
limacharlie workflow policy update demo --unset max-start-delay   # the default again
```

A message to a feedback channel also needs the policy's `identity`, and `ext-feedback/send_notification` in its
`extensions`. Without them nobody is told, and `render` and `validate --policy-file` warn about it.

It covers all live controls: `paused`, the `max_*` limits, `queue`, `source_orgs` (with `--file`),
`keep_releases`, `max_start_delay_seconds`, `owner`, `monitor` and `approvers`. `--approver EMAIL` (repeat it) says who may
decide the approvals of the workflow. They need `workflow.approve` all the same, and `key:ID` names an API key of the
organization. The command needs `workflow_policy.get` and
`workflow_policy.set`. The output has the controls as they are now, and `write` is `null` when nothing
had to change. When somebody else changed the policy in between, it is refused as a conflict: run it
again. The messages also need an `identity` and the grant `ext-feedback/send_notification` in the
policy, as `workflow init` writes them. When a file is the source of the policy (`sync push`, Git
Sync), change the file: the next push writes its values again. In the SDK this is
`Workflows.update_controls`.

A record that the service refuses is not written. The answer names the field
and what is allowed there, and repeats no value of the record (an older service
may repeat one, and `hive` and `sync push` show its answer as it came):

```
$ limacharlie hive set --hive-name workflow_policy --key triage --input-file policy.yaml
Error: API error (400): queue.ttl_seconds must be a whole number from 300 to 604800 (invalid, field queue.ttl_seconds)
Suggestion: Nothing was written. Correct the record and write it again.
```

`hive validate` answers the same without writing. `sync push` names each
refused record with its field and the same text. The `workflow` commands print
JSON with `error_code`, `field` and `message`. A field name that is not a plain
identifier, or that looks like a key, is not shown: its parent is named.

### Refused requests

A start, signal, decision, review, revocation, run control or read that is
refused prints why. `error_code` is the class, `reason_code` the stable reason,
`field` the request field or the policy field it is about and `message` one
sentence for people:

```
$ limacharlie workflow run start triage --inputs-file inputs.json --idempotency-key case-7
{"error": "budget_exceeded", "status": 429, "message": "max_starts_per_hour is reached: the policy allows 100 runs an hour", "error_code": "budget_exceeded", "reason_code": "LIMIT_REACHED", "field": "max_starts_per_hour", "retryable": true, "retry_after_ms": null}
```

Use the codes in scripts, and expect reasons that this version does not list:
the service may add some. A caller that may start a workflow but not read it is
told which permission shows the reason. A sentence never repeats a value that
was sent. `unknown_fields` names the fields of the answer that only a later
version knows.

`ENGINE_OLDER_THAN_PACKAGE` (`unavailable`, retryable) means that the region runs
an older engine than the one that built the package, for example after a rollback.
Nothing has to be rebuilt: starts work again when the region is back on the newer
engine. Until then, runs in progress wait, up to their own deadline.

`CAPACITY_BUSY` (`unavailable` or `conflict`, retryable) means that the service had no room and did nothing. Send the same
request again after `retry_after_ms`, with the same idempotency key. A start gets it when the run would have to wait longer
than `max_start_delay_seconds` of the policy, see "Too many starts at once". `workflow publish` sends its request again by itself.

`NEWER_ENGINE` (`unavailable`, retryable) means the same for a run: a newer engine wrote its
state, so a signal, an answer, an approval or a cancel is refused, and nothing was done. The run can still be read. It
goes on when the region is back on that engine.

### Answers of a later service

The service can be newer than your version. An answer may then have a field
that your version does not know: the JSON output and the SDK show it as it was
sent, without a check. It may also have a value that your version does not know
in a field with a fixed list of values, for example a new kind of alert or
trigger. You then see that value as text, so a script that compares a state or a
kind needs a branch for a value that it does not know. Everything else is checked
as before. Two answers are refused instead, with `invalid_response`: a release
whose policy or bindings have such a field or value, because a person approves
them, and a package manifest. Upgrade to read them. For an error code that your
version does not know you get the code of the HTTP status, with the sentence and
the reason as they were sent. An unknown field never decides the exit status, the end of
a `--wait` or whether pages agree. Requests, records and project files with an
unknown field or value are always refused, so if you copy part of an answer into a
request (for example the `at` of a job), copy only the fields that you know.

### Optional release review

Review defaults to off. When required, a user or API key can inspect and decide with
**only** `workflow.approve`. The permission decides, so whoever saved the policy may approve
the release too when they have it. Give it only to those who should approve.
Use the release ID from activation status. Check the target's author,
package and `can_review`, then use the exact proof and revision returned.
`can_deny` says whether you may deny or revoke it. `http_calls` lists each call to an outside service
that the release can make: the connection, host, method and path, and the `token_host` to which
an OAuth connection sends its client's secret, or that gives a connection to AWS or Google its temporary
credential. A call to AWS has the `action` that it names. `role_arn`, `scope` and `subject` are those of the connection. A call of a step also has its fixed `headers` and its
`query`, where an entry without a `value` is filled by the run. A call that the code of an activity
makes has the `activity`, and `code_chooses` names what the code chooses by itself. `filled_headers` names the headers
whose value the run fills. For an international name, `host` and `token_host` have the `xn--` form that is called, and
`host_readable` and `token_host_readable` the same name in its own letters: read it beside the first, never instead. An empty
list says that the release makes no such call. When `http_calls` is absent, they were not recorded.
`credential_fields` names the fields of an answer that the workflow reads although they look like a credential.
`declared_read` marks a POST that the connection declares as a read: it runs without approval and may be sent more than
once. `changed_by` says who last changed that connection, and `path_unclear` that the path does not say that it reads.

The target also says what happened since the last approval, and stderr says it in words:

| Field | What it has |
|---|---|
| `policy_saves` | Who saved the policy, and what that changed |
| `approval_taken_back` | Who took back the approval of an earlier release |
| `renewed` | Nobody saved the policy for this release: the service made it again because the `records` in it changed, such as a connection or a Secret. With `child`, the policy of that child workflow names the record. `more` counts those left out |

When another record changes before the review, a new release takes the place of the one that waits. One approval is still enough.
`review approve` of the release before is refused with `STATE_CHANGED`: look at the one that waits now with `review list`.

```bash
limacharlie workflow review target --release-sha256 "$RELEASE"
limacharlie workflow review approve --release-sha256 "$RELEASE" \
  --proof-sha256 "$PROOF" --expected-revision "$REVISION" --idempotency-key "$REVIEW_KEY"
```

Use `review deny` or `review revoke` with the same flags and a separate key
for a different decision. Both take `--note`, one line of at most 512 characters that says why. It is shown as `review_note`
beside `reviewer`, and `status get` has it while the release is denied or revoked. An approval takes no note. Refresh the target on conflict. Approval needs
no further Hive write. `review list` (SDK `list_reviews`) is the queue of
releases awaiting review; it needs `workflow.get` and `workflow_policy.get`.
Filter by workflow or pass `--state` for another review state.

`review deny`, `review revoke` and `policy revoke` take effect also when somebody changed the release or the
revocation since you read it. So do not compare the revision in the answer with the one that you gave: it can be any, also
a lower one.
`review approve` and `policy clear` need the current one.

While an update waits for its review, or after it was denied, new starts go on with the release before it, under what
both policies allow. So what the update takes away is gone at once, and what it adds waits for the approval.
`status get`, `status list` and `fleet status` have that release in `standing`: its `release_sha256` and
`package_sha256`, since when new starts use it (`since_ms`), its own `state` and `reason`, and in `lost_triggers` the ways
to start it that the update took away. `state` and `release_sha256` beside it are those of the update, and
`waiting_since_ms` says since when it waits. `status get` and `status list` also have `renewed` when the service made the
release that waits because records changed. Without `standing` nothing starts until the approval: for the first release,
and when the update was saved while the workflow was paused or turned off. A policy that takes something away that the running release needs is written with the warning
`running_version_loses`, which says what stops.

`live_since_ms` says since when new starts use the release that is live: the last approval, resume, lift or save that made them use it.
`status get` says it in words, and so does `history` for the live one of its releases.

To look at a version before anybody approved it, `package find --package-sha256 HASH` takes the `package_sha256` of the
workflow or of its policy. The `artifact_sha256` of the answer is what `package plan`, `package blob` and `package download` take.

### Diagnostics and runs

`authoring catalog` returns the pins and the list of starters. With `--generation newest`
or `--generation ID` they are those of that [generation](#generations), and
`generations` lists all that the region builds with. `authoring starter --name NAME`, with
the same `--generation`, returns the files of one starter in base64. For low-level publication,
use `package upload` for source, project, source tree, both locks, suite and
wheels, then `builds compile` with the upload ID and source digests. The
service generates the plan and source map. For optional tenant diagnostics,
use `package test` with the artifact digest, an idempotency key and optional
non-secret `config` and child release IDs. Inspect the results with
`builds report` and the frozen selection with `release details`.

Start a ready workflow with `run start demo --input-file event.json
--idempotency-key "$RUN_KEY"`. With `--wait 600` the command waits until the run has
ended, at most that many seconds, and prints the run with `ok`. The exit status is 0
when the run completed, and 4 when it did not, or when the time was up first
(`wait` says why: `wait_timeout`, `unavailable`, `limit_reached` or `refused`). The run
goes on then. When the run waits for a person, stderr names the command for it, and the wait goes on.

Follow the receipt with `run get`,
`run jobs`, `run events`, `run graph` (per-step counts) and `run io`, which
shows what a step took and returned. For a step that ended `http_refused` or `extension_refused` it shows in `response`
what the service or the extension said, in the form that a handler of the flow gets. Give that step with `--step-id` when the
job went on after it: to a handler, or to the `raise` that ends one. `run get` prints the whole command for a run that failed
this way. `run io` needs the permission
`workflow.evidence.get`, and a policy that had `inspect_step_values: true` and
`inspect_seconds` when the run began: it works for that many seconds from the begin. Without values, `reason` says why:
`inspection_disabled` (the policy did not let anybody see them), `inspection_no_time` (it kept them for 0 seconds) or
`inspection_expired` (the time is over). When a run failed
because a value is missing or does not fit its schema, the `detail` of the step
that failed names that value, in `run events` and `run jobs` (add `--output
json` or `-W`: a table cuts it). For some refusals the `detail` is a fixed
sentence with a `detail_code`: `message_not_found` (the organization has no
email with this ID, or has it no longer), `mail_not_enabled` (email security is
not enabled for the organization), `service_not_configured` (the notification
service is not set up to send), `adapter_unheld` (no host has taken the
adapter yet) and `identity_denied` (the key of the workflow lacks a permission
that the step needs, or the organization is on hold). A job that failed has a `failure`: one
sentence, the file and line of the step and of its activity, and for a map with
too many items how many there were. When your code raised, it also has the
`exception_type` and up to 8 of your own lines that led to it (`frames`). Run approvals and recovery are separate from
release review.

When the last step of a run failed or was blocked, and is a read or Python, `run recover --run-id ID` tries it once more and the run
goes on from there, up to 4 tries in all, more for a step that polls. The job has `can_recover` while the service takes that, and
`run get` then prints the command. The service can still refuse it when something changed since, or when the workflow has as many active
runs as it may. Without `can_recover` it would refuse it, for example because the workflow was stopped since, the policy no longer allows
the step or the run has no time left, or it had no time to find out: `run recover --run-id ID --job-id JOB` asks it all the same. The command needs
`workflow.run.get`, `workflow.approve` and `workflow.exec`. It reads the job from the run, and prints what it sends on stderr:
after an uncertain outcome send exactly that again with `--file`.

When a flow waits in `w.signal`, answer it with `run signal --run-id ID --name
NAME --value-file answer.json`. The run's next wait for that name gets the value.
When no step waits for it yet, the run keeps the value: the receipt has
`kept: true`, and a line on stderr says so. A run keeps at most 8. One more is refused
with `TOO_MANY_WAITING`, and a name that the run does not wait for any more with
`NO_SUCH_WAIT`. The command prints a new idempotency key on stderr before it sends. After an uncertain
outcome repeat it with `--idempotency-key KEY`: the same request gets the first receipt.

The flow gets the value and who sent it: `answer["value"]` and `answer["answered_by"]`, which is `user:<user ID>`,
`apikey:<key ID>`, or `None` for an answer through the workflow's webhook. An approval has `approved_by`, the list of
all who approved, and a denial `denied_by`. They are the same names as `decided_by` in `run events`, never an email address.

To choose one of several waiting steps, add `--step` or `--job-id`. The step must wait
now (`run jobs --state signal`). The command then reads the waiting job, its step and its revision
from the run, and prints them on stderr as one line of JSON with the key. To repeat it, save
that line in a file and give `--file FILE` in place of `--step`, `--job-id` and
`--idempotency-key`. In the SDK, `waiting_signal(run_id)` returns these three fields.

When the flow bound an outside name with `w.reference`, answer by that name. You do not need the
run ID:

```bash
limacharlie workflow run answer --workflow ticket-watch --kind ticket --reference SEC-42 \
  --name ticket_update --value-file reply.json
```

It needs `workflow.run.get` and `workflow.exec`, and the receipt has `kept` as above.
`NO_SUCH_WAIT` says that no live run holds the reference, or that it does not wait for
the name any more. An answer never decides an approval: use `run decide`. In the SDK
this is `Workflows.answer`. A service without a LimaCharlie key posts the answer to
`/v1/workflows/OID/answers/webhook`, signed with the webhook secret of the policy:
`limacharlie.sdk.workflows.answer_headers` makes the headers.

### Find the runs that wait for a person

```bash
limacharlie workflow run list --state needs_person --all
```

These are the top-level runs in which, at any depth, a step waits for an approval or a signal, or the
outcome of an action is to be settled. A run is listed once, and leaves the list when its last wait is
answered or expires. `--workflow`, `--source-oid`, `--from-ms` and `--until-ms` narrow the list. A page
can be short or empty and still have a `cursor`: `--all` follows them.

`waits_for` of each run says what it waits for: `approval`, `signal` or `outcome`, or several of them.
`unknown` is an approval or a signal that began to wait before the service kept the kind. `run get` has
the field too, and so has each run that has not ended in any other list. It is empty when the run
waits for no person, but for a time, a sandbox or a service, and it is missing when the service could not tell, such as for a run with more than 10,000 waits. stderr says both in words.
A run whose content you may not see (`content_withheld`) has none. To list only some of them, and to count them all:

```bash
limacharlie workflow run list --waits-for approval --waits-for outcome --all
limacharlie workflow run list --wait-counts --limit 1
```

`--waits-on caller` leaves out the approvals that you may not decide now, and `--waits-on others` lists the runs that wait
for an approval and for none that you may decide. An approval of which the service cannot tell is in the first list. A signal
and an outcome are listed as `--waits-for` says, so with `--waits-for approval` no run is in both lists. With
`--waits-on others --waits-for approval --waits-for outcome` the list also has the runs with an action to settle, as long as no
approval in them is for you.

An action whose outcome nobody knows is in `pending_outcomes` of its run in the list, at most 5 of them, for a caller who may
say what happened. Each has the `operation`, its target, and the `job_id` (with `run_id` for one of a child run). stderr has
the `run reconcile` command for it. `more_outcomes` says that there may be others: see `run jobs --state needs_resolution`.

These options set `--state needs_person` by themselves. A run with a wait of `unknown` kind is in the list
for `approval` and in the one for `signal`. `wait_counts` has the number of `runs` for each kind, and
`approval_or_outcome` counts a run with both once. `on_caller` and `on_others` split the number for `approval` as
`--waits-on` does, and `on_caller_or_outcome` and `on_others_or_outcome` are for `--waits-on` with both kinds. `incomplete` there means that there are at least that
many, so 0 with `incomplete` does not say that there are none. Without `wait_counts` in the answer, the service
could not count this time, and the list is good all the same. The counts follow `--workflow`, `--release-sha256`, `--source-oid`, `--from-ms` and `--until-ms`, but not
`--waits-for` or `--limit`. In a region whose service is older, the command fails with
`this region does not support waits_for yet` (or `wait_counts`): it never lists runs that you did not ask for.

`--order wait_oldest` lists the run that waits longest first, and `--order wait_newest` the one that began to wait
last. Both set `--state needs_person` too. `waiting_since_ms` of a run then says since when. `run get` and the list in
its default order have it as well, for the oldest wait that still goes on. It is missing when the service cannot tell. The service sorts a
limited number of waits, those of the runs created last. When there are more, the answer has `incomplete: true` and
stderr says so: narrow the list with `--workflow`, `--from-ms` or `--until-ms`. A cursor belongs to one order.

`run jobs --run-id ID --state approval` shows until when the step waits for an approval and, to a
caller with `workflow.approve`, whether they voted already (`voted`). `run approval` shows what to
approve, and `run decide` decides it:

```bash
limacharlie workflow run approval --run-id "$RUN_ID" --approval-id "$APPROVAL_ID"
limacharlie workflow run decide --run-id "$RUN_ID" --approval-id "$APPROVAL_ID" --intent-sha256 "$INTENT" --decision approve
limacharlie workflow run decide --run-id "$RUN_ID" --approval-id "$APPROVAL_ID" --decision deny --note "Not during the freeze"
```

`run approval` shows the operation and its values, such as the extension, the action and the data of an
`extension.request@1` or the host of an `http.send@1`, and prints the whole command that decides it. `--decision approve` needs
the `--intent-sha256` of that command, also in a `--file`. It says which action you looked at, and the lists of runs do not
show it. A denial sends nothing out and does not need it.

`cannot_send` says that an approval would send nothing, because the service does not take a value of the request. `why` is
`empty`, `slash` (a slash or a backslash in the value), `dots` (a part of the path that is `.` or `..`) or `other`, and `param` names
the value when the service can tell. Once approved, the step ends with `invalid_request`.

`cannot_approve` says that nobody can approve this as things are now, and that it can only be denied. With `connection_changed`, the
connection of the action or its Secret was changed, replaced, turned off or deleted after the run began, or has expired, and an approval is
refused with `CONNECTION_CHANGED`. Only when the same record is on again, unchanged, can it be approved again. `may_decide` then says whether you may deny it. If the action is still needed, start the workflow again.

A denial can say why with `--note`, one line of at most 512 characters. `run events` shows it as
`decision_note` beside `decided_by`, and so does `run jobs` until the workflow goes on after the denial. No workflow can read
it. An approval takes none.

Each of the `pending_approvals` of a run, and `run approval`, say in `may_decide` whether you can decide now.
When you cannot, `cannot_decide` says why, and so does the refusal of a decision (`DECIDER_NOT_ALLOWED`):

| `cannot_decide` | Why |
|---|---|
| `not_listed` | The policy names others as its `approvers` |
| `not_yet` | The approval is escalated to you later: at `may_decide_from_ms` |
| `already_voted` | You voted on it already, with any of your keys |
| `unnamed` | The service cannot tell who you are |

Without `may_decide` the service does not know, which does not mean no. stderr says all this in words. When no policy
lists `approvers`, there are no `deciders`: everybody with the permission `workflow.approve` may decide then. In a list of
runs, `deciders` of an approval has at most 5 of those who may decide it now, and `deciders_more` how many others there are.

`run decide` reads the job, its revision and what the action would do from the run, which needs `workflow.run.get`. In
the SDK, `waiting_approval` returns these for `decide`: take the `intent_sha256` of the `get_approval` that you showed. A
decision about another action than the one of `--intent-sha256` is refused. When the approval no longer waits, the refusal (`denied`) has the
`reason_code` `APPROVAL_DECIDED`, `APPROVAL_EXPIRED`, `RUN_CANCELLED` or `RUN_ENDED`. Without a `reason_code`
the service does not say which it is: the approval no longer waits, or you may not see it. In a terminal,
the values of the action (`fields`) are below the table, and nothing of them is cut. `reason` is why the workflow asks:
its `text`, and in `parts` which pieces of it are values of the run. `deciders` says who may decide when the policy names
its `approvers`. `filled_headers` of an `http.send@1` names the headers whose value
the run fills. For a signal see `run signal`, and for an action whose outcome
nobody knows see [below](#say-what-happened-when-nobody-knows).

### Find a run by what it is about

```bash
limacharlie workflow run list --find ws-14 --all
limacharlie workflow run list --find 4411 --find-in case --workflow contain-host
```

A run has a `subject`, such as `Isolate ws-14`, in `about`, with the sensor, detection and case that it is about.
`--find` lists the top-level runs of which the text is the whole subject, a word of it, or a whole host name, sensor ID,
key, detection ID, case number, rule or person. Case does not matter, and a part of a word does not match. A child run
brings up the run that started it. `--find-in` looks in one of them only: `subject`, `key`, `sensor`, `detection`,
`case`, `rule`, `started_by` or `decided_by`. Both go with `--workflow`, `--release-sha256`, `--source-oid`, `--state`,
`--from-ms` and `--until-ms`.
A search reads the runs in parts: a page with a `cursor` can be short or empty, and the rest may have no run that
matches. With `--all` it goes to the end.

A search for a host or a case also finds the runs that changed it, if you have `workflow.approve`. Without it the answer
has `changes_not_searched`, and stderr says so: an empty list then means that no run is about this host or case, and
not that no run changed it. The field says nothing about whether there is such a run. An older service leaves it out.

The author writes the subject in `workflow.toml`, and can name the sensor, the detection and the case:

```toml
[about]
subject = "Isolate {input.hostname}"
sensor = "input.sid"
```

Without it, a run has the subject of the run that started it, the host of its event or its key. Everybody who can
see runs sees the subject.

Subjects can hold text from an event, which somebody else chose. Treat them as text.

### See what a run changed

```bash
limacharlie workflow run changes --run-id "$RUN_ID" --all
```

It lists every action that the run and the runs below it sent out, the oldest first. `state` is `applied`,
`not_applied`, `in_progress`, `unclear` (nobody knows whether it happened) or `already_done` (another run did it, named
in `made_by_run_id`). `by_person` says that somebody settled it. `maker_unknown` says that the change is there, but that
the reply to the request was lost, so nobody knows whether this run made it. `undo` is the promised action that takes
the change back: `owed` with its time in `due_ms`, `running`, `done`, `needs_person` or `not_needed`. `ai_asks` names the AI
questions that the change may depend on. `counts` are those of the whole run on every page. `complete: false` means
that the run began before the service kept this list, so there may be more. `at_least: true` in `counts` means that the
service stopped counting early: there may be more of each than it says, also where it says 0. Read every page then, also
after a page that is empty but has a `cursor`. Without `workflow.approve` a change has
`targets_withheld: permission` in place of its target. With `restricted_run` an access tag (`acl:`) restricts the run, and the target is hidden
from everybody whom the tag does not let in.
For a call of an extension, `extension` and `action` say what was called, and the table shows them as
`ext-name/action` in place of `extension.request@1`. The approvals that wait and `held list` do the same.

A cancel, a stop, a revocation and the deadline of a run take nothing back: what the workflow already did stays done,
and hosts that it isolated stay isolated until someone reconnects them. `host_isolated` marks the isolation of each host
that the run did not reconnect, and `counts.hosts_isolated` counts them. It is about what the run did: the sensor itself
says whether somebody reconnected it since. To list only these:

```bash
limacharlie workflow run changes --run-id "$RUN_ID" --hosts-isolated
```

`run get` names them on stderr when the run was cancelled, failed or was cut short in another way. In a project,
`workflow test` ends with the steps whose host stays isolated.

### Find the step that failed

`run get` says what a run is about: its subject, and the sensor, case, detection and event as far as they are known. It
names the step of a run that failed, was blocked, ran out of time or has an unclear outcome: its place in
your code, the reason, and the command to go on with. For more than that, look at the steps yourself.

Every command about one run also takes its ID without the option: `run get "$RUN_ID"` is the same as
`run get --run-id "$RUN_ID"`.

The step that failed is not always the last one: it can be in a map item or in
a child run. Ask for each state that means something went wrong: `failed`,
`blocked`, `timed_out` and `needs_resolution`. If none of them has a job, look
in two more:

- `subflow`: a step whose child run needs resolution keeps waiting in this
  state, while the run itself says `needs_resolution`. Go on in the child run.
- `cancelled`: the steps of a run that was cancelled.

```bash
limacharlie workflow run jobs --run-id "$RUN_ID" --state failed --all
```

`--state` looks in the whole run. A step whose denial or missing answer the flow caught
(`except Denied:`, `except NoAnswer:`) is not such a job: `run graph` counts it under
`branches`, as `denied` or `timed_out`. Nor is a step that failed when the flow has an
`except Failed:` for it. `run graph` counts it under `error` and has the reasons in
`handled_failures`, `run events` has the reason in `failure`, and the run ends as `completed`
with `handled_failures`: how many, and the step and reason of the first. `run list
--handled-failures` finds these runs, and `health list` counts them apart from the failed
ones. `run list --state failed_any --top-level` lists the runs that the failure counts of
`health get` count, newest failure first, also those that somebody resolved since (`--top-level` may be
left out). With
`--failed-from-ms` set to `day_counted_since_ms` it has the runs of `failures_last_day`.

A run that ends because a person denied its approval has not failed: the approval did its job. A table shows it as
`denied (blocked)`, and in JSON `state` is `blocked` and `reason` is `denied`. `denied_step` is the step that the person
denied, also in a map or in a child run, and `run get` names it on stderr. `run get` exits with 0 for it. It is not in
the failure counts, not in `run list --state failed_any`, not in `fleet attention --kind failed`, and sends no
message of `monitor.failures` and no `workflow_run_failed` event.
`denied_last_hour` and `denied_last_day` of `health get` count these runs, and `run list --state blocked` lists them with the
others that are blocked. What the policy refused (`authorization_revoked`) is still a failure. `run start --wait` exits with 0
only for a run that completed, so not for a denied one.

A job or event of a call to an outside service has the host, method, path, status and duration in `call`. `use` of an
event is what its step does, such as `http.send@1`. A step that
started a child run (`w.subflow`) has the ID of that run in `child_run_id`, and
the table lists these IDs in full. Use the ID as the next `--run-id`, and
repeat until you reach the step that failed. For its values, `run io` needs the
full `job_id`: a table cuts it, so add `-W` or `--output json`. With `--step-id`
it reads another step of the same job. The reason `not_evaluated` means that the
step has no value there: it did not run, or ended without a value and without a `response`. `run graph` gives at most 5
`child_run_ids` per step: first the children behind a failed step, then those
still going. `child_runs` says how many runs the step started. To list all the runs that a run started
itself, in the order of its history:

```bash
limacharlie workflow run list --parent-run-id "$RUN_ID" --all
```

The option goes with no other filter. `not_kept` counts the child runs whose own record is no longer kept: they are not
in the list. An event of a run's history is kept for 60 days. For a run that began earlier the list is refused with `HISTORY_GONE`
(`not_found`), and `run graph` has `incomplete: true`: every count there is at least what it says.
In Python use `service.pages("list_runs", parent_run_id=run_id)`: a page can be empty and still have a `cursor`, and
`not_kept` is about its own page. `HISTORY_GONE` can come after the first page: then the list is not whole.

Reading a child run needs the same `workflow.run.get`.

The items of a map are shown with a hash of their key, such as `each[3f2a]/close`. `run jobs --run-id ID --labels` shows the
keys that the author of the workflow gave them, such as a host name, and has them in `item_labels`, the outermost map first. A key is a value
of the run, so this needs `workflow.evidence.get` and a policy that lets people see values, as `run io` does, and the audit log has
each request. When the keys are not there, the jobs are still printed without them, and stderr says why. The exit status is 4
when the request for the keys was refused or failed, and 0 when the policy of the run keeps no values.
`run item-labels --run-id ID --job-id JOB` returns only the keys, for up to 100 jobs.

A job that waits for a child run, or ended with it, says in `blocking_child`
which state that run is in, why, and which of its steps failed. `run list` and
`run get` have in `failed_at` the step that failed (`step_id`) and what it calls (`use`), with the `attempts`
of the run, and when it started and ended. `run list --from-ms A --until-ms B` lists the runs created
from A until just before B. In `run list`, a caller with `workflow.approve` also sees
the `pending_approvals` of each run. One with a `run_id` belongs to a child run: read and
decide it with that ID. `more_approvals` says that the list may not hold all of them. For an action
on a sensor, `target_sensor` has the `sid` and the `hostname` that the sensor had when the approval was
asked for. `run approval`, `run get` and `run list` also print both on stderr, with "host name
unknown" when it could not be read. A sensor chooses its own name and two can have the same one, so
decide by the ID. `run approval` lists in `failed_inputs`
the steps that ended without a value, and whether the action is computed from
them, so that a reviewer knows what is missing. `inputs_checked` says that the
service looked. All these fields are absent when they are not known.

In these tables `--fields` and `--sort-by` take the names of the columns
(`step`, `state`, `reason`, `job_id`, ...). `--filter` and the other output
formats work on the JSON document.

Without `--all` you get one page, and a line on stderr says when there is more.
With `--state` a page can be short or empty and still have a `cursor`: only a
page without one is the last. If a later page fails, `--all` prints what it
read, then the error and the `--cursor` to resume from on stderr, and exits 4.
In Python use
`service.pages("list_jobs", run_id=run_id, state="failed")`.

### Say what happened when nobody knows

An action whose answer never came leaves its job in `needs_resolution` with the reason
`outcome_unknown`. It is never sent again. Look at the destination, then say what you found:

```bash
limacharlie workflow run jobs --run-id "$RUN_ID" --state needs_resolution
limacharlie workflow run reconcile --run-id "$RUN_ID" --outcome not_applied --evidence-ref SEC-42
limacharlie workflow run reconcile --run-id "$RUN_ID" --step send_ticket --outcome applied \
  --answer '{"json": {"id": "7"}}' --evidence-ref SEC-42 --note "Found the ticket"
```

For an `http.send@1`, `address` of the job is the path and query that went out, in parts, and the table shows it on one
line. `filled` marks what the run filled in, and a credential is `[REDACTED]` (`hidden`). It needs `workflow.approve`:
without it the job has `address_withheld`. `address_omitted` means that the page was full: add `--all --limit 1`.
`ended_ms` of a job says when its step ended. With the `detail_code` `not_checked` nothing checks any more what became of
the action, because the run or the step was over: look at the destination yourself.

- `--outcome not_applied`: it did not happen. The step ends as `failed` with the reason `not_applied`,
  and an `except Failed` around it takes over. Without one the run fails.
- `--outcome applied`: it happened, and the run goes on. When the flow reads the answer later, enter
  it with `--answer` or `--answer-file`: a JSON object in the shape of the action's result, such as
  `{"json": {"id": "7"}}`, or the callback's value for an action with a callback. The job's
  `answer_fields` lists what the flow reads, with the `pointer` of each field and its `schema`. The pointer `""`
  means the whole answer. Without `answer_fields`, `applied` needs none. You never have to make up a value that you
  don't know:
  - `required`: every path that the run can still take reads it. An answer without it is refused.
  - `some_paths`: only some paths read it. The answer can lack it. `answer_missing` of the receipt then names it, and
    a run that takes such a path fails there with `invalid_input`. Of a list or an object that the flow takes whole, you can
    enter a part: `answer_missing` names it too, and the step gets that part.
  - Neither: the flow has a default for it.
  - `members`: what later steps read below that place, and have no default for. Like `pointer`, they count from the start of
    the whole answer: `/json/ticket/id` for the field `/json/ticket`. An answer without one of these is refused.
- `--outcome lookup`: the service looks again what became of the action, and settles it if it can tell. A job with
  `can_check_again` takes it, and `run jobs` names those. Others, such as an `http.send@1`, have nothing to look at.
- `can_go_on` of the job says that the run goes on from this step once you settled it. Without it the run was stopped or
  is out of time, or its package is gone: what you say is only recorded.
- `--note` is for any of them, and the run's history shows it.

`run reconcile` reads the job, its revision and the action from the run. When several actions are open,
choose one with `--step`, or with `--job-id` for an item of a map. In a script that already has the job,
give `--job-id`, `--at-file`, `--effect-id` and `--expected-revision` instead. What it sends about the job is printed on
stderr first: after an uncertain outcome send exactly that again with `--file`. The command never
prints the answer, and the history has only the names of its fields: `finding` of the job and the event
says who found what, when and with which `evidence_ref`. `contradicted` there means that the
destination answered later and said otherwise, and `findings` of the run counts both.

`REQUEST_INVALID` on `answer` names a field that is missing or does not fit, and nothing changed.
`STATE_CHANGED` on `effect_id` names the run that sent the action: settle it there. A run that waits for that
action, and requires a field that nobody entered, then has the reason `answer_needed`: send `applied` with the
answer for its own job. `STATE_CHANGED` on `outcome` means that the destination's own answer says it was
applied: send `applied`.

When a service answers 429 to an `http.send@1`, nothing was done, and the run sends the same request
again by itself: as late as `Retry-After` says, or after 10 seconds and then ever longer. The job is
`ready` with the reason `rate_limited` meanwhile, and `resend` says how often it was tried and when it
goes out again. The step's `timeout_s` is the limit: then it fails with `rate_limited`.

A `w.poll` step asks a read again until its answer is ready. Between two checks its job is `ready` with
the reason `not_ready`, and `run jobs` shows the number and the time (`next_check_ms`) of the next check.
When the step's `timeout_s` passes, it ends as `timed_out`: `not_ready` when the service answered, and
`unknown` when no check got an answer. `detail` names a field that the last answer did not have.

### Decide what waits after a restore

When the service was restored from a backup, nobody knows what the runs did between the backup and the restore. So most
writes of a run from before the restore wait for a decision: they may have been done already. The job is in
`needs_resolution` with the reason `restored`, and waits until somebody sends or drops the action, at most until
`restore_hold.ends_ms`. New runs, waits and reads go on as always.

These go out without a decision:

- `cases.create@1` and `cases.note@2`: Cases takes the same one only once.
- A write whose approval was given after the restore. The approval says that the run is from before it.
- What a run undoes of its own changes. It is asked first whether the change is still its own.
- An `http.send@1` whose outcome was being checked when the backup was made, on a connection with `idempotency_header`.

An empty list does not say that nothing happened in the time that the backup does not have. A run whose time was over at
the restore ended as `timed_out` and has nothing in the list, although its last action may have gone out. `run get`
says of every such run that it is from before a restore.

A run that begins after the restore for something new sends its actions at once, and three things of the lost time are not
there for it. A table is as it was at the backup. An operation key that was used since is free again. And a start that
somebody sends again, because the first answer got lost, is a new run, also with the same idempotency key: look first
whether the first one did its work.

When the service is restored once more, what still waits gets a new `ends_ms`, and what was decided about many after the
first restore does not count any more.

```bash
limacharlie workflow held list                                   # your organization
limacharlie workflow held list --group "$GROUP" --all            # or --oid, --oids FILE, --all-orgs
limacharlie workflow held send --run-id "$RUN_ID"                # one action
limacharlie workflow held drop --run-id "$RUN_ID" --step reconnect --reason "The host is still infected"
limacharlie workflow held send --workflow contain-host --group "$GROUP" --reason "Checked with the customers" --dry-run
limacharlie workflow held drop --everything --all-orgs --reason "All done by hand" --reconnect-file reconnect.sh
```

- `held list` shows the actions that would reconnect an isolated host first, in a table of their own: the host stays
  isolated until somebody decides. `totals`, `orgs`, `unknown`, `not_allowed` and the exit status are as for
  `fleet stop-changes`. `restored` of an organization has the two times. It needs `workflow.run.get`, and the targets
  need `workflow.approve`.
- `held send` lets the actions go out. **Each of them may happen a second time.** An action whose approval has expired
  asks for it again first, and so does one of many whose approval you could not decide, or whose policy names
  `approvers`. That is why `asks_approval` is "at least". For one action whose approval you could not decide the answer
  is `DECIDER_NOT_ALLOWED`. When the evidence that a policy requires has expired, one action is refused with
  `POLICY_CHANGED`, and the step of one among many ends `blocked`.
- When the service refuses an action that was sent this way, its outcome stays unclear: it may have been done before the
  restore. Look at its target. The step does not end as `not_applied`, and no `except Failed` takes over.
- `held drop` ends the steps, and no `except Failed` takes over. The reason is then `restored_unclear`: nobody
  knows whether the action was done. It can also mean that it was sent again and that this had no effect. The same happens at `ends_ms` without a
  decision. A host that a dropped action would have reconnected stays isolated until you reconnect it yourself. The
  command prints how. `--reconnect-file FILE` writes the commands of all hosts to a file, and more than 50 hosts need
  one. With `--quiet` the commands are only in the file, or on stderr when you name none.
- Both show first what they would do, the hosts at the top, and ask. `--dry-run` only shows it. With `--yes` they look
  too, and send nothing when that fails or when the list of what waits cannot be read to its end. They send only to the
  organizations whose actions they could show. One whose region did not answer is `unknown` with the reason `NOT_SEEN`:
  nothing was sent there, so send the same again later. `--workflow` is about the runs of a workflow and those that they started. It
  also counts for what the same runs would send later. `--reason` is in the audit log of each
  organization. With `audit_missing` in a result the entry may be missing there: send the same again with the
  `--decision-id`, and what is missing is written. `result` alone says whether the decision was made.
- **A drop is final** for every held action that it covered. A later `held send --everything` sends nothing of it: it is
  only about what is held after the drop. When the service tells, the command says how many stay dropped, in the preview
  and after the decision (`already_dropped` in `results`, at most 1,000 for each organization). When it says nothing about
  them, nobody counted them. With an older service the list of what waits still has a dropped action until its step has
  ended.
  - After a drop of one workflow, a send of everything means everything but that workflow, also what it would send later.
    Only `held send --workflow NAME` changes that, for what is held from then on.
  - A drop after a send stops what did not go out yet, also what somebody approved after the restore. The numbers do not
    have these. A request that is on its way, or leaves within 2 seconds of the drop, is not taken back. When its answer is lost, it does not go out again, and
    the step waits until somebody says what happened (`needs_resolution`).
  - An approval that is given more than a minute after the drop lets that one action go out. `held send --run-id` for a
    dropped action is refused with `STATE_CHANGED`. When you want it after all, start a new run.
  - After another restore no earlier decision counts: what had not ended by then waits again.
- `held drop` for many does not begin when it cannot name every host that would stay isolated: nothing lists them
  afterwards. Look again, or decide about these actions one by one with `--run-id`.
- After a partial failure send the same command again with the `--decision-id` that it printed: nothing is done twice.
  The printed command has no `--yes`, because a group or a file can have other organizations by then: it shows them and asks.
  The exit status is 3 when nobody knows whether it worked somewhere or could look there, and 4 when it was not done
  somewhere. It is also 4 when the actions are dropped and the command cannot name every host that stays isolated, or
  cannot write the file again: `results` says what was done. The results are `decided`, `already_decided`, `not_restored` (nothing waits, because the region was not restored), `not_allowed`
  and `unknown`, whose reasons are those of `fleet stop`. With `KEY_REUSED` the ID belongs to a decision about something
  else, or to one from before another restore: leave `--decision-id` out to get a new one. Or nobody can read what it was
  for, and that decision may be in force: look at `held list` first. With `LIMIT_REACHED` too many decisions are in force
  there: decide about the actions one by one with `--run-id`. Or nobody can read these decisions. Then nothing that waits
  can be sent, and only `held drop` works, with `--everything` or `--run-id`. A drop of everything is always taken.
- When nobody knows whether the decision about one action worked, the exit status is 3 and the command prints itself with
  `--job-id` and `--effect-id`. Send that one again: it is about this action and never about the next one of the run.
- The file of `--reconnect-file` is written before anything is dropped, so it has the hosts whatever happens afterwards.
  After the drop it is written again, without the hosts of organizations where it did not work. It names these
  organizations and says `NOT COMPLETE` then. It must be a new file: nothing lists the hosts of an earlier drop again, so
  an earlier file is not replaced.
- When you looked at the destination and know what happened, use `run reconcile` instead, as above.

`run get` and `run approval` say when a run is from before a restore. In the SDK these are `held_action`,
`decide_held_action`, `fleet_held_actions`, `fleet_held_actions_pages` and `fleet_decide_held`.

### Keyed starts

`run start NAME --key HOST --delay 15m [--flush]` (SDK `start_run(key=,
delay_seconds=, start_at_ms=, flush=)`) batches starts per entity. The key
space is (workflow, source org, key). An event for a key that a run owns is
queued for it (`outcome: queued`); otherwise a run starts, held for the delay
while events coalesce (`outcome: started`). When `max_active` is full the
key waits for capacity (`outcome: pending`). `--flush` makes the start due
now and wakes an owner. The flow drains the queue with `await
w.collect(...)`. `queue list NAME` shows queue depths and pending keys and
`health get NAME` the backlog, lag and refusals. `needs_resolution` counts the runs with an action of
which nobody knows whether it was done, also those that ended, up to 1,000. It also has the starts and
failures of the last day, the latest runs (`recent_runs`; for `health list` add
`--recent-runs N`), what can start the workflow now (`triggers`) and
`rebuild_required`: the release was built for a version that the region no longer
supports, or supports only until `rebuild_by_ms`, so run `lock --upgrade`, build and release it again.
With `rebuild_by_ms`, its runs go on as before until that time. `blocking_child` names the child
workflow that keeps the release from running: `status get NAME` says why. The policy's `queue`,
`max_events_per_hour` and `max_events_per_source_hour` bound it; a start over
a limit is refused with a reason, never dropped silently.

The organization is told as well: its `deployment` stream gets one event `workflow_rebuild_required` for all the
workflows that run and need a rebuild. `state` is `first` when they come to need it, `14_days` and `3_days` when no more
than that is left, and `added` when more workflows came to need one, at most once a day. `workflows` names at most 100 of
them. `count` is how many there are, and 1000 means that many or more. They stop at `rebuild_by_ms`. A policy with a
`monitor.channel` that can send messages gets the same as a message, and `workflow monitors` then has an entry with the
reason `rebuild`.

### After a restore

When the service was restored from a backup, each organization with a workflow gets one event `workflow_restored` without
a `count` in its `deployment` stream. It says what the restore means for what you had forbidden. A stop, a revocation, a
denied release or a lower run budget stays in force, also when it was made after the backup. `forbidden_known_until_ms`
is until when that is known: one that was made later may be missing. What you had **allowed again** after the backup is
forbidden once more: `still_forbidden` names each one, at most 20, and `allow_again` says how to allow it again.
`tables_behind` names the tables whose records are not those from before the failure, and `tables_not_compared` those of
which nobody can say it. An event `workflow_restored` with a `count` is about the actions that wait for a decision.

### Late starts

When the workflow service of a region is away, the starts of D&R rules wait for it. A run that began
later than its rule asked has `late_ms`, in milliseconds, and the flow reads it as `trigger["late_ms"]`.
A scheduled run has it too: how much later than the time of its schedule it began. So has a run that a webhook started, when the
start had to wait for a limit of the workflow.
The policy's `max_start_delay_seconds` says how late a run may still begin: 7200 by default, at most
21600, and 0 for never late. A value from 1 to 59 counts as 60. An older start does not run, and the events `workflow_starts_late`
(`too_old`) and `workflow_trigger_refused` say so.

#### Too many starts at once

A region starts only so many runs a minute, and each organization has a part of that. While an organization asks for no more
than its part, nothing waits. Above it, its workflows share the part evenly. A workflow that asks for no more than its even
share does not wait, so a noisy workflow does not hold back a quiet one. Many quiet workflows that together ask for more
than the part do wait. The region grows with what is asked for, usually within a few minutes, and the part with it.

- A start of a D&R rule waits like a late start. A rule's start that would wait longer than `max_start_delay_seconds` is lost.
- A start of a webhook is accepted, and its run begins later: `not_before_ms` says when at the latest (sooner when there is room), and until then the `reason` of the
  run is `start_pace`, also when it was started with a delay. `run get` and `run list` show it. When the run would have to wait longer than
  `max_start_delay_seconds`, the start is refused with `CAPACITY_BUSY`.
- A few starts by hand or with an API key begin at once, also then. Above a few a minute they wait like those of webhooks.
  The answer to a start that waits has `not_before_ms` and the `reason` (`start_pace`, or `delayed` for `--delay`), and
  `run start` says both on stderr.
- Schedules and child runs do not wait.

The event `workflow_starts_late` with the `reason` `start_pace` says it once for a burst: `count` runs began at least a
minute late, `late_ms` is the longest of these waits, and `too_old` starts were dropped. `health get` has the numbers of the
last hour, `starts_held_last_hour` and `starts_dropped_last_hour`, and `slow_handoffs_last_hour`: the steps that waited
because the service was slow to send their request. Such a step tries again for 10 minutes, or for its own time limit when
that is longer, and then fails with `send_window_passed`: nothing was sent. So an action can go out some minutes late. A
cancel, a stop, a revocation, or the end of its approval or of the run still keeps it from going out.

#### Starts that wait for a limit

When a workflow reaches a limit of its policy, what happens to a further start depends on who sent it:

| Start by | `max_active` | `max_starts_per_hour` | `max_events_per_hour`, `max_events_per_source_hour` |
|---|---|---|---|
| a D&R rule | waits | waits | waits |
| a webhook | waits | waits | is refused |
| a schedule | waits | waits | has no such limit |
| a person or an API key (`run start`) | is refused | is refused | is refused |

One with a `key` waits for `max_active` whoever sent it. For an hourly limit it waits only when a D&R rule sent it.

A start that waits begins as soon as a run ends or the limit has room again, the oldest first. Nobody has to do anything.
The run has `late_ms`, how much later than asked it began. It waits up to `max_start_delay_seconds` of the policy, and then
it is lost, as when the workflow is stopped or paused or its run budget is used up before. With 0 it is refused at once. The answer to a webhook whose start waits has `outcome: pending` and no `run_id`,
because there is no run yet. Events of a key and starts without one that wait count together for `queue.max_total`.
When only an update that waits for its review allows a start, the start waits for the review and the others go on without it. It
begins up to about a minute after somebody approves the update, and it is dropped when somebody denies it. Events with a `key` wait
for a review in the same way, in the queue of their key. With `require_review` in the policy, no run gets an event that no approved
policy allows: `w.collect` leaves it in the queue, and takes the allowed ones behind it.

`starts_waiting_for_limit` in `health get` and `health list` has one entry for each cause that holds starts now, or held or ended
some that were lost: `limit`, `waiting`, `since_ms`, `expired_last_hour` (lost in this clock hour or the one before), `last_lost_ms`
(when the last of those was lost, which says whether it goes on) and, for
`max_events_per_source_hour`, `sources`, the source organizations that are over it (counting stops at 1,000). A start is lost
when it waited too long, when the last try to start its run failed, when a limit refused it at once, or when the workflow was
stopped or paused while it waited. `scope` says whose
limit it was, for the two that the organization can have too. stderr says in words what holds them and what to do:

| `limit` | What held or ended the starts | What to do |
|---|---|---|
| `max_starts_per_hour`, `scope: workflow` | the hourly limit of the workflow | raise it in the policy, or make the rule more exact |
| `max_starts_per_hour`, `scope: organization` | the starts of an hour that the workflows without a limit of their own share | give the workflow its own `max_starts_per_hour`, or find the one that used them up |
| `max_events_per_hour`, `max_events_per_source_hour` | an hourly limit of the policy | raise it, or make the rule more exact |
| `start_pace` | the organization asks for more starts than its part | nothing, they start later; to lose none, raise `max_start_delay_seconds` |
| `max_active` | as many runs as the policy allows at once are or were under way | raise it, or make the runs shorter |
| `review` | only an update of the policy allows them, and it waits for its review | approve or deny the update (`review list --state awaiting_review`) |
| `queue_full` | the queue of the workflow, or of one of its keys, was full | raise `max_active`, `queue.max_total` or `queue.max_per_key` |
| `run_budget`, `scope: workflow` | the workflow used up its runs of the month | raise the budget of the workflow (`budget set --workflow`) |
| `run_budget`, `scope: organization` | the organization used up its runs of the month | raise the budget of the organization (`budget set`) |
| `platform_delay` | no limit, but a fault or a delay of the service | nothing to change; to make up for a lost alert, start the workflow by hand |
| `stopped` | a person stopped the workflow while they waited | lift the stop, and start the workflow by hand for those that still matter |
| `paused` | the policy was paused while they waited | end the pause, and start the workflow by hand for those that still matter |

With `run_budget`, `platform_delay`, `stopped` and `paused`, `waiting` is 0: the entry is only about starts that were lost. The
event of a lost alert is still stored
with its sensor, and so is the detection when the rule reports one. Its values are the inputs for a start by hand.
With `review`, `waiting` stops at 10,000. Of events with a `key`, `waiting` counts the key once, and not each event. An entry shows
up to about 40 seconds after the first start began to wait, so a shorter wait may never be there.

`state` is `alerting` from the first start that has to wait because the limit is reached, as for every other limit. Alerts can
also wait while the limit is not reached: after an outage, its places are kept for new alerts, and older ones take what is left.
Then `state` stays `ok`, and becomes `alerting` once one of them expires.

The event `workflow_limit_reached` has `starts_wait: true` when starts wait and are not refused, and `workflow_starts_late` has
the `reason` `start_limit` for them. `fleet attention --kind start_limit` lists the workflows with such an entry, of all
organizations and for each cause.

#### Steps that wait for their turn

The workflows of an organization make at most 32 calls to LimaCharlie in a second. Calls over HTTP are not among them: they have
limits of their own. A step above a limit waits with the `reason` `capacity`, and its `detail_code` in `run jobs` says which one it is.
It makes its call when it is its turn, for as long as the run has time. Nothing is lost, and there is nothing to do.

| `detail_code` | Calls | At most |
|---|---|---|
| `calls_per_second` | all to LimaCharlie, for each organization that they go to | 32 in a second |
| `cases_calls_per_second` | all to Cases: `cases.*`, `jira.inspect@1`, `jira.sync@1`, and requests to its extension `ext-cases` | 5 in a second |
| `new_cases_per_minute` | those that open a case | 15 in ten seconds, which is 90 in a minute |
| `history_reads_per_second` | reads of stored events and detections: `event.around@2`, `detection.get@1`, `ioc.prevalence@1`, `entity.activity@1` | 5 in a second |
| `cases_busy` | those to Cases of all organizations in the region | 10 in a second, of which 3 are only for an organization's first call in the second |

A `cases.create@2` that first asks for an approval takes one of the 15 places when it asks, and another one when it opens the case.
The code of a Python step waits in the same way when it reads from LimaCharlie. When its time ends first, the read fails with
`capacity_busy` and the same `detail_code`.

### Starts that do not fit the workflow

A D&R rule can match an event that has no value for something that the rule hands over. What happens then is up to the
workflow's input schema:

- The schema does not require that input: the run begins without it. `inputs_missing` of the run names what was missing, by its
  place in the rule (`host`, `source.sid`, `hosts[1].name`), and `run get` says it on stderr. A list with a missing item is left out
  as a whole.
- The schema requires it, or the event has no value for the `key` of the rule: no run begins. A start never runs without its key.

A start whose inputs the schema does not take begins no run either. The rule's organization gets the event
`workflow_trigger_refused` for each of these. In the workflow's organization, `rule_faults` in `health get` and `health list` has one
entry for each reason: `reason`, `last_hour` (this clock hour and the one before), `last_ms` (when the last of these starts came),
`rule`, the rule of that last one, with its hive in front: `general.failed-login` is the rule `failed-login` in `dr-general`, and
`inputs`, the inputs that the last one was about. `rule` is not there when it is a rule of another organization. stderr says it in
words. With an entry, `state` is `alerting`. These starts are in no other number, such as `lost_starts_last_hour`, and there is no
failed run for them. A number can be up to a minute behind.

| `reason` | Why no run began | `inputs` |
|---|---|---|
| `input_missing` | There is no value for an input that the workflow requires | Those inputs |
| `input_invalid` | An input has another type or form than the workflow takes, is not in its schema, or the inputs are too large | That input. Not there when they are too large |
| `key_missing` | The event has no value for the `key` of the rule | Not there |

Trying again does not help. Give the value a default in the rule, let the rule match only events that have it, or take the input
out of `required` in the input schema.

A rule can also match and make no start at all, for example because a template of it fails, or because the event is restricted
content that must not go to this workflow. Only the rule's own organization sees these: in `workflow_trigger_refused`, and in the
errors of the rule.

`fleet attention --kind rule_fault` lists such workflows of all organizations. `workflow validate --rules` finds many of these
rules before they run: it warns when the `key` or an input that the workflow requires needs a field that an alert may not have. It does not check all that the service does.

### Connections that cannot sign in

A workflow whose connections cannot sign in stays `ready`, and `state` of its health stays as it is. `connection_problems`
says it, in `health get`, `health list` and `fleet status --health`, and stderr says it in words. `count` is how many
connections cannot sign in, and `code` is one of their codes: `credential_incomplete` (the secret is not what the
connection needs) or `token_refused` (the token service refused the client). A cause can follow after a dot, such as
`token_refused.invalid_client`, so compare the part before the dot. A later service may have more codes: they are
shown as they are. The field is not there when every connection can sign in, or when the service could not read it.
In `health get` and `health list` it needs `workflow_policy.get`.

`health get` names up to 4 of the connections in `monitor_warnings`, with what to correct. The field is what the last call
showed. After you corrected a secret, `health list` and `fleet status` still count the connection until the next call, or
until `connection check` or `health get` looks at it. After `token_refused` only a call or `connection check` can tell.

When `connection check` finds nothing wrong, `checked` says what that stands on. With `signed_in` the service took the
credential. With `form_only` the secret has the right form, and nobody asked the service: that is all a check can say about
a fixed key, so only a call can tell whether the service takes it.

While an update waits for its review, this and `rebuild_required` are about the release before it, which new starts use.

### Messages that nobody gets

`health get` and `health list` print a warning for each channel of the policy's `monitor` that can deliver no message
(`monitor_warnings`): the organization does not have it, or it is a web channel. Without `workflow_policy.get` you see the
rest of the health, and not these warnings. `state` is
then `alerting`. `workflow monitors` lists the alerts, the newest first. `message` says what became of the message, and with
`not_sent` or `unconfirmed` `detail` says why, where that is known. `outcome` says how the wait of an alert ended: `approved`,
`denied`, `answered`, `expired`, `run_cancelled`, `run_stopped`, `run_ended`, or `mixed` for several waits. `raised_ms` is
when the alert was raised, and `changed_ms` when `state` last changed. With `incomplete` the service could not read an alert
that belongs in the list.

A message that asks somebody to act and is lost for good is also the event `workflow_message_undelivered`, with `reason`,
`state` and `detail_code`. A D&R rule on it can tell somebody another way.

### Tables, flags and records

A flow reads and writes table records with `w.table_get`, `w.table_read`,
`w.table_write` and `w.flags`. A write commits with the step, exactly once.
From the CLI, `records put|merge|incr|delete` change one record and `records
get|list` read them. All of them need `workflow_policy.get` and
`workflow.evidence.get`, and a change `workflow_policy.set` too.
A flag flip is a records write, not a release:

```bash
limacharlie workflow records merge --table runtime_config --key flags --set shadow=true
```

`--set COLUMN=VALUE` parses VALUE as JSON when it can (`true`, `5`), and as a
string otherwise. `--if-etag` and `--if-absent` make the write conditional;
a failed condition writes nothing and exits 4 with `conflicts`. Each change
prints its idempotency key on stderr before it is sent; reuse it with
`--idempotency-key` if the outcome was uncertain. The SDK's
`change_records(ops=[...], idempotency_key=...)` applies up to 32 ops on up
to 4 tables atomically.

### History, rollback and fleet

`history NAME` lists the releases the policy retains (`keep_releases`,
default 10), newest first, also when the policy or its saved version is turned off or has
expired. `rollback NAME --back 1` (or `--to
RELEASE_SHA256`) writes the policy once: the chosen release's package,
profile and grants with today's live controls (`paused`, the `max_*` limits, `queue`,
`source_orgs`, `keep_releases`, `max_start_delay_seconds`, `owner`, `monitor`, `approvers`), conditional on the live
record. Nothing is uploaded. It prints the activation status after; when that
cannot be read, the policy is still written, and the state is `unknown` with
the reason. When the write itself fails, the error names the chosen
`release_sha256`: try again with `--to`, because `--back` counts from the
release that is live now. A release
older than `keep_releases` must be re-published from its commit. The SDK
helpers are `release_history`, `rollback_policy` and
`rollback_policy_document`.

`fleet status [--workflow W] [--package SHA] [--tag TAG] [--group G] [--oid OID ...]
[--all]` (SDK `fleet_activations`) lists which release each org runs, across
the orgs you can read with `workflow_policy.get`. Filtering is server side. An
org whose region gave no answer that could be used is listed as `unknown` with
`SITE_UNAVAILABLE`. With `NOT_SUPPORTED` its region cannot answer this yet: the
org may have workflows, and nobody read them. With `NOT_OPEN` Workflows is not
open in its region. A row also has the `profile`, its `profile_sha256`, and
`policy_sha256`, which is equal for two orgs whose policies grant the same; use
it only to compare, not to decide that an org needs a write. When a child
workflow is what keeps this one `blocked` or `revoked`, `blocking_child` names
it: look at that workflow next. With the reason `STALE_REFERENCES`, `stale_reference` names the record (`kind` and
`name`) that was removed or disabled, or a table that was made again or lost a column. `remedy` says what a person has to do, and stderr says it in words:

| `remedy` | What makes the workflow run again |
|---|---|
| `restore_record` | Restore the record of `stale_reference`, or enable it |
| `correct_record` | Correct that record: it cannot be used as it is |
| `save_policy` | Save the policy again to accept the change, or change what it allows. With `blocking_child`, that child workflow was changed |
| `publish_version` | The policy names another package than the published one. Publish that version again, or save the policy with the published one |
| `fix_child` | Look at the status of the workflow in `blocking_child` first, and at `allow_subflow` of its policy |
| `remove_access_tag` | Remove the `acl:` or `segment:` tag from the `workflow` record itself, or from its policy when the reason is `NOT_ALLOWED`, or `NOT_FOUND` with the policy in `record`: with such a tag it cannot run |

Without `remedy` the service cannot tell, or something else blocks the workflow: see `lift` and `reason`. A refused start, and every other
refusal that is about such a record, has `remedy` and `stale_reference` in its error too. `field` can have the name that the
workflow gives the record, such as `connections.crm`. `stale_reference` is the record itself, and of a connection whose Secret
cannot be used it is the Secret. With the state `disabled`,
`disabled_because` is `turned_off`, or `expired` with the time in `expired_at_ms`. `status list --expired` lists the
workflows whose policy expired, the last one first: `status list` alone does not have them. A workflow can take up
to a minute to appear there after its policy expired; `status get` says it at once. `status get` and `status list` have
these fields too. With `--health`, `last_reason` says why the last run ended as `last_state` says. `starts_last_day` and
`failures_last_day` count from `day_counted_since_ms` on: this clock hour (UTC) and the 23 before it. Without them nobody counted, which is not 0. With `last_day_at_least` there may be
more of both than they say, also where they say 0, and the table adds a `+` to both, such as `1200+ starts, 0+ failed`: ask for fewer workflows at once, or use `health get`.

With the reason `CANDIDATE_NOT_FOUND`, `version_because` says why the saved version of the workflow cannot be used: `turned_off` (its
`workflow` record is disabled: enable it), or `expired` with the time in `version_expired_at_ms` (save it again with a later expiry, or with
none). Without it the version is not there, or you may not see it. The refusal of a policy, when you save or check it, says it too.

`expires_at_ms` is when the policy expires, and nothing starts from then on. stderr says it in the last 30 days.
The event `workflow_policy_expiring` comes 7 days before, with the same `expires_at_ms`. At the end comes
`workflow_activation_changed`, with the state `disabled` and `disabled_because` `expired`. That event also has the state before it, in
`state_before`.

`--tag TAG` lists only the workflows whose record has that tag, in all of these orgs. A row has the `description` of the
workflow and at most 16 of its `tags`: with `tags_more` there are others, and `--tag` looks at all of them.

A page can be empty and still have a `cursor`: only a page
without one is the last. `--all` follows them. If the site of an org that a
page ended inside does not answer, `--all` asks again after 1, 2 and 4 seconds,
then lists the org as `unknown` and goes on with the others.
The exit status is 3 when an org is `unknown` for another reason than
`NOT_OPEN`, and stderr names it: nobody read it, so the list is not complete.
If a later page fails, for example over the request quota, it prints
the items it has with `"ok": false`, the `error_code` and `reason_code` of the
failure and the `cursor` to resume from, and exits 4, or 3 if an org is
`unknown`. The SDK's `fleet_pages`
walks the same way and yields each page. If a request fails, it raises the error
after the last page, so keep the items and the cursor of each page as it comes.
With a user API key or a login, both cover every org of the user, not only the
selected one. An org API key covers its own org.
An org where you lack `workflow_policy.get` is left out: stderr says how many there are, and the first page has
`asked`, `not_allowed` and `not_allowed_count`, as in `fleet attention` below.

To check a rollout, add `--expect PACKAGE_SHA256` to `--workflow W`. Each row on another package gets `behind: true`, and
`behind_count` says how many there are. stderr names them, and the exit status is 4. An organization without the
workflow has no row. When you name the organizations with `--oid` or `--oids`, without `--group`, those without it are
in `missing` and on stderr, and the exit status is 4 too. Otherwise stderr says how many of those that were asked these
are. Both need the complete list.

An update to the expected package that nobody has approved yet counts as `behind` too, when `standing` is on another
package, and the exit status is 4: `standing` names the release that runs until then. After the approval the organization
is no longer behind. An update that changes only the policy keeps the package, so it is not behind.

Without `--expect`, stderr says when the workflow runs from several packages. During a rollout in stages that is as it should be.

With `--health`, each row also has `last_run_ms`, `last_state`, `last_failed_at` (the step where that run failed) and `open_alerts`. That needs `workflow.run.get` in the
organization: without it the row has `health_withheld`. A row also has `connection_problems` when connections of the
workflow cannot sign in ([Connections that cannot sign in](#connections-that-cannot-sign-in)), and stderr says it. A row with a `stop` is a workflow that an emergency stop
holds. stderr says since when, by whom, why and how to lift it. `status get` and `status list` say so too.

`stop` is one of the stops that hold the workflow. `status get` has the others in `other_stops`, at most 16, and
`other_stops_more` says how many more there are: the workflow runs again once all of them are lifted. `earlier_stops` are
the stops that ended runs of the workflow and hold it no more, newest first, with who lifted each in `lifted`. What these
runs left behind is still there, such as an isolated host: `fleet stop-changes --stop-id` lists it. A stop stays in
`earlier_stops` for at least 30 days after it ended the last of these runs.

### Work in many organizations

All `fleet` commands take the organizations with `--group ID`, `--oid OID` (repeatable) and `--oids FILE`, a file with
one organization ID per line. Use a user API key or a login: an API key of an organization works in that organization
only. Permissions are checked in each organization. With a login or a user API key these commands need no organization of
their own: `limacharlie --oid` and `auth use-org` do not matter to them.

`fleet stop`, `fleet lift` and `fleet stop-changes` also take `--all-orgs`: every organization that you can access. The
command reads the whole list first and says how many there are. When it cannot read all of it, it stops there, and
nothing was changed anywhere. The result has each organization, also those where you lack the permission or whose region
did not answer, and the exit status is then not 0.

To see what needs attention:

```bash
limacharlie workflow fleet attention --all
limacharlie workflow fleet attention --kind waiting --workflow contain-host --group "$GROUP"
limacharlie workflow fleet attention --since 7d --all --output json
limacharlie workflow fleet attention --ends-first
limacharlie workflow fleet attention --by-workflow --since 7d --all
limacharlie workflow fleet attention --longest-wait
limacharlie workflow fleet attention --kind start_limit
limacharlie workflow fleet attention --kind rule_fault
```

`failed` are the runs that failed in the last 24 hours, or since `--since` (up to 30 days). `waiting` are the runs that
wait for an approval or an answer, and `unclear` those with a change of which nobody knows whether it happened: both
are listed however old they are. The table says since when a run waits, and `-` when the service cannot tell: that is
`waiting_since_ms`, and `at_ms` can be hours earlier. Without an option below, the rows are in the order of `at_ms`. `waiting_for` in `orgs` counts
what the runs wait for: an `approval` (split into `approval_on_caller`, those that you may decide or of which nobody can tell,
and `approval_on_others`; a row has `approval` when nobody can tell), an `answer` of a person, another `signal`, or `unknown`, which may need a person
too. A run with two kinds of wait is in both. `unclear_waiting_for` says the same of the runs in `unclear`: what they wait for
beside their outcome. No run is in `waiting` and in `unclear`, so the two together are all that wait for an approval. `failed_at` of a
failed run has the step where it failed. Each run in `waiting` and `unclear` has its own kinds in `waits_for`, the same words and
`outcome`. Where you have `workflow.approve`, `deciders` names up to 5 who can decide its approval that ends first, and `deciders_more`
says how many others can. `subject` says what the run is about: its subject, or else its host. `totals` has the
number of each kind. `at_least` says that counting stopped, so there may be more, also when a number is 0. When the
region of an organization does not answer, the command asks again for some seconds. Then it names the organization, lists
it in `unknown` and exits 3, because its rows and numbers are missing. The `reason` there says why:

| `reason` | Meaning | Exit status |
|---|---|---|
| `SITE_UNAVAILABLE` | The region gave no answer that could be used. Ask again later | 3 |
| `NOT_SUPPORTED` | The region cannot answer this yet. The organization may have workflows, and nobody read them | 3 |
| `ORG_NOT_IN_REGION` | The region does not have the organization, or is deleting it | 3 |
| `NOT_OPEN` | Workflows is not open in the region, so nothing is missing | 0 |

The command needs `workflow.run.get`. In the SDK these are `fleet_attention` and `fleet_attention_pages`.

`--kind waiting_for_sandbox` lists the runs with a Python step that has waited for a sandbox for more than 5 minutes, and
counts them. They go on by themselves, so they are in the list only when you ask for them. `workflow health get` has their number for one
workflow in `sandbox_waits`, and `sandbox_wait_since_ms` of a run and of its step says since when. An organization with more waiting
steps than a region reads is in `incomplete`, and the exit status is 4.

`--kind start_limit` lists workflows, not runs: starts by D&R rules, webhooks or schedules wait, or were lost in this clock
hour or the one before. See "Starts that wait for a limit". Such a row has `limits`,
and no `run_id`, `release_sha256` or `state`. It too is in the list only when you ask for it. `start_limit_lost` in `totals`
says how many of these workflows lost some. The others only have starts that wait, which can still begin.

`--kind rule_fault` lists workflows as well: a D&R rule matched, and what it handed over does not fit them, in this clock hour
or the one before. See "Starts that do not fit the workflow". Such a row has `rule_faults` instead of `limits`, and is in the list only when you
ask for it.

Three options put the most urgent rows first:

- `--ends-first` lists what waits, and the wait that ends first is at the top. When a wait ends while the command reads
  the pages, its run is listed once, with the end of its next wait.
- `--longest-wait` lists what waits for a sandbox, and the run that has waited longest is at the top.
- `--by-workflow` lists one row for each workflow that failed in an organization: its newest failed run, with the number
  of them in `runs`. Counting stops at 100, and `runs_at_least` says that there may be more. `totals.workflows` is the
  number of rows of the whole list.

A region reads a bounded number of runs for such a list. An organization that has more is in `incomplete`: its rows are
right, but others may be missing, also one that belongs at the top. stderr names it, and the exit status is 4. The same
list for this organization alone (`--oid`) reads more, and the list without the option has all of its runs. In the SDK
the options are `order="ends_first"` with `kinds=["waiting"]`, `order="longest_wait"` with `kinds=["waiting_for_sandbox"]`,
and `by_workflow=True` with `kinds=["failed"]`.

In the SDK, `count_kinds` says whose numbers the first page has. A kind that was not counted has no number in `totals` and
`orgs`: that is not 0.

An empty list is not an all-clear for the organizations that nobody asked. The first page says which those are, and
`--all` keeps it:

- `asked` is how many organizations the list is about, also those in `unknown`. When it is 0, nothing was asked: the
  command says so, prints no totals and exits 4.
- `not_allowed` has the organizations where you lack `workflow.run.get`, at most 1,000 of them, and `not_allowed_count`
  the number of all of them. stderr says how many are left out. The exit status is then 4 if you named organizations or
  a group, and 0 for the list of every organization.
- Members of a group that you cannot access at all are not mentioned.
- An older service has none of the three, and the command says that it cannot tell.

To stop a workflow in an emergency:

```bash
limacharlie workflow fleet stop --workflow contain-host --group "$GROUP" --reason "isolates the wrong hosts"
limacharlie workflow fleet lift --stop-id "$STOP_ID" --group "$GROUP" --reason "fixed in the new release"
```

- `--workflow` stops all versions of a workflow, `--package-sha256` one version, and `--everything` every workflow.
  A stop ends the runs that are under way and refuses new ones until it is lifted. An organization that joins the
  group later is not covered.
- A stop takes nothing back: what the workflow already did stays done, and hosts that it isolated stay isolated until
  someone reconnects them. The command lists what stays behind, the isolated hosts of all organizations first, before it
  asks and again with the result (`left_behind`). That needs `workflow.run.get`.
- **In an emergency add `--yes`: the stop is then the first request.** There is no preview, and what stays behind comes
  with the result.
- Without `--yes` the command first shows in how many organizations it stops, how many runs end and what stays behind,
  and asks. A preview that fails, or is not there after 15 seconds for each of its two parts, does not block the stop:
  the command says what it could not read and asks all the same. With `--dry-run` it only looks.
- A number that may be too low is never shown as final. It says "at least" when counting stopped somewhere or an
  organization was not counted, also at 0, and how many organizations were not counted.
- The organizations are sent in parts of 1,000, and the command adds up the results.
- It prints the stop ID before it sends anything, with the command to send the same stop again. Sending it again does
  nothing twice. `counts` and `results` say what happened in each organization:

| `result` | Meaning |
|---|---|
| `stopped`, `lifted` | Done. `lifted` after `fleet stop` means that this stop was lifted before, so nothing was stopped: use a new stop ID |
| `already_stopped` | A stop of the same target holds. It can be an earlier one: `stop` says which, and only its ID lifts it |
| `not_stopped` | After `fleet lift`: there was no such stop |
| `other_stop` | After `fleet lift`: this stop is lifted, and another one is still in force |
| `not_allowed` | You lack `workflow.revoke` there |
| `unknown` | Nobody knows, so send the same again. Only with a `reason` below is it certain that nothing was done |

- With the reason `CAPACITY_BUSY` or `REGION_PAUSED` nothing was done yet: send the same again in some minutes. With the
  other reasons here that does not help. With `ORG_NOT_IN_REGION` the region does not have the organization.
- With the reason `NOT_SUPPORTED` the region cannot do this yet, and what runs there goes on. With `KEY_REUSED` the stop
  ID belongs to a stop of something else, and with `LIMIT_REACHED` too many stops are in force there. With `NOT_OPEN`
  Workflows is not open in the region, so there is nothing to stop.
- The exit status is 3 when nobody knows whether the request worked somewhere, and 4 when it was not done somewhere. It is
  also 4 when a stop is made and `--reconnect-file` could not be written: `results` says where the stop holds.
  `NOT_OPEN` does not count as a failure.
- A lift starts new runs at once, on the same release, without a new review. The runs that ended do not come back.

To see what an earlier stop left behind, also after its lift, or what a stop would leave behind now:

```bash
limacharlie workflow fleet stop-changes --stop-id "$STOP_ID" --group "$GROUP" --all
limacharlie workflow fleet stop-changes --workflow contain-host --group "$GROUP" --all --output json
```

`items` has the hosts that stay isolated first, over all organizations, and then every other change. `top_run_id` is the
run to open. `totals` and `orgs` count them. `at_least` says that counting stopped, so there may be more, also when a
number is 0. With `ending: true` the stop is still ending runs, so ask again. More than 1,000 organizations are read in
parts and completely, as with `--all`: `totals` has the sums, there is no `cursor`, and the organizations of a part that
could not be read are in `unknown` with `NOT_READ`. Hosts may
also be isolated in the organizations in `unknown`, whose region did not answer or cannot tell yet (exit 3; `NOT_OPEN`
is no failure, as above), and in `not_allowed`, where
you lack `workflow.run.get` (exit 4). `not_allowed` ends at 1,000 organizations: `not_allowed_count` has the number
of all of them, and with `asked: 0` nothing was asked. Without `workflow.approve` a change has `targets_withheld`,
which says why its target is not there, as in `run changes`. Here and in `held list` the target of a
run that an access tag restricts is hidden from everybody, also from those whom the tag lets in.

For a list to work through, write it as CSV:

```bash
limacharlie --output csv workflow fleet stop-changes --stop-id "$STOP_ID" --group "$GROUP" --all > left-behind.csv
```

Each line is one change, the isolated hosts first (`host_isolated` is `yes`), with the host in `hostname` and
`sensor_id`. An organization that nobody looked at has a line too, with the state `not_read` and the reason, so that the
file does not read as an all-clear for it: at most 1,000 of those where you lack the permission. Where Workflows is not
open there is no line. A text that a spreadsheet would read as a formula starts with `'`.

A stop also prints the command that reconnects each host that stays isolated. `--reconnect-file FILE`, on `fleet stop`
and `fleet stop-changes`, writes the commands of all of them to a file, with the name of the host, the organization and
the run above each:

```bash
limacharlie workflow fleet stop-changes --stop-id "$STOP_ID" --group "$GROUP" --reconnect-file reconnect.sh
```

Nothing is reconnected for you. Check each host before you run its command, since somebody may have isolated it for
another reason too. When hosts may be missing, the file says so in its first lines and names the organizations.

To see where a stop holds, and who made and lifted it:

```bash
limacharlie workflow fleet stop-status --stop-id "$STOP_ID" --all
```

It covers every organization that you can read, or those of `--group`, `--oid` and `--oids`, and needs
`workflow_policy.get`. `items` has only those that have the stop, with the `state` `stopped` or `lifted`, and `not_stopped`
counts the others that were asked. `by` and `reason` of `stop` and `lifted` are there until 30 days after the lift, and the
rest for at least 400 days. When `stop` has another `stop_id` than you asked for, an earlier stop of the same target held
there already, and only that ID lifts it. An organization in `unknown` or `not_allowed` may have the stop too. The exit
status is then 3 or 4, as above.

In the SDK these are `fleet_stop`, `fleet_lift`, `fleet_stop_changes`, `fleet_stop_changes_pages`, `fleet_stop_status` and
`fleet_stop_status_pages`.

To change a key, or to save the policies again, in many organizations:

```bash
limacharlie workflow fleet set-secret --name vendor-key --values keys.csv --results done.csv
limacharlie workflow fleet set-secret --name vendor-key --value-file key.txt --group "$GROUP" --results done.csv
limacharlie workflow fleet save-policies --workflow contain-host --group "$GROUP" --results saved.csv
```

- `set-secret` writes a new value of one Secret. Workflows use it from their next request on, without a new release.
  `keys.csv` has one organization ID and its value on each line. `--value-file` has one value for all of them, and `-`
  reads it from stdin. The value is never an option and never printed. Delete the file when you are done. A Secret that
  is not there is `not_found`, unless you add `--create`. One that somebody changed in the meantime is `conflict`, and
  is left alone. It needs `secret.get.mtd` and `secret.set`.
- `save-policies` writes the policy of a workflow back as it is, then those of the workflows that start it. A changed
  connection, Secret or AI agent doesn't need that. A table that was made again or lost a column does, and so does a child
  workflow with a new policy or new code. A policy
  with `require_review` waits for a review again. When a child waits for its review and no release of it goes on
  meanwhile, its parent fails with `CHILD_NOT_READY`: approve the child, then send the command again. When one goes on,
  the parent keeps it, with a warning: send the command again after the approval. It needs `workflow.get`, `workflow_policy.get` and
  `workflow_policy.set`.
- Both show first what they would write and ask, as `fleet stop` does. `--results` keeps the result of each
  organization in a CSV file. The same command with the same file goes on with those that are not `done`. It refuses
  the file of another command, or of other values, and a value from stdin, which it could not tell from another one.

Each of these commands exits 0 when all is done, 3 when nobody knows the result in some organization, and 4 when it
was refused or failed in some.

If a job shows a `sensor_quota` or `ticket_pair` hold in
`held_reservation`, check the destination and record what you found.
Use a signed-in human account with `workflow.run.get`, `workflow.approve`
and `workflow.exec`. Submit `run reconcile` with the exact job occurrence,
effect ID, current revision, a fresh idempotency key,
`outcome="release_reservation"` and a nonblank `evidence_ref` pointing to
that record. Keep credentials and message contents out of the reference.

This records who released the hold and allows a later change to be planned
and approved separately. The original outcome stays unknown. Releasing
the hold neither retries the operation nor resumes the run. If a receipt
has since arrived, refresh the job and use `lookup` instead.

Candidate and policy deletes also require the observed etag and version.
An equal-content edit still changes the version. A missing version on an older
record or server must be resolved before a guarded write; there is no unguarded
fallback. `write_version_mismatch` means refresh and review again;
`write_version_unsupported` means the server cannot honor the guard.
`outcome_unknown` preserves uncertainty and supplies no ownership receipt.
Reading matching content afterward does not prove which caller committed it.
Do not automatically repeat that write or use the read as rollback authority.

Only an explicit 401 on a JWT-authenticated request allows one refresh and
resend. Keep the key and exact request together. A connection failure before
sending returns `unavailable`. On an uncertain outcome check current state
before resubmitting the original request. A changed command needs a different key. A 409 can indicate a
revision conflict, incomplete result or unknown outcome. The SDK exposes
`WorkflowsError` with the status and available reason and retry guidance.

## Operator reference

- For workflow candidates use `list`, `get NAME`, `save` and `delete NAME`.
  The `policy`, `connection`, `library` and `table` groups have `list`, `get`
  and `delete`. For the last three use `set NAME --file DATA --etag ETAG`.
  See [Hive permissions and opt-in sync](infrastructure.md). Shared table
  rows use `records search` and `records change` (an atomic batch of ops),
  or the `records` verbs above.
- Direct saves and offline rendering check candidate configuration for
  credentials. Hive validates synced records. Use numbers for settings such
  as `max_tokens` and `token_count` and booleans for `oauth_enabled`.
  Credential fields such as `password_value` or `secret_key` cannot hold
  numbers either. A sensitive subtree such as `secret_rotation` may contain
  typed settings, but cannot carry nonempty strings. Neither record accepts
  JSON null. Config reserves policy names and rejects embedded authorization
  values. Library content can describe a canvas edge with `source` and
  `target`, but cannot embed a retired workflow document.
- `release current --workflow demo` (SDK `get_current_release(workflow="demo")`)
  needs `workflow_policy.get`. It reads the matching frozen release with
  the live policy and etag, even when paused or blocked. The lookup succeeds
  in either state. Check the state and blockers before starting a run.
  No frozen match returns `not_found`. A concurrent selection change can
  return `conflict`. Use the server-issued release and binding digests as
  opaque IDs. `release get` by digest returns the original policy and etag.
- `package download --artifact-sha256 HASH
  --out bundle.json` retrieves a verified source bundle.
- Live `connection check`, `reads preview`, `reads open` and `reads sample`
  require explicit `--consent`. A draft session is bound to a candidate,
  approved release and operator. Respect approved aliases and projections.
  A preview shows at most 16 KiB; a larger answer, such as a long list of sensors, is
  refused with a message that says so.
  Close the session with its current revision. Offline tests never open one.
- `webhook sign NAME --secret-file KEY --delivery-id ID --file INPUT
  [--key K] [--delay 15m] [--flush]` signs exact object bytes locally for
  the explicit OID with signature v2. It covers
  `v2.<ts>.<oid>.<len(workflow)>:<workflow>.<len(id)>:<id>.<len(key)>:<key>.<delay>.<flush>.<body>` (`len` is the UTF-8 byte
  length; an absent key is `0:`, delay is `0` when absent and flush is `1` or
  `0`), so a signed
  event cannot be moved to another key or delay. Send the key, delay and
  flush in `X-Workflow-Key`, `X-Workflow-Delay` and `X-Workflow-Flush: 1`. The key file must
  contain the exact secret bytes. Do not append a newline. The CLI preserves
  every byte, including any trailing LF or CRLF. Protect the result
  and pass it to `webhook send --file FILE`. A callback requires an authorized
  principal matching the committed issuer, correlation and deadline.
- `run inspect` can return a 403 with a closed reason. For private exports
  use `evidence export`, `evidence status` and then `evidence download
  --export-id ID --out FILE` before expiry. The SDK verifies offsets,
  lengths and the whole-content hash. Replay, export and deletion require
  separate permissions. Use the same identity to create and read an export.
- `evidence search` of a run without a recording has no `items`, and `reason` says why: `not_recorded` (the policy
  records nothing) or `expired`.
- Only a recorded run can be replayed: its `workflow_policy` had `capture` when
  the run started and still has it, and the recording has not expired
  (`capture.retention_seconds`, at most 2592000, which is 30 days). Without a recording `run replay` answers
  `not_found`, as for an unknown run ID, with a `hint` that says so.
  Submit `run replay --run-id ID --idempotency-key KEY` once. If the state
  is `evaluating`, use `replays get --replay-id ID` with the same identity.
  A zero exit status while evaluating means the request succeeded. Wait
  for a terminal state before using the result. Keep revisions as opaque
  strings. States `matched`, `different`, `incomplete` and `nondeterministic`
  include a comparison with the same state. States `failed` and `timed_out`
  describe execution failures and have no comparison. The CLI exits 4 for
  incomplete, nondeterministic, failed or timed-out results.
  `first_divergence` is the first step that differs, and `divergence` says how
  the recorded run and the new version each ended it. An `output` there holds
  only the members that `capture_fields` select; `output_omitted` says that some
  were left out, and `withheld` that `[redacted]` stands for a credential in it. `missing` names the values that the
  recording lacks. With the reason `withheld` it was a credential, which no recording has. The reason
  `after_divergence` stands for a step that the recorded run never reached: what
  the new version would do there is not known.
  `replays list [--run-id ID] [--workflow NAME]` returns the replays that the
  same user or API key created, newest first, until they expire (24 hours at
  most). One also leaves the list when you can no longer read the evidence of its
  run, or when a revocation covers the run. A replay that is `timed_out` with the
  `reason` `no_sandbox` found no free sandbox in time, which says nothing about the
  workflow: submit it again with a new idempotency key.
- `policy preview-revocation --selector SELECTOR --value VALUE` shows what a
  revocation would stop before you send it, and changes nothing: the releases it
  covers, also through a pinned child (`via_child`), and their unfinished runs.
  The selector is `org`, `workflow`, `artifact` or `bindings`. Pass its
  `generation` as `--expected-generation` to `policy revoke`. A revocation takes
  nothing back: hosts that these runs isolated stay isolated until someone
  reconnects them. The totals are for
  the whole scope on every page. With `incomplete` they are lower bounds.
  `active_runs` has the runs that can still go on, also those that wait for somebody
  to say what became of an action, unless they have ended already.
- `records uses --selector connection --value GUID` shows the releases that use a
  `workflow_connection` record, also through a pinned child (`via_child`), and how
  many of their runs can still go on (`active_runs`). `GUID` is `sys_mtd.guid` of the record. No revocation names a
  connection: to stop it, disable the record. Every later use is then refused, also in
  runs that have started. `unusable_because` marks a release that cannot use the
  connection any more: each of its unfinished runs ends at its next call, and an approval that
  waits for such a call can only be denied (`cannot_approve`): start the workflow again
  if it is still needed. It is `changed` (the
  record changed after the release was made, such as its secret or host), `recreated` (the
  record was deleted and made again) or `secret_gone` (the Secret that the record names is
  missing, turned off or expired, has an access tag, or was deleted and made again).
  `last_check` is what the last `connection check` found, whoever ran it. It is there
  for 30 days, until the record changes. The totals also count workflows that an access tag hides from you. `checked` says what it stands on: `signed_in` or `form_only`. It needs `workflow_policy.get`.
- `records uses --selector table --value GUID` shows in the same way what uses a
  `workflow_table` record. `records` on the first page is how many records the table has,
  which are lost when it is deleted, also when no release uses it. Records whose time is over
  do not count. With `records_at_least` it has at least so many: the service stops
  counting at 10,000. Without `records` the number is not known, which does not mean that
  the table is empty: they could not be counted, or the table is turned off, has expired, is gone or has
  an access tag.
- `policy revocations` lists the revocations in force, the latest change first,
  with who revoked, when and why. `--selector` and `--value` narrow it; `--value`
  needs `--selector`. `policy clear` takes the `revocation_id` and
  the `generation`. A release needs its review or its activation again after its
  revocation is cleared.
- `budget get --period YYYY-MM [--workflow NAME]` reads an accounting month
  in UTC. Omit the workflow for the organization cap. Revision `"0"` and
  limit `"0"` mean unconfigured and still report actual use. Zero at any
  stored revision blocks starts. Both scopes apply. Send decimal strings
  to `budget set` with the observed expected_revision and a new command key.

## Hosted operations

Use `limacharlie --output json workflow schema OPERATION` for the complete
request schema, including references. Each command below takes `--file`
with a JSON object or `-` for stdin. Alternatively use field names as
hyphenated flags and `--FIELD-file` for JSON values. Duplicate fields are
rejected. Use `--out FILE` to save the private JSON response. This is
mandatory for `package upload`. Build and hosted test commands support
`--wait SECONDS` for bounded polling. The `review approve`, `review deny` and `review revoke`
commands set the corresponding `add_review` decision for you.

In Python construct `Workflows(org)` from `limacharlie.sdk.workflows` with
an authenticated `Organization`. Pass request fields as keyword arguments.
Use `service.pages("list_runs", workflow="demo", limit=50)` to follow
opaque cursors, with the same filters throughout. The CLI returns one page
and accepts `--cursor`; `run jobs` and `fleet status` also have `--all`. Preserve cursors until a page has no successor.
A page limit or repeated cursor raises an error.

`workflow usage --by source` is different: it reads every page and returns
one `Usage` with all the source organizations (`service.usage_by_source` in
Python). Add `--limit` or `--cursor` to read one page (100 sources without `--limit`). Every page has the
whole month's totals, so never add the totals of two pages together.

`workflow usage --period 2026-12-25` reads one UTC day. A day has no split by source and is kept for 400 days. A month
and a day have the same numbers. These are counted by day, and are missing when the service does not count them yet:

| Field | What it counts |
|---|---|
| `runs_started`, `started_by_trigger` | runs that something outside started, on the day they began. `run_count` also has the child runs |
| `python_steps`, `python_ms` | the times that Python code ran, and for how many milliseconds. `python_ms_at_least_10s` counts each as at least 10,000 |
| `steps_by_kind` | steps of the runs that ended that day: `python`, `call`, `ai`, `approval`, `wait`, `child_run`, `table` and `logic` |
| `runs_by_python_time`, `runs_by_steps` | the runs of `runs_started` that ended that day, by the Python time and the steps of the run and its child runs |
| `kept_bytes` | bytes of values that the runs still had when they ended |

A key that is not in one of the objects is 0. The counts of a month begin on the day the service began to count them.
Test runs, simulations and replays are not in them.

### How long a run is kept

A run can be read for 30 days after its end, with its input, steps, evidence and answers. After that every command
answers `not_found`. So `--since` and the window of `run observe` go back 30 days at most, and a policy cannot keep a
recording longer. The history keeps each event for 60 days, so a run that was open for more than 30 days can lose its
oldest events before the run itself is gone. The report of a build or a test run can be read for 30 days after the
deadline of the build.

| After `workflow` | SDK method | Request | HTTP response | Required access |
|---|---|---|---|---|
| `authoring catalog` | `get_authoring_catalog` | `GetAuthoringCatalogRequest` | 200 `AuthoringCatalog` | `workflow.get` |
| `authoring starter` | `get_starter` | `GetStarterRequest` | 200 `StarterProject` | `workflow.get` |
| `budget get` | `get_run_budget` | `GetRunBudgetRequest` | 200 `Budget` | `workflow_policy.get` |
| `budget set` | `set_run_budget` | `SetRunBudgetRequest` | 200 `Budget` | `workflow_policy.set` |
| `builds cancel` | `cancel_build` | `CancelBuildRequest` | 200 `Build` | `workflow.set` |
| `builds compile` | `compile_project` | `CompileProjectRequest` | 202 `Build` | `workflow.get`, `workflow.set` |
| `builds get` | `get_build` | `GetBuildRequest` | 200 `Build` | `workflow.get` |
| `builds report` | `get_build_report` | `GetBuildReportRequest` | 200 `BuildReport` | `workflow.get`, `workflow_policy.get` |
| `callback` | `callback` | `CallbackRequest` | 200 `Delivery` | `workflow.exec` |
| `catalog` | `catalog` | `CatalogRequest` | 200 `Catalog` | `workflow.get` |
| `connection check` | `check_connection` | `CheckConnectionRequest` | 200 `Probe` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `evidence delete` | `delete_evidence` | `DeleteEvidenceRequest` | 200 `Capture` | `workflow.evidence.del` |
| `evidence export` | `export_evidence` | `ExportEvidenceRequest` | 202 `Export` | `workflow.evidence.export`, `workflow.evidence.get` |
| `evidence get` | `get_evidence` | `GetEvidenceRequest` | 200 `Capture` | `workflow.evidence.get` |
| `evidence read` | `read_export` | `ReadExportRequest` | 200 `ExportChunk` | `workflow.evidence.export`, `workflow.evidence.get` |
| `evidence search` | `search_evidence` | `SearchEvidenceRequest` | 200 `CapturePage` | `workflow.evidence.get` |
| `evidence status` | `get_export` | `GetExportRequest` | 200 `Export` | `workflow.evidence.export`, `workflow.evidence.get` |
| `health get` | `get_health` | `GetHealthRequest` | 200 `Health` | `workflow.run.get` |
| `health list` | `list_health` | `ListHealthRequest` | 200 `HealthPage` | `workflow.run.get` |
| `history` | `list_release_history` | `ListReleaseHistoryRequest` | 200 `ReleaseHistoryPage` | `workflow_policy.get` |
| `monitors` | `list_monitors` | `ListMonitorsRequest` | 200 `Monitors` | `workflow.run.get` |
| `operations` | `operations` | `OperationsRequest` | 200 `Operations` | `workflow.run.get` |
| `package blob` | `get_blob` | `GetBlobRequest` | 200 `PackageChunk` | `workflow.get` |
| `package find` | `find_package` | `FindPackageRequest` | 200 `Artifact` | `workflow.get` |
| `package get` | `get_package` | `GetPackageRequest` | 200 `Artifact` | `workflow.get` |
| `package plan` | `get_plan_view` | `GetPlanViewRequest` | 200 `PlanView` | `workflow.get` |
| `package test` | `test_package` | `TestPackageRequest` | 202 `Build` | `workflow.get`, `workflow.set`, `workflow_policy.get` |
| `package upload` | `create_upload` | `CreateUploadRequest` | 200 `Upload` | `workflow.set` |
| `policy clear` | `clear_revocation` | `ClearRevocationRequest` | 200 `Fence` | `workflow.revoke` |
| `policy preview-revocation` | `preview_revocation` | `PreviewRevocationRequest` | 200 `RevocationPreview` | `workflow.revoke` |
| `policy revocations` | `list_revocations` | `ListRevocationsRequest` | 200 `RevocationPage` | `workflow.revoke` |
| `policy revoke` | `revoke` | `RevokeRequest` | 200 `Fence` | `workflow.revoke` |
| `queue list` | `list_queue` | `ListQueueRequest` | 200 `QueuePage` | `workflow.run.get` |
| `reads close` | `close_read_session` | `CloseReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads get` | `get_read_session` | `GetReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads open` | `create_read_session` | `CreateReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads preview` | `preview_read` | `PreviewReadRequest` | 200 `Sample` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads sample` | `draft_read` | `DraftReadRequest` | 200 `Sample` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `records change` | `change_records` | `ChangeRecordsRequest` | 200 `RecordChanges` | `workflow_policy.get`, `workflow_policy.set`, `workflow.evidence.get` |
| `records uses` | `list_record_uses` | `ListRecordUsesRequest` | 200 `RecordUses` | `workflow_policy.get` |
| `records search` | `search_records` | `SearchRecordsRequest` | 200 `RecordPage` | `workflow_policy.get`, `workflow.evidence.get` |
| `release current` | `get_current_release` | `GetCurrentReleaseRequest` | 200 `Release` | `workflow_policy.get` |
| `release details` | `get_release_details` | `GetReleaseDetailsRequest` | 200 `ReleaseDetails` | `workflow.get`, `workflow_policy.get` |
| `release get` | `get_release` | `GetReleaseRequest` | 200 `Release` | `workflow_policy.get` |
| `replays get` | `get_replay` | `GetReplayRequest` | 200 `Replay` | `workflow.get`, `workflow.evidence.get` |
| `replays list` | `list_replays` | `ListReplaysRequest` | 200 `ReplayPage` | `workflow.get`, `workflow.evidence.get` |
| `review approve` | `add_review` | `AddReviewRequest` | 200 `ReviewTarget` | `workflow.approve` |
| `review list` | `list_releases` | `ListReleasesRequest` | 200 `ReleasePage` | `workflow.get`, `workflow_policy.get` |
| `review target` | `get_review_target` | `GetReviewTargetRequest` | 200 `ReviewTarget` | `workflow.approve` |
| `run answer` | `answer` | `AnswerRequest` | 200 `Receipt` | `workflow.run.get`, `workflow.exec` |
| `run approval` | `get_approval` | `GetApprovalRequest` | 200 `ApprovalDetail` | `workflow.run.get`, `workflow.approve` |
| `run cancel` | `cancel_run` | `CancelRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.cancel` |
| `run changes` | `list_run_changes` | `ListRunChangesRequest` | 200 `RunChanges` | `workflow.run.get` |
| `run decide` | `decide` | `DecideRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.approve` |
| `run events` | `list_events` | `ListEventsRequest` | 200 `EventPage` | `workflow.run.get` |
| `run get` | `get_run` | `GetRunRequest` | 200 `Run` | `workflow.run.get` |
| `run graph` | `get_run_graph` | `GetRunGraphRequest` | 200 `RunGraph` | `workflow.run.get` |
| `run inspect` | `inspect_run` | `InspectRunRequest` | 200 `Inspection` | `workflow.run.get`, `workflow_policy.get`, `workflow.evidence.get` |
| `run io` | `get_step_io` | `GetStepIoRequest` | 200 `StepIO` | `workflow.run.get`, `workflow.evidence.get` |
| `run item-labels` | `get_item_labels` | `GetItemLabelsRequest` | 200 `ItemLabels` | `workflow.run.get`, `workflow.evidence.get` |
| `run jobs` | `list_jobs` | `ListJobsRequest` | 200 `JobPage` | `workflow.run.get` |
| `run list` | `list_runs` | `ListRunsRequest` | 200 `RunPage` | `workflow.run.get` |
| `run obligations` | `list_obligations` | `ListObligationsRequest` | 200 `ObligationPage` | `workflow.run.get` |
| `run observe` | `observe_runs` | `ObserveRunsRequest` | 200 `RunHealthPage` | `workflow.run.get` |
| `run reconcile` | `reconcile_run` | `ReconcileRunRequest` | 200 `Receipt` | `workflow.run.get`, `workflow.approve`, `workflow.exec` |
| `run recover` | `recover_run` | `RecoverRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.approve`, `workflow.exec` |
| `run replay` | `create_replay` | `CreateReplayRequest` | 202 `Replay` | `workflow.get`, `workflow.evidence.replay`, `workflow.evidence.get` |
| `run signal` | `signal_run` | `SignalRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.exec` |
| `run start` | `start_run` | `StartRunRequest` | 202 `Receipt` | `workflow.exec` |
| `schedule get` | `get_schedule` | `GetScheduleRequest` | 200 `ScheduleStatus` | `workflow_policy.get` |
| `status get` | `get_activation_status` | `GetActivationStatusRequest` | 200 `ActivationStatus` | `workflow_policy.get` |
| `status list` | `list_activation_status` | `ListActivationStatusRequest` | 200 `ActivationStatusPage` | `workflow_policy.get` |
| `usage` | `run_usage` | `RunUsageRequest` | 200 `Usage` | `workflow_policy.get` |
| `webhook send` | `start_webhook_run` | `StartWebhookRunRequest` | 202 `Receipt` | Webhook HMAC |

### Release health coverage

`workflow run observe --file query.json` reads one page for an exact workflow,
release and half-open creation interval `[from_ms, until_ms)`. The interval is
at most 30 days long, and all of it in the last 30 days. Use `Workflows.pages("observe_runs", ...)`
to follow the cursor; it checks the snapshot identity and duplicate run IDs.
Only the final page has `covered_through_ms == until_ms`; an intermediate page
has zero coverage. Do not use a partial page or a failed request as evidence of
a quiet, healthy release. The page counts top-level runs; child outcomes belong
to their parent result.
