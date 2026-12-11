"""AgentsAnd's Python client. Agent sessions never need the launcher's credentials."""

import re
from importlib import metadata

CLI_VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,31}")


def cli_version() -> str | None:
    """Installed release number of agentsand-cli, validated for ID's wire rule."""
    try:
        raw = metadata.version("agentsand-cli")
    except metadata.PackageNotFoundError:
        return None
    return raw if isinstance(raw, str) and CLI_VERSION.fullmatch(raw) else None
