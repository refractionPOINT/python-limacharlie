#!/usr/bin/env bash
# Use Workflows as somebody does who has only Python 3.13: install the package,
# create a project, build it and test it. The first command downloads the
# toolchain that toolchain.json names.
#
#   tools/workflow_first_use.sh PACKAGE
#
# PACKAGE is what pip installs: this directory, a wheel or limacharlie==X.Y.Z.
# Nothing is read or written outside a new temporary directory.
set -euo pipefail
package=${1:?what pip installs}
if [[ -e "$package" ]]; then package=$(cd "$(dirname "$package")" && pwd)/$(basename "$package"); fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME=$work/home
mkdir -m 700 "$HOME"
cd "$work"
python3.13 -m venv venv
venv/bin/pip install --quiet --disable-pip-version-check "$package"
lc() { "$work/venv/bin/limacharlie" "$@"; }
lc --version
lc workflow init demo
lc workflow lock --project demo
lc workflow validate --project demo --locked
lc workflow build --project demo --locked --out demo.json
lc workflow test --package demo.json
lc workflow simulate --package demo.json --case decision/then
lc workflow tool verify
