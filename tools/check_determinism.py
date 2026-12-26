# SPDX-License-Identifier: Apache-2.0

"""AST determinism and safety gate enforcing rules R1-R8 on packages/*/src."""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_CHECKOUT_VOCAB_RE = re.compile(r"(^|_)(checkout|place_order|submit_order|pay)(_|$)")

_WALL_CLOCK_ATTRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("datetime.datetime", "now"),
        ("datetime.datetime", "utcnow"),
        ("datetime.datetime", "today"),
        ("datetime.date", "today"),
        ("time", "time"),
        ("time", "time_ns"),
        ("time", "monotonic"),
    }
)
_NO_ARG_CLOCK_ATTRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("time", "localtime"),
        ("time", "gmtime"),
    }
)
_DOMAIN_MODULES: frozenset[str] = frozenset(
    {
        "identity",
        "presence",
        "consumption",
        "inventory",
        "meals",
        "composer",
        "cart_sync",
        "learning",
        "replay",
    }
)
_FORBIDDEN_HTTP_MODULES: frozenset[str] = frozenset(
    {
        "apprise",
        "http.client",
        "urllib.request",
        "requests",
        "urllib3",
        "aiohttp",
    }
)
_SQL_EXECUTE_NAMES: frozenset[str] = frozenset({"execute", "executemany", "executescript"})
_ENV_ATTRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("os", "environ"),
        ("os", "environb"),
        ("os", "getenv"),
        ("os", "putenv"),
    }
)


@dataclass(frozen=True, slots=True)
class Finding:
    path: Path
    line: int
    rule: str
    message: str


def _camel_to_snake(name: str) -> str:
    return _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name).lower()


def _rel_parts(path: Path) -> tuple[str, ...]:
    parts = path.as_posix().split("/")
    for idx, part in enumerate(parts):
        if part == "src" and idx + 1 < len(parts):
            return tuple(parts[idx + 1 :])
    return tuple(parts)


def _is_clock_module(rel: tuple[str, ...]) -> bool:
    return rel == ("skafferi", "clock.py")


def _is_registry_module(rel: tuple[str, ...]) -> bool:
    return rel == ("skafferi", "providers", "registry.py")


def _is_config_module(rel: tuple[str, ...]) -> bool:
    return len(rel) >= 2 and rel[0] == "skafferi" and rel[1] == "config"


def _is_store_module(rel: tuple[str, ...]) -> bool:
    return len(rel) >= 2 and rel[0] == "skafferi" and rel[1] == "store"


def _is_domain_module(rel: tuple[str, ...]) -> bool:
    return len(rel) >= 2 and rel[0] == "skafferi" and rel[1] in _DOMAIN_MODULES


def _resolve_dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        parent = _resolve_dotted(node.value, aliases)
        if parent is not None:
            return f"{parent}.{node.attr}"
    return None


def _build_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname if alias.asname is not None else alias.name.split(".")[0]
                if alias.asname is None and "." in alias.name:
                    aliases[local] = local
                else:
                    aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname if alias.asname is not None else alias.name
                aliases[local] = f"{node.module}.{alias.name}"
    # Single-pass propagation for simple local aliases (e.g. f = datetime.now, r = random).
    for _ in range(3):
        changed = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target_name = node.targets[0].id
                if target_name in aliases:
                    continue
                resolved = _resolve_dotted(node.value, aliases)
                if resolved is not None and resolved != target_name:
                    aliases[target_name] = resolved
                    changed = True
        if not changed:
            break
    return aliases


def _collect_entry_point_vars(tree: ast.AST, aliases: dict[str, str]) -> set[str]:
    ep_vars: set[str] = {"ep", "entry_point"}
    collections: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Call)
            and _resolve_dotted(node.value.func, aliases)
            in {"importlib.metadata.entry_points", "entry_points"}
        ):
            collections.add(node.targets[0].id)
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.For, ast.AsyncFor))
            and isinstance(node.target, ast.Name)
            and (
                (
                    isinstance(node.iter, ast.Call)
                    and _resolve_dotted(node.iter.func, aliases)
                    in {"importlib.metadata.entry_points", "entry_points"}
                )
                or (isinstance(node.iter, ast.Name) and node.iter.id in collections)
            )
        ):
            ep_vars.add(node.target.id)
    return ep_vars


def _body_has_sql_call(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        for node in ast.walk(stmt):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _SQL_EXECUTE_NAMES
            ):
                return True
    return False


def _is_broad_or_sqlite_handler(exc_type: ast.expr | None, aliases: dict[str, str]) -> bool:
    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Tuple):
        return any(_is_broad_or_sqlite_handler(elt, aliases) for elt in exc_type.elts)
    resolved = _resolve_dotted(exc_type, aliases)
    if resolved is None:
        return False
    return (
        resolved in {"Exception", "BaseException", "builtins.Exception", "builtins.BaseException"}
        or resolved.startswith("sqlite3.")
        or resolved == "sqlite3"
    )


def _branch_may_exit_without_raise(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, ast.Raise):
            return False
        if isinstance(stmt, (ast.Return, ast.Break, ast.Continue)):
            return True
        if isinstance(stmt, ast.If) and (
            _branch_may_exit_without_raise(stmt.body) or _branch_may_exit_without_raise(stmt.orelse)
        ):
            return True
    return False


def _stmts_unconditionally_raise(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, ast.Raise):
            return True
        if isinstance(stmt, (ast.Return, ast.Break, ast.Continue)):
            return False
        if isinstance(stmt, ast.If):
            if (
                stmt.orelse
                and _stmts_unconditionally_raise(stmt.body)
                and _stmts_unconditionally_raise(stmt.orelse)
            ):
                return True
            if _branch_may_exit_without_raise(stmt.body) or _branch_may_exit_without_raise(
                stmt.orelse
            ):
                return False
    return False


def check_source(source: str, path: Path) -> list[Finding]:
    tree = ast.parse(source, filename=str(path))
    rel = _rel_parts(path)
    aliases = _build_aliases(tree)
    ep_vars = _collect_entry_point_vars(tree, aliases)
    findings: list[Finding] = []

    allow_clock = _is_clock_module(rel)
    allow_registry = _is_registry_module(rel)
    allow_config = _is_config_module(rel)
    in_store = _is_store_module(rel)
    in_domain = _is_domain_module(rel)

    for node in ast.walk(tree):
        # R8: no postponed annotations in packages/*/src
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            findings.extend(
                Finding(
                    path,
                    node.lineno,
                    "R8",
                    "from __future__ import annotations is forbidden in src",
                )
                for alias in node.names
                if alias.name == "annotations"
            )

        # R6: raw HTTP / apprise imports
        if isinstance(node, ast.Import):
            findings.extend(
                Finding(
                    path,
                    node.lineno,
                    "R6",
                    f"Forbidden HTTP/notifier import: {alias.name}",
                )
                for alias in node.names
                if alias.name in _FORBIDDEN_HTTP_MODULES
                or any(alias.name.startswith(f"{mod}.") for mod in _FORBIDDEN_HTTP_MODULES)
            )
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            mod = node.module
            if mod in _FORBIDDEN_HTTP_MODULES or any(
                mod.startswith(f"{fm}.") for fm in _FORBIDDEN_HTTP_MODULES
            ):
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        "R6",
                        f"Forbidden HTTP/notifier import: {mod}",
                    )
                )
            for alias in node.names:
                full = f"{mod}.{alias.name}"
                if full in _FORBIDDEN_HTTP_MODULES:
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            "R6",
                            f"Forbidden HTTP/notifier import: {full}",
                        )
                    )
            # R3: import_module / entry_points imported from importlib
            if not allow_registry and mod in {"importlib", "importlib.metadata"}:
                findings.extend(
                    Finding(
                        path,
                        node.lineno,
                        "R3",
                        f"Dynamic import {mod}.{alias.name} allowed only in registry.py",
                    )
                    for alias in node.names
                    if alias.name in {"import_module", "entry_points"}
                )

        # R7: checkout vocabulary in function / method names
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            normalized = _camel_to_snake(node.name)
            if _CHECKOUT_VOCAB_RE.search(normalized):
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        "R7",
                        f"Forbidden checkout/payment vocabulary in function name: {node.name}",
                    )
                )

        # R5: environment reads (attribute or direct reference)
        if not allow_config and isinstance(node, ast.Attribute):
            resolved = _resolve_dotted(node, aliases)
            if resolved is not None and "." in resolved:
                parent, attr = resolved.rsplit(".", 1)
                if (parent, attr) in _ENV_ATTRS:
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            "R5",
                            f"Environment access {resolved} allowed only in skafferi/config/",
                        )
                    )
        if not allow_config and isinstance(node, ast.Name):
            resolved_name = aliases.get(node.id)
            if resolved_name in {"os.environ", "os.environb", "os.getenv", "os.putenv"}:
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        "R5",
                        f"Environment access {resolved_name} allowed only in skafferi/config/",
                    )
                )

        # R4: swallowed SQL errors in skafferi/store (including except* / TryStar)
        if in_store and isinstance(node, (ast.Try, ast.TryStar)) and _body_has_sql_call(node.body):
            findings.extend(
                Finding(
                    path,
                    handler.lineno,
                    "R4",
                    "Swallowed SQL error without unconditional re-raise",
                )
                for handler in node.handlers
                if _is_broad_or_sqlite_handler(handler.type, aliases)
                and not _stmts_unconditionally_raise(handler.body)
            )

        # Call-based checks: R1, R2, R3
        if isinstance(node, ast.Call):
            target = _resolve_dotted(node.func, aliases)
            if target is not None:
                if not allow_clock and "." in target:
                    parent, attr = target.rsplit(".", 1)
                    if (parent, attr) in _WALL_CLOCK_ATTRS:
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                "R1",
                                f"Wall/monotonic clock {target} allowed only in skafferi/clock.py",
                            )
                        )
                    if (
                        (parent, attr) in _NO_ARG_CLOCK_ATTRS
                        and not node.args
                        and not node.keywords
                    ):
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                "R1",
                                f"No-arg clock call {target}() allowed only in skafferi/clock.py",
                            )
                        )

                # R2: ambient randomness (including unseeded random.Random())
                if target.startswith("random.") and target != "random.Random":
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            "R2",
                            f"Ambient module-level randomness {target} is forbidden",
                        )
                    )
                if target == "random.Random":
                    seed_kw = next((kw.value for kw in node.keywords if kw.arg == "x"), None)
                    first_arg = node.args[0] if node.args else seed_kw
                    if first_arg is None or (
                        isinstance(first_arg, ast.Constant) and first_arg.value is None
                    ):
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                "R2",
                                "Unseeded random.Random() is forbidden; pass an explicit seed",
                            )
                        )
                if in_domain and target in {"uuid.uuid1", "uuid.uuid4"}:
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            "R2",
                            f"Ambient randomness {target} forbidden in domain modules",
                        )
                    )
                if in_domain and target.startswith("secrets."):
                    findings.append(
                        Finding(
                            path,
                            node.lineno,
                            "R2",
                            f"secrets access {target} forbidden in domain modules",
                        )
                    )

                # R3: dynamic import
                if not allow_registry:
                    if target in {
                        "__import__",
                        "importlib.import_module",
                        "importlib.metadata.entry_points",
                        "builtins.__import__",
                    }:
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                "R3",
                                f"Dynamic import {target} allowed only in registry.py",
                            )
                        )
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "load"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in ep_vars
                    ):
                        findings.append(
                            Finding(
                                path,
                                node.lineno,
                                "R3",
                                "EntryPoint.load() allowed only in skafferi/providers/registry.py",
                            )
                        )

    findings.sort(key=lambda f: (str(f.path), f.line, f.rule, f.message))
    return findings


def iter_source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    if root.is_file() and root.suffix == ".py":
        return [root]
    for path in sorted(root.rglob("*.py")):
        parts = path.parts
        if "tests" in parts or "__pycache__" in parts:
            continue
        if "src" in parts:
            files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    target = Path(args[0]) if args else Path("packages")
    all_findings: list[Finding] = []
    for path in iter_source_files(target):
        all_findings.extend(check_source(path.read_text(encoding="utf-8"), path))
    for finding in all_findings:
        print(f"{finding.path}:{finding.line} {finding.rule} {finding.message}")
    return 1 if all_findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
