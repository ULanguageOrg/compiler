"""ai/base.py — Base LLM adapter for the u keyword.

Every provider (Anthropic, OpenAI, local) implements this interface.
The compiler calls generate() with structured context; the adapter
handles the API differences.
"""
from dataclasses import dataclass, field
from typing import List, Optional, Dict


@dataclass
class GenerationRequest:
    """What the compiler sends to the LLM."""
    function_name: str
    signature: str          # full signature line
    udoc_comment: str       # /// comments (prescriptive intent)
    modifiers: List[str]    # ['-M', '-E', '+R', '! Error', ...]
    param_types: List[Dict] # [{name, type, mods}]
    return_type: str
    error_types: List[str]
    callee_summaries: List[Dict]  # [{name, synopsis, preconditions}]
    call_sites: List[str]   # how callers use this function
    sibling_examples: List[str]  # human-written functions as style examples
    constraints: List[str]  # inferred constraints from UDoc


@dataclass
class GenerationResult:
    """What the LLM returns."""
    body: str               # the generated function body (U source)
    confidence: float       # 0.0-1.0 self-reported confidence
    tokens_used: int        # total tokens (prompt + completion)
    model: str              # which model was used
    attempts: int           # how many attempts before success
    errors: List[str]       # compilation errors from failed attempts


class LLMAdapter:
    """Base class for LLM adapters. Subclass for each provider."""

    def __init__(self, config: Dict = None):
        self.config: dict = config or {}
        self.max_retries: int = self.config.get('max_retries', 3)
        self.model: str = self.config.get('model', '')

    def generate(self, request: GenerationRequest) -> GenerationResult:
        raise NotImplementedError

    def build_prompt(self, request: GenerationRequest) -> str:
        """Build the prompt from structured context.

        Organized for KV cache efficiency:
        1. System rules (stable across all functions)
        2. Callee summaries (stable across regens of this function)
        3. This function's signature and constraints (changes on contract change)
        4. Call sites and examples (most volatile)
        """
        parts = []

        # Layer 1: System rules (cacheable)
        parts.append(SYSTEM_PROMPT)

        # Layer 2: Callee summaries (cacheable per module)
        if request.callee_summaries:
            parts.append('\n## Functions you can call:\n')
            for cs in request.callee_summaries:
                parts.append(f'- {cs.get("name", "?")}: {cs.get("synopsis", "")}')
                if cs.get('preconditions'):
                    parts.append(f'  preconditions: {cs["preconditions"]}')

        # Layer 3: This function's contract
        parts.append(f'\n## Generate the body for:\n')
        parts.append(f'```u\n{request.signature}\n```\n')

        if request.udoc_comment:
            parts.append(f'Intent:\n{request.udoc_comment}\n')

        if request.constraints:
            parts.append('Constraints:\n' + '\n'.join(f'- {c}' for c in request.constraints))

        if request.error_types:
            parts.append(f'\nMust handle errors: {", ".join(request.error_types)}')

        # Layer 4: Call sites and examples (volatile)
        if request.call_sites:
            parts.append('\n## How callers use this function:\n')
            for cs in request.call_sites:
                parts.append(f'```u\n{cs}\n```')

        if request.sibling_examples:
            parts.append('\n## Style examples (human-written functions in same module):\n')
            for ex in request.sibling_examples[:3]:
                parts.append(f'```u\n{ex}\n```')

        parts.append(GENERATION_INSTRUCTION)

        return '\n'.join(parts)

    def parse_response(self, text: str) -> str:
        """Extract U function body from LLM response."""
        # Try to find code between ```u and ```
        import re
        m = re.search(r'```u\s*\n(.*?)```', text, re.DOTALL)
        if m:
            return m.group(1).strip()

        # Try ``` without language
        m = re.search(r'```\s*\n(.*?)```', text, re.DOTALL)
        if m:
            return m.group(1).strip()

        # Assume the whole response is the body (for structured output)
        lines = text.strip().split('\n')
        # Strip any leading/trailing prose
        body_lines = []
        in_body = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('f ') or stripped.startswith('u f '):
                continue  # skip the signature if echoed
            if stripped.startswith('\t') or stripped.startswith('r =>') or stripped.startswith('x '):
                in_body = True
            if in_body or stripped == '':
                body_lines.append(line)

        return '\n'.join(body_lines).strip() if body_lines else text.strip()


def _load_primer():
    """Load the U LLM primer from the package."""
    import os
    primer_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'U-LLM-PRIMER.md')
    if os.path.exists(primer_path):
        with open(primer_path, encoding='utf-8') as f:
            return f.read()
    # Fallback: inline essentials
    return """U language: tab-indented, no braces/semicolons.
Keywords: a(async) c(copy) d(data) e(event) f(function) o(import) r(return) t(this) u(AI) w(infinity) x(throw) z(compiletime).
Types: I(int) N(float) S(string) L(bool) B(byte) D(date) Q(rational).
Modifiers: -M(readonly) -E(pure) -D(deterministic) +R(heap) +N(nullable).
Return: r => expr. Throw: x ErrorType(). Guard: cond ? action.
MVCC: obj << { field: value }. Iterate: .on() .map() .filter() .reduce().
Identifiers must be ≥2 chars. Last line of void function: none."""


SYSTEM_PROMPT = _load_primer()

GENERATION_INSTRUCTION = """

## Your task:
Generate ONLY the function body. Each line must start with a tab.
Do NOT include the function signature — just the body.
Do NOT include any explanation or comments.
Output raw U code only."""
