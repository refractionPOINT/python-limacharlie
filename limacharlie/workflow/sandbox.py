"""What the code of an activity does that a sandbox does not let it do, said before a run.

Such code passes its tests on the author's computer, or against a fake, and fails in
the service. The files are only parsed here, never run. Only calls in the project's own
files count: many packages can open a connection or start a thread, and work well in a
sandbox without it.

A warning is no proof: code can catch the error and go on, or only build and sign a
request. So ``--strict`` does not count these.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from .check import _table
from .flowcheck import _spans, _tree

LIMIT = "sandbox_limit"

_VERBS = ("delete", "get", "head", "options", "patch", "post", "put", "request")
# The name of a package on an index, its module, and what in it is for calling a service.
_CLIENTS: dict[str, dict[str, tuple[str, ...]]] = {
    "aiohttp": {"aiohttp": ("ClientSession", "request")},
    "boto3": {"boto3": ("client", "resource", "Session")},
    "dnspython": {"dns.resolver": ("Resolver", "resolve", "resolve_address"), "dns.query": ("https", "tcp", "tls", "udp")},
    "grpcio": {"grpc": ("insecure_channel", "secure_channel"), "grpc.aio": ("insecure_channel", "secure_channel")},
    "httplib2": {"httplib2": ("Http",)},
    "httpx": {"httpx": (*_VERBS, "AsyncClient", "Client", "stream")},
    "ldap3": {"ldap3": ("Connection",)},
    "paramiko": {"paramiko": ("SSHClient", "Transport")},
    "pycurl": {"pycurl": ("Curl",)},
    "requests": {"requests": (*_VERBS, "Session", "session")},
    "slack-sdk": {"slack_sdk": ("WebClient", "WebhookClient")},
    "urllib3": {"urllib3": ("HTTPConnectionPool", "HTTPSConnectionPool", "PoolManager", "ProxyManager", "request")},
    "websockets": {"websockets": ("connect",)},
}
# What nearly every library that calls another service is made on, and some that are made on nothing.
CLIENT_PACKAGES = frozenset(_CLIENTS)
_NETWORK: dict[str, tuple[str, ...]] = {
    **{module: names for modules in _CLIENTS.values() for module, names in modules.items()},
    "asyncio": ("open_connection", "start_server"),
    "ftplib": ("FTP", "FTP_TLS"),
    "http.client": ("HTTPConnection", "HTTPSConnection"),
    "imaplib": ("IMAP4", "IMAP4_SSL"),
    "poplib": ("POP3", "POP3_SSL"),
    "smtplib": ("LMTP", "SMTP", "SMTP_SSL"),
    "socket": (
        "create_connection", "create_server", "getaddrinfo", "gethostbyaddr", "gethostbyname", "gethostbyname_ex", "socket",
    ),
    "urllib.request": ("build_opener", "urlopen", "urlretrieve"),
    "xmlrpc.client": ("ServerProxy",),
}
_THREADS: dict[str, tuple[str, ...]] = {
    "_thread": ("start_new_thread",),
    "asyncio": ("to_thread",),
    "concurrent.futures": ("ThreadPoolExecutor",),
    "multiprocessing.pool": ("ThreadPool",),
    "threading": ("Thread", "Timer"),
}
_PROCESSES: dict[str, tuple[str, ...]] = {
    "asyncio": ("create_subprocess_exec", "create_subprocess_shell"),
    "concurrent.futures": ("ProcessPoolExecutor",),
    "multiprocessing": ("Manager", "Pool", "Process"),
    "os": (
        "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe", "fork", "forkpty", "popen",
        "posix_spawn", "posix_spawnp", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp",
        "spawnvpe", "system",
    ),
    "subprocess": ("Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "run"),
}

# As the service says it about a step that failed.
_CANNOT = "a step can't do that"
_REACH = "Use an HTTP step to reach a service."
_ALONE = "Do the work in the step itself. To do many things at once, start one activity for each with w.map."
_LIMITS = {
    f"{module}.{name}": (what, hint)
    for table, what, hint in (
        (_NETWORK, "opens a connection", _REACH), (_THREADS, "starts a thread", _ALONE), (_PROCESSES, "starts a process", _ALONE),
    )
    for module, names in table.items()
    for name in names
}


def _finding(message: str, hint: str, span: dict[str, Any]) -> dict[str, Any]:
    return {"code": LIMIT, "severity": "warning", "message": message, "hint": hint, "span": span}


def _module_file(files: Mapping[str, bytes], module: str) -> str | None:
    path = module.replace(".", "/")
    return next((name for name in (f"{path}.py", f"{path}/__init__.py") if name in files), None)


def _imports(tree: ast.Module, path: str) -> Iterator[tuple[str, str]]:
    """Every name that a file imports, with the dotted name that it stands for"""
    package = path.removesuffix(".py").split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                # "import a.b" binds a, and "import a.b as c" binds c to a.b.
                yield (name.asname, name.name) if name.asname else (name.name.partition(".")[0],) * 2
                yield "", name.name
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            yield "", module
            for name in node.names:
                yield name.asname or name.name, f"{module}.{name.name}" if module else name.name


def _activity_files(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> list[tuple[str, ast.Module]]:
    """The project's files that run in a sandbox: those of the activities, and what they import"""
    entries = [str(a.get("entry", "")).partition(":")[0] for a in _table(doc, "activities").values() if isinstance(a, dict)]
    pending = [path for module in entries if (path := _module_file(files, module))]
    found: dict[str, ast.Module] = {}
    while pending:
        path = pending.pop()
        if path in found or (tree := _tree(files, path)) is None:
            continue
        found[path] = tree
        for _, name in _imports(tree, path):
            # "from a import b" can mean the module a.b, or something in a.
            for module in (name, name.rpartition(".")[0]):
                if module and (other := _module_file(files, module)):
                    pending.append(other)
    return sorted(found.items(), key=lambda item: item[0])


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (before := _dotted(node.value)):
        return f"{before}.{node.attr}"
    return None


def _calls(tree: ast.Module, path: str) -> Iterable[tuple[ast.Call, str]]:
    """The calls of a file to something that it imports, by its dotted name"""
    names = {name: stands for name, stands in _imports(tree, path) if name}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (called := _dotted(node.func)):
            first, _, rest = called.partition(".")
            if first in names:
                yield node, f"{names[first]}.{rest}" if rest else names[first]


def check_sandbox(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> list[dict[str, Any]]:
    """Say which calls in the code of the activities cannot work in a sandbox.

    Args:
        doc: The parsed workflow.toml.
        files: The files of the project.
    """
    out = []
    sources = _activity_files(doc, files)
    for path, tree in sources:
        for call, name in _calls(tree, path):
            # A module of the project can have the name of one of these.
            if name in _LIMITS and _module_file(files, name.rpartition(".")[0]) is None:
                what, hint = _LIMITS[name]
                out.append(_finding(f"{name} {what}: {_CANNOT}.", hint, _spans(files, path, call.func)))
    # search.query@2 is made to be read page by page, which only the code of an activity can do.
    searches = {alias for alias, read in _table(doc, "reads").items() if isinstance(read, dict) and read.get("operation") == "search.query@1"}
    for path, tree in sources if searches else ():
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or call.func.attr != "read":
                continue
            alias = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "alias"), None)
            if isinstance(alias, ast.Constant) and alias.value in searches:
                out.append(_finding(
                    f"This search waits 2 minutes at most for its turn, because the code of an activity makes it (ctx.read({alias.value!r})).",
                    "Search in a step w.read of the flow, which waits as long as the run has time, and give its rows to the activity.",
                    _spans(files, path, call),
                ))
    return sorted(out, key=lambda f: (f["span"]["path"], f["span"]["start_byte"]))
