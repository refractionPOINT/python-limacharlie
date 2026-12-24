# Workflows tests with the real tool

The tests in `tests/unit` check the local Workflows loop against stand-ins. The
real compiler and simulator, `workflow-tool`, has no public download, so the
public CI cannot run it. Cloud Build does, in the step "Workflows with the real
tool" of `cloudbuild_pr.yaml`: the tests here, and all Workflows unit tests,
which then use the tool wherever they have a stand-in for it. Nothing is
skipped: without the tool the tests here fail.

To run them yourself, with a tool that you have on a Linux amd64 machine:

```bash
export LC_TEST_WORKFLOW_TOOL=/path/to/workflow-tool
export LC_TEST_WORKFLOW_MANIFEST=$PWD/tests/native/workflow-tool.json
export LC_TEST_WORKFLOW_SHA256=$(sha256sum "$LC_TEST_WORKFLOW_MANIFEST" | cut -d' ' -f1)
export LC_TEST_WORKFLOW_PYTHON=$(command -v python3.13)
pytest tests/native tests/unit/test_workflow*.py tests/unit/test_sdk_workflows.py
```

`workflow-tool.json` names the exact tool: its SHA-256 and the versions that it
pins. A new version of the Workflows contract that changes these needs a new
file here and the new image digest in `cloudbuild_pr.yaml`, in the same change.
The file is canonical JSON: sorted keys, no spaces, no newline at the end.
