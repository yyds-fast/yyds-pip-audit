# -*- coding:utf-8 -*-

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .__version__ import __title__, __version__
from .audit import audit_dependencies, normalize_package_name, parse_requirements_file

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

console = Console()
err_console = Console(stderr=True)

_KNOWN_CONFIG_KEYS = {
    "output",
    "format",
    "exclude",
    "source_roots",
    "source-roots",
    "check",
    "venv",
    "fail_on",
    "fail-on",
    "include_unresolved",
    "include-unresolved",
    "include_type_checking",
    "include-type-checking",
    "evaluate_markers",
    "evaluate-markers",
}


def load_config_from_toml(project_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """
    Loads configuration from pyproject.toml if present.
    Uses the standard TOML parser or its compatibility backport.
    """
    toml_path = Path(project_dir) / "pyproject.toml"
    if not toml_path.exists():
        return {}

    try:
        with toml_path.open("rb") as config_file:
            data = tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise click.ClickException(
            f"Failed to load configuration {toml_path}: {exc}"
        ) from exc

    config = data.get("tool", {}).get("yyds-pip-audit", {})
    if not isinstance(config, dict):
        raise click.ClickException(
            "Configuration section [tool.yyds-pip-audit] must be a TOML table"
        )
    return config


def format_display_imports(import_name_str: str, max_items: int = 3) -> str:
    if not import_name_str:
        return ""
    parts = [p.strip() for p in import_name_str.split(",") if p.strip()]
    if len(parts) > max_items:
        return ", ".join(parts[:max_items]) + f" ... (+{len(parts) - max_items} more)"
    return import_name_str


def _config_string_list(config: dict[str, Any], *keys: str) -> list[str]:
    value: Any = []
    for key in keys:
        if key in config:
            value = config[key]
            break
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise click.ClickException(
        f"Configuration value {keys[0]} must be a string or an array of strings"
    )


def _config_bool(config: dict[str, Any], default: bool, *keys: str) -> bool:
    for key in keys:
        if key in config:
            val = config[key]
            if not isinstance(val, bool):
                raise click.ClickException(
                    f"Configuration value {key} must be a boolean"
                )
            return val
    return default


def _config_choice(
    config: dict[str, Any], default: str, allowed: set[str], *keys: str
) -> str:
    for key in keys:
        if key in config:
            val = config[key]
            if not isinstance(val, str) or val not in allowed:
                raise click.ClickException(
                    f"Unsupported {keys[0]} value in configuration: {val!r}"
                )
            return val
    return default


def _config_nonempty_str(config: dict[str, Any], key: str) -> str | None:
    if key not in config:
        return None
    val = config[key]
    if not isinstance(val, str) or not val.strip():
        raise click.ClickException(
            f"Configuration value {key} must be a non-empty string"
        )
    return val


def requirements_lines(
    results: list[dict[str, Any]], include_unresolved: bool = False
) -> tuple[list[str], list[str]]:
    """Render safe requirement lines and return unresolved packages skipped."""
    lines = []
    skipped = []
    for item in results:
        if item.get("resolution") == "unresolved" and not include_unresolved:
            skipped.append(item["pypi_name"])
            continue
        if item["status"] == "installed":
            lines.append(f"{item['pypi_name']}=={item['version']}")
        else:
            lines.append(item["pypi_name"])
    return lines, skipped


def resolve_config_output_path(
    project_dir: str | os.PathLike[str], configured_output: str
) -> str:
    """Resolve config-controlled output without allowing writes outside a project."""
    try:
        project_path = Path(project_dir).resolve()
        output_path = Path(configured_output).expanduser()
        if not output_path.is_absolute():
            output_path = project_path / output_path
        output_path = output_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(
            f"Failed to resolve configured output path {configured_output}: {exc}"
        ) from exc

    if not output_path.is_relative_to(project_path):
        raise click.ClickException(
            "The output path from pyproject.toml must stay inside the audited project. "
            "Use --output explicitly to write elsewhere."
        )
    return str(output_path)


def resolve_config_project_path(
    project_dir: str | os.PathLike[str], configured_path: str, option_name: str
) -> str:
    """Resolve a config-controlled input path constrained within the project."""
    try:
        project_path = Path(project_dir).resolve()
        candidate = Path(configured_path).expanduser()
        if not candidate.is_absolute():
            candidate = project_path / candidate
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(
            f"Failed to resolve configured {option_name} path {configured_path}: {exc}"
        ) from exc

    if not resolved.is_relative_to(project_path):
        raise click.ClickException(
            f"The {option_name} path from pyproject.toml must stay inside the audited project."
        )
    return str(resolved)


def _default_file_mode() -> int:
    current_umask = os.umask(0o022)
    os.umask(current_umask)
    return 0o666 & ~current_umask


def _validate_output_target(output_path: str | os.PathLike[str]) -> tuple[Path, Path]:
    """Validate output path and parent directory upfront (fail-fast before scanning)."""
    raw_target = Path(output_path).expanduser()
    try:
        target = raw_target.resolve() if raw_target.is_symlink() else raw_target
        parent = target.parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(
            f"Failed to resolve output path {raw_target}: {exc}"
        ) from exc

    if not parent.is_dir():
        raise click.ClickException(f"Output directory does not exist: {parent}")
    if target.exists() and target.is_dir():
        raise click.ClickException(f"Output path is a directory: {target}")
    return target, parent


def write_text_atomic(output_path: str | os.PathLike[str], content: str) -> None:
    """
    Atomically replace a text output file while preserving symlinks and standard
    file permissions (avoiding NamedTemporaryFile's restrictive 0600 mode).
    """
    target, parent = _validate_output_target(output_path)

    if target.exists():
        try:
            file_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            file_mode = _default_file_mode()
    else:
        file_mode = _default_file_mode()

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_file.write(content)
            temp_path = Path(temp_file.name)
        os.chmod(str(temp_path), file_mode)
        os.replace(str(temp_path), str(target))
    except OSError as exc:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise click.ClickException(
            f"Failed to write output file {target}: {exc}"
        ) from exc


def _detect_shell_virtual_env(project_dir: str) -> str | None:
    """
    When running from an isolated tool environment (e.g. pipx/uvx) and the project
    has no local .venv/venv directory, honor an activated $VIRTUAL_ENV in the shell.
    """
    project_path = Path(project_dir)
    for local_name in (".venv", "venv"):
        if (project_path / local_name / "pyvenv.cfg").is_file():
            return None

    env_venv = os.environ.get("VIRTUAL_ENV")
    if not env_venv:
        return None

    env_path = Path(env_venv)
    if not (env_path / "pyvenv.cfg").is_file():
        return None
    try:
        if env_path.resolve() != Path(sys.prefix).resolve():
            return str(env_path)
    except (OSError, RuntimeError):
        pass
    return None


@click.command()
@click.argument(
    "directory",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    default=".",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(writable=True, dir_okay=False),
    help="Save dependency output to specified file (e.g. requirements.txt)",
)
@click.option(
    "-f",
    "--format",
    "output_format",
    type=click.Choice(["text", "requirements", "json"]),
    default=None,
    help="Format of the dependency output: text (terminal table), requirements (standard dependencies), json (JSON data)",
)
@click.option(
    "-e",
    "--exclude",
    multiple=True,
    help="Extra directory names to exclude (can be specified multiple times)",
)
@click.option(
    "--source-root",
    multiple=True,
    help="Project import root used to identify local packages (e.g. src)",
)
@click.option(
    "--venv",
    type=click.Path(exists=True),
    default=None,
    help="Target virtual environment or Python interpreter used to resolve installed packages",
)
@click.option(
    "-c",
    "--check",
    type=click.Path(exists=True, dir_okay=False),
    help="Audit and compare against specified requirements.txt or pyproject.toml file",
)
@click.option(
    "--fail-on",
    type=click.Choice(["none", "missing", "unused", "any"]),
    default=None,
    help="Return exit code 1 when selected requirement issues are found",
)
@click.option(
    "--include-unresolved/--skip-unresolved",
    default=None,
    help="Include or skip unverified package guesses in requirements output",
)
@click.option(
    "--include-type-checking/--skip-type-checking",
    default=None,
    help="Include or skip imports inside `if TYPE_CHECKING:` blocks",
)
@click.option(
    "--evaluate-markers/--ignore-markers",
    default=None,
    help="Select whether requirement markers are evaluated for this interpreter",
)
@click.version_option(version=__version__, prog_name=__title__)
def main(
    directory: str,
    output: str | None,
    output_format: str | None,
    exclude: tuple[str, ...],
    source_root: tuple[str, ...],
    venv: str | None,
    check: str | None,
    fail_on: str | None,
    include_unresolved: bool | None,
    include_type_checking: bool | None,
    evaluate_markers: bool | None,
) -> None:
    """
    yyds-pip-audit: A fast and precise Python project import dependency auditing and PyPI mapping tool.

    Scans the specified directory (defaults to current directory) for Python files,
    extracts all third-party package imports, and associates them with installed local versions.
    """
    directory_path = os.path.abspath(directory)

    config = load_config_from_toml(directory_path)
    unknown_keys = sorted(set(config) - _KNOWN_CONFIG_KEYS)
    if unknown_keys:
        err_console.print(
            "[yellow]Warning: Ignoring unknown [tool.yyds-pip-audit] key(s): "
            f"{escape(', '.join(unknown_keys))}[/yellow]"
        )

    configured_output = _config_nonempty_str(config, "output")
    if output is None and configured_output is not None:
        output = resolve_config_output_path(directory_path, configured_output)

    configured_check = _config_nonempty_str(config, "check")
    if check is None and configured_check is not None:
        check = resolve_config_project_path(directory_path, configured_check, "check")
        if not os.path.isfile(check):
            raise click.ClickException(f"Configured check file does not exist: {check}")

    configured_venv = _config_nonempty_str(config, "venv")
    if venv is None and configured_venv is not None:
        venv_candidate = Path(configured_venv).expanduser()
        if not venv_candidate.is_absolute():
            venv_candidate = Path(directory_path) / venv_candidate
        if not venv_candidate.exists():
            raise click.ClickException(
                f"Configured venv path does not exist: {venv_candidate}"
            )
        venv = str(venv_candidate)

    if venv is None:
        venv = _detect_shell_virtual_env(directory_path)

    if output_format is None:
        output_format = _config_choice(
            config, "text", {"text", "requirements", "json"}, "format"
        )

    if fail_on is None:
        fail_on = _config_choice(
            config, "none", {"none", "missing", "unused", "any"}, "fail_on", "fail-on"
        )

    configured_include_unresolved = _config_bool(
        config, False, "include_unresolved", "include-unresolved"
    )
    if include_unresolved is None:
        include_unresolved = configured_include_unresolved

    configured_include_tc = _config_bool(
        config, False, "include_type_checking", "include-type-checking"
    )
    if include_type_checking is None:
        include_type_checking = configured_include_tc

    configured_evaluate_markers = _config_bool(
        config, False, "evaluate_markers", "evaluate-markers"
    )
    if evaluate_markers is None:
        evaluate_markers = configured_evaluate_markers

    if fail_on != "none" and not check:
        err_console.print(
            "[yellow]Warning: --fail-on has no effect without --check.[/yellow]"
        )

    # Fail-fast validation before walking the codebase
    if output:
        _validate_output_target(output)

    active_reqs: dict[str, dict[str, str]] = {}
    all_declared_reqs: dict[str, dict[str, str]] = {}
    if check:
        try:
            active_reqs = parse_requirements_file(
                check, evaluate_markers=evaluate_markers
            )
            all_declared_reqs = (
                parse_requirements_file(check, evaluate_markers=False)
                if evaluate_markers
                else active_reqs
            )
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise click.ClickException(
                f"Failed to read requirements file {check}: {exc}"
            ) from exc

    exclude_list = []
    for item in exclude:
        exclude_list.extend([x.strip() for x in item.split(",") if x.strip()])

    config_excludes = _config_string_list(config, "exclude")
    for item in config_excludes:
        if item.strip():
            exclude_list.append(item.strip())

    configured_source_roots = _config_string_list(
        config, "source_roots", "source-roots"
    )
    source_roots = list(source_root) if source_root else list(configured_source_roots)

    start_time = time.perf_counter()
    try:
        results = audit_dependencies(
            directory_path,
            exclude_dirs=exclude_list,
            source_roots=source_roots,
            venv_path=venv,
            include_type_checking=include_type_checking,
            evaluate_markers=evaluate_markers,
        )
    except Exception as exc:
        raise click.ClickException(f"Error during dependency auditing: {exc}") from exc
    duration = time.perf_counter() - start_time

    missing_in_reqs = []
    unused_in_reqs = []
    if check:
        audited_pypi_names = {
            normalize_package_name(item["pypi_name"]) for item in results
        }

        for item in results:
            pypi_norm = normalize_package_name(item["pypi_name"])
            if pypi_norm not in all_declared_reqs:
                missing_in_reqs.append(item)

        for norm_name, req_info in active_reqs.items():
            if norm_name not in audited_pypi_names:
                unused_in_reqs.append(req_info)

    if output_format == "json":
        output_data: dict[str, Any] = {
            "project_dir": directory_path,
            "duration_seconds": round(duration, 4),
            "dependencies": results,
        }
        if check:
            output_data["check"] = {
                "requirements_file": os.path.abspath(check),
                "missing": [item["pypi_name"] for item in missing_in_reqs],
                "unused": [item["name"] for item in unused_in_reqs],
            }

        formatted_content = json.dumps(output_data, indent=2, ensure_ascii=False)
        if output:
            write_text_atomic(output, formatted_content)
            console.print(
                f"[green]JSON audit results successfully saved to {escape(str(output))}[/green]"
            )
        else:
            print(formatted_content)

    elif output_format == "requirements":
        lines, skipped_unresolved = requirements_lines(results, include_unresolved)
        if skipped_unresolved:
            err_console.print(
                "[yellow]Skipped unresolved package guesses: "
                f"{escape(', '.join(skipped_unresolved))}. "
                "Use --include-unresolved to export them.[/yellow]"
            )

        formatted_content = ("\n".join(lines) + "\n") if lines else ""
        if output:
            write_text_atomic(output, formatted_content)
            console.print(
                f"[green]Dependencies list successfully exported to {escape(str(output))}[/green]"
            )
        else:
            print(formatted_content, end="")

    else:  # 'text' format
        title_panel = Panel(
            f"[bold green]yyds-pip-audit v{escape(__version__)}[/bold green]\n"
            f"[dim]Project Path: {escape(directory_path)}\n"
            f"Audit Time: {duration:.3f} seconds[/dim]",
            title="🔍 Dependency Analysis & Audit",
            expand=False,
        )
        console.print(title_panel)

        if not results:
            console.print(
                "[yellow]No third-party dependency imports detected.[/yellow]"
            )
        else:
            table = Table(show_header=True, header_style="bold magenta", box=None)
            table.add_column("Import Name", style="cyan", max_width=45)
            table.add_column("PyPI Package", style="green")
            table.add_column("Local Version", style="yellow")
            table.add_column("Status", style="bold")
            table.add_column("Resolution", style="blue")

            for item in results:
                status_str = (
                    "[green]Installed[/green]"
                    if item["status"] == "installed"
                    else "[red]Not Installed[/red]"
                )
                ver_str = escape(str(item["version"])) if item["version"] else "-"
                display_imp = escape(format_display_imports(item["import_name"]))
                table.add_row(
                    display_imp,
                    escape(item["pypi_name"]),
                    ver_str,
                    status_str,
                    escape(item.get("resolution", "unknown").title()),
                )

            console.print(table)

        if check:
            console.print(
                "\n[bold blue]📋 Requirements Audit & Comparison Results[/bold blue]"
            )
            console.print(
                f"[dim]Comparison File: {escape(os.path.abspath(check))}[/dim]\n"
            )

            if missing_in_reqs:
                console.print(
                    "[bold red]❌ Missing Dependencies (imported in code but not registered in requirements):[/bold red]"
                )
                for item in missing_in_reqs:
                    ver_suffix = (
                        f" (local version: {escape(str(item['version']))})"
                        if item["version"]
                        else ""
                    )
                    display_imp = escape(format_display_imports(item["import_name"]))
                    console.print(
                        f"  • [red]{escape(item['pypi_name'])}[/red] "
                        f"[dim](introduced by import {display_imp}){ver_suffix}[/dim]"
                    )
            else:
                console.print(
                    "[green]✔ No missing dependencies found (all imports are registered in requirements)[/green]"
                )

            if unused_in_reqs:
                console.print(
                    "\n[bold yellow]⚠️ Unused Dependencies (registered in requirements but not imported in code):[/bold yellow]"
                )
                for item in unused_in_reqs:
                    console.print(f"  • [yellow]{escape(item['raw'])}[/yellow]")
            else:
                console.print(
                    "\n[green]✔ No unused dependencies found (all requirements are imported in code)[/green]"
                )

        if output:
            lines, skipped_unresolved = requirements_lines(results, include_unresolved)
            formatted_reqs = ("\n".join(lines) + "\n") if lines else ""
            write_text_atomic(output, formatted_reqs)
            console.print(
                f"\n[green]✔ Dependencies successfully exported to {escape(str(output))}[/green]"
            )
            if skipped_unresolved:
                err_console.print(
                    "[yellow]Skipped unresolved package guesses: "
                    f"{escape(', '.join(skipped_unresolved))}[/yellow]"
                )

    should_fail = check and (
        (fail_on == "missing" and missing_in_reqs)
        or (fail_on == "unused" and unused_in_reqs)
        or (fail_on == "any" and (missing_in_reqs or unused_in_reqs))
    )
    if should_fail:
        if output_format == "requirements":
            if missing_in_reqs:
                missing_names = ", ".join(item["pypi_name"] for item in missing_in_reqs)
                err_console.print(
                    f"[red]Audit check failed — missing dependencies: {escape(missing_names)}[/red]"
                )
            if unused_in_reqs:
                unused_names = ", ".join(item["name"] for item in unused_in_reqs)
                err_console.print(
                    f"[yellow]Audit check failed — unused dependencies: {escape(unused_names)}[/yellow]"
                )
        raise click.exceptions.Exit(1)


if __name__ == "__main__":
    main()
