# LimaCharlie Python SDK & CLI

![LimaCharlie.io](https://storage.googleapis.com/limacharlie-io/logo_fast_glitch.gif)

Python SDK and command-line interface for the [LimaCharlie](https://limacharlie.io) endpoint detection and response platform.

* **[Documentation](doc/README.md)** — CLI reference, SDK guide, authentication
* [Platform Docs](https://doc.limacharlie.io/) | [REST API](https://api.limacharlie.io) | [Issues](https://github.com/refractionPOINT/python-limacharlie)

## Installation

```bash
pip install limacharlie
```

```bash
docker run refractionpoint/limacharlie:latest --help
```

The `toon` extra adds the TOON output format (`limacharlie --output toon`); every other format works with a default install.

```bash
pip install 'limacharlie[toon]'
```

On uv older than 0.12 the extra is not enough, because `toon_format` publishes only a pre-release and those versions resolve pre-releases for directly named requirements only. Name it directly there: `uv tool install limacharlie --with 'toon-format>=0.9.0b1'`. See [the CLI output formats guide](doc/cli/README.md#output-formats) for details.

API responses are requested compressed (gzip, or zstd when a decoder is available) and decoded transparently. On Python 3.10-3.13 the `zstd` extra adds the zstd decoder; Python 3.14+ has one built in. See [Compressed Responses](doc/sdk/README.md#compressed-responses).

```bash
pip install 'limacharlie[zstd]'
```

See [Getting Started](doc/getting-started.md) for Docker credential mounting and first steps.

## Quick Start

```bash
limacharlie auth login --oid YOUR_ORG_ID --api-key YOUR_API_KEY
limacharlie auth whoami
limacharlie org info
limacharlie sensor list
```

See [Authentication](doc/authentication.md) for OAuth, environments, credential resolution, JWT caching, and config directory migration.

## Documentation

| Guide | Topics |
|-------|--------|
| [Getting Started](doc/getting-started.md) | Installation, Docker, first steps |
| [Authentication](doc/authentication.md) | API keys, OAuth, environments, JWT caching, config migration |
| [CLI Overview](doc/cli/README.md) | Command pattern, output formats, filtering, discovery |
| [SDK Overview](doc/sdk/README.md) | Architecture, setup, class reference |

Full reference: [doc/README.md](doc/README.md)

## Shell Completion

The CLI supports tab-completion for all commands, subcommands, and options.

**Bash** - add to `~/.bashrc`:

```bash
eval "$(limacharlie completion bash)"
```

**Zsh** - add to `~/.zshrc`:

```bash
eval "$(limacharlie completion zsh)"
```

**Fish** - run once:

```bash
mkdir -p ~/.config/fish/completions
limacharlie completion fish > ~/.config/fish/completions/limacharlie.fish
```

Restart your shell (or `source` the rc file) for completions to take effect.

### Static completion files

If you prefer not to run `eval` on every shell start, you can write the completion script to a file once. This is slightly faster at shell startup but needs to be re-run after upgrading to pick up new commands and options.

**Bash:**

```bash
mkdir -p ~/.local/share/bash-completion/completions
limacharlie completion bash > ~/.local/share/bash-completion/completions/limacharlie
```

**Zsh:**

```bash
mkdir -p ~/.zfunc
limacharlie completion zsh > ~/.zfunc/_limacharlie
```

Ensure `~/.zfunc` is in your `fpath` by adding this to `~/.zshrc` (before `compinit`):

```bash
fpath=(~/.zfunc $fpath)
autoload -Uz compinit && compinit
```

## Development

### Setup

```bash
git clone https://github.com/refractionPOINT/python-limacharlie.git
cd python-limacharlie
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

The editable install (`-e`) means changes to the source code take effect immediately without reinstalling.

### Running the CLI

After the editable install, the `limacharlie` command is available in your venv:

```bash
limacharlie --version
limacharlie --help
limacharlie sensor list --help
```

### Running Tests

Unit tests run without any credentials or network access:

```bash
# All unit tests
pytest tests/unit/ -v

# Single test file
pytest tests/unit/test_client.py -v

# Single test case
pytest tests/unit/test_client.py::TestClientInit::test_creates_with_explicit_creds -v
```

Integration tests require a real LimaCharlie organization:

```bash
pytest tests/integration/ --oid YOUR_ORG_ID --key YOUR_API_KEY -v
```

### Building

```bash
pip install build && python -m build
pip install dist/limacharlie-*-py3-none-any.whl && limacharlie version
```

## Releasing

Releases are published to [PyPI](https://pypi.org/project/limacharlie/) automatically via GitHub Actions when a version tag is pushed. The package version is derived from the git tag using `setuptools-scm` — there is no hardcoded version to bump.

```bash
git tag 5.1.0
git push origin 5.1.0
```

The tagged commit must be on `master`, otherwise the workflow stops before publishing. It then runs unit tests, builds the package, and publishes to PyPI using [Trusted Publishers](https://docs.pypi.org/trusted-publishers/) (OIDC) — no API tokens or secrets required. See [`.github/workflows/publish-to-pypi.yml`](.github/workflows/publish-to-pypi.yml) for details.
