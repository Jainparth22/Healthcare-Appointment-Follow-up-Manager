"""Google Gemini provider. Uses the `google-genai` SDK with structured output
(`response_schema`) for BOTH calls, plus a system instruction."""
from __future__ import annotations

from ...config import settings
from ...schemas import PostVisitDraft, PreVisitSummary


class GeminiProvider:
    name = "gemini"

    def __init__(self) -> None:
        self.model = settings.GEMINI_MODEL
        self._client = None

    def available(self) -> bool:
        return bool(settings.GEMINI_API_KEY)

    def _client_or_raise(self):
        if self._client is None:
            from google import genai

            from google.genai import types

            self._client = genai.Client(
                api_key=settings.GEMINI_API_KEY,
                http_options=types.HttpOptions(timeout=int(settings.LLM_TIMEOUT_SECONDS * 1000)),
            )
        return self._client

    def _structured(self, prompt: str, system: str, schema):
        from google.genai import types

        resp = self._client_or_raise().models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.2,
                max_output_tokens=1024,
            ),
        )
        try:
            return schema.model_validate_json(resp.text)
        except Exception:
            parsed = getattr(resp, "parsed", None)
            if isinstance(parsed, schema):
                return parsed
            if parsed is not None:
                return schema.model_validate(parsed)
            raise

    def complete_text(self, prompt: str, system: str) -> str:
        from google.genai import types

        resp = self._client_or_raise().models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(system_instruction=system, temperature=0.2, max_output_tokens=800),
        )
        text = (resp.text or "").strip()
        if not text:
            raise RuntimeError("Empty response from Gemini")
        return text

    def previsit(self, prompt: str, system: str) -> PreVisitSummary:
        return self._structured(prompt, system, PreVisitSummary)

    def postvisit(self, prompt: str, system: str) -> PostVisitDraft:
        return self._structured(prompt, system, PostVisitDraft)
