"""ai/anthropic.py — Anthropic (Claude) adapter for the u keyword.

Uses the Messages API with prefix caching for KV efficiency.
Supports structured output for constrained generation.
"""
import json
import os
import urllib.request
import urllib.error
from .base import LLMAdapter, GenerationRequest, GenerationResult


class AnthropicAdapter(LLMAdapter):

    def __init__(self, config: dict = None):
        super().__init__(config)
        self.api_key: str = (config or {}).get('api_key') or os.environ.get('ANTHROPIC_API_KEY', '')
        self.model: str = (config or {}).get('model', 'claude-sonnet-4-6')
        self.base_url: str = (config or {}).get('base_url', 'https://api.anthropic.com')
        self.api_version: str = '2023-06-01'

    def generate(self, request: GenerationRequest) -> GenerationResult:
        if not self.api_key:
            raise RuntimeError('ANTHROPIC_API_KEY not set — u f requires --ai flag and API key')

        prompt = self.build_prompt(request)
        errors = []

        for attempt in range(1, self.max_retries + 1):
            try:
                text, tokens, model = self._call_api(prompt, errors)
                body = self.parse_response(text)

                if not body.strip():
                    errors.append(f'Attempt {attempt}: empty response')
                    continue

                return GenerationResult(
                    body=body,
                    confidence=0.8,  # could parse from response
                    tokens_used=tokens,
                    model=model,
                    attempts=attempt,
                    errors=errors,
                )
            except Exception as e:
                errors.append(f'Attempt {attempt}: {str(e)}')

        # All retries failed
        return GenerationResult(
            body='\t... // generation failed after {self.max_retries} attempts',
            confidence=0.0,
            tokens_used=0,
            model=self.model,
            attempts=self.max_retries,
            errors=errors,
        )

    def _call_api(self, prompt: str, previous_errors: list=None):
        """Call the Anthropic Messages API."""
        messages = [{'role': 'user', 'content': prompt}]

        # If there were previous errors, append them for self-correction
        if previous_errors:
            correction = '\n'.join([
                'Your previous attempt had errors:',
                *[f'- {e}' for e in previous_errors[-2:]],
                'Fix the issues and try again. Generate ONLY the corrected function body.'
            ])
            messages.append({'role': 'assistant', 'content': 'I\'ll fix the errors.'})
            messages.append({'role': 'user', 'content': correction})

        body = {
            'model': self.model,
            'max_tokens': 4096,
            'temperature': 0.3,
            'messages': messages,
            'system': [{
                'type': 'text',
                'text': 'You are the U language compiler code generation backend. Output ONLY valid U function bodies. No prose.',
                'cache_control': {'type': 'ephemeral'}
            }]
        }

        data = json.dumps(body).encode('utf-8')
        req = urllib.request.Request(
            f'{self.base_url}/v1/messages',
            data=data,
            headers={
                'Content-Type': 'application/json',
                'x-api-key': self.api_key,
                'anthropic-version': self.api_version,
            },
            method='POST'
        )

        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                result = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8')
            raise RuntimeError(f'Anthropic API error {e.code}: {body[:300]}')

        # Extract text from content blocks
        text = ''
        for block in result.get('content', []):
            if block.get('type') == 'text':
                text += block.get('text', '')

        usage = result.get('usage', {})
        tokens = usage.get('input_tokens', 0) + usage.get('output_tokens', 0)
        model = result.get('model', self.model)

        return text, tokens, model
