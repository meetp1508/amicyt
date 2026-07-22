"""Code-based reflection / number-audit — the Phase-0 "Reflection" pattern, ZERO LLM calls.

After the tool loop drafts an answer, we check its numbers against what the tools actually
returned. Two levels, deliberately asymmetric (see agentic-roadmap.md):

  • SOFT (observability): every number asserted in the answer that traces neither to a tool
    output nor to the user's own words is recorded in an audit dict (logged to interaction_log,
    never shown). Pure code can't verify model-DERIVED figures (P&L %, ₹ amounts, MA distances),
    so we log — we do NOT rewrite — to avoid damaging correct answers with false positives.

  • HARD (enforced): the one thing the model must NEVER do — express the forward-looking
    forecast as a percentage/probability (hard rule #1: bands only). That pattern is precise to
    detect, so if it slips through we surgically neutralise just the offending token.

This is best-effort throughout: any parsing hiccup degrades to "nothing flagged", never a crash.
"""

from __future__ import annotations

import re
from typing import Any

# A number in prose: optional ₹/$, digits with optional thousands separators + decimals,
# optional trailing %. Captures e.g. "₹2,934.50", "9.8%", "1,20,000" (Indian grouping too).
_NUM_RE = re.compile(r"[₹$]?\s?\d[\d,]*(?:\.\d+)?\s?%?")

# Technical tokens whose embedded integers are labels, not claims — strip before auditing so
# "50-day", "200-DMA", "RSI(14)", "52-week", "MACD(12,26,9)" don't show up as "unsourced".
_LABEL_RE = re.compile(
    r"\b\d{1,3}\s?-?\s?(?:day|dma|week|wk|month|yr|year)s?\b"
    r"|\bRSI\s*\(?\s*\d+\s*\)?"
    r"|\bMACD\s*\([^)]*\)"
    r"|\(\s*\d+(?:\s*,\s*\d+)*\s*\)",
    re.IGNORECASE,
)

# The banned pattern: a quantified likelihood sitting next to forecast-probability language, in
# either order ("70% chance", "probability of ~65%"). Strong nouns only (chance/probability/odds/
# likelihood/confidence) so legitimate %s — ROE, growth, yield, P&L, distance-from-high — pass.
#
# The QUANTITY is deliberately broader than the `%` glyph. Hard rule #1 (bands, never a forecast
# percentage) is the one rule this module *enforces* rather than merely logs, and matching only on
# `%` let three natural phrasings walk straight through it:
#     "There's a 68 percent chance of upside."      (spelled out)
#     "I'd put it at 70-30 in favour of a rise."    (odds pair)
#     "The odds of an increase are roughly 3 in 4." (N in M)
#
# The CONTEXT term is what keeps this precise. The quantity alone can't be banned — "P/E 22-26",
# "ROE 9.8%" and "down 12% from its high" are exactly the real, checkable numbers the product
# exists to publish (hard rule #2). So a quantity only offends when it sits next to language that
# turns it into a claim about the FUTURE: a probability noun, or an "in favour of" / "leaning"
# phrasing that means the same thing without one.
_PROB_WORDS = (r"chance|probabilit(?:y|ies)|likelihood|odds|confiden(?:ce|t)"
               r"|in\s+favou?r\s+of|lean(?:ing|s)?\s+(?:towards?|to)")
_QUANTITY = (
    r"\d{1,3}(?:\.\d+)?\s?(?:%|percent(?:age)?\b)"    # 65% / 68 percent
    r"|\d{1,3}\s?[-–:]\s?\d{1,3}\b"                   # 70-30, 3:1
    r"|\d{1,3}\s+in\s+\d{1,3}\b"                      # 3 in 4
    r"|\d(?:\.\d+)?\s+out\s+of\s+\d"                  # 3 out of 4
)
_FORECAST_PCT_RE = re.compile(
    rf"(?:(?:{_QUANTITY})[^.\n]{{0,40}}?(?:{_PROB_WORDS}))"
    rf"|(?:(?:{_PROB_WORDS})[^.\n]{{0,40}}?(?:{_QUANTITY}))",
    re.IGNORECASE,
)

# The offending SENTENCE is replaced wholesale with this one. Anything narrower cannot be made
# grammatical: the banned span is "70% chance", so splicing over it yields "There is an internal
# estimate (see the band) chance the stock rises." — and swapping the clause yields "There is the
# band above the stock rises." A sentence is the smallest unit that can be replaced and still read
# like English. Sentences that DON'T offend are left completely untouched, so the real numbers
# around it (hard rule #2) survive.
_BAND_SENTENCE = ("The directional view is the qualitative band stated above — this system does "
                  "not publish a forecast percentage.")

# Sentence boundary: a .!? followed by whitespace. Decimals are safe ("22.4" has no space after
# the dot) and so are ₹ amounts.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])(\s+)")

_MATCH_TOL = 0.01   # relative tolerance when matching an answer number to a source number


def _to_float(token: str) -> float | None:
    """Parse a prose number token ('₹2,934.50', '9.8%') to a float, or None."""
    cleaned = token.replace("₹", "").replace("$", "").replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except (ValueError, TypeError):
        return None


def collect_source_numbers(*sources: Any) -> set[float]:
    """Recursively gather every numeric value from tool results / user text into a float set.

    `sources` may be tool-result dicts/lists (numbers pulled from any nesting) and plain
    strings (user input / history — numbers extracted via the same prose regex).
    """
    out: set[float] = set()

    def walk(obj: Any) -> None:
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            out.add(float(obj))
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                walk(v)
        elif isinstance(obj, str):
            for m in _NUM_RE.findall(obj):
                f = _to_float(m)
                if f is not None:
                    out.add(f)

    for src in sources:
        walk(src)
    return out


def _is_sourced(value: float, sources: set[float]) -> bool:
    """True if `value` matches a source number by rounding or small relative tolerance."""
    tol = max(0.5, abs(value) * _MATCH_TOL)
    for s in sources:
        if abs(value - s) <= tol or round(value) == round(s):
            return True
    return False


def detect_forecast_percent(answer: str) -> re.Match | None:
    """Return the match if the answer expresses a forecast as a %/probability (the banned case)."""
    return _FORECAST_PCT_RE.search(answer or "")


def audit_answer(answer: str, source_numbers: set[float]) -> dict:
    """Diagnose the draft: which asserted numbers are unsourced, and is a forecast-% present.

    Returns {"unsourced": [str], "unsourced_count": int, "forecast_percent": bool,
             "blocked": bool}. `blocked` is set later by enforce().
    """
    text = _LABEL_RE.sub(" ", answer or "")
    unsourced: list[str] = []
    seen: set[float] = set()
    for token in _NUM_RE.findall(text):
        f = _to_float(token)
        if f is None or f in seen:
            continue
        seen.add(f)
        if not _is_sourced(f, source_numbers):
            unsourced.append(token.strip().strip(","))
    return {
        "unsourced": unsourced,
        "unsourced_count": len(unsourced),
        "forecast_percent": bool(detect_forecast_percent(answer)),
        "blocked": False,
    }


def enforce(answer: str, audit: dict) -> str:
    """Apply the one HARD rule: neutralise a forecast expressed as a quantified likelihood.

    Replaces each offending SENTENCE with `_BAND_SENTENCE` and leaves every other sentence exactly
    as written, so the real, checkable numbers around it survive. Operates line by line so
    markdown structure (bullets, headings) is preserved. Sets audit['blocked'] when it acts.
    """
    if not audit.get("forecast_percent"):
        return answer

    out_lines: list[str] = []
    for line in (answer or "").split("\n"):
        if not detect_forecast_percent(line):
            out_lines.append(line)
            continue
        # Keep any leading markdown marker ("- ", "> ", "**View:** ") so the shape survives.
        prefix = re.match(r"^\s*(?:[-*>]\s+|\d+\.\s+)?(?:\*\*[^*]+\*\*:?\s*)?", line).group(0)
        body = line[len(prefix):]
        parts = _SENTENCE_SPLIT.split(body)
        rebuilt = "".join(
            _BAND_SENTENCE if (i % 2 == 0 and detect_forecast_percent(p)) else p
            for i, p in enumerate(parts))
        out_lines.append(prefix + rebuilt)

    fixed = "\n".join(out_lines)
    audit["blocked"] = fixed != answer
    return fixed


def review(answer: str, tool_results: list, user_input: str = "",
           history: list[dict] | None = None) -> tuple[str, dict]:
    """One-shot: audit the answer against tool results + user text, enforce the hard rule.

    Returns (possibly-corrected answer, audit dict). This is the single entry point the
    orchestrator calls before returning a final answer.
    """
    history_text = " ".join((t.get("content") or "") for t in (history or []))
    sources = collect_source_numbers(tool_results, user_input, history_text)
    audit = audit_answer(answer, sources)
    corrected = enforce(answer, audit)
    return corrected, audit
