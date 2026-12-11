"""Agent routing for inbound Feishu messages.

First matching keyword wins; otherwise the configured default agent. Rules
come from ``FEISHU_ROUTE_RULES`` (``keyword=Agent,k2=Agent2``) and are
deliberately simple so non-engineers can change them without a deploy.
"""

from __future__ import annotations

from typing import Sequence


def resolve_agent(text: str, rules: Sequence[tuple[str, str]], default_agent: str) -> str:
    haystack = text or ""
    for keyword, agent in rules:
        if keyword and keyword in haystack:
            return agent
    return default_agent
