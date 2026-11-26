# -*- coding:utf-8 -*-

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from yyds_pip_audit.audit import (
    audit_dependencies,
    build_local_import_mapping,
    extract_imports,
    parse_requirements_file,
    should_exclude,
)


def test_should_exclude():
    assert should_exclude(".venv") is True
    assert should_exclude("venv") is True
    assert should_exclude("src") is False
    assert should_exclude("data") is False  # Application directories are scanned
    assert should_exclude("some_package.egg-info") is True
    assert should_exclude("my_custom_dir", exclude_dirs={"my_custom_dir"}) is True

    # Test relative path matching
    assert should_exclude("data", "src/data", exclude_dirs={"src/data"}) is True
    assert should_exclude("other", "src/other", exclude_dirs={"src/data"}) is False


def test_parse_requirements_file(tmp_path):
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "opencv-python==4.8.0.76\n"
        "PyYAML>=6.0\n"
        "# this is a comment\n"
        "   \n"
        "unused-package==1.0.0\n",
        encoding="utf-8",
    )

    parsed = parse_requirements_file(str(req_file))
    assert "opencv-python" in parsed
    assert "pyyaml" in parsed
    assert "unused-package" in parsed
    assert parsed["opencv-python"]["name"] == "opencv-python"
    assert parsed["pyyaml"]["raw"] == "PyYAML>=6.0"


def test_extract_imports_and_local_modules(tmp_path):
    # Create a mock project structure
    project_dir = tmp_path / "my_project"
    project_dir.mkdir()

    # Create main.py
    main_file = project_dir / "main.py"
    main_file.write_text(
        "import os\n"
        "import sys\n"
        "import requests\n"
        "from PIL import Image\n"
        "import local_module\n"
        "from subpkg import helper\n",
        encoding="utf-8",
    )

    # Create local_module.py
    local_module = project_dir / "local_module.py"
    local_module.write_text("def run(): pass\n", encoding="utf-8")

    # Create subpkg/helper.py
    subpkg = project_dir / "subpkg"
    subpkg.mkdir()
    subpkg_init = subpkg / "__init__.py"
    subpkg_init.write_text("", encoding="utf-8")
    subpkg_helper = subpkg / "helper.py"
    subpkg_helper.write_text("def help(): pass\n", encoding="utf-8")

    # Scan
    imports = extract_imports(str(project_dir))

    # Expected results:
    # - 'os', 'sys' are standard libraries, so they should be filtered out.
    # - 'local_module', 'subpkg' are local modules/packages, so they should be filtered out.
    # - 'requests' and 'PIL' are third-party, so they should be present.

    assert "requests" in imports
    assert "PIL.Image" in imports
    assert "os" not in imports
    assert "sys" not in imports
    assert "local_module" not in imports
    assert "subpkg" not in imports


def test_extract_imports_detects_dynamic_only_files(tmp_path):
    project_dir = tmp_path / "dynamic_project"
    project_dir.mkdir()
    (project_dir / "plugins.py").write_text(
        "__import__('numpy')\nimportlib.import_module('pandas')\n",
        encoding="utf-8",
    )

    imports = extract_imports(str(project_dir))

    assert "numpy" in imports
    assert "pandas" in imports


def test_extract_imports_supports_src_layout(tmp_path):
    project_dir = tmp_path / "src_project"
    package_dir = project_dir / "src" / "my_package"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (project_dir / "main.py").write_text(
        "import my_package\nimport requests\n",
        encoding="utf-8",
    )

    imports = extract_imports(str(project_dir))

    assert "my_package" not in imports
    assert "requests" in imports


def test_nested_module_does_not_hide_external_import(tmp_path):
    project_dir = tmp_path / "shadow_project"
    tests_dir = project_dir / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "requests.py").write_text("", encoding="utf-8")
    (project_dir / "main.py").write_text("import requests\n", encoding="utf-8")

    assert "requests" in extract_imports(str(project_dir))


def test_project_directory_name_does_not_hide_external_import(tmp_path):
    project_dir = tmp_path / "requests"
    project_dir.mkdir()
    (project_dir / "main.py").write_text("import requests\n", encoding="utf-8")

    assert "requests" in extract_imports(str(project_dir))


def test_gitignore_patterns_are_applied(tmp_path):
    project_dir = tmp_path / "ignored_project"
    generated_dir = project_dir / "generated"
    ignored_dir = project_dir / "ignored_dir"
    nested_dir = project_dir / "nested"
    generated_dir.mkdir(parents=True)
    ignored_dir.mkdir()
    nested_dir.mkdir()
    (project_dir / ".gitignore").write_text(
        "generated/*.py\n!generated/keep.py\n/root_only.py\nignored_dir/\n",
        encoding="utf-8",
    )
    (generated_dir / "ignored.py").write_text("import numpy\n", encoding="utf-8")
    (generated_dir / "keep.py").write_text("import pandas\n", encoding="utf-8")
    (project_dir / "root_only.py").write_text("import flask\n", encoding="utf-8")
    (nested_dir / "root_only.py").write_text("import requests\n", encoding="utf-8")
    (ignored_dir / "module.py").write_text("import django\n", encoding="utf-8")

    imports = extract_imports(str(project_dir))

    assert "pandas" in imports
    assert "requests" in imports
    assert "numpy" not in imports
    assert "flask" not in imports
    assert "django" not in imports


def test_nested_gitignore_patterns_are_applied(tmp_path):
    project_dir = tmp_path / "nested_ignored_project"
    nested_dir = project_dir / "nested"
    nested_dir.mkdir(parents=True)
    (project_dir / ".gitignore").write_text("*.py\n", encoding="utf-8")
    (nested_dir / ".gitignore").write_text("!active.py\n", encoding="utf-8")
    (nested_dir / "generated.py").write_text("import numpy\n", encoding="utf-8")
    (nested_dir / "active.py").write_text("import requests\n", encoding="utf-8")

    imports = extract_imports(str(project_dir))

    assert "requests" in imports
    assert "numpy" not in imports


def test_xdg_is_not_treated_as_standard_library(tmp_path):
    (tmp_path / "main.py").write_text("import xdg\n", encoding="utf-8")

    assert "xdg" in extract_imports(str(tmp_path))


def test_python_symlink_outside_project_is_skipped(tmp_path):
    project_dir = tmp_path / "symlink_project"
    project_dir.mkdir()
    outside_file = tmp_path / "outside.py"
    outside_file.write_text("import should_not_leak\n", encoding="utf-8")
    try:
        (project_dir / "linked.py").symlink_to(outside_file)
    except OSError:
        pytest.skip("Symbolic links are not available on this platform")

    assert "should_not_leak" not in extract_imports(str(project_dir))


def test_audit_marks_unknown_mapping_as_unresolved(tmp_path):
    package_name = "definitely_yyds_internal_package"
    (tmp_path / "main.py").write_text(f"import {package_name}\n", encoding="utf-8")

    result = audit_dependencies(str(tmp_path))

    assert result == [
        {
            "import_name": package_name,
            "pypi_name": package_name,
            "version": None,
            "status": "not_installed",
            "resolution": "unresolved",
        }
    ]


@patch("yyds_pip_audit.audit.build_local_import_mapping")
def test_empty_project_skips_dependency_mapping(mock_mapping, tmp_path):
    (tmp_path / "main.py").write_text("value = 1\n", encoding="utf-8")

    assert audit_dependencies(str(tmp_path)) == []
    mock_mapping.assert_not_called()


@patch("importlib.metadata.distributions")
def test_mapping_skips_metadata_for_unrelated_top_level(mock_dists):
    class UnrelatedDistribution:
        files = []

        def read_text(self, filename):
            assert filename == "top_level.txt"
            return "unrelated\n"

        @property
        def metadata(self):
            raise AssertionError("unrelated distribution metadata should not be read")

    class RelevantDistribution:
        files = []
        metadata = {"Name": "wanted-distribution"}

        def read_text(self, filename):
            assert filename == "top_level.txt"
            return "wanted\n"

    mock_dists.return_value = [UnrelatedDistribution(), RelevantDistribution()]

    mapping = build_local_import_mapping({"wanted"})

    assert mapping["wanted"] == "wanted-distribution"


@patch("importlib.metadata.distributions")
def test_build_local_import_mapping(mock_dists):
    # Mock some distributions
    mock_dist1 = MagicMock()
    mock_dist1.metadata = {"Name": "opencv-python"}
    mock_dist1.read_text.return_value = "cv2"

    mock_dist2 = MagicMock()
    mock_dist2.metadata = {"Name": "Pillow"}
    mock_dist2.read_text.return_value = "PIL\n# comment"

    mock_dist3 = MagicMock()
    mock_dist3.metadata = {"Name": "requests"}
    # read_text raises exception to test fallback
    mock_dist3.read_text.side_effect = Exception("No top_level.txt")

    mock_dists.return_value = [mock_dist1, mock_dist2, mock_dist3]

    mapping = build_local_import_mapping()

    assert mapping["cv2"] == "opencv-python"
    assert mapping["PIL"] == "Pillow"
    # Fallback normalizations
    assert mapping["requests"] == "requests"
    # Hardcoded fallbacks
    assert mapping["yaml"] == "PyYAML"


@patch("importlib.metadata.distributions")
def test_build_mapping_uses_files_for_nonstandard_name(mock_dists):
    dist = MagicMock()
    dist.metadata = {"Name": "different-distribution-name"}
    dist.read_text.return_value = None
    dist.files = [Path("unusual_import/__init__.py")]
    mock_dists.return_value = [dist]

    mapping = build_local_import_mapping({"unusual_import"})

    assert mapping["unusual_import"] == "different-distribution-name"
    assert mapping["onnxruntime"] == "onnxruntime"


def test_resolve_pypi_name():
    from yyds_pip_audit.audit import resolve_pypi_name

    mapping = {
        "google.cloud.storage": "google-cloud-storage",
        "google.cloud.pubsub": "google-cloud-pubsub",
        "requests": "requests",
    }

    assert resolve_pypi_name("google.cloud.storage.blob", mapping) == (
        "google-cloud-storage",
        "google.cloud.storage",
    )
    assert resolve_pypi_name("google.cloud.pubsub.client", mapping) == (
        "google-cloud-pubsub",
        "google.cloud.pubsub",
    )
    assert resolve_pypi_name("requests.adapters", mapping) == ("requests", "requests")
    assert resolve_pypi_name("unknown_package", mapping) == (
        "unknown_package",
        "unknown_package",
    )


def test_normalize_package_name():
    from yyds_pip_audit.audit import normalize_package_name

    assert normalize_package_name("google.cloud.storage") == "google-cloud-storage"
    assert normalize_package_name("Django") == "django"
    assert normalize_package_name("ruamel.yaml") == "ruamel-yaml"
    assert normalize_package_name("ruamel_yaml") == "ruamel-yaml"
    assert normalize_package_name("ruamel---yaml") == "ruamel-yaml"


def test_parse_requirements_file_advanced(tmp_path):
    from yyds_pip_audit.audit import parse_requirements_file

    # Create recursive requirements files
    req_sub = tmp_path / "requirements_sub.txt"
    req_sub.write_text("requests==2.26.0\npillow>=9.0.0\n", encoding="utf-8")

    req_main = tmp_path / "requirements.txt"
    req_main.write_text(
        f"-r {req_sub.name}\n"
        "Django==4.0\n"
        "-e git+https://github.com/psf/requests.git@v2.26.0#egg=requests\n"
        "google-cloud-storage @ https://github.com/.../google-cloud-storage-1.0.0.tar.gz\n"
        "numpy; python_version < '3.9'\n",
        encoding="utf-8",
    )

    parsed = parse_requirements_file(str(req_main))

    # Check that Django, requests, pillow, google-cloud-storage, numpy are all parsed
    assert "django" in parsed
    assert "requests" in parsed
    assert "pillow" in parsed
    assert "google-cloud-storage" in parsed
    assert "numpy" in parsed

    assert parsed["django"]["name"] == "Django"
    assert parsed["requests"]["name"] == "requests"
    assert parsed["pillow"]["name"] == "pillow"
    assert parsed["google-cloud-storage"]["name"] == "google-cloud-storage"
    assert parsed["numpy"]["name"] == "numpy"


def test_parse_requirements_file_rejects_missing_include(tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("-r missing.txt\n", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="missing.txt"):
        parse_requirements_file(str(requirements))


def test_parse_requirements_handles_hashes_comments_and_markers(tmp_path):
    requirements = tmp_path / "requirements.txt"
    included = tmp_path / "included.txt"
    included.write_text("urllib3==2.2.0  # inline comment\n", encoding="utf-8")
    requirements.write_text(
        "-rincluded.txt  # compact include\n"
        "requests[security]==2.31.0 \\\n"
        "    --hash=sha256:abc123\n"
        "never-active; python_version < '0'\n"
        "always-active; python_version >= '3'\n",
        encoding="utf-8",
    )

    all_markers = parse_requirements_file(str(requirements))
    active_markers = parse_requirements_file(
        str(requirements),
        evaluate_markers=True,
    )

    assert {"urllib3", "requests", "never-active", "always-active"} <= set(all_markers)
    assert "never-active" not in active_markers
    assert "always-active" in active_markers


def test_parse_gitignore(tmp_path):
    from yyds_pip_audit.audit import parse_gitignore

    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("# Comments\nvenv/\ncustom/path/\n*.pyc\n", encoding="utf-8")

    patterns = parse_gitignore(str(tmp_path))
    assert "venv" in patterns
    assert "custom/path" in patterns
    assert "*.pyc" in patterns


def test_should_exclude_dir():
    from pathlib import Path

    from yyds_pip_audit.audit import should_exclude_dir

    project_path = Path("/home/user/project")
    exclude_base = {"venv", "data"}
    exclude_paths = {Path("/home/user/project/src/custom")}

    assert (
        should_exclude_dir(
            "/home/user/project/venv", "venv", project_path, exclude_base, exclude_paths
        )
        is True
    )
    assert (
        should_exclude_dir(
            "/home/user/project/src/custom",
            "custom",
            project_path,
            exclude_base,
            exclude_paths,
        )
        is True
    )
    assert (
        should_exclude_dir(
            "/home/user/project/src/custom/sub",
            "sub",
            project_path,
            exclude_base,
            exclude_paths,
        )
        is True
    )
    assert (
        should_exclude_dir(
            "/home/user/project/src/other",
            "other",
            project_path,
            exclude_base,
            exclude_paths,
        )
        is False
    )


def test_load_config_from_toml(tmp_path):
    from yyds_pip_audit.cli import load_config_from_toml

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.yyds-pip-audit]\n"
        'exclude = ["build_assets", "custom_dir"]\n'
        'format = "json"\n'
        'output = "audit_report.json"\n',
        encoding="utf-8",
    )

    config = load_config_from_toml(str(tmp_path))
    assert config.get("exclude") == ["build_assets", "custom_dir"]
    assert config.get("format") == "json"
    assert config.get("output") == "audit_report.json"


def test_import_visitor_dynamic():
    import ast

    from yyds_pip_audit.audit import ImportVisitor

    code = """
import requests
def load():
    importlib.import_module('pandas')
    __import__('numpy')
    importlib.import_module(dynamic_var) # should be skipped gracefully
"""
    tree = ast.parse(code)
    visitor = ImportVisitor()
    visitor.visit(tree)

    assert "requests" in visitor.imports
    assert "pandas" in visitor.imports
    assert "numpy" in visitor.imports


def test_import_visitor_dynamic_aliases():
    import ast

    from yyds_pip_audit.audit import ImportVisitor

    tree = ast.parse(
        "import importlib as il\n"
        "from importlib import import_module as load\n"
        "il.import_module('pandas')\n"
        "load('numpy')\n"
    )
    visitor = ImportVisitor()
    visitor.visit(tree)

    assert "pandas" in visitor.imports
    assert "numpy" in visitor.imports


def test_cli_main(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    # Create pyproject.toml and a python file
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[tool.yyds-pip-audit]\nexclude = ["custom_dir"]\n', encoding="utf-8"
    )

    custom_dir = tmp_path / "custom_dir"
    custom_dir.mkdir()
    skipped_file = custom_dir / "skipped.py"
    skipped_file.write_text("import numpy\n", encoding="utf-8")

    main_file = tmp_path / "main.py"
    main_file.write_text("import requests\n", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(main, [str(tmp_path), "-f", "json"])
    assert result.exit_code == 0

    import json

    data = json.loads(result.output)
    deps = [d["pypi_name"] for d in data["dependencies"]]
    assert "requests" in deps
    assert "numpy" not in deps


def test_cli_fail_on_missing(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "main.py").write_text("import requests\n", encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("", encoding="utf-8")

    result = CliRunner().invoke(
        main,
        [
            str(tmp_path),
            "--check",
            str(requirements),
            "--fail-on",
            "missing",
            "-f",
            "json",
        ],
    )

    assert result.exit_code == 1
    data = __import__("json").loads(result.output)
    assert data["check"]["missing"] == ["requests"]


def test_cli_reports_missing_recursive_requirements(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "main.py").write_text("import requests\n", encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("-r missing.txt\n", encoding="utf-8")

    result = CliRunner().invoke(main, [str(tmp_path), "--check", str(requirements)])

    assert result.exit_code != 0
    assert "missing.txt" in result.output


def test_config_output_cannot_escape_project(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    project_dir = tmp_path / "unsafe_project"
    project_dir.mkdir()
    (project_dir / "main.py").write_text("import requests\n", encoding="utf-8")
    (project_dir / "pyproject.toml").write_text(
        '[tool.yyds-pip-audit]\nformat = "json"\noutput = "../escaped.json"\n',
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, [str(project_dir)])

    assert result.exit_code != 0
    assert "must stay inside" in result.output
    assert not (tmp_path / "escaped.json").exists()


def test_requirements_export_skips_unresolved_by_default():
    from yyds_pip_audit.cli import requirements_lines

    results = [
        {
            "pypi_name": "requests",
            "version": "2.31.0",
            "status": "installed",
            "resolution": "metadata",
        },
        {
            "pypi_name": "company_internal",
            "version": None,
            "status": "not_installed",
            "resolution": "unresolved",
        },
    ]

    safe_lines, skipped = requirements_lines(results)
    all_lines, _ = requirements_lines(results, include_unresolved=True)

    assert safe_lines == ["requests==2.31.0"]
    assert skipped == ["company_internal"]
    assert "company_internal" in all_lines


def test_format_display_imports():
    from yyds_pip_audit.cli import format_display_imports

    assert format_display_imports("") == ""
    assert format_display_imports("requests") == "requests"
    assert format_display_imports("requests, pillow") == "requests, pillow"
    assert format_display_imports("a, b, c") == "a, b, c"
    assert format_display_imports("a, b, c, d") == "a, b, c ... (+1 more)"
    assert format_display_imports("a, b, c, d, e, f") == "a, b, c ... (+3 more)"


def test_cli_requirements_format_with_unresolved_does_not_crash(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "main.py").write_text(
        "import click\nimport some_unknown_internal_pkg_xyz\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "out_reqs.txt"

    runner = CliRunner()
    res = runner.invoke(main, [str(tmp_path), "-f", "requirements"])
    assert res.exit_code == 0, res.output
    assert "Skipped unresolved package guesses" in res.output
    assert "some_unknown_internal_pkg_xyz" in res.output
    stdout_text = getattr(res, "stdout", res.output)
    assert "click==" in stdout_text

    # Test writing to output file and --include-unresolved
    res_file = runner.invoke(
        main,
        [
            str(tmp_path),
            "-f",
            "requirements",
            "--include-unresolved",
            "-o",
            str(out_file),
        ],
    )
    assert res_file.exit_code == 0, res_file.output
    exported = out_file.read_text(encoding="utf-8")
    assert "click==" in exported
    assert "some_unknown_internal_pkg_xyz" in exported


def test_cli_text_format_and_rich_markup_escaping(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    (project_dir / "main.py").write_text(
        "import click\nimport missing_unresolved_pkg\n",
        encoding="utf-8",
    )
    reqs = project_dir / "requirements.txt"
    reqs.write_text(
        "uvicorn[standard]==0.29.0\n"
        "extra-pkg[bold]==1.0.0  # comment with [/closing] tag\n",
        encoding="utf-8",
    )
    exported_reqs = project_dir / "exported.txt"

    res = CliRunner().invoke(
        main,
        [str(project_dir), "--check", str(reqs), "-o", str(exported_reqs)],
    )
    assert res.exit_code == 0, res.output
    assert "uvicorn[standard]==0.29.0" in res.output
    assert "extra-pkg[bold]==1.0.0" in res.output
    assert "missing_unresolved_pkg" in res.output
    assert exported_reqs.is_file()
    assert "click==" in exported_reqs.read_text(encoding="utf-8")


def test_cli_text_empty_project(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "main.py").write_text("import os\n", encoding="utf-8")
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("", encoding="utf-8")

    res = CliRunner().invoke(main, [str(tmp_path), "--check", str(reqs)])
    assert res.exit_code == 0
    assert "No third-party dependency imports detected" in res.output
    assert "No missing dependencies found" in res.output
    assert "No unused dependencies found" in res.output


def test_relative_and_invalid_dynamic_imports_do_not_crash(tmp_path):
    (tmp_path / "app.py").write_text(
        "import importlib\n"
        "from requests import *\n"
        "importlib.import_module('.plugins', __package__)\n"
        "importlib.import_module('..sub', 'requests.adapters')\n"
        "importlib.import_module('.sessions', package='urllib3')\n"
        "importlib.import_module(name='pandas')\n"
        "importlib.import_module('')\n"
        "importlib.import_module('not/a/valid/module')\n"
        "__import__('.relative_ignored')\n",
        encoding="utf-8",
    )

    results = audit_dependencies(str(tmp_path))
    pypi_names = {r["pypi_name"].lower() for r in results}
    assert "requests" in pypi_names
    assert "urllib3" in pypi_names
    assert "pandas" in pypi_names


def test_deep_ast_does_not_hit_recursion_error(tmp_path):
    expr = " + ".join(["1"] * 1500)
    (tmp_path / "deep.py").write_text(
        f"import requests\nx = {expr}\n",
        encoding="utf-8",
    )

    assert "requests" in extract_imports(str(tmp_path))


def test_pep263_non_utf8_encoding_and_large_or_invalid_files(tmp_path):
    gbk_src = '# -*- coding: gbk -*-\nmsg = "中文编码测试"\nimport yaml\n'.encode("gbk")
    (tmp_path / "gbk_mod.py").write_bytes(gbk_src)
    (tmp_path / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "huge.py").write_bytes(b"x = 1\n" * 400_000)

    imports = extract_imports(str(tmp_path))
    assert "yaml" in imports


def test_bogus_fallbacks_removed(tmp_path):
    (tmp_path / "main.py").write_text(
        "import command\nfrom backports import zoneinfo_custom_xyz\n",
        encoding="utf-8",
    )
    results = audit_dependencies(str(tmp_path))
    by_import = {r["import_name"]: r for r in results}

    assert by_import["command"]["pypi_name"] == "command"
    assert by_import["command"]["resolution"] == "unresolved"
    assert by_import["backports"]["resolution"] == "unresolved"


@patch("importlib.metadata.distributions")
def test_namespace_deferred_and_shim_and_binary_extension_mapping(mock_dists):
    # 1. PEP 420 / hatchling namespace package without top_level.txt
    # (google.cloud.bigquery is in HARDCODED_FALLBACK, google.cloud.aiplatform is not)
    ai_dist = MagicMock()
    ai_dist.metadata = {"Name": "google-cloud-aiplatform", "Version": "1.60.0"}
    ai_dist.read_text.return_value = None
    ai_dist.files = [
        Path("google/cloud/aiplatform/__init__.py"),
        Path("google/cloud/aiplatform/models.py"),
    ]

    # 2. pkgutil namespace shim (zope/__init__.py inside zope.interface)
    zope_dist = MagicMock()
    zope_dist.metadata = {"Name": "zope.interface", "Version": "6.4"}
    zope_dist.read_text.return_value = "zope\n"
    zope_dist.files = [
        Path("zope/__init__.py"),
        Path("zope/interface/__init__.py"),
        Path("zope/interface/declarations.py"),
    ]

    # 3. Compiled C/Rust extension without top_level.txt
    bin_dist = MagicMock()
    bin_dist.metadata = {"Name": "python-rapidjson", "Version": "1.16"}
    bin_dist.read_text.return_value = None
    bin_dist.files = [Path("rapidjson.cpython-311-x86_64-linux-gnu.so")]

    # 4. Lower-precedence duplicate package later on sys.path
    higher_prio_dist = MagicMock()
    higher_prio_dist.metadata = {"Name": "modern-pkg", "Version": "2.0"}
    higher_prio_dist.read_text.return_value = "shared_mod\n"
    higher_prio_dist.files = [Path("shared_mod/__init__.py")]

    shadow_dist = MagicMock()
    shadow_dist.metadata = {"Name": "legacy-pkg", "Version": "0.1"}
    shadow_dist.read_text.return_value = "shared_mod\n"
    shadow_dist.files = [Path("shared_mod/__init__.py")]

    mock_dists.return_value = [
        ai_dist,
        zope_dist,
        bin_dist,
        higher_prio_dist,
        shadow_dist,
    ]

    imported_mods = [
        "google.cloud.aiplatform.models",
        "zope.interface",
        "zope.event",
        "rapidjson",
        "shared_mod",
    ]
    mapping, sources = build_local_import_mapping(
        {"google", "zope", "rapidjson", "shared_mod"},
        include_sources=True,
        imported_modules=imported_mods,
    )

    assert mapping["google.cloud.aiplatform.models"] == "google-cloud-aiplatform"
    assert sources["google.cloud.aiplatform.models"] == "metadata"
    assert mapping["zope.interface"] == "zope.interface"
    assert "zope" not in mapping  # namespace shim must not hijack zope.event
    assert mapping["rapidjson"] == "python-rapidjson"
    assert mapping["shared_mod"] == "modern-pkg"


def test_custom_venv_and_external_src_symlink_and_local_extensions(tmp_path):
    project_dir = tmp_path / "app_proj"
    project_dir.mkdir()
    outside_dir = tmp_path / "outside_src"
    outside_dir.mkdir()
    (outside_dir / "leaked.py").write_text("import leaked_pkg\n", encoding="utf-8")

    # External src symlink should not crash auto-detection
    try:
        (project_dir / "src").symlink_to(outside_dir)
    except OSError:
        pass

    # Custom-named virtualenv directory with pyvenv.cfg should be skipped
    custom_venv = project_dir / "venv_py311"
    sp = custom_venv / "lib" / "python3.11" / "site-packages"
    sp.mkdir(parents=True)
    (custom_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (sp / "third_party.py").write_text("import boto3\n", encoding="utf-8")

    # Excluded local package with __init__.py + local Cython/binary extensions
    gen_pkg = project_dir / "generated_protos"
    gen_pkg.mkdir()
    (gen_pkg / "__init__.py").write_text("", encoding="utf-8")
    (gen_pkg / "msg_pb2.py").write_text("import grpc\n", encoding="utf-8")

    (project_dir / "fast_kernel.cpython-311-x86_64-linux-gnu.so").write_bytes(b"")
    (project_dir / "cy_helper.pyx").write_text("", encoding="utf-8")
    (project_dir / "main.py").write_text(
        "import fast_kernel\n"
        "import cy_helper\n"
        "from generated_protos import msg_pb2\n"
        "import requests\n",
        encoding="utf-8",
    )

    imports = extract_imports(str(project_dir), exclude_dirs=["generated_protos"])
    assert imports == ["requests"]


def test_nested_gitignore_whitespace_and_indented_comments(tmp_path):
    from yyds_pip_audit.audit import _scope_gitignore_line

    assert _scope_gitignore_line("   ", Path("sub")) == ""
    assert _scope_gitignore_line("  # indented comment", Path("sub")) == ""
    assert _scope_gitignore_line("/anchored.py", Path("sub")) == "sub/anchored.py"

    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / ".gitignore").write_text(
        "   \n  # comment\nignored.py\n", encoding="utf-8"
    )
    (nested / "ignored.py").write_text("import numpy\n", encoding="utf-8")
    (nested / "kept.py").write_text("import requests\n", encoding="utf-8")

    imports = extract_imports(str(tmp_path))
    assert imports == ["requests"]


def test_parse_requirements_edge_cases_and_pyproject_toml(tmp_path):
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "# Comment ending with backslash \\\n"
        "requests==2.31.0\n"
        "torch==2.2.0 --index-url https://download.pytorch.org/whl/cu121 --only-binary=:all: --prefer-binary\n"
        "-e git+https://github.com/pallets/flask.git@3.0.0#egg=Flask[async] ; python_version >= '3.0'\n"
        "-egit+https://example.com/skip.git#egg=skipped_pkg[dev] ; python_version < '0'\n"
        "--editable=git+https://example.com/click.git#egg=click\n",
        encoding="utf-8",
    )

    parsed = parse_requirements_file(str(req_file), evaluate_markers=True)
    assert "requests" in parsed
    assert "torch" in parsed
    assert "flask" in parsed
    assert "click" in parsed
    assert "skipped-pkg" not in parsed

    # Test PEP 621 pyproject.toml parsing
    pep621_toml = tmp_path / "pyproject.toml"
    pep621_toml.write_text(
        "[project]\n"
        'name = "demo"\n'
        'dependencies = ["click>=8.1", "rich>=13.0", "old-pkg; python_version < \'0\'"]\n',
        encoding="utf-8",
    )
    parsed_toml = parse_requirements_file(str(pep621_toml), evaluate_markers=True)
    assert "click" in parsed_toml
    assert "rich" in parsed_toml
    assert "old-pkg" not in parsed_toml

    # Test Poetry pyproject.toml parsing
    poetry_toml = tmp_path / "poetry_pyproject.toml"
    poetry_toml.write_text(
        "[tool.poetry.dependencies]\n"
        'python = "^3.10"\n'
        'fastapi = "^0.110.0"\n'
        'optional_lib = { version = "^1.0", optional = true }\n',
        encoding="utf-8",
    )
    parsed_poetry = parse_requirements_file(str(poetry_toml))
    assert "fastapi" in parsed_poetry
    assert "python" not in parsed_poetry
    assert "optional-lib" not in parsed_poetry


def test_write_text_atomic_permissions_and_symlink(tmp_path):
    import os
    import stat

    from yyds_pip_audit.cli import write_text_atomic

    out_file = tmp_path / "requirements.txt"
    old_umask = os.umask(0o022)
    try:
        write_text_atomic(str(out_file), "requests==2.31.0\n")
    finally:
        os.umask(old_umask)

    mode = stat.S_IMODE(out_file.stat().st_mode)
    if os.name != "nt":
        assert mode == 0o644
        os.chmod(out_file, 0o640)
    else:
        assert mode & stat.S_IREAD
        assert mode & stat.S_IWRITE

    # Preserve custom existing permissions and symlink
    link_path = tmp_path / "reqs_link.txt"
    try:
        link_path.symlink_to(out_file)
    except OSError:
        pytest.skip("Symlinks unavailable")

    write_text_atomic(str(link_path), "click==8.1.7\n")
    assert link_path.is_symlink()
    assert out_file.read_text(encoding="utf-8") == "click==8.1.7\n"
    if os.name != "nt":
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o640


def test_cross_venv_resolution_and_cli_config_options(tmp_path):
    import json

    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    # Build a synthetic target virtualenv with a custom package installed ONLY there
    fake_venv = tmp_path / "target_venv"
    sp = fake_venv / "lib" / "python3.11" / "site-packages"
    dist_info = sp / "acme_Super_SDK-3.4.5.dist-info"
    pkg_dir = sp / "acme_sdk"
    dist_info.mkdir(parents=True)
    pkg_dir.mkdir(parents=True)
    (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: acme-Super-SDK\nVersion: 3.4.5\n",
        encoding="utf-8",
    )
    (dist_info / "top_level.txt").write_text("acme_sdk\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    proj = tmp_path / "service"
    proj.mkdir()
    (proj / "app.py").write_text("import acme_sdk\n", encoding="utf-8")
    (proj / "pyproject.toml").write_text(
        "[project]\n"
        'name = "service"\n'
        'dependencies = ["acme-super-sdk>=3.0"]\n\n'
        "[tool.yyds-pip-audit]\n"
        'check = "pyproject.toml"\n'
        'venv = "../target_venv"\n'
        'fail-on = "any"\n'
        "include-unresolved = false\n"
        "evaluate-markers = true\n",
        encoding="utf-8",
    )

    res = CliRunner().invoke(main, [str(proj), "-f", "json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["dependencies"] == [
        {
            "import_name": "acme_sdk",
            "pypi_name": "acme-Super-SDK",
            "version": "3.4.5",
            "status": "installed",
            "resolution": "metadata",
        }
    ]
    assert payload["check"]["missing"] == []
    assert payload["check"]["unused"] == []


def test_auto_project_dot_venv_discovery(tmp_path):
    proj = tmp_path / "auto_venv_proj"
    dot_venv = proj / ".venv"
    sp = dot_venv / "lib" / "python3.11" / "site-packages"
    dist_info = sp / "local_venv_only_pkg-1.0.0.dist-info"
    dist_info.mkdir(parents=True)
    (dot_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: local-venv-only-pkg\nVersion: 1.0.0\n",
        encoding="utf-8",
    )
    (dist_info / "top_level.txt").write_text("local_venv_mod\n", encoding="utf-8")
    (proj / "main.py").write_text("import local_venv_mod\n", encoding="utf-8")

    results = audit_dependencies(str(proj))
    assert results == [
        {
            "import_name": "local_venv_mod",
            "pypi_name": "local-venv-only-pkg",
            "version": "1.0.0",
            "status": "installed",
            "resolution": "metadata",
        }
    ]


def test_cli_warnings_and_validation_errors(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    runner = CliRunner()
    (tmp_path / "main.py").write_text("import click\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.yyds-pip-audit]\ntypo_key = "ignored"\nfail_on = "missing"\n',
        encoding="utf-8",
    )
    json_out = tmp_path / "report.json"

    res = runner.invoke(main, [str(tmp_path), "-f", "json", "-o", str(json_out)])
    assert res.exit_code == 0, res.output
    assert "typo_key" in res.output
    assert "--fail-on has no effect without --check" in res.output
    assert json_out.is_file()

    # Source root escaping project should fail cleanly
    outside_root = tmp_path.parent
    res_bad_root = runner.invoke(
        main, [str(tmp_path), "--source-root", str(outside_root)]
    )
    assert res_bad_root.exit_code != 0
    assert "Source root must stay inside the project" in res_bad_root.output


def test_type_checking_blocks_ignored_by_default_and_optional_flag(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "typed_mod.py").write_text(
        "from typing import TYPE_CHECKING as TC\n"
        "import typing as t\n"
        "import requests\n"
        "if TC:\n"
        "    import _typeshed\n"
        "    from mypy_boto3_s3 import S3Client\n"
        "if t.TYPE_CHECKING and True:\n"
        "    import pandas_stubs\n"
        "if not TC:\n"
        "    import click\n"
        "else:\n"
        "    import only_for_typecheck\n",
        encoding="utf-8",
    )

    default_imports = extract_imports(str(tmp_path))
    assert "requests" in default_imports
    assert "click" in default_imports
    assert "_typeshed" not in default_imports
    assert "mypy_boto3_s3.S3Client" not in default_imports
    assert "pandas_stubs" not in default_imports
    assert "only_for_typecheck" not in default_imports

    with_tc = extract_imports(str(tmp_path), include_type_checking=True)
    assert "_typeshed" in with_tc
    assert "mypy_boto3_s3.S3Client" in with_tc
    assert "pandas_stubs" in with_tc

    res = CliRunner().invoke(
        main, [str(tmp_path), "--include-type-checking", "-f", "json"]
    )
    assert res.exit_code == 0
    names = {
        d["pypi_name"] for d in __import__("json").loads(res.output)["dependencies"]
    }
    assert "_typeshed" in names


def test_conditional_imports_and_evaluate_markers_symmetry(tmp_path):
    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    (tmp_path / "compat.py").write_text(
        "import os\n"
        "import sys\n"
        "try:\n"
        "    import json\n"
        "except ImportError:\n"
        "    import simplejson as json\n"
        "if sys.version_info < (3, 0):\n"
        "    import ancient_py2_backport\n"
        "else:\n"
        "    import click\n"
        "if sys.platform == 'never_os_xyz':\n"
        "    import never_os_pkg\n"
        "if os.name == 'never_os_name':\n"
        "    import never_os_name_pkg\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        'name = "compat-demo"\n'
        "dependencies = [\n"
        '    "click>=8.0",\n'
        "    \"simplejson>=3.0; python_version < '3.0'\",\n"
        "    \"ancient-py2-backport; python_version < '3.0'\",\n"
        "]\n",
        encoding="utf-8",
    )

    all_imports = extract_imports(str(tmp_path), evaluate_markers=False)
    assert "simplejson" in all_imports
    assert "ancient_py2_backport" in all_imports
    assert "never_os_pkg" in all_imports

    active_imports = extract_imports(str(tmp_path), evaluate_markers=True)
    assert active_imports == ["click"]

    res = CliRunner().invoke(
        main,
        [
            str(tmp_path),
            "--check",
            str(tmp_path / "pyproject.toml"),
            "--evaluate-markers",
            "--fail-on",
            "any",
            "-f",
            "json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = __import__("json").loads(res.output)
    assert data["check"]["missing"] == []
    assert data["check"]["unused"] == []


def test_strict_venv_isolation_and_cross_python_stdlib(tmp_path):
    from yyds_pip_audit.audit import _stdlib_for_version

    assert "tomllib" not in _stdlib_for_version((3, 10))
    assert "tomllib" in _stdlib_for_version((3, 11))
    assert "distutils" in _stdlib_for_version((3, 11))
    assert "distutils" not in _stdlib_for_version((3, 12))
    assert "cgi" in _stdlib_for_version((3, 12))
    assert "cgi" not in _stdlib_for_version((3, 13))

    proj = tmp_path / "isolated_proj"
    dot_venv = proj / ".venv"
    sp = dot_venv / "lib" / "python3.13" / "site-packages"
    sp.mkdir(parents=True)
    (dot_venv / "pyvenv.cfg").write_text(
        "home = /usr/bin\ninclude-system-site-packages = false\nversion = 3.13.1\n",
        encoding="utf-8",
    )
    # click IS installed in the test runner host, but NOT in proj/.venv;
    # cgi was removed from stdlib in Python 3.13.
    (proj / "app.py").write_text("import click\nimport cgi\n", encoding="utf-8")

    results = audit_dependencies(str(proj))
    by_pkg = {r["pypi_name"]: r for r in results}
    assert by_pkg["click"]["status"] == "not_installed"
    assert "cgi" in by_pkg
    assert by_pkg["cgi"]["status"] == "not_installed"


def test_pep660_editable_pth_and_finder_hook_resolution(tmp_path):
    fake_venv = tmp_path / "editable_venv"
    sp = fake_venv / "lib" / "python3.11" / "site-packages"
    dist_info = sp / "acme_editable-0.2.0.dist-info"
    editable_src = tmp_path / "external_acme_src"
    (editable_src / "acme_live").mkdir(parents=True)
    (editable_src / "acme_live" / "__init__.py").write_text("", encoding="utf-8")
    (editable_src / "standalone_live.py").write_text("", encoding="utf-8")

    dist_info.mkdir(parents=True)
    (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: acme-editable\nVersion: 0.2.0\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "__editable___acme_editable_0_2_0_finder.py,sha256=abc,10\n"
        "_acme_editable.pth,sha256=def,20\n"
        "acme_editable-0.2.0.dist-info/METADATA,sha256=ghi,30\n",
        encoding="utf-8",
    )
    (sp / "__editable___acme_editable_0_2_0_finder.py").write_text("", encoding="utf-8")
    (sp / "_acme_editable.pth").write_text(f"{editable_src}\n", encoding="utf-8")

    proj = tmp_path / "consumer"
    proj.mkdir()
    (proj / "main.py").write_text(
        "import acme_live\nimport standalone_live\n",
        encoding="utf-8",
    )

    results = audit_dependencies(str(proj), venv_path=str(fake_venv))
    assert results == [
        {
            "import_name": "acme_live, standalone_live",
            "pypi_name": "acme-editable",
            "version": "0.2.0",
            "status": "installed",
            "resolution": "metadata",
        }
    ]


def test_pep420_local_namespace_vs_external_package_and_native_subdir(tmp_path):
    proj = tmp_path / "pep420_proj"
    # 1. Helper script in `docker/` WITHOUT __init__.py must NOT hide PyPI `docker`
    (proj / "docker").mkdir(parents=True)
    (proj / "docker" / "entrypoint.py").write_text("import os\n", encoding="utf-8")

    # 2. Local PEP 420 namespace package `services/` WITHOUT __init__.py
    (proj / "services").mkdir(parents=True)
    (proj / "services" / "auth.py").write_text("x = 1\n", encoding="utf-8")

    # 3. Pure compiled-extension namespace directory under custom setuptools where=["packages"]
    native_dir = proj / "packages" / "native_ns"
    native_dir.mkdir(parents=True)
    (native_dir / "fast_op.cpython-311-x86_64-linux-gnu.so").write_bytes(b"")
    (proj / "pyproject.toml").write_text(
        '[tool.setuptools.packages.find]\nwhere = ["packages"]\n',
        encoding="utf-8",
    )

    # 4. Data-only file with zero imports (fast byte pre-filter path)
    (proj / "constants.py").write_text("DATA = [1, 2, 3]\n", encoding="utf-8")

    (proj / "main.py").write_text(
        "import docker\n"
        "from docker import from_env\n"
        "from services import auth\n"
        "from native_ns import fast_op\n",
        encoding="utf-8",
    )

    imports = extract_imports(str(proj))
    assert "docker" in imports
    assert "docker.from_env" in imports
    assert "services.auth" not in imports
    assert "native_ns.fast_op" not in imports


def test_mismatched_top_level_and_canonical_result_sorting(tmp_path):
    fake_venv = tmp_path / "venv_sort"
    sp = fake_venv / "lib" / "python3.11" / "site-packages"
    # Distribution named 'alpha' that ONLY exposes module 'beta', NOT 'alpha'
    alpha_info = sp / "alpha-1.0.0.dist-info"
    alpha_info.mkdir(parents=True)
    (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (alpha_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: alpha\nVersion: 1.0.0\n",
        encoding="utf-8",
    )
    (alpha_info / "top_level.txt").write_text("beta\n", encoding="utf-8")

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "main.py").write_text(
        "import yaml\nimport PIL.Image\nimport cv2\nimport alpha\n",
        encoding="utf-8",
    )

    results = audit_dependencies(str(proj), venv_path=str(fake_venv))
    pypi_order = [r["pypi_name"] for r in results]
    # Sorted canonically by normalized PyPI name: alpha, opencv-python, Pillow, PyYAML
    assert pypi_order == ["alpha", "opencv-python", "Pillow", "PyYAML"]
    alpha_entry = results[0]
    assert alpha_entry["status"] == "not_installed"
    assert alpha_entry["resolution"] == "unresolved"


def test_env_var_requirements_and_setuptools_dynamic_and_poetry_list(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SUB_REQ_FOLDER", "reqs")
    sub_dir = tmp_path / "reqs"
    sub_dir.mkdir()
    (sub_dir / "base.txt").write_text(
        "corp-pkg @ https://${CORP_USER}:${CORP_PASS}@pypi.corp.local/corp_pkg-1.0.whl\n",
        encoding="utf-8",
    )
    main_req = tmp_path / "requirements.txt"
    main_req.write_text(
        "-r ${SUB_REQ_FOLDER}/base.txt\nrequests>=2.0\n", encoding="utf-8"
    )

    parsed_req = parse_requirements_file(str(main_req))
    assert "corp-pkg" in parsed_req
    assert "requests" in parsed_req

    # Dynamic setuptools pyproject.toml
    dyn_toml = tmp_path / "pyproject.toml"
    dyn_toml.write_text(
        "[project]\n"
        'name = "dyn-proj"\n'
        'dynamic = ["dependencies"]\n\n'
        "[tool.setuptools.dynamic]\n"
        'dependencies = { file = ["requirements.txt"] }\n',
        encoding="utf-8",
    )
    parsed_dyn = parse_requirements_file(str(dyn_toml))
    assert "corp-pkg" in parsed_dyn
    assert "requests" in parsed_dyn

    # Poetry multi-constraint list with markers
    poetry_toml = tmp_path / "poetry.toml"
    poetry_toml.write_text(
        "[tool.poetry.dependencies]\n"
        'python = "^3.10"\n'
        "scipy = [\n"
        '    { version = "^1.11", markers = "python_version < \'0\'" },\n'
        '    { version = "^1.14", markers = "python_version >= \'3.0\'" },\n'
        "]\n"
        'win_only = { version = "^1.0", markers = "python_version < \'0\'" }\n',
        encoding="utf-8",
    )
    parsed_poetry = parse_requirements_file(str(poetry_toml), evaluate_markers=True)
    assert "scipy" in parsed_poetry
    assert "win-only" not in parsed_poetry


def test_cli_falsy_config_rejection_and_requirements_fail_summary_and_logging(
    tmp_path, caplog
):
    import logging

    from click.testing import CliRunner

    from yyds_pip_audit.cli import main

    runner = CliRunner()
    (tmp_path / "main.py").write_text("import click\n", encoding="utf-8")

    # 1. Falsy invalid config format="" must raise error rather than falling back
    (tmp_path / "pyproject.toml").write_text(
        '[tool.yyds-pip-audit]\nformat = ""\n',
        encoding="utf-8",
    )
    res_bad_fmt = runner.invoke(main, [str(tmp_path)])
    assert res_bad_fmt.exit_code != 0
    assert "format" in res_bad_fmt.output

    # 2. Falsy invalid fail_on=false must raise error
    (tmp_path / "pyproject.toml").write_text(
        "[tool.yyds-pip-audit]\nfail_on = false\n",
        encoding="utf-8",
    )
    res_bad_fail = runner.invoke(main, [str(tmp_path)])
    assert res_bad_fail.exit_code != 0
    assert "fail_on" in res_bad_fail.output

    # 3. -f requirements --check --fail-on any outputs reason to stderr on failure
    (tmp_path / "pyproject.toml").unlink()
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("unused-dep==1.0.0\n", encoding="utf-8")
    res_req_fail = runner.invoke(
        main,
        [str(tmp_path), "-f", "requirements", "--check", str(reqs), "--fail-on", "any"],
    )
    assert res_req_fail.exit_code == 1
    assert "Audit check failed" in res_req_fail.output
    assert "click" in res_req_fail.output
    assert "unused-dep" in res_req_fail.output

    # 4. Library logging integration on empty .toml warning
    empty_toml = tmp_path / "empty.toml"
    empty_toml.write_text("[tool.ruff]\nline-length = 88\n", encoding="utf-8")
    audit_logger = logging.getLogger("yyds_pip_audit.audit")
    with caplog.at_level(logging.WARNING, logger="yyds_pip_audit.audit"):
        dummy_handler = logging.NullHandler()
        audit_logger.addHandler(dummy_handler)
        try:
            assert parse_requirements_file(str(empty_toml)) == {}
        finally:
            audit_logger.removeHandler(dummy_handler)
    assert any(
        "No dependency declarations found" in rec.message for rec in caplog.records
    )
