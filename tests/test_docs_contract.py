"""Exercise the operator links against the installed CLI's help parser."""

import tomllib
from pathlib import Path

import pytest

from opencdr_deploy import cli, mcp_runtime

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("command", "path"),
    [
        ("", ""),
        ("install", "reference/compatibility/"),
        ("install core", "start/one-account/"),
        ("install fleet", "start/multiple-accounts/"),
        ("install connect", "fleet/connect/"),
        ("install mcp", "integrate/mcp/"),
        ("mcp", "integrate/mcp/"),
    ],
)
def test_public_guide_in_help_and_readme(command, path, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args([*command.split(), "--help"])
    assert exit_info.value.code == 0
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    url = project["urls"]["Documentation"] + path
    assert url in capsys.readouterr().out
    for filename in ("README.md", project["readme"]):
        assert url in (ROOT / filename).read_text(encoding="utf-8")


def test_mcp_requirement_in_setup_guides():
    for name in ("README.md", "docs/mcp.md"):
        assert mcp_runtime.PACKAGE in (ROOT / name).read_text(encoding="utf-8")
