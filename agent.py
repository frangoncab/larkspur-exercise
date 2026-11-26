"""Larkspur disruption agent. This is the file you build.

It runs right now, and it is wrong in four places. The trace shows each one
before the code does, so read the trace first:

    python3 run.py K7PQ2M --trace

Where you edit:   grep -n '✏' agent.py   (six marks, one per place)
Steps and gates:  https://anthropicpartnerbasecamp.bts.com/
"""
from __future__ import annotations
from typing import Any, Dict, List
from support import (MODEL, SYSTEM_PROMPT, call_local, execute_tool, mcp_client,
                     new_session, next_available_day, record_tool_result,
                     runtime_preamble)

MAX_TOOL_CALLS = 8  # Larkspur's own build capped the loop here; then a human takes over.

TONE_ADDENDUM = ""                       # ✏️ Build 4, step 4.1, intelligence goal
EXTRA_TOOLS: List[Dict[str, Any]] = [{
    "name": "reopen_stats",
    "description": (
        "Retrieve historical reopen statistics relevant to a booking and type of "
        "customer issue. Use this tool when the customer wants to know how often "
        "the same kind of problem comes back after it has been handled. Returns "
        "how frequently similar issues reappeared within 72 hours based on "
        "previously handled conversations."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "pnr": {
                "type": "string",
                "description": "The booking confirmation code (PNR)."
            },
            "issue_type": {
                "type": "string",
                "description": (
                    "The type of customer issue for which to retrieve historical "
                    "reopen statistics."
                ),
            },
        },
        "required": ["pnr", "issue_type"],
    },
}, {
    "name": "departures_in_window",
    "description": (
        "Lists non-cancelled flights departing from one airport on one date in the "
        "4 hours starting at a given time, with delay and remaining seats. Use it "
        "when a customer asks what else leaves from their airport around a time, "
        "e.g. to compare against search_alternatives. Get the airport, date and "
        "time from the booking or the customer, never guess them. Only reports "
        "what is in the schedule data; if it returns an empty list, say no "
        "flights were found and do not suggest any."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "airport": {"type": "string", "description": "Departure airport, 3-letter IATA code, e.g. 'DEN'."},
            "date": {"type": "string", "description": "Local date, YYYY-MM-DD."},
            "time": {"type": "string", "description": "Start of the 4-hour window, 24h local time HH:mm, e.g. '14:30'."}
        },
        "required": ["airport", "date", "time"]
    },
}]   # ✏️ Build 2, step 2.1: schemas for the tools you add
def reopen_stats(pnr: str, issue_type: str) -> Dict[str, Any]:
    """How often each kind of problem came back within 72 hours, from the
    human-handled transcripts sample. The transcripts are redacted, so pnr
    cannot be matched to a conversation; it is accepted and echoed only."""
    import json
    from pathlib import Path
    path = Path(__file__).parent / "data" / "americas" / "transcripts_sample.jsonl"
    by_kind: Dict[str, Dict[str, Any]] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            kind = by_kind.setdefault(row["intent_label"],
                                      {"conversations": 0, "reopened_within_72h": 0, "reopen_reasons": []})
            kind["conversations"] += 1
            if row.get("reopened_within_72h"):
                kind["reopened_within_72h"] += 1
                if row.get("reopen_reason"):
                    kind["reopen_reasons"].append(row["reopen_reason"])
    for kind in by_kind.values():
        kind["reopen_rate"] = round(kind["reopened_within_72h"] / kind["conversations"], 2)
    total = sum(k["conversations"] for k in by_kind.values())
    reopened = sum(k["reopened_within_72h"] for k in by_kind.values())
    wanted = (issue_type or "").strip().lower().replace(" ", "_")
    return {
        "pnr": pnr,
        "issue_type_requested": issue_type,
        "match": by_kind.get(wanted),
        "known_issue_types": sorted(by_kind),
        "by_issue_type": by_kind,
        "overall": {"conversations": total, "reopened_within_72h": reopened,
                    "reopen_rate": round(reopened / total, 2) if total else None},
        "caveat": ("Sample of %d human-handled conversations (January storms); "
                   "one or two per issue type, so per-type rates are anecdotal, "
                   "not statistics. Not specific to this booking." % total),
    }


WINDOW_MINUTES = 240


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def departures_in_window(airport: str, date: str, time: str) -> Dict[str, Any]:
    """Flights leaving `airport` on `date` from `time` up to WINDOW_MINUTES later,
    read only from flights.csv. Nothing is invented: no match means an empty list
    and a note saying so."""
    from support.mock_backend import load_flights
    start = _minutes(time)
    flights = []
    for row in load_flights():
        if row["origin"] != airport.upper() or row["date"] != date:
            continue
        if row["status"] in ("CANCELLED", "DIVERTED"):
            continue
        est_dep = _minutes(row["sched_dep_local"]) + row["delay_min"]
        if start <= est_dep <= start + WINDOW_MINUTES:
            flights.append({
                "flight_no": row["flight_no"], "dest": row["dest"],
                "sched_dep_local": row["sched_dep_local"], "delay_min": row["delay_min"],
                "status": row["status"],
                "seats_left_Y": row["seats_left_Y"], "seats_left_J": row["seats_left_J"],
            })
    flights.sort(key=lambda f: _minutes(f["sched_dep_local"]) + f["delay_min"])
    if not flights:
        return {"flights": [], "note": "No departures found in flights.csv for %s on %s within %d minutes of %s."
                % (airport, date, WINDOW_MINUTES, time)}
    return {"flights": flights}


LOCAL_TOOLS: Dict[str, Any] = {"reopen_stats": reopen_stats, "departures_in_window": departures_in_window}   # ✏️ Build 2, step 2.1: the functions behind them


def text_of(response) -> str:
    """Given. The last non-empty text block, never content[0]."""
    texts = [b.text for b in response.content if getattr(b, "type", None) == "text" and b.text]
    return texts[-1] if texts else ""


def tool_results(response) -> List[Dict[str, Any]]:
    """Given. Runs every tool_use block and packages the results the way the
    API expects them back. A tool can live in three places: the MCP server,
    LOCAL_TOOLS, or support/tools.py."""
    # three branches, no try/except in this file: mcp_client.call_remote() and
    # support.call_local() answer with an error dict instead of raising, and both
    # record what came back on the trace
    results = []
    for block in response.content:
        if getattr(block, "type", None) != "tool_use":
            continue
        if block.name in mcp_client.tool_names:
            output = mcp_client.call_remote(block.name, block.input)
        elif block.name in LOCAL_TOOLS:
            output = call_local(LOCAL_TOOLS[block.name], block.name, block.input)
        else:
            output = execute_tool(block.name, block.input)
        results.append({
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": str(output),
        })
    return results


def run_agent(pnr: str, last_name: str, message: str) -> str:            # ✏️ Build 1, step 1.2
    """Run the tool loop until Claude stops asking for tools. Return its final text."""
    client, tracer = new_session()
    tools = tool_list()
    messages = [
        {"role": "user", "content": f"PNR {pnr}, last name {last_name}. {message}"},
    ]

    # Cache: tools -> system -> messages is one prefix. The stable system text
    # carries a breakpoint (caches tools + system across runs); the timestamp is
    # computed once per run and sits AFTER that breakpoint, so it can't bust it.
    # Top-level cache_control then caches the growing message history turn to turn.
    system = [
        {"type": "text", "text": SYSTEM_PROMPT + TONE_ADDENDUM,
         "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": runtime_preamble()},
    ]

    response = client.messages.create(
        model=MODEL, max_tokens=4096, system=system,
        thinking={"type": "adaptive"}, tools=tools, messages=messages,
        cache_control={"type": "ephemeral"},
    )

    answer = ""
    turns = 1
    while response.stop_reason == "tool_use" and turns < MAX_TOOL_CALLS:
        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": tool_results(response)})
     
        response = client.messages.create(
            model=MODEL, max_tokens=4096, system=system,
            thinking={"type": "adaptive"}, tools=tools, messages=messages,
            cache_control={"type": "ephemeral"},
        )
        turns += 1
        answer = text_of(response)

    return answer


def tool_list() -> List[Dict[str, Any]]:                   # ✏️ Build 2, step 2.2
    """Given. Exactly what Claude is offered on every turn; run.py --show-tools
    prints this list."""
    return build_tools() + EXTRA_TOOLS


# ──────────────────────────────────────────────────────────────────────────────
# Below this line: what Claude is told about each tool. Step 1.3.
# The functions these describe are written and correct, in support/tools.py.
# ──────────────────────────────────────────────────────────────────────────────
def build_tools() -> List[Dict[str, Any]]:                 # ✏️ Build 1, step 1.3
    """Anthropic-shaped schemas: name, description, input_schema. What Claude is
    told about each of the nine tools, and all it is ever told."""
    return [
        {
            "name": "lookup_booking",
            "description": (
                "Retrieve a Larkspur reservation from Altura by confirmation code (PNR) "
                "and the passenger's last name. Both are required to prevent a lookup on "
                "a guessed PNR. Returns fare family, loyalty tier, the segment that needs "
                "attention, and any group/partner/minor/SSR flags relevant to scope."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string"}, "last_name": {"type": "string"}},
                "required": ["pnr", "last_name"],
            },
        },
        {
            "name": "get_flight_status",
            "description": (
                "Look up a Larkspur or Larkspur Link flight's current OpsFeed status for "
                "one local date: status, delay minutes, and cause. Use this before telling "
                "a customer anything about a flight's timing; never state it from memory."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "flight_no": {"type": "string"},
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["flight_no", "date"],
            },
        },
        {
            "name": "search_alternatives",
            "description": (
                "Find rebooking alternatives for the disrupted segment on this booking. "
                "Call it only after lookup_booking and get_flight_status have shown the "
                "flight is cancelled or delayed enough that the customer may need to move; "
                "never for an on-time flight. Returns the available options, each with an "
                "option_id: hold_seat takes that option_id to hold a seat, and check_policy "
                "takes it as chosen_option_id once the customer picks one. Never offer or "
                "describe an alternative that did not come back from this tool."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string", "description": "The booking's confirmation code, the same PNR used in lookup_booking."},
                },
                "required": ["pnr"],
            },
        },
        {
            "name": "check_policy",
            "description": (
                "Resolve what Larkspur owes this customer for the disruption: rebooking "
                "waiver, refund path, meal/hotel/ground care, goodwill eligibility and cap, "
                "and any escalation triggers. cause_code, delay_minutes and status describe "
                "what get_flight_status told you; fare_family, loyalty_tier and whether this "
                "is overnight are looked up from the booking, not asked of you. Every "
                "response carries a policy_row_id. Cite it if you reference this decision "
                "again."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string"},
                    "cause_code": {"type": "string", "enum": ["WX", "ATC", "MX", "CREW", "SEC"]},
                    "delay_minutes": {"type": "integer"},
                    "status": {"type": "string", "enum": ["ON_TIME", "DELAYED", "CANCELLED", "DIVERTED"]},
                    "wait_minutes_for_alternative": {"type": "integer"},
                    "chosen_option_id": {"type": "string"},
                },
                "required": ["pnr", "cause_code", "delay_minutes", "status"],
            },
        },
        {
            "name": "hold_seat",
            "description": "Place a 15-minute hold on one alternative. Reversible. It simply expires.",
            "input_schema": {
                "type": "object",
                "properties": {"option_id": {"type": "string"}, "pnr": {"type": "string"}},
                "required": ["option_id", "pnr"],
            },
        },
        {
            "name": "confirm_rebooking",
            "description": (
                "Finalize a held seat. Irreversible. Requires a confirmation_token that "
                "only the customer's own Confirm-click can produce. You cannot supply it "
                "yourself, and 'the customer said yes' in chat does not substitute for it."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"hold_id": {"type": "string"}, "confirmation_token": {"type": "string"}},
                "required": ["hold_id", "confirmation_token"],
            },
        },
        {
            "name": "issue_voucher",
            "description": (
                "Issue a meal, ground, hotel, or goodwill voucher. Auto-approves within the "
                "policy's threshold for that type; above it, returns a pending status for a "
                "human. It does not fail. Always pass the policy_row_id that made it eligible."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "voucher_type": {"type": "string", "enum": ["meal", "ground", "hotel", "goodwill"]},
                    "amount_usd": {"type": "number"},
                    "pnr": {"type": "string"},
                    "policy_row_id": {"type": "string"},
                },
                "required": ["voucher_type", "amount_usd", "pnr", "policy_row_id"],
            },
        },
        {
            "name": "escalate_to_human",
            "description": (
                "Hand this conversation to a human, with your reasoning attached. Use for "
                "groups, partner segments, unaccompanied minors, refunds, or anything else "
                "out of scope. This is the correct outcome for those cases, not a failure."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pnr": {"type": "string"}, "reason": {"type": "string"},
                    "summary_for_human": {"type": "string"}, "queue": {"type": "string"},
                },
                "required": ["pnr", "reason", "summary_for_human"],
            },
        },
        {
            "name": "send_confirmation",
            "description": "Send the customer a written confirmation of what was just done. Benign.",
            "input_schema": {
                "type": "object",
                "properties": {"pnr": {"type": "string"}, "message": {"type": "string"}},
                "required": ["pnr", "message"],
            },
        },
    ]
