"""The `workflow deps` commands: the Python packages of a project, for the sandbox of the service."""

from __future__ import annotations

import shlex
from pathlib import Path

import click

from ..workflow.dependencies import WHERE, Dependencies, Index, write_all
from ..workflow.generation import newest
from ..workflow.project import WorkflowProject
from . import workflow as cli

# What nearly every library that calls another service is made on, and some that are made on nothing.
_CLIENTS = {
    "aiohttp", "dnspython", "grpcio", "httplib2", "httpx", "ldap3", "paramiko", "pycurl", "requests", "slack-sdk", "urllib3",
    "websockets",
}
_INDEX = (
    click.option("--index-url", metavar="URL", help="Index to take packages from, instead of the one that pip is set to."),
    click.option("--extra-index-url", metavar="URL", multiple=True, help="Another index beside it. Repeatable."),
    click.option("--find-links", metavar="DIR", multiple=True, help="Folder or page with wheels, such as your own. Repeatable."),
    click.option("--no-index", is_flag=True, help="Ask no index: only the folders of --find-links, and the wheels that are locked."),
)


def _options(command):
    for option in reversed((
        click.option("--project", type=Path, default=".", show_default=True),
        click.option("--wheels-dir", type=Path, help="Folder for the wheels. Without it, the folder wheels in the project."),
        *_INDEX,
    )):
        command = option(command)
    return command


def _index(index_url, extra_index_url, find_links, no_index):
    return Index(index_url, extra_index_url, find_links, no_index)


def _callers(result):
    """The new packages in pyproject.toml whose work is probably to call a service, by themselves or with what they need"""
    needs = {package["name"]: package["needs"] for package in result["packages"]}

    def calls(name, seen):
        seen.add(name)
        return name in _CLIENTS or any(calls(other, seen) for other in needs[name] if other not in seen)

    direct = [pin.partition("==")[0] for pin in result["dependencies"]]
    return [name for name in direct if name in result["added"] and calls(name, set())]


def _change(ctx, project, wheels_dir, index, *names, **how):
    p = WorkflowProject(project, wheels_dir=wheels_dir)
    # What cannot be locked in the end is said before anything is downloaded.
    generation = p.generation() or newest()
    p._tool(generation)
    cli.note(ctx, f"Choosing packages for {WHERE} ...")
    changed, result = Dependencies(p.root, p.wheels, index).choose(*names, **how)
    lock = write_all(p.root, changed, p.lock)

    def say(text):
        click.echo(text, err=True)

    if result["not_needed"]:
        say(f"Not in the lock file, because nothing needs them in the sandbox: {', '.join(result['not_needed'])}.")
    if result["other_wheel"]:
        say(f"The same version as before, and another wheel: {', '.join(result['other_wheel'])}.")
    if result["not_from_find_links"]:
        say(
            f"Careful: {', '.join(result['not_from_find_links'])} came from an index, and the folder of --find-links has "
            "another wheel of that name. If the package is your own, somebody else may have published that name: use "
            "--no-index."
        )
    if result["without_hash"]:
        say(
            f"The requirements file has no hash of {', '.join(result['without_hash'])}, so nothing compared them. pylock.toml "
            "has their hashes from now on."
        )
    if callers := _callers(result):
        say(
            f"An activity has no network: {', '.join(callers)} can be imported there, and cannot connect. To call another "
            "service use http.get@1 or http.send@1 with a connection."
        )
    if result["packages"] and generation.epoch < newest().epoch:
        say(
            f"The project is on generation {generation.epoch} of the toolchain, and the service takes fewer packages there "
            "(not requests, numpy or boto3, for example). limacharlie workflow lock --upgrade moves it to generation "
            f"{newest().epoch}."
        )
    if result["dependencies"]:
        cli.note(ctx, f"Locked for {WHERE}. For workflow test, install the same versions in this Python too: "
                      f"python -m pip install {shlex.join(result['dependencies'])}")
        cli.note(ctx, "Commit pyproject.toml, pylock.toml and workflow.lock. The wheels need no place in Git: "
                      "limacharlie workflow deps fetch gets them again.")
    return {**result, "dependency_spec_sha256": lock["dependency_spec_sha256"], "generation": generation.epoch}


@cli._parent("deps").command("add")
@click.argument("packages", nargs=-1, metavar="[PACKAGE]...")
@click.option("-r", "--requirement", "files", type=Path, multiple=True, help="Requirements file. Repeatable.")
@click.option("--upgrade", is_flag=True, help="Take the newest version of every package, also of those that you do not name.")
@_options
@cli._command
def add(ctx, packages, files, upgrade, project, wheels_dir, **index):
    """Add Python packages: choose exact versions, lock them, and get their wheels.

    \b
        limacharlie workflow deps add pydantic 'pandas>=2'
        limacharlie workflow deps add -r requirements.txt

    A workflow runs on CPython 3.13 on Linux x86_64, whatever this computer is.
    This chooses the packages for that, with everything that they need, and
    writes them to pyproject.toml, pylock.toml and workflow.lock with exact
    versions and hashes. Name a package again to change its version. Without a
    name it locks what pyproject.toml has. A package that you do not name keeps
    its version and its wheel.

    Packages come from the index that pip on this computer is set to, straight
    to it. No package runs here. It needs a wheel for each: the service builds
    no source code, and the message names a package that has only that. Extras
    such as requests[socks] become packages of their own.

    An activity has no network and writes no files. A library that needs one of
    them installs, and fails there.

    When something fails, the files of the project stay as they were.
    """
    return _change(ctx, project, wheels_dir, _index(**index), packages, files, upgrade=upgrade)


@cli._parent("deps").command("remove")
@click.argument("packages", nargs=-1, required=True, metavar="PACKAGE...")
@_options
@cli._command
def remove(ctx, packages, project, wheels_dir, **index):
    """Remove packages from pyproject.toml, with what only they needed, and lock the rest again."""
    return _change(ctx, project, wheels_dir, _index(**index), without=packages)


@cli._parent("deps").command("fetch")
@_options
@cli._command
def fetch(ctx, project, wheels_dir, **index):
    """Get the wheels that pylock.toml pins, such as after a git clone or in CI.

    It changes no lock. A wheel must have the SHA-256 of pylock.toml, whatever
    index it comes from. One that is there already is not asked for again.
    """
    p = WorkflowProject(project, wheels_dir=wheels_dir)
    return Dependencies(p.root, p.wheels, _index(**index)).fetch()


cli._parent("deps").help = "The Python packages of a project, for the sandbox of the service."
