"""Hides secrets in log lines before they leave an adapter."""

import re

HIDDEN = "***"
EXCERPT_CHARS = 160

# A quote may be escaped, as in JSON or logfmt inside a log line; a value cut off before its closing quote is hidden to the end.
_VALUE = r"""(?:"(?:[^"\\]|\\.)*(?:"|$)|'[^']*(?:'|$)|\\+["'].*?(?:\\["']|$)|[^\s,;&"'\\}]+)"""
_NAME = r"(?:(?<![a-z])pass(?![a-z])|password|passwd|passphrase|pwd|secret|token|credential|api[_-]?key|access[_-]?key|private[_-]?key)[\w.-]{0,40}"
# shortcut: known shapes only. A secret with no name next to it and no known prefix is not recognised.
_SECRETS = [
    (re.compile(r"""://[^\s/"']*@"""), f"://{HIDDEN}@"),
    (re.compile(r"""://[^\s/"':@]{0,100}:[^\s"'@]{0,200}@"""), f"://{HIDDEN}@"),  # a password with a slash in it
    (re.compile(r"""(\bcookie\\*["']?\s*[:=]\s*\\*["']?)[^"'\\\r\n]+""", re.IGNORECASE), rf"\1{HIDDEN}"),
    (re.compile(r"""(authorization\\*["']?\s*[:=]\s*\\*["']?)[^"'\\\r\n]+""", re.IGNORECASE), rf"\1{HIDDEN}"),
    (re.compile(r"\b(bearer)\s+[\w.~+/=-]+", re.IGNORECASE), rf"\1 {HIDDEN}"),
    (re.compile(rf"""({_NAME}\\*["']?\s*[:=]\s*){_VALUE}""", re.IGNORECASE | re.DOTALL), rf"\1{HIDDEN}"),
    (re.compile(rf"(--?{_NAME}\s+){_VALUE}", re.IGNORECASE | re.DOTALL), rf"\1{HIDDEN}"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), HIDDEN),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_|sk[-_]|xox[abeprs]-|glpat-)\w[\w-]{15,}"), HIDDEN),
    # a JSON web token, with what is joined to its front: a search from every "eyJ" would take too long on a hostile line
    (re.compile(r"(?<![\w-])(?=[\w-]*\beyJ[\w-])[\w-]++\.[\w-]++\.[\w-]*"), HIDDEN),
]


def mask(text: str) -> str:
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def excerpt(text: str) -> str:
    """One short masked line for people. Masked before it is cut, or half a secret would no longer be recognised."""
    line = " ".join(mask(text).split())
    return line if len(line) <= EXCERPT_CHARS else line[:EXCERPT_CHARS - 1] + "…"
