"""What a model in Python reads beside the rows it is handed, as far as its syntax tree shows it.

A name is followed to the module it was imported from, so `from os import environ as e` is seen.
What a function of another module does is not, nor a name that is worked out.
"""

import ast
from collections.abc import Collection, Iterator, Mapping, Sequence

# Modules that are there to reach a network, a machine, a file, a clock or chance.
_OUTSIDE = frozenset(
    # chance
    "random secrets "
    # files and what runs beside
    "dbm fileinput getpass glob importlib linecache locale mmap pkgutil platform pwd resource "
    "runpy shelve shutil sqlite3 subprocess tempfile dotenv fsspec "
    # a network
    "aiohttp boto3 botocore ftplib gcsfs google.auth google.cloud http.client http.server httpx "
    "huggingface_hub imaplib nntplib paramiko poplib psycopg psycopg2 pymongo redis requests s3fs "
    "smtplib socket socketserver sqlalchemy ssl telnetlib urllib.request urllib3 websocket "
    "websockets xmlrpc".split()
)
# Modules of which these parts, and what is in them, only compute.
_ONLY = {
    "os": "os.path.basename os.path.commonpath os.path.commonprefix os.path.dirname os.path.isabs "
    "os.path.join os.path.normpath os.path.split os.path.splitext os.fspath os.linesep os.sep "
    "os.PathLike",
    "sys": "sys.byteorder sys.float_info sys.getrecursionlimit sys.getsizeof sys.intern "
    "sys.maxsize sys.maxunicode sys.setrecursionlimit sys.stderr sys.stdout sys.version_info",
    "time": "time.strptime time.struct_time",
    "uuid": "uuid.UUID uuid.uuid3 uuid.uuid5 uuid.NAMESPACE_DNS uuid.NAMESPACE_OID "
    "uuid.NAMESPACE_URL uuid.NAMESPACE_X500",
    "pathlib": "pathlib.PurePath pathlib.PurePosixPath pathlib.PureWindowsPath",
    "urllib": "urllib.parse urllib.error",
    "http": "http.HTTPStatus http.HTTPMethod",
    "io": "io.BytesIO io.StringIO io.TextIOWrapper",
}
_PURE = {module: tuple(names.split()) for module, names in _ONLY.items()}
# Parts of modules that else compute.
_NEVER = frozenset(
    "duckdb.connect numpy.fromfile numpy.genfromtxt numpy.load numpy.loadtxt numpy.memmap "
    "numpy.random pyarrow.OSFile pyarrow.dataset pyarrow.fs pyarrow.memory_map".split()
)
# Whatever these are called on: a day of any library, a Path that was handed on, or DuckDB.
_CLOCKS = frozenset({"now", "utcnow", "today"})
_FILES = frozenset({"from_csv_auto", "from_parquet", "iterdir", "rglob", "table_function"})
_FILE_PREFIXES = ("read_", "scan_")
# `hash` of a text and `id` are others in each run of Python.
_BUILT_IN = frozenset({"__import__", "eval", "exec", "hash", "id", "input", "open"})


def beside_input(
    nodes: Sequence[ast.AST], module: Sequence[ast.AST] | None = None
) -> Iterator[str]:
    """What it uses that is no part of its input, by name. `nodes` may be one function of a
    `module`: it then counts with what it names, and not with what else is imported there."""
    modules, own = _imports(module or nodes), bound(nodes)
    if module is not None:
        named = {n.id for n in nodes if isinstance(n, ast.Name)}
        brought = {name for own_name, name in modules.items() if own_name in named}
        yield from (name for name in sorted(brought) if _is_in(name, _OUTSIDE))
    imported = [name for node in nodes for _, name in _brings(node)]
    yield from (name for name in imported if _is_in(name, _OUTSIDE) or _is_all_of(name))
    inside = {id(node.value) for node in nodes if isinstance(node, ast.Attribute)}
    for node in nodes:
        if isinstance(node, ast.Attribute | ast.Name) and id(node) not in inside:
            yield from _named(node, modules, own)
    called = [node.func for node in nodes if isinstance(node, ast.Call)]
    for name in [_spelled(func) for func in called if isinstance(func, ast.Attribute)]:
        if name[-1] in _CLOCKS and name[0] not in modules:
            yield f"{name[-1]}()"


def of_the_session(nodes: Sequence[ast.AST]) -> Iterator[str]:
    """The tables that a model asks of DuckDB by their names. `session` is what dbt hands it."""
    models = [n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == "model"]
    sessions = {arg.arg for model in models for arg in model.args.args[1:2]}
    for node in nodes:
        names = _spelled(node) if isinstance(node, ast.Attribute) else []
        if names[1:] in (["table"], ["view"]) and names[0] in sessions:
            yield ".".join(names)


def _brings(node: ast.AST) -> Iterator[tuple[str, str]]:
    """Each name that an import gives the file, with what it stands for in full."""
    if isinstance(node, ast.Import):
        for name in node.names:
            yield name.asname or name.name, name.name
    elif isinstance(node, ast.ImportFrom) and not node.level:
        for name in node.names:
            yield name.asname or name.name, f"{node.module}.{name.name}"


def _imports(nodes: Sequence[ast.AST]) -> dict[str, str]:
    """`import a.b` gives the name a, and any other import the one that it says."""
    found = [pair for node in nodes for pair in _brings(node)]
    return {
        own.partition(".")[0]: own.partition(".")[0] if own == name else name for own, name in found
    }


def _is_all_of(name: str) -> bool:
    """Whether it is `import *` from a module that does more than compute."""
    return name.endswith(".*") and name.partition(".")[0] in _PURE


def bound(nodes: Sequence[ast.AST]) -> set[str]:
    """The names that the file itself gives something."""
    found = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    found |= {n.arg for n in nodes if isinstance(n, ast.arg)}
    return found | {n.name for n in nodes if isinstance(n, ast.FunctionDef | ast.ClassDef)}


def _named(
    node: ast.Attribute | ast.Name, modules: Mapping[str, str], own: set[str]
) -> Iterator[str]:
    root, *parts = _spelled(node)
    if any(part in _FILES or part.startswith(_FILE_PREFIXES) for part in parts):
        yield ".".join(parts)
    elif root in modules:
        yield from _of_a_module(".".join([modules[root], *parts]))
    elif not parts and root in _BUILT_IN - own:
        yield f"{root}()"


def _spelled(node: ast.expr) -> list[str]:
    """The names in a.b.c, the first of them empty where that is no name."""
    names: list[str] = []
    while isinstance(node, ast.Attribute):
        names.insert(0, node.attr)
        node = node.value
    return [node.id if isinstance(node, ast.Name) else "", *names]


def _of_a_module(name: str) -> Iterator[str]:
    computes = _PURE.get(name.partition(".")[0])
    beside = computes is not None and not _is_in(name, computes)
    if beside or _is_in(name, _NEVER) or name.rpartition(".")[2] in _CLOCKS:
        yield name


def _is_in(name: str, holders: Collection[str]) -> bool:
    return any(name == holder or name.startswith(f"{holder}.") for holder in holders)
