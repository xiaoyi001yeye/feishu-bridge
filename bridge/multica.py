"""Multica issue creation via the official CLI.

The bridge deliberately shells out to ``multica issue create`` instead of
re-implementing the platform API: the CLI is the documented contract, it
honours the credential already present in the service account's
environment, and the issue description is passed through a private temp
file so it never shows up in a process listing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Mapping, Sequence

logger = logging.getLogger(__name__)

_SECRET_PATTERN = re.compile(r"(t_[A-Za-z0-9_\-]{8,}|[A-Za-z0-9]{24,})")


class MulticaError(RuntimeError):
    """The CLI refused the request or produced unusable output."""


@dataclass(frozen=True)
class CreatedIssue:
    id: str
    identifier: str
    url: str = ""


@dataclass(frozen=True)
class IssueStatus:
    id: str
    identifier: str
    status: str
    url: str = ""


def _sanitize(text: str, limit: int = 300) -> str:
    cleaned = _SECRET_PATTERN.sub("<redacted>", text.strip())
    return cleaned[:limit]


# The CLI child gets a minimal environment. Inheriting the bridge's whole
# environment would hand the Feishu app secret and the notify bearer token to
# every CLI invocation, where a crash report or a `--debug` flag could leak
# them. The Multica credential travels only through MULTICA_* variables.
_ENV_PASSTHROUGH = frozenset({"PATH", "HOME", "LANG", "TZ"})


def _child_env(env: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in env.items()
        if name in _ENV_PASSTHROUGH or name.startswith("MULTICA_")
    }


class MulticaCliClient:
    def __init__(
        self,
        cli_path: str = "multica",
        timeout: float = 60.0,
        url_template: str = "",
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._cli_path = cli_path
        self._timeout = timeout
        self._url_template = url_template
        self._env = _child_env(os.environ if env is None else env)

    def create_issue(
        self,
        title: str,
        description: str,
        assignee: str | None = None,
        priority: str | None = None,
        parent: str | None = None,
    ) -> CreatedIssue:
        argv: list[str] = [self._cli_path, "issue", "create", "--title", title]
        if assignee:
            argv += ["--assignee", assignee]
        if priority:
            argv += ["--priority", priority]
        if parent:
            argv += ["--parent", parent]
        argv += ["--output", "json"]

        with tempfile.TemporaryDirectory(prefix="feishu-bridge-") as workdir:
            description_path = os.path.join(workdir, "description.md")
            with open(description_path, "w", encoding="utf-8") as handle:
                handle.write(description)
            argv += ["--description-file", description_path]
            stdout = self._run(argv, cwd=workdir)

        return self._parse_issue(stdout, title)

    def get_issue(self, issue_id: str) -> IssueStatus:
        """Read one issue's status via ``multica issue get``."""
        argv = [self._cli_path, "issue", "get", issue_id, "--output", "json"]
        with tempfile.TemporaryDirectory(prefix="feishu-bridge-") as workdir:
            stdout = self._run(argv, cwd=workdir, action="multica issue get")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise MulticaError("multica issue get did not return JSON; check --output json support") from exc
        if not isinstance(payload, dict):
            raise MulticaError("multica issue get returned an unexpected body")
        issue_id_value = payload.get("id") if isinstance(payload.get("id"), str) else issue_id
        identifier = payload.get("identifier") if isinstance(payload.get("identifier"), str) else ""
        status = payload.get("status") if isinstance(payload.get("status"), str) else ""
        url = payload.get("url") if isinstance(payload.get("url"), str) else ""
        if not url and self._url_template and identifier:
            url = self._url_template.format(id=issue_id_value, identifier=identifier)
        return IssueStatus(id=issue_id_value, identifier=identifier, status=status, url=url)

    def _run(self, argv: Sequence[str], cwd: str, action: str = "multica issue create") -> str:
        try:
            completed = subprocess.run(
                list(argv),
                cwd=cwd,
                env=self._env,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise MulticaError(f"multica CLI not found ({self._cli_path}); set MULTICA_CLI_PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise MulticaError(f"{action} timed out") from exc

        if completed.returncode != 0:
            detail = _sanitize(completed.stderr) or _sanitize(completed.stdout) or "no output"
            raise MulticaError(f"{action} failed (exit {completed.returncode}): {detail}")
        if not completed.stdout.strip():
            raise MulticaError(f"{action} returned no output")
        return completed.stdout

    def _parse_issue(self, stdout: str, title: str) -> CreatedIssue:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise MulticaError("multica issue create did not return JSON; check --output json support") from exc
        candidates = [payload]
        if isinstance(payload, dict) and isinstance(payload.get("issue"), dict):
            candidates.insert(0, payload["issue"])
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            issue_id = candidate.get("id")
            identifier = candidate.get("identifier") or candidate.get("key")
            if isinstance(issue_id, str) and issue_id and isinstance(identifier, str) and identifier:
                url = candidate.get("url") if isinstance(candidate.get("url"), str) else ""
                if not url and self._url_template:
                    url = self._url_template.format(id=issue_id, identifier=identifier)
                return CreatedIssue(id=issue_id, identifier=identifier, url=url)
        raise MulticaError(f"multica issue create output lacks id/identifier (title={title[:40]!r})")
