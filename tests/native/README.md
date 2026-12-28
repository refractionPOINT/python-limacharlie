# Workflows tests with the real tool

The tests in `tests/unit` check the local Workflows loop against stand-ins. The
tests here need the real compiler and simulator, `workflow-tool`. The CI run
of a pull request does not have it. The workflow `Workflows toolchain` runs
them with the published files, before each release and when
`limacharlie/workflow/toolchain.json` changes. Run them yourself before you
merge a change to `limacharlie/workflow`, together with all Workflows unit
tests, which then use the tool as well as their stand-in for it. Nothing is
skipped: without the tool the tests here fail.

With the published files, on a Linux amd64 machine:

```bash
python tools/workflow_toolchain.py --check --save /tmp/workflow-tools
export LC_TEST_WORKFLOW_TOOLS=/tmp/workflow-tools
export LC_TEST_WORKFLOW_PYTHON=$(command -v python3.13)
pytest tests/native tests/unit/test_workflow*.py tests/unit/test_sdk_workflows.py
```

`LC_TEST_WORKFLOW_TOOLS` has a folder for each generation of the toolchain, named
by its number, with the files `workflow-tool-PLATFORM` and
`workflow-tool-PLATFORM.json` in it. Every generation of
`limacharlie/workflow/toolchain.json` must be there, and the manifests must be
those that the table names.
