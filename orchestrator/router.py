"""Router gate — the Tier-A "Router" pattern (agentic-roadmap-v2.md, item D1). ZERO LLM calls.

Before the ReAct loop runs we decide WHICH tools Gemini should even see this turn:

  • chitchat — "hi", "thanks", "what can you do?" → expose NO tools at all. The loop returns on
    the model's first response (it has nothing to call), so a greeting costs 1 LLM call instead
    of the 2+ a tool round-trip needs. Directly protects the tiny free-tier quota.
  • focused  — an unambiguous single-intent question ("P/E of TCS?", "news on INFY") → expose only
    the tools planner.py already picked for that question type. Fewer declarations = smaller
    prompt and far fewer wrong-tool calls.
  • full     — anything ambiguous or compound → expose the whole ACTIVE registry (today's behaviour).

Two deliberate conservatisms, because a wrong prune is worse than no prune:
  1. chitchat needs a POSITIVE greeting/meta match — never merely question_type == "other".
     "should I buy?" is vague but real, and must keep its tools so the system prompt's
     ask-one-clarifying-question behaviour still works.
  2. only PRUNE_TYPES are narrowed. 'outlook'/'analysis'/'compare'/'debate'/'other' keep every
     tool, so the model can always reach for data the heuristic didn't anticipate.

The chosen mode is recorded on the trace (interaction_log.route), so the Tier-B eval harness can
MEASURE whether pruning ever cost us an answer instead of us guessing.

Reuses planner._PLANS (the question_type → ordered-tools map) rather than inventing a second one.
Best-effort throughout: any hiccup degrades to "full" (the safe, current behaviour).
"""

from __future__ import annotations

import re

from . import intent

# Greetings, thanks, and meta questions about the assistant itself. Anchored at the start (with
# optional pleasantries) so "hi" matches but "Hitachi's P/E?" does not.
_CHITCHAT_RE = re.compile(
    r"^\W*(?:"
    r"h(?:i+|ey+|ello+)|good\s+(?:morning|afternoon|evening)|namaste|greetings"
    r"|thanks?(?:\s+you)?|thank\s+you|thx|ty|cheers|ok(?:ay)?|cool|nice|great"
    r"|bye|goodbye|see\s+you"
    r"|who\s+are\s+you|what\s+are\s+you|what\s+can\s+you\s+do|what\s+do\s+you\s+do"
    r"|how\s+do\s+you\s+work|help|who\s+made\s+you|are\s+you\s+(?:an?\s+)?(?:ai|bot|human)"
    r")\b",
    re.IGNORECASE,
)

# Question types whose planner plan is trustworthy enough to expose ALONE. Kept deliberately
# small — these are the unambiguous, single-intent asks. Everything else keeps all tools.
PRUNE_TYPES = frozenset({"price", "news", "valuation", "discovery"})

# A full-registry route: `tools=None` means "expose ACTIVE_DECLARATIONS unchanged".
_FULL = {"mode": "full", "tools": None, "why": "ambiguous or compound — expose every tool"}


def _is_chitchat(user_input: str) -> bool:
    """True for greetings/thanks/meta with no ticker-ish token in sight."""
    text = (user_input or "").strip()
    if not text or not _CHITCHAT_RE.match(text):
        return False
    # "Hi, what's RELIANCE at?" starts like a greeting but names a stock — not chitchat.
    return not intent._symbols(text)


def route(user_input: str, the_plan: dict | None = None) -> dict:
    """Decide which tools to expose this turn. Never raises.

    Returns {"mode", "tools", "why"} where `tools` is:
        frozenset()      → expose NO tools  (chitchat: the loop answers in one call)
        frozenset({...}) → expose only these tool names (focused)
        None             → expose the full ACTIVE registry (full)
    """
    try:
        # BEFORE the chitchat check, and that ordering is the entire point (master-plan-v6 §1).
        # _CHITCHAT_RE already matches "how do you work" and "what can you do", so a question about
        # our own accuracy was being answered with ZERO tools exposed — i.e. from the language
        # model's priors. That is the same failure CLAUDE.md records for a guessed ticker and an
        # invented scope limit: a confident answer with nothing behind it, about the one subject
        # where being wrong is least forgivable. Route it to the tool that holds the real numbers.
        if intent.is_methodology_question(user_input):
            return {"mode": "methodology", "tools": frozenset({"get_methodology"}),
                    "why": "about this system's own reliability — only get_methodology is needed"}

        if _is_chitchat(user_input):
            return {"mode": "chitchat", "tools": frozenset(),
                    "why": "greeting/meta — no market data needed"}

        the_plan = the_plan or {}
        qtype = the_plan.get("question_type")
        if qtype in PRUNE_TYPES:
            tools = frozenset(s["tool"] for s in the_plan.get("steps", []) if s.get("tool"))
            if tools:
                return {"mode": "focused", "tools": tools,
                        "why": f"single-intent '{qtype}' — only the tools it needs"}
        return dict(_FULL)
    except Exception:
        return dict(_FULL)
