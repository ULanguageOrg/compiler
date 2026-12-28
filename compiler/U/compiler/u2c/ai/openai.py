"""ai/openai.py — OpenAI adapter for the u keyword."""
import json
import os
import urllib.request
import urllib.error
from .base import LLMAdapter, GenerationRequest, GenerationResult


class OpenAIAdapter(LLMAdapter):

    def __init__(self, config: dict = None):
        super().__init__(config)
        self.api_key: str = (config or {}).get('api_key') or os.environ.get('OPENAI_API_KEY', '')
        self.model: str = (config or {}).get('model', 'gpt-4o')
        self.base_url: str = (config or {}).get('base_url', 'https://api.openai.com')

    def generate(self, request: GenerationRequest) -> GenerationResult:
        if not self.api_key:
            raise RuntimeError('OPENAI_API_KEY not set')

        prompt = self.build_prompt(request)
        errors = []

        for attempt in range(1, self.max_retries + 1):
            try:
                text, tokens, model = self._call_api(prompt, errors)
                body = self.parse_response(text)
                if not body.strip():
                    errors.append(f'Attempt {attempt}: empty response')
                    continue
                return GenerationResult(body=body, confidence=0.8, tokens_used=tokens,
                                       model=model, attempts=attempt, errors=errors)
            except Exception as e:
                errors.append(f'Attempt {attempt}: {str(e)}')

        return GenerationResult(body='\t... // generation failed', confidence=0.0,
                               tokens_used=0, model=self.model,
                               attempts=self.max_retries, errors=errors)

    def _call_api(self, prompt: str, previous_errors: list=None):
        messages = [
            {'role': 'system', 'content': 'You are the U language compiler. Output ONLY valid U function bodies. No prose.'},
            {'role': 'user', 'content': prompt}
        ]
        if previous_errors:
            messages.append({'role': 'assistant', 'content': 'I\'ll fix the errors.'})
            messages.append({'role': 'user', 'content': 'Errors:\n' + '\n'.join(previous_errors[-2:]) + '\nFix and output ONLY the body.'})

        body = {'model': self.model, 'max_tokens': 4096, 'temperature': 0.3, 'messages': messages}
        data = json.dumps(body).encode('utf-8')
        req = urllib.request.Request(f'{self.base_url}/v1/chat/completions', data=data,
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {self.api_key}'},
            method='POST')

        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read().decode('utf-8'))

        text = result['choices'][0]['message']['content']
        tokens = result.get('usage', {}).get('total_tokens', 0)
        return text, tokens, result.get('model', self.model)
