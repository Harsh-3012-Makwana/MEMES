"""Versioned prompt loader, variable validator, and XML data-delimiter escaper."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_DELIMITER_TAG_RE = re.compile(
    r"(</?(?:untrusted_input|untrusted_claim|stored_memory_data|system|assistant)>)",
    re.I,
)


@dataclass(frozen=True)
class PromptTemplate:
    """Parsed versioned prompt template loaded from `prompts/*.md`."""

    name: str
    prompt_version: str
    system_instruction: str
    user_template: str
    required_variables: tuple[str, ...]

    def render(self, **variables: object) -> tuple[str, str]:
        """Render system instruction and user prompt after validating all placeholders."""
        missing = [var for var in self.required_variables if var not in variables]
        if missing:
            raise ValueError(
                f"Prompt '{self.prompt_version}' missing required template variable(s): {missing}"
            )
        rendered_user = self.user_template
        for key in self.required_variables:
            rendered_user = rendered_user.replace(f"{{{key}}}", str(variables[key]))
        return self.system_instruction, rendered_user


def escape_xml_delimiters(text: str) -> str:
    """Neutralize XML data-tag breakout attempts inside untrusted text."""
    escaped = _DELIMITER_TAG_RE.sub(
        lambda m: m.group(1).replace("<", "&lt;").replace(">", "&gt;"),
        text,
    )
    return escaped


def _parse_prompt_markdown(name: str, raw: str) -> PromptTemplate:
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"Prompt '{name}' must begin with YAML-style '---' header.")

    version: str | None = None
    body_start_idx = 0
    for idx in range(1, len(lines)):
        line = lines[idx].strip()
        if line == "---":
            body_start_idx = idx + 1
            break
        if line.startswith("prompt_version:"):
            version = line.split(":", 1)[1].strip()

    if not version:
        raise ValueError(f"Prompt '{name}' missing 'prompt_version:' header.")

    body = "\n".join(lines[body_start_idx:])
    sys_marker = "## System Instruction"
    usr_marker = "## User Template"
    if sys_marker not in body or usr_marker not in body:
        raise ValueError(
            f"Prompt '{name}' must contain both '{sys_marker}' and '{usr_marker}' sections."
        )

    after_sys = body.split(sys_marker, 1)[1]
    system_text, user_text = after_sys.split(usr_marker, 1)
    system_instruction = system_text.strip()
    user_template = user_text.strip()
    required_vars = tuple(dict.fromkeys(_PLACEHOLDER_RE.findall(user_template)))
    return PromptTemplate(
        name=name,
        prompt_version=version,
        system_instruction=system_instruction,
        user_template=user_template,
        required_variables=required_vars,
    )


@lru_cache(maxsize=16)
def load_prompt(name: str, prompts_dir: Path | None = None) -> PromptTemplate:
    """Load and validate a versioned prompt file from `prompts/<name>.md`."""
    base_dir = prompts_dir or _PROMPTS_DIR
    path = base_dir / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt template not found: {path}")
    return _parse_prompt_markdown(name, path.read_text(encoding="utf-8"))
