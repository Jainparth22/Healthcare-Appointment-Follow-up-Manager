"""Optional Anthropic (Claude) provider — set LLM_PROVIDER=anthropic to use.

Both calls use structured outputs via ``messages.parse`` plus a system prompt.
"""
from __future__ import annotations

from ...config import settings
from ...schemas import PostVisitDraft, PreVisitSummary


class AnthropicProvider:
    name = "anthropic"

    def __init__(self) -> None:
        self.model = settings.ANTHROPIC_MODEL
        self._client = None

    def available(self) -> bool:
        return bool(settings.ANTHROPIC_API_KEY)

    def _client_or_raise(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=settings.LLM_TIMEOUT_SECONDS)
        return self._client

    def _parse(self, prompt: str, system: str, schema):
        resp = self._client_or_raise().messages.parse(
            model=self.model,
            max_tokens=1024,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_format=schema,
        )
        return resp.parsed_output

    def complete_text(self, prompt: str, system: str) -> str:
        resp = self._client_or_raise().messages.create(
            model=self.model, max_tokens=800, system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()
        if not text:
            raise RuntimeError("Empty response from Anthropic")
        return text

    def previsit(self, prompt: str, system: str) -> PreVisitSummary:
        return self._parse(prompt, system, PreVisitSummary)

    def postvisit(self, prompt: str, system: str) -> PostVisitDraft:
        return self._parse(prompt, system, PostVisitDraft)
