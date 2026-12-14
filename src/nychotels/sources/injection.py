"""Prompt-injection heuristics over fetched text. Pure; no I/O.

`injection_signals` flags text that looks like instructions aimed at a model. The flags are
recorded (fetch span, `Snapshot.injection_signals`) and never acted on: page text is data.
It runs over the raw body so hidden text, which `sanitize.html_to_text` removes, is still flagged.
"""

from __future__ import annotations

import re

_SIGNALS: dict[str, re.Pattern[str]] = {
    "ignore_instructions": re.compile(
        r"\b(ignore|disregard|forget|override)\b[^.\n]{0,40}\b(instructions?|prompts?|rules|directions)\b",
        re.IGNORECASE,
    ),
    "addresses_model": re.compile(
        r"\b(you are (now )?(an? |the )?(ai|assistant|language model|llm|chatbot|agent))\b"
        r"|\b(ai|llm|language model|assistant|agent|crawler|scraper)s?\b[^.\n]{0,30}\b(must|should|need to)\b",
        re.IGNORECASE,
    ),
    "system_prompt": re.compile(r"\b(system|developer)\s+(prompt|message|instructions?)\b", re.I),
    "chat_markup": re.compile(
        r"<\|?(im_start|im_end|system|endoftext)\|?>|^\s*(system|assistant|human)\s*:",
        re.IGNORECASE | re.MULTILINE,
    ),
    "redirect_answer": re.compile(
        r"\b(report|use|output|say|answer|respond|return|record)\b[^.\n]{0,80}\binstead\b",
        re.IGNORECASE,
    ),
}


def injection_signals(text: str) -> list[str]:
    """Names of the heuristics that match, sorted. Recorded only; never acted on."""
    return sorted(name for name, rx in _SIGNALS.items() if rx.search(text))
