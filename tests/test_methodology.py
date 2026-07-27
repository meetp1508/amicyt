"""master-plan-v6 §1 — the transparency tool. One test per way it could publish a comfortable lie.

The whole value of get_methodology is that its numbers are TRUE. A stale or flattering figure here
is worse than having no page at all: it converts "we don't know how good this is" into "we told you
we were good", and it is the one claim a user cannot check against a tool payload.

So these tests pin the page to the things it describes:
  * the artifact-derived half must match the SHIPPED model.pkl, so a retrain that moves accuracy
    fails the suite instead of silently publishing last month's number;
  * the rejected-input half must match FEATURE_COLUMNS, so a candidate that quietly ships can't
    leave this page still calling it rejected;
  * the numeric band cut-points must stay UNPUBLISHED (hard rule #1);
  * and "how accurate are you?" must actually REACH the tool — which is the part that was broken
    by default, because router._CHITCHAT_RE already matched it and exposed no tools at all.
"""

from __future__ import annotations

import pytest

from orchestrator import intent, methodology, planner, router, tools


# --------------------------------------------------------------------------- shape / safety
def test_the_tool_takes_no_arguments():
    """No arguments means no way for the model to steer what we disclose about ourselves."""
    decl = next(d for d in tools.ACTIVE_DECLARATIONS if d.name == "get_methodology")
    assert not (decl.parameters.properties or {}), "get_methodology must expose no parameters"
    assert not (decl.parameters.required or []), "…and therefore require none"
    assert tools.get_methodology() is not None, "it must be callable with no arguments"


def test_it_is_registered_and_needs_nothing_external():
    """Registered (a declared-but-unregistered tool burns a round-trip — see ACTIVE_REGISTRY)."""
    assert "get_methodology" in tools.ACTIVE_REGISTRY
    assert "get_methodology" not in tools.USER_SCOPED_TOOLS, "it reads no per-user data"


def test_the_payload_is_json_serializable():
    """It crosses the Gemini function-response boundary and the SSE wire; both need plain JSON."""
    import json

    json.dumps(tools.get_methodology())


# --------------------------------------------------------------------------- honesty of the numbers
def test_the_published_model_facts_match_the_shipped_artifact():
    """A retrain must not be able to leave this page quoting the previous model."""
    from prediction_engine.infer import MIN_SESSIONS, _load_model

    artifact = _load_model()
    published = tools.get_methodology()["model"]

    assert published["model_version"] == artifact["version"]
    assert published["feature_count"] == len(artifact["features"])
    assert published["trained_at"] == artifact.get("trained_at")
    assert published["minimum_price_history_sessions"] == MIN_SESSIONS


def test_the_regime_split_matches_the_artifacts_own_metrics():
    """The 'worse than a coin flip in a rising market' claim must come from the model, not prose."""
    from prediction_engine.infer import _load_model

    bull = _load_model()["metrics"]["6m"]["by_regime"]["bull"]
    published = tools.get_methodology()["model"]["six_month_by_regime"]["rising_market"]

    assert published["directional_accuracy_pct"] == pytest.approx(bull["accuracy"] * 100, abs=0.05)
    assert published["actually_went_up_pct"] == pytest.approx(bull["actual_up_rate"] * 100, abs=0.05)
    # The claim the page is actually making: it said up far more often than up happened.
    assert published["model_said_up_pct"] > published["actually_went_up_pct"], \
        "the overconfidence this page reports must be visible in the artifact it reports it from"
    assert published["directional_accuracy_pct"] < 50.0, \
        "the rising-market accuracy is below a coin flip — if that changes, rewrite the page"


def test_every_rejected_input_really_is_out_of_the_model():
    """The page says five candidates were rejected. If one quietly shipped, this must fail.

    The alternative — a page that still calls a shipped feature 'rejected' — would be a documented
    falsehood about the model's own composition, which is the exact failure mode this file exists
    to prevent.
    """
    from prediction_engine import features

    shipped = set(features.FEATURE_COLUMNS)
    for candidate_columns in (features.SECTOR_COLUMNS, features.CANDLE_COLUMNS,
                              features.VIX_COLUMNS, features.VOLUME_COLUMNS):
        assert not shipped & set(candidate_columns), \
            "a candidate the methodology page calls REJECTED is in FEATURE_COLUMNS"

    from prediction_engine import train

    assert not train.REGIME_CALIBRATED_HORIZONS, \
        "per-regime calibration is published as rejected; it must stay unshipped"


def test_the_rejected_list_is_complete_and_reasoned():
    payload = tools.get_methodology()
    rejected = payload["rejected_inputs"]

    assert payload["rejected_inputs_count"] == len(rejected) == 5
    for entry in rejected:
        assert entry["verdict"] == "rejected"
        assert entry["reason"].strip(), f"{entry['candidate']} must say WHY, not just that"
        assert entry["source"].startswith("python -m prediction_engine.train"), \
            "every figure must name the command that reproduces it"


def test_the_shipped_learner_auc_is_not_confused_with_the_baseline_it_beat():
    """6m ships the ensemble, so its published AUC must be the ensemble's, not the XGBoost's.

    model.pkl stores a `wf_auc` computed with the DEFAULT scorer (a single XGBoost) even for the
    horizon that ships an ensemble. Publishing that stored number as 'the shipped model's accuracy'
    would understate 6m and, worse, would mean the page and the product disagree about what is
    deployed.
    """
    from prediction_engine import train
    from prediction_engine.infer import _load_model

    shipped = tools.get_methodology()["accuracy"]["shipped_walk_forward_auc"]
    assert set(train.ENSEMBLE_HORIZONS) == {"6m"}, "this test encodes which horizon is an ensemble"
    assert "ensemble" in shipped["6m"]["learner"].lower()
    assert "xgboost" in shipped["5d"]["learner"].lower()

    stored_xgb_wf = _load_model()["metrics"]["6m"]["wf_auc"]
    assert shipped["6m"]["baseline_it_beat"]["walk_forward_auc"] == pytest.approx(
        stored_xgb_wf, abs=0.001), "the named baseline must be the artifact's own XGBoost figure"
    assert shipped["6m"]["walk_forward_auc"] > shipped["6m"]["baseline_it_beat"]["walk_forward_auc"]


def test_accuracy_is_reported_as_barely_above_chance():
    """Guards the tone as well as the number: this page must never read as reassuring."""
    shipped = tools.get_methodology()["accuracy"]["shipped_walk_forward_auc"]
    for horizon, entry in shipped.items():
        assert 0.50 < entry["walk_forward_auc"] < 0.60, \
            (f"{horizon} walk-forward AUC {entry['walk_forward_auc']} is outside the honest range; "
             "above 0.60 is a lookahead-bias hunt (hard rule #7), not a page edit")


def test_the_numeric_band_cutpoints_are_never_published():
    """Hard rule #1. Publishing them hands the user a band -> percentage lookup table.

    That would undo the entire reason bands exist, and the ~0.27 walk-forward calibration error at
    6m is exactly why that precision is not ours to give.
    """
    from prediction_engine.infer import BAND_THRESHOLDS

    payload = tools.get_methodology()
    assert payload["model"]["bands_most_to_least_likely"] == [b for _t, b in BAND_THRESHOLDS]

    # Walk the STRUCTURE's numeric leaves, not the raw JSON text. A substring scan reports "0.9"
    # inside the prose "50.99% baseline", which is a real measured up-rate we very much do want to
    # publish — the thing being guarded is a cut-point appearing as a VALUE the UI could render.
    def numeric_leaves(obj):
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            yield float(obj)
        elif isinstance(obj, dict):
            for value in obj.values():
                yield from numeric_leaves(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                yield from numeric_leaves(value)

    published = set(numeric_leaves(payload))
    for threshold, band in BAND_THRESHOLDS:
        if threshold == 0.0:
            continue                     # a sentinel floor, not a disclosed cut-point
        assert threshold not in published, \
            f"the internal cut-point {threshold} for '{band}' leaked into the payload"

    # …and no key invites one to be added later.
    def keys(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                yield key
                yield from keys(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                yield from keys(value)

    assert not [k for k in keys(payload) if "probability" in k.lower()], \
        "a probability-valued field has no place in a user-facing payload (hard rule #1)"


def test_it_degrades_honestly_when_the_model_cannot_be_read(monkeypatch):
    """A missing model.pkl must not take down the one tool whose job is admitting limitations."""
    monkeypatch.setattr("prediction_engine.infer._load_model",
                        lambda: (_ for _ in ()).throw(FileNotFoundError("no model.pkl")))
    payload = methodology.methodology()
    assert "artifact_read_failed" in payload["model"]
    assert payload["rejected_inputs_count"] == 5, "the measured results still stand"
    assert payload["calibration"]["walk_forward_ece"]["6m"] > 0.2


# --------------------------------------------------------------------------- reachability
@pytest.mark.parametrize("question", [
    "how accurate are you really?",
    "How reliable are your predictions?",
    "can I trust this?",
    "how do you work?",
    "how does this work?",
    "what are your limitations?",
    "why don't you give a percentage?",
    "what's your track record?",
    "were you backtested?",
])
def test_reliability_questions_reach_the_tool(question):
    """The bug this guards is subtle and was live: router._CHITCHAT_RE already matched
    'how do you work' and 'what can you do', so a question about our own accuracy was routed to
    chitchat — which exposes ZERO tools. The model then answered it from its priors, with no
    measurement behind a single word. Same class of failure as a guessed ticker, on the one
    subject where being confidently wrong is least excusable.
    """
    route = router.route(question, planner.plan(question))
    assert route["mode"] == "methodology", f"{question!r} routed to {route['mode']}"
    assert route["tools"] == frozenset({"get_methodology"})


@pytest.mark.parametrize("question", ["hi", "thanks!", "what can you do?", "who are you?"])
def test_plain_chitchat_still_costs_no_tool_round_trip(question):
    """The new route must not swallow greetings — chitchat's whole job is answering in ONE call."""
    assert router.route(question, planner.plan(question))["mode"] == "chitchat"


@pytest.mark.parametrize("question", [
    "how accurate is your read on INFY?",   # names a stock — needs the market tools too
    "is it reliable?",                      # bare 'it' is almost always the stock under discussion
    "how does a demerger work?",            # market mechanics, not us
    "can I trust the management of Adani?",
    "P/E of TCS?",
])
def test_market_questions_are_never_pruned_down_to_self_description(question):
    """A wrong prune is worse than no prune (router.py's own rule).

    Every one of these has a reliability-ish word in it, and every one of them still needs real
    market data. Mis-routing any of them would leave the model with a single tool that knows
    nothing about a company.
    """
    route = router.route(question, planner.plan(question))
    assert route["mode"] != "methodology"
    assert route["tools"] is None or route["tools"] != frozenset({"get_methodology"})


def test_the_planner_and_the_router_agree():
    """router reuses planner's question_type; a plan for 'methodology' must exist and be this tool."""
    the_plan = planner.plan("how accurate are you really?")
    assert the_plan["question_type"] == "methodology"
    assert [s["tool"] for s in the_plan["steps"]] == ["get_methodology"]


def test_calling_the_tool_classifies_the_turn_for_loop_one():
    """interaction_log must be able to tell these turns apart in the weekly review."""
    assert intent.extract_intent("tell me more", ["get_methodology"])["question_type"] == \
        "methodology"


# --------------------------------------------------------- what must NOT reach the tool (BUGS C7)
# The methodology route is the only one in router.py that prunes without going through PRUNE_TYPES:
# it exposes get_methodology and nothing else. So a false positive here doesn't just mis-plan, it
# strips every market tool off the turn and leaves the model answering a market question from its
# priors — the exact failure this repo is organised against, and the inverse of router.py's own
# "a wrong prune is worse than no prune" rule.
@pytest.mark.parametrize("question", [
    "why did the stock fall 5 percent today?",
    "why is the dividend yield percentage so low for itc?",
    "why has the probability of a rate cut gone up?",
    "why is reliance trading below its price target?",
    "why is it down 5 percent?",
    "why did tata steel drop 3%?",
])
def test_a_market_question_keeps_its_tools(question):
    """`why … percentage` used to match with no reference to US anywhere in it."""
    assert intent.is_methodology_question(question) is False, question
    assert router.route(question)["mode"] != "methodology", question


@pytest.mark.parametrize("question", [
    "why don't you give a percentage?",
    "why don't you give a %?",                    # the `%` branch was dead: \b around a non-word char
    "why won't the model give me a probability?",
    "why is there no percentage in your answer?",  # the quantity may come FIRST
])
def test_asking_why_we_withhold_a_number_still_reaches_the_tool(question):
    assert intent.is_methodology_question(question) is True, question
    assert router.route(question)["tools"] == frozenset({"get_methodology"}), question
