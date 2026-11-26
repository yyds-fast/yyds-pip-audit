# -*- coding:utf-8 -*-

from __future__ import annotations

import ast
import logging
import os
import re
import sys
from collections import defaultdict, deque
from importlib import metadata
from pathlib import Path
from typing import Any

from packaging.markers import InvalidMarker, Marker
from packaging.requirements import InvalidRequirement, Requirement
from pathspec import PathSpec

try:
    from pathspec import GitIgnoreSpec
except ImportError:  # pragma: no cover - compatibility with older pathspec
    GitIgnoreSpec = None

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

logger = logging.getLogger(__name__)

# Default directories to ignore during traversal
DEFAULT_EXCLUDES = {
    ".venv",
    "venv",
    "env",
    ".env",
    "__pycache__",
    ".git",
    ".idea",
    ".vscode",
    "build",
    "dist",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytype",
    ".pyre",
    ".hg",
    ".svn",
    "egg-info",
    ".eggs",
    "__pypackages__",
    "site-packages",
    ".pixi",
    "htmlcov",
}

MAX_PYTHON_FILE_BYTES = 2 * 1024 * 1024

_HOST_STDLIB = frozenset(sys.stdlib_module_names) | frozenset(sys.builtin_module_names)
_STDLIB_ADDED_311 = frozenset({"tomllib", "_typing"})
_STDLIB_REMOVED_312 = frozenset({"asynchat", "asyncore", "distutils", "imp", "smtpd"})
_STDLIB_REMOVED_313 = frozenset(
    {
        "aifc",
        "audioop",
        "cgi",
        "cgitb",
        "chunk",
        "crypt",
        "imghdr",
        "lib2to3",
        "mailcap",
        "msilib",
        "nis",
        "nntplib",
        "ossaudiodev",
        "pipes",
        "sndhdr",
        "spwd",
        "sunau",
        "telnetlib",
        "uu",
        "xdrlib",
    }
)

_NORMALIZE_RE = re.compile(r"[-_.]+")
_INLINE_COMMENT_RE = re.compile(r"\s+#.*$")
_PIP_VALUE_OPT_RE = re.compile(
    r"(?:^|\s+)(?:--hash|--index-url|--extra-index-url|--find-links|"
    r"--no-binary|--only-binary|--trusted-host|--config-settings|-i|-f)"
    r"(?:=|\s+)\S+"
)
_PIP_FLAG_OPT_RE = re.compile(
    r"(?:^|\s+)(?:--prefer-binary|--no-build-isolation|--use-pep517|--pre|--require-hashes)(?=\s|$)"
)
_EGG_DELIM_RE = re.compile(r"[;&\s]")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PORT_ENV_PLACEHOLDER_RE = re.compile(r":\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_PY_VER_DIR_RE = re.compile(r"python(\d+)\.(\d+)")


def _warn(message: str) -> None:
    """
    Emit a warning through standard logging when handlers are attached, or fall
    back to current sys.stderr when WARNING level is enabled.
    """
    if logger.hasHandlers():
        logger.warning(message)
    elif logger.isEnabledFor(logging.WARNING):
        print(f"Warning: {message}", file=sys.stderr)


def _stdlib_for_version(
    target_version: tuple[int, int] | None = None,
) -> frozenset[str]:
    host_ver = (sys.version_info.major, sys.version_info.minor)
    if target_version is None or target_version == host_ver:
        return _HOST_STDLIB

    adjusted = set(_HOST_STDLIB)
    if target_version < (3, 11):
        adjusted -= _STDLIB_ADDED_311
    else:
        adjusted |= _STDLIB_ADDED_311

    if target_version >= (3, 12):
        adjusted -= _STDLIB_REMOVED_312
    else:
        adjusted |= _STDLIB_REMOVED_312

    if target_version >= (3, 13):
        adjusted -= _STDLIB_REMOVED_313
    else:
        adjusted |= _STDLIB_REMOVED_313

    return frozenset(adjusted)


def normalize_package_name(name: str) -> str:
    """
    Normalize package name according to PEP 503.
    Lowers the name and replaces any sequence of ., _, - with a single -.
    """
    if not name:
        return ""
    return _NORMALIZE_RE.sub("-", name).lower()


def _is_valid_module_path(mod_path: Any) -> bool:
    """Return True if mod_path is a dot-separated sequence of Python identifiers."""
    if not mod_path or not isinstance(mod_path, str):
        return False
    return all(part.isidentifier() for part in mod_path.split("."))


def _resolve_relative_import(name: str, package: str | None) -> str | None:
    """
    Resolve a relative module string (e.g. '.sub') against a static package name.
    Returns None when resolution is impossible or invalid.
    """
    level = len(name) - len(name.lstrip("."))
    remainder = name[level:]
    if level == 0:
        return name
    if not package or not _is_valid_module_path(package):
        return None
    pkg_parts = package.split(".")
    if len(pkg_parts) < level:
        return None
    anchor_parts = pkg_parts[: len(pkg_parts) - (level - 1)]
    if remainder:
        return f"{'.'.join(anchor_parts)}.{remainder}"
    return ".".join(anchor_parts)


def _extract_constant_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _get_call_arg(call_node: ast.Call, index: int, keyword_name: str) -> ast.AST | None:
    if len(call_node.args) > index:
        return call_node.args[index]
    for kw in call_node.keywords:
        if kw.arg == keyword_name:
            return kw.value
    return None


def _is_type_checking_expr(
    expr: ast.AST, typing_aliases: set[str], type_checking_names: set[str]
) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in type_checking_names
    if isinstance(expr, ast.Attribute):
        return (
            isinstance(expr.value, ast.Name)
            and expr.value.id in typing_aliases
            and expr.attr == "TYPE_CHECKING"
        )
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "bool"
        and len(expr.args) == 1
    ):
        return _is_type_checking_expr(expr.args[0], typing_aliases, type_checking_names)
    return False


def _classify_type_checking_guard(
    test: ast.AST, typing_aliases: set[str], type_checking_names: set[str]
) -> bool | None:
    """
    Return True when an `if` test is always False at runtime due to TYPE_CHECKING,
    False when `if not TYPE_CHECKING:` (always True at runtime), or None otherwise.
    """
    if _is_type_checking_expr(test, typing_aliases, type_checking_names):
        return True
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        if _is_type_checking_expr(test.operand, typing_aliases, type_checking_names):
            return False
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        if any(
            _is_type_checking_expr(val, typing_aliases, type_checking_names)
            for val in test.values
        ):
            return True
    return None


def _extract_int_tuple(node: ast.AST) -> tuple[int, ...] | None:
    if isinstance(node, (ast.Tuple, ast.List)):
        items: list[int] = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and type(elt.value) is int:
                items.append(elt.value)
            else:
                return None
        return tuple(items)
    return None


def _is_sys_version_info(node: ast.AST, sys_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return (
            isinstance(node.value, ast.Name)
            and node.value.id in sys_aliases
            and node.attr == "version_info"
        )
    if isinstance(node, ast.Subscript):
        return _is_sys_version_info(node.value, sys_aliases)
    return False


def _evaluate_env_guard(
    test: ast.AST,
    target_version: tuple[int, int],
    target_platform: str,
    sys_aliases: set[str],
    os_aliases: set[str],
) -> bool | None:
    """
    Evaluate simple static sys.version_info / sys.platform / os.name guards when
    evaluate_markers=True. Returns True, False, or None if unknown.
    """
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _evaluate_env_guard(
            test.operand, target_version, target_platform, sys_aliases, os_aliases
        )
        return None if inner is None else (not inner)

    if (
        not isinstance(test, ast.Compare)
        or len(test.ops) != 1
        or len(test.comparators) != 1
    ):
        return None

    left = test.left
    op = test.ops[0]
    right = test.comparators[0]

    # sys.version_info < (3, 11), >= (3, 12), etc.
    if _is_sys_version_info(left, sys_aliases):
        ver_rhs = _extract_int_tuple(right)
        if ver_rhs:
            lhs = target_version[: len(ver_rhs)]
            rhs = ver_rhs[: len(lhs)]
            if isinstance(op, ast.Lt):
                return lhs < rhs
            if isinstance(op, ast.LtE):
                return lhs <= rhs
            if isinstance(op, ast.Gt):
                return lhs > rhs
            if isinstance(op, ast.GtE):
                return lhs >= rhs
            if isinstance(op, ast.Eq):
                return lhs == rhs
            if isinstance(op, ast.NotEq):
                return lhs != rhs

    # sys.platform == 'win32' / os.name == 'nt'
    if isinstance(left, ast.Attribute) and isinstance(left.value, ast.Name):
        rhs_str = _extract_constant_str(right)
        if rhs_str is not None:
            actual: str | None = None
            if left.value.id in sys_aliases and left.attr == "platform":
                actual = target_platform
            elif left.value.id in os_aliases and left.attr == "name":
                actual = "nt" if target_platform == "win32" else "posix"
            if actual is not None:
                if isinstance(op, ast.Eq):
                    return actual == rhs_str
                if isinstance(op, ast.NotEq):
                    return actual != rhs_str

    return None


def _catches_import_error(handlers: list[ast.ExceptHandler]) -> bool:
    import_err_names = {
        "ImportError",
        "ModuleNotFoundError",
        "Exception",
        "BaseException",
    }
    for handler in handlers:
        if handler.type is None:
            return True
        if isinstance(handler.type, ast.Name) and handler.type.id in import_err_names:
            return True
        if isinstance(handler.type, ast.Tuple) and any(
            isinstance(elt, ast.Name) and elt.id in import_err_names
            for elt in handler.type.elts
        ):
            return True
    return False


def _try_body_satisfied_by_available(
    body: list[ast.stmt], available_top_levels: frozenset[str]
) -> bool:
    """
    Return True when a `try:` block imports one or more modules and every imported
    module in the block is guaranteed available (e.g. `try: import tomllib` on 3.11+).
    """
    imported_tops: list[str] = []
    for stmt in body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                imported_tops.append(alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0 and stmt.module:
                imported_tops.append(stmt.module.split(".")[0])
            else:
                return False
        else:
            return False
    return bool(imported_tops) and all(
        top in available_top_levels for top in imported_tops
    )


class ImportVisitor:
    """
    Iterative, single-pass AST visitor that extracts absolute imports and static
    dynamic imports without recursion-depth limits.
    Ignores `if TYPE_CHECKING:` blocks by default.
    """

    def __init__(
        self,
        include_type_checking: bool = False,
        evaluate_markers: bool = False,
        target_version: tuple[int, int] | None = None,
        target_platform: str | None = None,
        available_top_levels: frozenset[str] | None = None,
    ) -> None:
        self.imports: set[str] = set()
        self.importlib_aliases: set[str] = {"importlib"}
        self.import_module_aliases: set[str] = set()
        self.include_type_checking = include_type_checking
        self.evaluate_markers = evaluate_markers
        self.target_version = target_version or (
            sys.version_info.major,
            sys.version_info.minor,
        )
        self.target_platform = target_platform or sys.platform
        self.available_top_levels = (
            available_top_levels
            if available_top_levels is not None
            else _stdlib_for_version(self.target_version)
        )

    def _collect_top_level_guard_aliases(
        self, node: ast.AST
    ) -> tuple[set[str], set[str], set[str], set[str]]:
        typing_aliases = {"typing", "typing_extensions"}
        type_checking_names = {"TYPE_CHECKING"}
        sys_aliases = {"sys"}
        os_aliases = {"os"}

        stmts = node.body if isinstance(node, ast.Module) else ()
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name in {"typing", "typing_extensions"}:
                        typing_aliases.add(alias.asname or alias.name)
                    elif alias.name == "sys":
                        sys_aliases.add(alias.asname or alias.name)
                    elif alias.name == "os":
                        os_aliases.add(alias.asname or alias.name)
            elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
                if stmt.module in {"typing", "typing_extensions"}:
                    for alias in stmt.names:
                        if alias.name == "TYPE_CHECKING":
                            type_checking_names.add(alias.asname or alias.name)
        return typing_aliases, type_checking_names, sys_aliases, os_aliases

    def visit(self, node: ast.AST) -> None:
        typing_aliases, type_checking_names, sys_aliases, os_aliases = (
            self._collect_top_level_guard_aliases(node)
        )
        calls: list[ast.Call] = []
        queue: deque[ast.AST] = deque([node])

        while queue:
            curr = queue.popleft()

            if isinstance(curr, ast.If):
                if not self.include_type_checking:
                    tc_guard = _classify_type_checking_guard(
                        curr.test, typing_aliases, type_checking_names
                    )
                    if tc_guard is True:
                        queue.extend(curr.orelse)
                        continue
                    if tc_guard is False:
                        queue.extend(curr.body)
                        continue

                if self.evaluate_markers:
                    env_guard = _evaluate_env_guard(
                        curr.test,
                        self.target_version,
                        self.target_platform,
                        sys_aliases,
                        os_aliases,
                    )
                    if env_guard is True:
                        queue.extend(curr.body)
                        continue
                    if env_guard is False:
                        queue.extend(curr.orelse)
                        continue

            elif isinstance(curr, ast.Try) and self.evaluate_markers:
                if _catches_import_error(
                    curr.handlers
                ) and _try_body_satisfied_by_available(
                    curr.body, self.available_top_levels
                ):
                    queue.extend(curr.body)
                    queue.extend(curr.orelse)
                    queue.extend(curr.finalbody)
                    continue

            elif isinstance(curr, ast.Import):
                for alias in curr.names:
                    if _is_valid_module_path(alias.name):
                        self.imports.add(alias.name)
                    if alias.name == "importlib":
                        self.importlib_aliases.add(alias.asname or alias.name)
                    elif alias.name in {"typing", "typing_extensions"}:
                        typing_aliases.add(alias.asname or alias.name)
                continue

            elif isinstance(curr, ast.ImportFrom):
                if curr.level == 0 and curr.module:
                    for alias in curr.names:
                        if alias.name == "*":
                            if _is_valid_module_path(curr.module):
                                self.imports.add(curr.module)
                        else:
                            full_path = f"{curr.module}.{alias.name}"
                            if _is_valid_module_path(full_path):
                                self.imports.add(full_path)
                        if curr.module == "importlib" and alias.name == "import_module":
                            self.import_module_aliases.add(alias.asname or alias.name)
                        elif (
                            curr.module in {"typing", "typing_extensions"}
                            and alias.name == "TYPE_CHECKING"
                        ):
                            type_checking_names.add(alias.asname or alias.name)
                continue

            elif isinstance(curr, ast.Call):
                calls.append(curr)

            queue.extend(ast.iter_child_nodes(curr))

        for call in calls:
            self._inspect_call(call)

    def _inspect_call(self, node: ast.Call) -> None:
        is_import_module = False
        is_dunder_import = False

        if isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id in self.importlib_aliases
                and node.func.attr == "import_module"
            ):
                is_import_module = True
        elif isinstance(node.func, ast.Name):
            if node.func.id in self.import_module_aliases:
                is_import_module = True
            elif node.func.id == "__import__":
                is_dunder_import = True

        if not (is_import_module or is_dunder_import):
            return

        name_node = _get_call_arg(node, 0, "name")
        raw_name = _extract_constant_str(name_node)
        if not raw_name:
            return

        if raw_name.startswith("."):
            if not is_import_module:
                return
            pkg_node = _get_call_arg(node, 1, "package")
            pkg_name = _extract_constant_str(pkg_node)
            resolved = _resolve_relative_import(raw_name, pkg_name)
        else:
            resolved = raw_name

        if resolved and _is_valid_module_path(resolved):
            self.imports.add(resolved)


def _read_gitignore_lines(directory_path: str | os.PathLike[str]) -> list[str]:
    gitignore_path = Path(directory_path) / ".gitignore"
    if not gitignore_path.is_file():
        return []

    try:
        return gitignore_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError as exc:
        _warn(f"Failed to read {gitignore_path}: {exc}")
        return []


def parse_gitignore(project_dir: str | os.PathLike[str]) -> list[str]:
    """
    Parses .gitignore file in project_dir and returns a list of patterns to exclude.
    """
    patterns = []
    for line in _read_gitignore_lines(project_dir):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("/"):
            line = line[:-1]
        patterns.append(line.replace("\\", "/"))
    return patterns


def _build_gitignore_spec_from_lines(lines: list[str]) -> PathSpec:
    """Build a matcher implementing Git's wildmatch and negation rules."""
    if GitIgnoreSpec is not None:
        return GitIgnoreSpec.from_lines(lines)
    return PathSpec.from_lines("gitwildmatch", lines)


def _scope_gitignore_line(line: str, relative_dir: Path) -> str:
    """Translate a nested .gitignore rule to a project-root-relative rule."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""

    is_negated = stripped.startswith("!")
    prefix = "!" if is_negated else ""
    pattern = stripped[1:] if is_negated else stripped

    if pattern.startswith("/"):
        pattern = pattern[1:]
    elif "/" not in pattern.rstrip("/"):
        pattern = f"**/{pattern}"

    return f"{prefix}{relative_dir.as_posix()}/{pattern}"


def _is_gitignored(
    target_path: Path,
    gitignore_stack: tuple[tuple[Path, PathSpec], ...],
    is_dir: bool = False,
) -> bool:
    """
    Evaluate ancestor .gitignore specs from deepest directory to project root.
    Deepest matching rule wins (respecting !negation across nested .gitignore files).
    """
    suffix = "/" if is_dir else ""
    for base_dir, spec in reversed(gitignore_stack):
        rel_str = f"{target_path.relative_to(base_dir).as_posix()}{suffix}"
        if hasattr(spec, "check_file"):
            result = spec.check_file(rel_str)
            if result.include is not None:
                return bool(result.include)
        elif spec.match_file(rel_str):  # pragma: no cover - legacy pathspec fallback
            return True
    return False


def should_exclude(
    dir_name: str, rel_path_str: str = "", exclude_dirs: set[str] | None = None
) -> bool:
    """
    Check if a directory should be excluded from scanning (backward compatibility).
    """
    if exclude_dirs is None:
        exclude_dirs = DEFAULT_EXCLUDES

    norm_rel_path = rel_path_str.replace("\\", "/")
    if dir_name in exclude_dirs or norm_rel_path in exclude_dirs:
        return True
    if dir_name.endswith(".egg-info"):
        return True
    return False


def should_exclude_dir(
    dir_full_path: str | os.PathLike[str],
    dir_name: str,
    project_path: Path,
    exclude_base_names: set[str],
    exclude_absolute_paths: set[Path],
) -> bool:
    """
    Determine if a directory should be excluded from search (backward compatibility).
    """
    if dir_name in exclude_base_names or dir_name.endswith(".egg-info"):
        return True

    try:
        dir_abs = Path(dir_full_path).resolve()
        for p in exclude_absolute_paths:
            p_abs = Path(p).resolve()
            if dir_abs == p_abs or dir_abs.is_relative_to(p_abs):
                return True
    except (OSError, RuntimeError):
        return True

    return False


def _parse_pyvenv_cfg(venv_root: Path) -> dict[str, str]:
    cfg_path = venv_root / "pyvenv.cfg"
    info: dict[str, str] = {}
    if not cfg_path.is_file():
        return info
    try:
        for line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip().lower()] = v.strip()
    except OSError:
        pass
    return info


def _infer_venv_python_version(
    venv_root: Path, site_packages_dirs: list[str]
) -> tuple[int, int] | None:
    cfg = _parse_pyvenv_cfg(venv_root)
    for key in ("version", "version_info"):
        raw = cfg.get(key, "")
        parts = raw.split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])

    for sp in site_packages_dirs:
        match = _PY_VER_DIR_RE.search(sp)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def _discover_venv_details(
    venv_path: str | os.PathLike[str],
) -> tuple[list[str], tuple[int, int] | None]:
    """
    Locate (site_packages_dirs, inferred_python_version) for a virtual environment
    root, Python interpreter path, or explicit site-packages directory.
    """
    raw_path = Path(venv_path).expanduser()
    if not raw_path.exists():
        raise ValueError(f"Virtual environment path does not exist: {venv_path}")

    try:
        resolved = raw_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Failed to resolve virtual environment {venv_path}: {exc}"
        ) from exc

    if resolved.is_file():
        venv_root = resolved.parent.parent
    else:
        venv_root = resolved

    if venv_root.name in {"site-packages", "dist-packages"} and venv_root.is_dir():
        sp_list = [str(venv_root)]
        return sp_list, _infer_venv_python_version(venv_root.parent.parent, sp_list)

    candidates: list[str] = []
    for pattern in (
        "lib/python*/site-packages",
        "lib64/python*/site-packages",
        "lib/pypy*/site-packages",
        "Lib/site-packages",
    ):
        for match in sorted(venv_root.glob(pattern)):
            if match.is_dir():
                match_str = str(match)
                if match_str not in candidates:
                    candidates.append(match_str)

    if not candidates:
        raise ValueError(
            f"Could not find site-packages inside virtual environment: {venv_path}"
        )

    cfg = _parse_pyvenv_cfg(venv_root)
    if cfg.get("include-system-site-packages", "").lower() == "true":
        home_dir = cfg.get("home")
        if home_dir:
            base_prefix = Path(home_dir).resolve().parent
            for pattern in (
                "lib/python*/site-packages",
                "lib/python*/dist-packages",
                "lib64/python*/site-packages",
                "Lib/site-packages",
            ):
                for match in sorted(base_prefix.glob(pattern)):
                    if match.is_dir() and str(match) not in candidates:
                        candidates.append(str(match))

    return candidates, _infer_venv_python_version(venv_root, candidates)


def _discover_venv_site_packages(venv_path: str | os.PathLike[str]) -> list[str]:
    paths, _ = _discover_venv_details(venv_path)
    return paths


def _resolve_environment_info(
    project_path: Path, venv_path: str | os.PathLike[str] | None = None
) -> tuple[list[str] | None, tuple[int, int]]:
    """
    Determine (search_paths, target_python_version) with strict isolation:
    1. Explicit venv_path: strictly isolate to that environment's site-packages.
    2. Project-local .venv / venv (with pyvenv.cfg): if different from the active
       interpreter (e.g. running via pipx/uvx), isolate strictly to .venv without
       leaking pipx's own sys.path packages.
    3. Default: None (use active interpreter's metadata.distributions()).
    """
    host_ver = (sys.version_info.major, sys.version_info.minor)
    if venv_path is not None:
        sp_paths, detected_ver = _discover_venv_details(venv_path)
        return sp_paths, (detected_ver or host_ver)

    try:
        active_prefix = Path(sys.prefix).resolve()
    except (OSError, RuntimeError):
        active_prefix = Path(sys.prefix)

    for venv_dir_name in (".venv", "venv"):
        candidate_venv = project_path / venv_dir_name
        if (candidate_venv / "pyvenv.cfg").is_file():
            try:
                if candidate_venv.resolve() != active_prefix:
                    sp_paths, detected_ver = _discover_venv_details(candidate_venv)
                    return sp_paths, (detected_ver or host_ver)
            except (OSError, RuntimeError, ValueError):
                pass
            break

    return None, host_ver


def _iter_distribution_file_paths(dist: Any):
    """
    Yield relative file path strings from a distribution without paying stdlib
    PackagePath construction overhead on PathDistribution RECORD files.
    """
    if isinstance(dist, metadata.PathDistribution):
        try:
            record_text = dist.read_text("RECORD")
        except Exception:
            record_text = None
        if isinstance(record_text, str) and record_text:
            for line in record_text.splitlines():
                if line:
                    yield line.partition(",")[0]
            return

    try:
        dist_files = tuple(dist.files or ())
    except Exception:
        return

    for file_path in dist_files:
        yield str(file_path)


def _modules_from_editable_pth(dist: Any, pth_filenames: list[str]) -> list[str]:
    """Discover top-level modules exposed via PEP 660 / legacy editable .pth files."""
    dist_info_path = getattr(dist, "_path", None)
    if not dist_info_path:
        return []

    try:
        site_packages_dir = Path(str(dist_info_path)).parent
    except (OSError, TypeError):
        return []

    discovered: list[str] = []
    for pth_name in pth_filenames:
        pth_file = site_packages_dir / pth_name
        if not pth_file.is_file():
            continue
        try:
            lines = pth_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue

        for raw_line in lines:
            line = raw_line.strip()
            if (
                not line
                or line.startswith("#")
                or line.startswith(("import ", "import\t"))
            ):
                continue
            src_dir = Path(line)
            if not src_dir.is_absolute():
                src_dir = site_packages_dir / src_dir
            try:
                if not src_dir.is_dir():
                    continue
                with os.scandir(src_dir) as scanner:
                    for entry in scanner:
                        ename = entry.name
                        if ename.startswith(".") or ename.endswith(
                            (".dist-info", ".egg-info")
                        ):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if (
                                ename.isidentifier()
                                and (Path(entry.path) / "__init__.py").is_file()
                            ):
                                discovered.append(ename)
                        elif ename.endswith(".py"):
                            stem = ename[:-3]
                            if (
                                stem != "__init__"
                                and not stem.startswith("__editable___")
                                and stem.isidentifier()
                            ):
                                discovered.append(stem)
                        elif ename.endswith((".so", ".pyd")):
                            stem = ename.split(".", 1)[0]
                            if stem != "__init__" and stem.isidentifier():
                                discovered.append(stem)
            except OSError:
                continue

    return discovered


def _scan_distribution_modules(
    dist: Any, package_name: str = "", candidate_prefixes: set[str] | None = None
) -> tuple[list[str], bool]:
    """
    Extract (filtered_module_paths, has_any_modules) from distribution RECORD data.
    Ignores PEP 660 __editable___* finder hooks, follows plain .pth editable paths,
    and filters out pkgutil-style namespace __init__.py shims.
    """
    raw_modules: list[str] = []
    pth_filenames: list[str] = []
    init_only_candidates: set[str] = set()
    dirs_with_direct_modules: set[str] = set()

    for raw_path in _iter_distribution_file_paths(dist):
        path_str = raw_path.replace("\\", "/")
        if path_str.endswith(".pth") and "/" not in path_str:
            pth_filenames.append(path_str)
            continue

        if path_str.endswith(".py"):
            is_py = True
        elif path_str.endswith((".so", ".pyd")):
            is_py = False
        else:
            continue

        parts = [p for p in path_str.split("/") if p]
        if not parts:
            continue
        if any(
            part.startswith(".") or part.endswith((".dist-info", ".egg-info", ".data"))
            for part in parts
        ):
            continue

        filename = parts[-1]
        dir_parts = parts[:-1]
        is_init = False

        if is_py:
            if filename == "__init__.py":
                mod_parts = dir_parts
                is_init = True
            else:
                stem = filename[:-3]
                if stem.startswith("__editable___"):
                    continue
                mod_parts = dir_parts + [stem]
        else:
            stem = filename.split(".", 1)[0]
            if stem.startswith("__editable___"):
                continue
            if stem == "__init__":
                mod_parts = dir_parts
                is_init = True
            else:
                mod_parts = dir_parts + [stem]

        if not mod_parts or not all(part.isidentifier() for part in mod_parts):
            continue

        mod_path = ".".join(mod_parts)
        if is_init:
            init_only_candidates.add(mod_path)
        elif dir_parts and all(part.isidentifier() for part in dir_parts):
            dirs_with_direct_modules.add(".".join(dir_parts))

        raw_modules.append(mod_path)

    if not raw_modules and pth_filenames:
        raw_modules.extend(_modules_from_editable_pth(dist, pth_filenames))

    if not raw_modules:
        return [], False

    norm_pkg = normalize_package_name(package_name) if package_name else ""
    namespace_shims: set[str] = set()
    if norm_pkg and init_only_candidates:
        unique_mods = set(raw_modules)
        for cand in init_only_candidates:
            if cand in dirs_with_direct_modules:
                continue
            norm_cand = normalize_package_name(cand)
            if norm_pkg.startswith(f"{norm_cand}-") and any(
                other.startswith(f"{cand}.")
                and (
                    normalize_package_name(other) == norm_pkg
                    or norm_pkg.startswith(f"{normalize_package_name(other)}-")
                )
                for other in unique_mods
            ):
                namespace_shims.add(cand)

    if candidate_prefixes is not None:
        return (
            [
                m
                for m in raw_modules
                if m not in namespace_shims and m in candidate_prefixes
            ],
            True,
        )

    if namespace_shims:
        return [m for m in raw_modules if m not in namespace_shims], True
    return raw_modules, True


def _module_paths_from_distribution(
    dist: Any, package_name: str = "", candidate_prefixes: set[str] | None = None
) -> list[str]:
    """Extract importable Python module paths from distribution RECORD data."""
    paths, _ = _scan_distribution_modules(
        dist, package_name=package_name, candidate_prefixes=candidate_prefixes
    )
    return paths


# Common PyPI packages with non-standard import/package names
HARDCODED_FALLBACK: dict[str, str] = {
    "PIL": "Pillow",
    "OpenSSL": "pyOpenSSL",
    "MySQLdb": "mysqlclient",
    "apiclient": "google-api-python-client",
    "apscheduler": "APScheduler",
    "argon2": "argon2-cffi",
    "arrow": "arrow",
    "async_timeout": "async-timeout",
    "attr": "attrs",
    "backoff": "backoff",
    "bcrypt": "bcrypt",
    "beautifulsoup4": "beautifulsoup4",
    "blessed": "blessed",
    "brotli": "Brotli",
    "bs4": "beautifulsoup4",
    "celery": "celery",
    "certifi": "certifi",
    "cffi": "cffi",
    "charset_normalizer": "charset-normalizer",
    "clearml": "clearml",
    "click": "click",
    "colorama": "colorama",
    "comet_ml": "comet-ml",
    "croniter": "croniter",
    "cryptography": "cryptography",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodomex",
    "cssselect": "cssselect",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "decorator": "decorator",
    "discord": "discord.py",
    "distro": "distro",
    "django": "Django",
    "dns": "dnspython",
    "docx": "python-docx",
    "docker": "docker",
    "dotenv": "python-dotenv",
    "elasticsearch": "elasticsearch",
    "eventlet": "eventlet",
    "fabric": "fabric",
    "fastapi": "fastapi",
    "fasttext": "fasttext",
    "fitz": "PyMuPDF",
    "flask": "Flask",
    "gensim": "gensim",
    "gevent": "gevent",
    "gi": "PyGObject",
    "git": "GitPython",
    "github": "PyGithub",
    "github3": "github3.py",
    "google.auth": "google-auth",
    "google.cloud.bigquery": "google-cloud-bigquery",
    "google.cloud.firestore": "google-cloud-firestore",
    "google.cloud.iam": "google-cloud-iam",
    "google.cloud.logging": "google-cloud-logging",
    "google.cloud.monitoring": "google-cloud-monitoring",
    "google.cloud.pubsub": "google-cloud-pubsub",
    "google.cloud.secretmanager": "google-cloud-secretmanager",
    "google.cloud.storage": "google-cloud-storage",
    "google.cloud.translate": "google-cloud-translate",
    "google.cloud.vision": "google-cloud-vision",
    "google.genai": "google-genai",
    "google.generativeai": "google-generativeai",
    "google.oauth2": "google-auth",
    "google.protobuf": "protobuf",
    "googleapiclient": "google-api-python-client",
    "gpustat": "gpustat",
    "greenlet": "greenlet",
    "gunicorn": "gunicorn",
    "huggingface_hub": "huggingface-hub",
    "humanize": "humanize",
    "idna": "idna",
    "importlib_metadata": "importlib-metadata",
    "importlib_resources": "importlib-resources",
    "inflect": "inflect",
    "inquirer": "inquirer",
    "invoke": "invoke",
    "jieba": "jieba",
    "jinja2": "Jinja2",
    "jose": "python-jose",
    "jwt": "PyJWT",
    "kombu": "kombu",
    "kubernetes": "kubernetes",
    "langdetect": "langdetect",
    "langid": "langid",
    "ldap": "python-ldap",
    "Levenshtein": "Levenshtein",
    "lxml": "lxml",
    "lz4": "lz4",
    "magic": "python-magic",
    "matplotlib": "matplotlib",
    "memcache": "python-memcached",
    "mlflow": "mlflow",
    "mpl_toolkits": "matplotlib",
    "msgpack": "msgpack",
    "mysql": "mysql-connector-python",
    "nacl": "PyNaCl",
    "nltk": "nltk",
    "onnxruntime": "onnxruntime",
    "openpyxl": "openpyxl",
    "opensearchpy": "opensearch-py",
    "packaging": "packaging",
    "paramiko": "paramiko",
    "passlib": "passlib",
    "pdfminer": "pdfminer.six",
    "peft": "peft",
    "pendulum": "pendulum",
    "pexpect": "pexpect",
    "pika": "pika",
    "platformdirs": "platformdirs",
    "playwright": "playwright",
    "pptx": "python-pptx",
    "prometheus_client": "prometheus-client",
    "prompt_toolkit": "prompt-toolkit",
    "psutil": "psutil",
    "psycopg2": "psycopg2",
    "ptyprocess": "ptyprocess",
    "pycparser": "pycparser",
    "pydantic": "pydantic",
    "pygments": "Pygments",
    "pymysql": "PyMySQL",
    "pynvml": "pynvml",
    "pypdf": "pypdf",
    "PyPDF2": "PyPDF2",
    "pypinyin": "pypinyin",
    "pyquery": "pyquery",
    "pytest": "pytest",
    "pythoncom": "pywin32",
    "pytz": "pytz",
    "pywintypes": "pywin32",
    "redis": "redis",
    "regex": "regex",
    "reportlab": "reportlab",
    "retrying": "retrying",
    "rich": "rich",
    "ruamel.yaml": "ruamel.yaml",
    "sacrebleu": "sacrebleu",
    "sacremoses": "sacremoses",
    "scapy": "scapy",
    "scrapy": "Scrapy",
    "sdk_updater": "android_sdk_updater",
    "selenium": "selenium",
    "sentence_transformers": "sentence-transformers",
    "sentencepiece": "sentencepiece",
    "sentry_sdk": "sentry-sdk",
    "serial": "pyserial",
    "setuptools_scm": "setuptools-scm",
    "skimage": "scikit-image",
    "sklearn": "scikit-learn",
    "slack": "slack-sdk",
    "slack_sdk": "slack-sdk",
    "snappy": "python-snappy",
    "snownlp": "snownlp",
    "socketio": "python-socketio",
    "socks": "PySocks",
    "spacy": "spacy",
    "sqlalchemy": "SQLAlchemy",
    "starlette": "starlette",
    "subword_nmt": "subword-nmt",
    "telegram": "python-telegram-bot",
    "tenacity": "tenacity",
    "tensorboardX": "tensorboardX",
    "tiktoken": "tiktoken",
    "tomli": "tomli",
    "tornado": "tornado",
    "tqdm": "tqdm",
    "twisted": "Twisted",
    "typer": "typer",
    "typing_extensions": "typing-extensions",
    "tzlocal": "tzlocal",
    "usb": "pyusb",
    "uvicorn": "uvicorn",
    "uvloop": "uvloop",
    "wandb": "wandb",
    "weasyprint": "WeasyPrint",
    "websocket": "websocket-client",
    "win32api": "pywin32",
    "win32com": "pywin32",
    "win32con": "pywin32",
    "wrapt": "wrapt",
    "wx": "wxPython",
    "xlsxwriter": "XlsxWriter",
    "xxhash": "xxhash",
    "yaml": "PyYAML",
    "youtokentome": "youtokentome",
    "zhon": "zhon",
    "zipp": "zipp",
    "zmq": "pyzmq",
    "zstandard": "zstandard",
}


def _build_candidate_prefixes(
    imported_modules: list[str] | set[str] | None,
) -> set[str] | None:
    if imported_modules is None:
        return None
    prefixes: set[str] = set()
    for mod in imported_modules:
        parts = mod.split(".")
        for i in range(1, len(parts) + 1):
            prefixes.add(".".join(parts[:i]))
    return prefixes


def _has_any_prefix(import_path: str, mapping: dict[str, str]) -> bool:
    parts = import_path.split(".")
    while parts:
        if ".".join(parts) in mapping:
            return True
        parts.pop()
    return False


def build_local_import_mapping(
    imported_top_levels: set[str] | None = None,
    include_sources: bool = False,
    imported_modules: list[str] | set[str] | None = None,
    search_paths: list[str] | None = None,
    include_versions: bool = False,
    include_mismatched_dists: bool = False,
) -> Any:
    """
    Stream-scans metadata of installed distributions in the target environment
    and builds a reverse mapping: [imported module name -> PyPI package name].
    Supports PEP 420 / pkgutil namespace packages, PEP 660 editable installs,
    and compiled C/Rust extensions.
    """
    mapping: dict[str, str] = {}
    mapping_sources: dict[str, str] = {}
    dist_versions: dict[str, tuple[str, str]] = {}
    mismatched_dist_names: set[str] = set()
    deferred_distributions: list[tuple[Any, str]] = []

    candidate_prefixes = _build_candidate_prefixes(imported_modules)
    distributions = (
        metadata.distributions()
        if search_paths is None
        else metadata.distributions(path=search_paths)
    )

    for dist in distributions:
        declared_top_levels: list[str] = []
        try:
            top_txt = dist.read_text("top_level.txt")
            if top_txt:
                declared_top_levels = [
                    line.strip()
                    for line in top_txt.splitlines()
                    if line.strip() and not line.startswith("#")
                ]
        except Exception:
            pass

        if (
            imported_top_levels is not None
            and declared_top_levels
            and not any(
                top_level in imported_top_levels for top_level in declared_top_levels
            )
        ):
            # If a distribution explicitly declared top_level.txt (e.g. 'beta') and
            # none matched imported_top_levels (e.g. 'alpha'), inspect Name only if
            # include_mismatched_dists is enabled and a top-level could collide.
            if include_mismatched_dists:
                dist_dir_name = getattr(getattr(dist, "_path", None), "name", "")
                if dist_dir_name:
                    dist_stem = dist_dir_name.split("-", 1)[0]
                    norm_stem = normalize_package_name(dist_stem)
                    if any(
                        normalize_package_name(imp_top) == norm_stem
                        for imp_top in imported_top_levels
                    ):
                        mismatched_dist_names.add(norm_stem)
                else:
                    try:
                        dname = dist.metadata.get("Name") or dist.name
                        if dname:
                            norm_dname = normalize_package_name(dname)
                            if not any(
                                normalize_package_name(tl) == norm_dname
                                for tl in declared_top_levels
                            ):
                                mismatched_dist_names.add(norm_dname)
                    except Exception:
                        pass
            continue

        try:
            dist_meta = dist.metadata
            package_name = dist_meta.get("Name") or dist.name
            if not package_name:
                continue
            raw_ver = dist_meta.get("Version")
            if not isinstance(raw_ver, str) or not raw_ver:
                raw_ver = getattr(dist, "version", None)
            dist_ver = raw_ver if isinstance(raw_ver, str) and raw_ver else None
        except Exception:
            continue

        norm_pkg = normalize_package_name(package_name)
        if dist_ver and norm_pkg not in dist_versions:
            dist_versions[norm_pkg] = (package_name, dist_ver)

        top_levels = declared_top_levels or list(
            dict.fromkeys([norm_pkg.replace("-", "_"), package_name])
        )

        if imported_top_levels is not None and not any(
            top_level in imported_top_levels for top_level in top_levels
        ):
            if not declared_top_levels:
                deferred_distributions.append((dist, package_name))
            continue

        module_paths, has_any_modules = _scan_distribution_modules(
            dist,
            package_name=package_name,
            candidate_prefixes=candidate_prefixes,
        )
        for module_path in module_paths:
            if module_path not in mapping:
                mapping[module_path] = package_name
                mapping_sources[module_path] = "metadata"

        if not module_paths and not has_any_modules:
            for tl in top_levels:
                if tl not in mapping:
                    mapping[tl] = package_name
                    mapping_sources[tl] = "metadata"

    for k, v in HARDCODED_FALLBACK.items():
        if k not in mapping:
            mapping[k] = v
            mapping_sources[k] = "fallback"

    if imported_top_levels is not None and deferred_distributions:
        if imported_modules is not None:
            unresolved_top_levels = {
                mod.split(".")[0]
                for mod in imported_modules
                if not _has_any_prefix(mod, mapping)
            }
        else:
            mapped_exact_tops = {k for k in mapping if "." not in k}
            unresolved_top_levels = set(imported_top_levels) - mapped_exact_tops

        if unresolved_top_levels:
            for dist, package_name in deferred_distributions:
                module_paths, has_any_mods = _scan_distribution_modules(
                    dist,
                    package_name=package_name,
                    candidate_prefixes=candidate_prefixes,
                )
                distribution_top_levels = {
                    module_path.split(".")[0] for module_path in module_paths
                }
                if not distribution_top_levels.intersection(unresolved_top_levels):
                    if has_any_mods:
                        mismatched_dist_names.add(normalize_package_name(package_name))
                    continue
                for module_path in module_paths:
                    if (
                        module_path not in mapping
                        or mapping_sources.get(module_path) != "metadata"
                    ):
                        mapping[module_path] = package_name
                        mapping_sources[module_path] = "metadata"

    if include_sources and include_versions and include_mismatched_dists:
        return mapping, mapping_sources, dist_versions, mismatched_dist_names
    if include_sources and include_versions:
        return mapping, mapping_sources, dist_versions
    if include_sources:
        return mapping, mapping_sources
    if include_versions:
        return mapping, dist_versions
    return mapping


def _discover_pyproject_source_roots(project_path: Path) -> list[str]:
    """Read optional source-root hints from [tool.setuptools] in pyproject.toml."""
    toml_path = project_path / "pyproject.toml"
    if not toml_path.is_file():
        return []
    try:
        with toml_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return []

    found: list[str] = []
    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    if isinstance(setuptools_cfg, dict):
        pkg_dir = setuptools_cfg.get("package-dir", setuptools_cfg.get("package_dir"))
        if isinstance(pkg_dir, dict) and isinstance(pkg_dir.get(""), str):
            found.append(pkg_dir[""])
        where_cfg = setuptools_cfg.get("packages", {})
        if isinstance(where_cfg, dict):
            find_cfg = where_cfg.get("find", {})
            if isinstance(find_cfg, dict):
                where_val = find_cfg.get("where")
                if isinstance(where_val, str):
                    found.append(where_val)
                elif isinstance(where_val, list):
                    found.extend(x for x in where_val if isinstance(x, str))
    return found


def _resolve_source_roots(
    project_path: Path,
    source_roots: list[str] | tuple[str, ...] | str | os.PathLike[str] | None = None,
) -> list[Path]:
    """Return import roots used to identify project-local modules."""
    roots = [project_path]
    if isinstance(source_roots, (str, os.PathLike)):
        configured_roots = [str(source_roots)]
    else:
        configured_roots = [str(r) for r in (source_roots or ())]

    if not configured_roots:
        auto_candidates = ["src", *_discover_pyproject_source_roots(project_path)]
        for rel in auto_candidates:
            cand = project_path / rel
            if cand.is_dir():
                try:
                    resolved = cand.resolve()
                    if resolved.is_relative_to(project_path) and resolved not in roots:
                        roots.append(resolved)
                except (OSError, RuntimeError):
                    pass
        return roots

    for root in configured_roots:
        candidate = Path(root)
        if not candidate.is_absolute():
            candidate = project_path / candidate
        try:
            candidate = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Failed to resolve source root {root}: {exc}") from exc
        if not candidate.is_relative_to(project_path):
            raise ValueError(f"Source root must stay inside the project: {root}")
        if not candidate.is_dir():
            raise ValueError(
                f"Source root does not exist or is not a directory: {root}"
            )
        if candidate not in roots:
            roots.append(candidate)

    return roots


def _prepare_exclusions(
    project_path: Path,
    exclude_dirs: list[str] | tuple[str, ...] | set[str] | None = None,
) -> tuple[set[str], set[str], set[Path]]:
    base_names = set(DEFAULT_EXCLUDES)
    relative_paths: set[str] = set()
    absolute_paths: set[Path] = set()

    for raw_item in exclude_dirs or ():
        item = str(raw_item).strip()
        if not item:
            continue

        item_path = Path(item)
        if item_path.is_absolute():
            try:
                absolute_paths.add(item_path.resolve())
            except (OSError, RuntimeError):
                continue
            continue

        normalized = item.replace("\\", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.strip("/")
        if "/" in normalized:
            relative_paths.add(normalized)
        else:
            base_names.add(normalized)

    return base_names, relative_paths, absolute_paths


def _matches_relative_exclusion(relative_path: Path, excluded_paths: set[str]) -> bool:
    path_str = relative_path.as_posix().strip("/")
    return any(
        path_str == excluded or path_str.startswith(f"{excluded}/")
        for excluded in excluded_paths
    )


def _index_local_modules(
    python_files: list[Path],
    project_path: Path,
    extra_local_entries: dict[Path, set[str]] | None = None,
) -> tuple[dict[Path, set[str]], dict[Path, set[str]]]:
    """
    Index local modules per directory, distinguishing:
    - regular_entries: direct .py/.so/.pyx/.pyi modules and packages WITH __init__.py
    - namespace_entries: directories WITHOUT __init__.py containing local modules
      (modeled accurately after PEP 420 so ordinary folders like `docker/script.py`
      do not shadow `from docker import from_env` from PyPI `docker`).
    """
    regular_entries: dict[Path, set[str]] = defaultdict(set)
    namespace_entries: dict[Path, set[str]] = defaultdict(set)
    dirs_with_init: set[Path] = set()

    for file_path in python_files:
        if file_path.name == "__init__.py":
            dirs_with_init.add(file_path.parent)
        elif file_path.stem.isidentifier():
            regular_entries[file_path.parent].add(file_path.stem)

    if extra_local_entries:
        for parent_dir, names in extra_local_entries.items():
            regular_entries[parent_dir].update(names)

    active_dirs = {fp.parent for fp in python_files}
    if extra_local_entries:
        active_dirs.update(extra_local_entries.keys())

    for leaf_dir in active_dirs:
        current = leaf_dir
        while current != project_path and current.is_relative_to(project_path):
            if current.name.isidentifier():
                if current in dirs_with_init or (current / "__init__.py").is_file():
                    regular_entries[current.parent].add(current.name)
                else:
                    namespace_entries[current.parent].add(current.name)
            current = current.parent

    return regular_entries, namespace_entries


def _is_local_import(
    imp: str,
    source_file: Path,
    import_roots: list[Path],
    regular_entries: dict[Path, set[str]],
    namespace_entries: dict[Path, set[str]],
) -> bool:
    parts = imp.split(".")
    first_comp = parts[0]
    candidate_bases = [source_file.parent, *import_roots]

    # 1. Regular module or regular package (with __init__.py) always wins locally
    if any(first_comp in regular_entries[base] for base in candidate_bases):
        return True

    # 2. PEP 420 implicit namespace directory (without __init__.py)
    for base in candidate_bases:
        if first_comp not in namespace_entries[base]:
            continue
        if len(parts) >= 2:
            ns_dir = base / first_comp
            second_comp = parts[1]
            if (
                second_comp in regular_entries[ns_dir]
                or second_comp in namespace_entries[ns_dir]
            ):
                return True
        else:
            # Bare `import foo` where `foo/` has no __init__.py: treat as local
            # namespace only if it is not a known external regular package.
            if first_comp not in HARDCODED_FALLBACK:
                return True

    return False


def extract_imports(
    project_dir: str | os.PathLike[str],
    exclude_dirs: list[str] | tuple[str, ...] | set[str] | None = None,
    source_roots: list[str] | tuple[str, ...] | str | os.PathLike[str] | None = None,
    include_type_checking: bool = False,
    evaluate_markers: bool = False,
    target_version: tuple[int, int] | None = None,
    available_top_levels: frozenset[str] | None = None,
) -> list[str]:
    """
    Scan project_dir, filter standard-library and project-local modules, and
    return sorted third-party import paths.
    """
    project_path = Path(project_dir).resolve()

    import_roots = _resolve_source_roots(project_path, source_roots)
    import_roots_set = set(import_roots)
    exclude_base_names, exclude_relative_paths, exclude_absolute_paths = (
        _prepare_exclusions(project_path, exclude_dirs)
    )

    initial_gi_stack: tuple[tuple[Path, PathSpec], ...] = ()
    root_gi_lines = _read_gitignore_lines(project_path)
    if root_gi_lines:
        initial_gi_stack = (
            (project_path, _build_gitignore_spec_from_lines(root_gi_lines)),
        )

    stdlib = _stdlib_for_version(target_version)
    effective_available = (
        available_top_levels if available_top_levels is not None else stdlib
    )

    imported_occurrences: list[tuple[str, Path]] = []
    python_files: list[Path] = []
    extra_local_entries: dict[Path, set[str]] = defaultdict(set)

    walk_stack: list[tuple[Path, tuple[tuple[Path, PathSpec], ...]]] = [
        (project_path, initial_gi_stack)
    ]

    while walk_stack:
        current_dir, gi_stack = walk_stack.pop()
        try:
            with os.scandir(current_dir) as scanner:
                entries = sorted(scanner, key=lambda e: e.name)
        except OSError as exc:
            _warn(f"Failed to scan directory {current_dir}: {exc}")
            continue

        entry_names = {e.name for e in entries}

        if current_dir != project_path and (
            "pyvenv.cfg" in entry_names or "conda-meta" in entry_names
        ):
            continue

        if current_dir != project_path and ".gitignore" in entry_names:
            nested_lines = _read_gitignore_lines(current_dir)
            if nested_lines:
                gi_stack = gi_stack + (
                    (current_dir, _build_gitignore_spec_from_lines(nested_lines)),
                )

        subdirs_to_push: list[tuple[Path, tuple[tuple[Path, PathSpec], ...]]] = []
        for entry in entries:
            name = entry.name
            entry_path = current_dir / name

            try:
                is_symlink = entry.is_symlink()
                is_dir_no_follow = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue

            if is_dir_no_follow:
                relative_dir = entry_path.relative_to(project_path)
                is_excluded = (
                    name in exclude_base_names
                    or name.endswith(".egg-info")
                    or _matches_relative_exclusion(relative_dir, exclude_relative_paths)
                    or _is_gitignored(entry_path, gi_stack, is_dir=True)
                    or any(
                        entry_path == excluded or entry_path.is_relative_to(excluded)
                        for excluded in exclude_absolute_paths
                    )
                )
                if is_excluded:
                    if (
                        current_dir in import_roots_set
                        and name not in DEFAULT_EXCLUDES
                        and name.isidentifier()
                        and (entry_path / "__init__.py").is_file()
                    ):
                        extra_local_entries[current_dir].add(name)
                    continue

                subdirs_to_push.append((entry_path, gi_stack))
                continue

            # Register local Cython / stub / compiled extension modules (including symlinks inside project)
            if name.endswith((".pyx", ".pyi", ".so", ".pyd")):
                if is_symlink:
                    try:
                        resolved_ext = entry_path.resolve()
                        if not resolved_ext.is_relative_to(project_path):
                            continue
                    except (OSError, RuntimeError):
                        continue
                ext_stem = name.split(".", 1)[0]
                if ext_stem != "__init__" and ext_stem.isidentifier():
                    extra_local_entries[current_dir].add(ext_stem)
                continue

            if not name.endswith(".py"):
                continue

            relative_file = entry_path.relative_to(project_path)
            if name in exclude_base_names:
                continue
            if _matches_relative_exclusion(relative_file, exclude_relative_paths):
                continue
            if _is_gitignored(entry_path, gi_stack, is_dir=False):
                continue

            if is_symlink:
                try:
                    resolved_file = entry_path.resolve()
                except (OSError, RuntimeError) as exc:
                    _warn(f"Failed to resolve file {entry_path}: {exc}")
                    continue
                if not resolved_file.is_relative_to(project_path):
                    _warn(f"Skipping Python symlink outside project: {entry_path}")
                    continue
                if not resolved_file.is_file():
                    continue
            else:
                resolved_file = entry_path

            if any(
                resolved_file == excluded or resolved_file.is_relative_to(excluded)
                for excluded in exclude_absolute_paths
            ):
                continue

            python_files.append(entry_path)

            try:
                if entry.stat().st_size > MAX_PYTHON_FILE_BYTES:
                    _warn(f"Skipping Python file larger than 2 MiB: {entry_path}")
                    continue

                raw_source = entry_path.read_bytes()
                # Fast byte-level pre-filter: every import construct ('import',
                # 'from ... import', 'import_module', '__import__') contains ASCII
                # b'import'. Skip AST construction entirely on data/empty files.
                if not raw_source or (
                    not raw_source.startswith((b"\xff\xfe", b"\xfe\xff"))
                    and b"import" not in raw_source
                ):
                    continue

                tree = ast.parse(raw_source, filename=str(entry_path))
                visitor = ImportVisitor(
                    include_type_checking=include_type_checking,
                    evaluate_markers=evaluate_markers,
                    target_version=target_version,
                    available_top_levels=effective_available,
                )
                visitor.visit(tree)
                imported_occurrences.extend(
                    (import_name, entry_path) for import_name in visitor.imports
                )
            except (SyntaxError, ValueError, LookupError, RecursionError) as exc:
                _warn(f"Syntax error in file {entry_path}: {exc}")
            except PermissionError as exc:
                _warn(f"Permission denied for file {entry_path}: {exc}")
            except (OSError, UnicodeError) as exc:
                _warn(f"Failed to read file {entry_path}: {exc}")

        for item in reversed(subdirs_to_push):
            walk_stack.append(item)

    regular_entries, namespace_entries = _index_local_modules(
        python_files, project_path, extra_local_entries=extra_local_entries
    )

    ignored_project_names: set[str] = set()
    if (project_path / "__init__.py").is_file():
        project_name = project_path.name
        ignored_project_names = {
            project_name,
            project_name.replace("-", "_"),
            normalize_package_name(project_name),
        }

    filtered_imports: set[str] = set()
    for imp, source_file in imported_occurrences:
        first_comp = imp.split(".")[0]
        if not first_comp:
            continue

        if (
            first_comp not in stdlib
            and first_comp not in ignored_project_names
            and not _is_local_import(
                imp, source_file, import_roots, regular_entries, namespace_entries
            )
        ):
            filtered_imports.add(imp)

    return sorted(filtered_imports)


def resolve_pypi_details(
    import_path: str,
    import_to_pypi: dict[str, str],
    mapping_sources: dict[str, str],
) -> tuple[str, str, str]:
    """Resolve a package and expose whether metadata or a fallback proved it."""
    parts = import_path.split(".")
    while parts:
        candidate = ".".join(parts)
        if candidate in import_to_pypi:
            return (
                import_to_pypi[candidate],
                candidate,
                mapping_sources.get(candidate, "metadata"),
            )
        parts.pop()

    first_comp = import_path.split(".")[0]
    return first_comp, first_comp, "unresolved"


def resolve_pypi_name(
    import_path: str, import_to_pypi: dict[str, str]
) -> tuple[str, str]:
    """
    Resolve an import path to (pypi_name, matched_prefix) via longest-prefix match.
    """
    pypi_name, matched_prefix, _ = resolve_pypi_details(import_path, import_to_pypi, {})
    return pypi_name, matched_prefix


def _lookup_version_in_search_paths(
    candidates: list[str],
    dist_versions: dict[str, tuple[str, str]],
    search_paths: list[str] | None,
) -> tuple[str | None, str | None]:
    """
    Resolve installed version for candidate package names, consulting cached
    distribution versions first before falling back to metadata queries.
    """
    for idx, cand in enumerate(candidates):
        if not cand:
            continue
        norm_cand = normalize_package_name(cand)
        if norm_cand in dist_versions:
            canonical_name, ver = dist_versions[norm_cand]
            resolved_name = cand if idx == 0 else canonical_name
            return resolved_name, ver

    if search_paths is not None:
        wanted = {normalize_package_name(c) for c in candidates if c}
        for dist in metadata.distributions(path=search_paths):
            try:
                dist_meta = dist.metadata
                pkg_name = dist_meta.get("Name") or dist.name
                if not pkg_name:
                    continue
                norm_pkg = normalize_package_name(pkg_name)
                if norm_pkg in wanted:
                    ver = dist_meta.get("Version") or getattr(dist, "version", None)
                    if isinstance(ver, str) and ver:
                        dist_versions[norm_pkg] = (pkg_name, ver)
                        return pkg_name, ver
            except Exception:
                continue
        return None, None

    for cand in candidates:
        if not cand:
            continue
        try:
            ver = metadata.version(cand)
            return cand, ver
        except (metadata.PackageNotFoundError, ValueError):
            continue

    return None, None


def audit_dependencies(
    project_dir: str | os.PathLike[str],
    exclude_dirs: list[str] | tuple[str, ...] | set[str] | None = None,
    source_roots: list[str] | tuple[str, ...] | str | os.PathLike[str] | None = None,
    venv_path: str | os.PathLike[str] | None = None,
    include_type_checking: bool = False,
    evaluate_markers: bool = False,
) -> list[dict[str, Any]]:
    """
    Audits imports in project_dir and maps them to PyPI package names and versions.
    Groups and sorts results canonically by normalized PyPI package name.
    """
    project_path = Path(project_dir).resolve()
    search_paths, target_ver = _resolve_environment_info(
        project_path, venv_path=venv_path
    )
    imported_mods = extract_imports(
        project_path,
        exclude_dirs=exclude_dirs,
        source_roots=source_roots,
        include_type_checking=include_type_checking,
        evaluate_markers=evaluate_markers,
        target_version=target_ver,
    )
    if not imported_mods:
        return []

    imported_top_levels = {mod.split(".")[0] for mod in imported_mods if mod}
    (
        import_to_pypi,
        mapping_sources,
        dist_versions,
        mismatched_dist_names,
    ) = build_local_import_mapping(
        imported_top_levels,
        include_sources=True,
        imported_modules=imported_mods,
        search_paths=search_paths,
        include_versions=True,
        include_mismatched_dists=True,
    )

    resolution_rank = {"unresolved": 0, "fallback": 1, "metadata": 2}
    grouped_results: dict[str, dict[str, Any]] = {}

    for mod in imported_mods:
        pypi_name, import_name, resolution = resolve_pypi_details(
            mod,
            import_to_pypi,
            mapping_sources,
        )
        normalized_pypi_name = normalize_package_name(pypi_name)
        if not normalized_pypi_name:
            continue

        if normalized_pypi_name in grouped_results:
            grouped_results[normalized_pypi_name]["import_names"].add(import_name)
            if (
                resolution_rank[resolution]
                > resolution_rank[grouped_results[normalized_pypi_name]["resolution"]]
            ):
                grouped_results[normalized_pypi_name]["resolution"] = resolution
            continue

        if resolution == "fallback":
            # Only check the mapped PyPI package name, never raw import_name
            # (prevents an unrelated package named 'yaml' overriding 'PyYAML').
            candidates = list(
                dict.fromkeys(c for c in (pypi_name, normalized_pypi_name) if c)
            )
        elif resolution == "unresolved":
            if normalized_pypi_name in mismatched_dist_names:
                candidates = []
            else:
                candidates = list(
                    dict.fromkeys(
                        c
                        for c in (
                            pypi_name,
                            normalized_pypi_name,
                            import_name,
                            normalize_package_name(import_name),
                        )
                        if c
                    )
                )
        else:
            candidates = list(
                dict.fromkeys(c for c in (pypi_name, normalized_pypi_name) if c)
            )

        matched_name, installed_version = _lookup_version_in_search_paths(
            candidates, dist_versions, search_paths
        )

        if installed_version is not None and matched_name is not None:
            status = "installed"
            pypi_name = matched_name
            normalized_pypi_name = normalize_package_name(pypi_name)
            resolution = "metadata"
        else:
            status = "not_installed"

        if normalized_pypi_name in grouped_results:
            grouped_results[normalized_pypi_name]["import_names"].add(import_name)
            if (
                resolution_rank[resolution]
                > resolution_rank[grouped_results[normalized_pypi_name]["resolution"]]
            ):
                grouped_results[normalized_pypi_name]["resolution"] = resolution
            continue

        grouped_results[normalized_pypi_name] = {
            "import_names": {import_name},
            "pypi_name": pypi_name,
            "version": installed_version,
            "status": status,
            "resolution": resolution,
        }

    results = []
    for norm_key in sorted(grouped_results):
        info = grouped_results[norm_key]
        results.append(
            {
                "import_name": ", ".join(sorted(info["import_names"])),
                "pypi_name": info["pypi_name"],
                "version": info["version"],
                "status": info["status"],
                "resolution": info["resolution"],
            }
        )

    return results


def _expand_or_sanitize_env_vars(
    text: str, sanitize_unset_for_url: bool = False
) -> str:
    if "${" not in text:
        return text

    expanded = _ENV_VAR_RE.sub(
        lambda m: os.environ.get(m.group(1), m.group(0)),
        text,
    )
    if not sanitize_unset_for_url or "${" not in expanded:
        return expanded

    sanitized = _PORT_ENV_PLACEHOLDER_RE.sub(":80", expanded)
    sanitized = _ENV_VAR_RE.sub("envplaceholder", sanitized)
    return sanitized


def _requirement_logical_lines(file_obj: Any):
    """Join pip-style line continuations without letting comment lines swallow dependencies."""
    pending = ""
    for physical_line in file_obj:
        stripped = physical_line.rstrip("\r\n")
        lstripped = stripped.lstrip()
        if not pending and lstripped.startswith("#"):
            yield stripped
            continue
        if lstripped.startswith("#"):
            continue
        uncommented = _INLINE_COMMENT_RE.sub("", stripped)
        if uncommented.rstrip().endswith("\\"):
            pending += uncommented.rstrip()[:-1] + " "
            continue
        yield (pending + uncommented) if pending else stripped
        pending = ""
    if pending:
        yield pending


def _included_requirement_path(line: str) -> str | None:
    for prefix in ("-r ", "--requirement "):
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    if line.startswith("-r") and len(line) > 2:
        return line[2:].strip()
    if line.startswith("--requirement="):
        return line.split("=", 1)[1].strip()
    return None


def _poetry_spec_is_active(spec: Any, evaluate_markers: bool) -> bool:
    if isinstance(spec, str):
        return True
    if isinstance(spec, dict):
        if spec.get("optional") is True:
            return False
        if evaluate_markers and isinstance(spec.get("markers"), str):
            try:
                if not Marker(spec["markers"]).evaluate():
                    return False
            except InvalidMarker:
                pass
        return True
    if isinstance(spec, list):
        return any(_poetry_spec_is_active(item, evaluate_markers) for item in spec)
    return False


def _parse_pyproject_dependencies(
    file_path: str, visited: set[str], evaluate_markers: bool = False
) -> dict[str, dict[str, str]]:
    """Extract declared dependencies from pyproject.toml (PEP 621, dynamic setuptools, or Poetry)."""
    with open(file_path, "rb") as f:
        data = tomllib.load(f)

    packages: dict[str, dict[str, str]] = {}
    project_table = data.get("project", {})
    found_any_section = False
    dep_strings: list[str] = []

    if isinstance(project_table, dict) and isinstance(
        project_table.get("dependencies"), list
    ):
        found_any_section = True
        dep_strings.extend(
            item for item in project_table["dependencies"] if isinstance(item, str)
        )

    # Support [tool.setuptools.dynamic] dependencies = {file = ["requirements.txt"]}
    if not found_any_section:
        dyn_deps = (
            data.get("tool", {})
            .get("setuptools", {})
            .get("dynamic", {})
            .get("dependencies", {})
        )
        if isinstance(dyn_deps, dict) and "file" in dyn_deps:
            found_any_section = True
            files_val = dyn_deps["file"]
            req_files = (
                [files_val]
                if isinstance(files_val, str)
                else [x for x in files_val if isinstance(x, str)]
                if isinstance(files_val, list)
                else []
            )
            base_dir = os.path.dirname(file_path)
            for rel_req in req_files:
                sub_path = os.path.join(base_dir, rel_req)
                packages.update(
                    parse_requirements_file(
                        sub_path, visited=visited, evaluate_markers=evaluate_markers
                    )
                )
            return packages

    if not found_any_section:
        poetry_deps = data.get("tool", {}).get("poetry", {}).get("dependencies")
        if isinstance(poetry_deps, dict):
            found_any_section = True
            for name, spec in poetry_deps.items():
                if normalize_package_name(name) == "python":
                    continue
                if not _poetry_spec_is_active(spec, evaluate_markers):
                    continue
                norm_name = normalize_package_name(name)
                packages[norm_name] = {"raw": f"{name} ({spec})", "name": name}
            return packages

    if not found_any_section:
        _warn(f"No dependency declarations found in {file_path}")
        return packages

    for raw_dep in dep_strings:
        raw_strip = raw_dep.strip()
        if not raw_strip:
            continue
        sanitized_dep = _expand_or_sanitize_env_vars(
            raw_strip, sanitize_unset_for_url=True
        )
        try:
            req = Requirement(sanitized_dep)
        except InvalidRequirement:
            continue
        if evaluate_markers and req.marker is not None and not req.marker.evaluate():
            continue
        norm_name = normalize_package_name(req.name)
        packages[norm_name] = {"raw": raw_strip, "name": req.name}

    return packages


def parse_requirements_file(
    file_path: str | os.PathLike[str],
    visited: set[str] | None = None,
    evaluate_markers: bool = False,
) -> dict[str, dict[str, str]]:
    """
    Parses a requirements.txt or pyproject.toml file and returns a dictionary of
    normalized package names mapped to {'raw': ..., 'name': ...}.
    Supports recursive -r includes, -e editables, #egg= with extras, ${ENV_VAR}
    placeholders, inline pip options, and environment markers.
    """
    if visited is None:
        visited = set()

    packages: dict[str, dict[str, str]] = {}
    abs_path = os.path.abspath(file_path)
    if abs_path in visited:
        return packages
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Requirements file does not exist: {abs_path}")
    visited.add(abs_path)

    if abs_path.lower().endswith(".toml"):
        return _parse_pyproject_dependencies(
            abs_path, visited=visited, evaluate_markers=evaluate_markers
        )

    base_dir = os.path.dirname(abs_path)

    with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in _requirement_logical_lines(f):
            line_strip = line.strip()
            if not line_strip or line_strip.startswith("#"):
                continue

            directive_line = _INLINE_COMMENT_RE.sub("", line_strip).strip()

            included_path = _included_requirement_path(directive_line)
            if included_path:
                expanded_inc = _expand_or_sanitize_env_vars(included_path)
                sub_path = os.path.join(base_dir, expanded_inc)
                packages.update(
                    parse_requirements_file(
                        sub_path,
                        visited,
                        evaluate_markers=evaluate_markers,
                    )
                )
                continue

            if line_strip.startswith("-"):
                if line_strip.startswith("-e ") or line_strip.startswith("--editable "):
                    pkg_line = line_strip.split(None, 1)[1].strip()
                elif line_strip.startswith("--editable="):
                    pkg_line = line_strip.split("=", 1)[1].strip()
                elif (
                    line_strip.startswith("-e")
                    and len(line_strip) > 2
                    and not line_strip.startswith("--")
                ):
                    pkg_line = line_strip[2:].strip()
                else:
                    continue
            else:
                pkg_line = line_strip

            pkg_line = _PIP_VALUE_OPT_RE.sub("", pkg_line).strip()
            pkg_line = _PIP_FLAG_OPT_RE.sub("", pkg_line).strip()
            pkg_line = _INLINE_COMMENT_RE.sub("", pkg_line).strip()
            if not pkg_line:
                continue

            pkg_name: str | None = None
            requirement: Requirement | None = None
            if "#egg=" in pkg_line:
                _, egg_and_rest = pkg_line.split("#egg=", 1)
                marker_str = None
                if ";" in egg_and_rest:
                    egg_part, marker_str = egg_and_rest.split(";", 1)
                else:
                    egg_part = egg_and_rest

                if evaluate_markers and marker_str and marker_str.strip():
                    try:
                        if not Marker(marker_str.strip()).evaluate():
                            continue
                    except InvalidMarker:
                        pass

                raw_egg_name = _EGG_DELIM_RE.split(egg_part)[0].strip()
                pkg_name = raw_egg_name.split("[", 1)[0].strip()
            else:
                sanitized_pkg_line = _expand_or_sanitize_env_vars(
                    pkg_line, sanitize_unset_for_url=True
                )
                try:
                    requirement = Requirement(sanitized_pkg_line)
                    pkg_name = requirement.name
                except InvalidRequirement:
                    continue

            if (
                evaluate_markers
                and requirement is not None
                and requirement.marker is not None
                and not requirement.marker.evaluate()
            ):
                continue

            if pkg_name:
                norm_name = normalize_package_name(pkg_name)
                packages[norm_name] = {"raw": line_strip, "name": pkg_name}
    return packages
