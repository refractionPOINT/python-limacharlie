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
python tools/workflow_toolchain.py --check --save /tmp/workflow-tool
export LC_TEST_WORKFLOW_TOOL=/tmp/workflow-tool/workflow-tool-linux-amd64
export LC_TEST_WORKFLOW_MANIFEST=$PWD/tests/native/workflow-tool.json
export LC_TEST_WORKFLOW_SHA256=$(sha256sum "$LC_TEST_WORKFLOW_MANIFEST" | cut -d' ' -f1)
export LC_TEST_WORKFLOW_PYTHON=$(command -v python3.13)
pytest tests/native tests/unit/test_workflow*.py tests/unit/test_sdk_workflows.py
```

`workflow-tool.json` is the manifest of the published linux-amd64 tool: its
SHA-256 and the versions that it pins. A new version of the Workflows contract
that changes these needs a new file here, in the same change.
The file is canonical JSON: sorted keys, no spaces, no newline at the end.
