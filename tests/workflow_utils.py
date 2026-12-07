"""Extract every `run:` script of a GitHub Actions workflow, block scalars included."""

import re

import yaml

RUN_KEY = re.compile(r"^(?P<indent>\s*)(?:-\s+)?run:\s*(?P<value>.*)$")


def unquote(value: str) -> str:
    """Inline quoted scalars (`'...'` or `"..."`) as YAML loads them; plain values unchanged."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return yaml.safe_load(value)
    return value


def run_scripts(text: str) -> list[str]:
    """One string per `run:` step: inline values and multi-line `|` / `>` blocks alike."""
    lines = text.splitlines()
    scripts = []
    index = 0
    while index < len(lines):
        match = RUN_KEY.match(lines[index])
        index += 1
        if not match:
            continue
        value = match.group("value").strip()
        if not value or value[0] not in "|>":
            scripts.append(unquote(value))
            continue
        key_indent = len(match.group("indent")) + (
            2 if lines[index - 1].lstrip().startswith("-") else 0
        )
        body = []
        while index < len(lines):
            line = lines[index]
            if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
                break
            body.append(line)
            index += 1
        scripts.append("\n".join(body))
    return scripts
