import ast
from pathlib import Path

from crem_agent.cli import build_parser


ROOT = Path(__file__).parents[1]
SOURCE_ROOT = ROOT / "src" / "crem_agent"


def test_no_hosted_llm_or_http_client_imports():
    forbidden_roots = {
        "openai", "anthropic", "litellm", "langchain", "requests", "httpx", "aiohttp"
    }
    found = []
    for path in SOURCE_ROOT.glob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".", 1)[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".", 1)[0]]
            else:
                continue
            found.extend((path.name, name) for name in names if name in forbidden_roots)
    assert found == []


def test_no_llm_api_credentials_are_read_or_declared():
    credential_names = (
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_API_KEY",
        "OPENAI_TOKEN", "ANTHROPIC_TOKEN",
    )
    production_text = "\n".join(
        path.read_text() for path in [ROOT / "pyproject.toml", *SOURCE_ROOT.glob("*.py")]
    )
    assert not any(name in production_text for name in credential_names)


def test_no_llm_api_dependencies():
    project = (ROOT / "pyproject.toml").read_text().lower()
    assert not any(name in project for name in ("openai", "anthropic", "litellm", "langchain"))


def test_cli_has_no_raw_api_key_or_token_options():
    option_strings = {
        option.lower()
        for action in build_parser()._actions
        for option in action.option_strings
    }
    # Include every subparser action, not only the root parser.
    for action in build_parser()._actions:
        choices = getattr(action, "choices", None)
        if not choices:
            continue
        for subparser in choices.values():
            option_strings.update(
                option.lower() for item in subparser._actions for option in item.option_strings
            )
    # Local inference may read a key from a named file, but secret values must
    # never be accepted directly on the command line. Hosted providers remain
    # subscription-only.
    assert "--local-api-key-file" in option_strings
    assert not any(
        any(marker in option for marker in ("apikey", "api_key", "secret"))
        or option.endswith("-token")
        or option.endswith("-api-key")
        for option in option_strings
    )
