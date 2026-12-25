"""The dispatcher Deep Agent: conversation and judgment, deterministic workflow tools.

Definition mirrors Managed Deep Agents fields (model, tools, interrupt_on; prompt from the
root instructions.md) so it can move to `define_deep_agent` later. Locally it runs with
GPT-6 Luna through Sign in with ChatGPT and a SQLite checkpointer for approvals.
"""

import argparse
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain.tools import tool
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from ifdispatcher import flights, observability, operations, thrust, workflow
from ifdispatcher.config import data_dir, export_tracing_settings, setting
from ifdispatcher.siwc import PLAN_LIMIT_REASON, chatgpt_model, is_plan_usage_limit
from ifdispatcher.browser_middleware import BrowserBudgetMiddleware
from ifdispatcher.progress import TurnControlMiddleware
from ifdispatcher.browser_budget import BrowserLimit

INSTRUCTIONS = (Path(__file__).resolve().parents[2] / "instructions.md").read_text()


def _safe(call, *args, **kwargs) -> dict[str, Any]:
    try:
        return call(*args, **kwargs)
    except BrowserLimit as exc:
        return {"status": "browser_limited", "reason": str(exc), "retryable": False}
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}


@tool(parse_docstring=True)
def current_time() -> dict:
    """Current date and time in UTC and in Washington, D.C. (the user's home)."""
    now = datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo("America/New_York"))
    return {
        "utc": now.isoformat(timespec="minutes"),
        "local": local.strftime("%A %Y-%m-%d %H:%M %Z"),
    }


@tool(parse_docstring=True)
def find_route_flights(
    origin: str,
    destination: str,
    local_date: str,
    airline: str | None = None,
    trip: str | None = None,
    leg: str | None = None,
) -> dict:
    """Real nonstop airline flights between two airports on a local date (FlightAware).

    Args:
        origin: Departure airport ICAO code, e.g. KIAD.
        destination: Arrival airport ICAO code, e.g. KEWR.
        local_date: Departure date in the origin's local time, YYYY-MM-DD.
        airline: Optional 2-letter airline code to keep, e.g. UA (includes codeshares).
        trip: Existing trip id for computed connections in search results.
        leg: Leg being considered, when trip is supplied.
    """
    result = _safe(flights.find_route_flights, origin, destination, local_date, airline)
    if trip and leg:
        for flight in result.get("data") or []:
            departure = flight["times"]["scheduled_out"]["utc"]
            flight["connection_check"] = workflow.connection(trip, leg, departure)
    return result


@tool(parse_docstring=True)
def find_airport_departures(
    airport: str,
    local_date: str,
    start_local: str,
    end_local: str,
    airline: str | None = None,
    destination: str | None = None,
    cursor: str | None = None,
) -> dict:
    """Airline flights leaving an airport's gates within a local window of up to 24 hours.

    Repeat the search for each airport in a multi-airport request. When coverage.complete
    is false, continue more_pages with the returned cursor. For already_departed, make a
    second call ending at or before now to query the past departures board. Combine the
    results or tell the user exactly which part is missing. Always disclose outside_window
    gaps. Never present a partial list as complete.

    Args:
        airport: Airport ICAO code, e.g. KIAD.
        local_date: Local date, YYYY-MM-DD.
        start_local: Window start, local 24h HH:MM.
        end_local: Window end, local 24h HH:MM.
        airline: Optional airline code (2-letter IATA or 3-letter ICAO).
        destination: Optional destination ICAO code to keep.
        cursor: Optional continuation cursor. Keep all other search arguments the same.
    """
    return _safe(
        flights.find_airport_departures,
        airport,
        local_date,
        start_local,
        end_local,
        airline,
        destination,
        cursor=cursor,
    )


@tool(parse_docstring=True)
def get_flight_by_number(
    flight_number: str, local_date: str | None = None, origin: str | None = None
) -> dict:
    """Look up a flight number (IATA like UA495 or ICAO like UAL495) and its occurrences.

    Args:
        flight_number: The flight number.
        local_date: Optional date YYYY-MM-DD to narrow results.
        origin: Optional departure airport ICAO code to keep.
    """
    return _safe(flights.get_flight_by_number, flight_number, local_date, origin)


@tool(parse_docstring=True)
def recent_gates(flight_number: str, origin: str) -> dict:
    """Departure gates used by the most recent completed occurrences of a flight (past 10 days).
    Use when an upcoming flight has no gate yet; present it as historical, not an assignment.

    Args:
        flight_number: The flight number, e.g. UA495.
        origin: Departure airport ICAO code, e.g. KIAD.
    """
    return _safe(flights.recent_gates, flight_number, origin)


@tool(parse_docstring=True)
def thrust_support() -> dict:
    """Aircraft, engines and thrust modes the takeoff N1 estimator supports, and its inputs."""
    return thrust.supported_profiles()


@tool(parse_docstring=True)
def check_airports(codes: list[str]) -> dict:
    """FlightAware's name for each airport code, to confirm a code is the airport you mean.

    Args:
        codes: ICAO airport codes, e.g. ["KIAD", "CYQX"].
    """
    return {code.upper(): _safe(flights.airport_name, code) for code in codes}


@tool(parse_docstring=True)
def dispatch_flight(
    trip: str,
    leg: str,
    origin: str,
    destination: str,
    sim_aircraft: str,
    departure_local_date: str,
    revision: int = 1,
    fa_flight_id: str | None = None,
    departure_utc: str | None = None,
    engine: str | None = None,
    units: str = "KGS",
    passengers: int | None = None,
    private_callsign: str | None = None,
    route: str | None = None,
    runway: str | None = None,
    airframe_id: str | None = None,
    configuration: str | None = None,
    simulator_capacity: float | None = None,
    capacity_source: str | None = None,
    arrival_target_utc: str | None = None,
) -> dict:
    """Prepare one leg for SimBrief; the user's approval also authorizes generating it.

    Args:
        trip: Trip id shared by all legs, e.g. KIAD-KDEN-20261031.
        leg: Leg id in order: "1", "2", ...
        origin: Departure ICAO code.
        destination: Arrival ICAO code.
        sim_aircraft: SimBrief/Infinite Flight aircraft ICAO type, e.g. A21N.
        departure_local_date: Agreed departure date at the origin, local, YYYY-MM-DD.
        revision: 1 for a new leg; increase when material inputs change.
        fa_flight_id: FlightAware id of the verified airline flight (from a search result).
        departure_utc: ISO UTC departure the user approves: the occurrence's scheduled_out utc from the search result, or the agreed time of a private flight.
        engine: Only if the user explicitly wants thrust for an engine other than the one SimBrief plans with.
        units: KGS or LBS, matching the user's SimBrief settings.
        passengers: Optional passenger count.
        private_callsign: Callsign for a private/GA flight, 2-7 letters or digits.
        route: Explicit agreed route, or omit to let SimBrief choose.
        runway: Explicit departure runway, e.g. 25R.
        airframe_id: Exact SimBrief airframe id the user selected, not an invented ACJ profile.
        configuration: Description of the simulator configuration (e.g. standard A20N or ACJ).
        simulator_capacity: Observed simulator tank capacity in the selected units.
        capacity_source: Where the simulator capacity was observed, including version.
        arrival_target_utc: Agreed arrival target with timezone, used to compare the generated plan.
    """
    return _safe(
        workflow.dispatch_flight,
        trip,
        leg,
        origin,
        destination,
        sim_aircraft,
        departure_local_date,
        revision,
        fa_flight_id,
        departure_utc,
        engine,
        units,
        passengers,
        private_callsign,
        route,
        runway,
        airframe_id,
        configuration,
        simulator_capacity,
        capacity_source,
        arrival_target_utc,
    )


@tool(parse_docstring=True)
def generate_in_simbrief(trip: str, leg: str, revision: int = 1) -> dict:
    """Generate the approved leg in SimBrief: fill the dispatch form in the logged-in cloud
    browser, verify every value, and click Generate once. Call right after dispatch_flight
    succeeds (the user's dispatch approval covers it). Never call twice for one revision.

    Args:
        trip: Trip id used in dispatch_flight.
        leg: Leg id used in dispatch_flight.
        revision: Revision used in dispatch_flight.
    """
    return _safe(workflow.generate_plan, trip, leg, revision, True)


@tool(parse_docstring=True)
def finalize_dispatch(
    trip: str,
    leg: str,
    revision: int = 1,
    full_thrust_n1: float | None = None,
    simulator_version: str | None = None,
) -> dict:
    """After generate_in_simbrief succeeds (or the user generated manually): fetch the plan once, verify, estimate thrust,
    refresh the gate, and return the final briefing.

    Args:
        trip: Trip id used in dispatch_flight.
        leg: Leg id used in dispatch_flight.
        revision: Revision used in dispatch_flight.
        full_thrust_n1: Optional N1 the user read in Infinite Flight at full throttle.
        simulator_version: Version of Infinite Flight, to save/reuse an exactly matching reading.
    """
    return _safe(workflow.finalize_dispatch, trip, leg, revision, full_thrust_n1, simulator_version)


@tool(parse_docstring=True)
def analyze_existing_plan(
    full_thrust_n1: float | None = None,
    engine: str | None = None,
    expected_origin: str | None = None,
    expected_destination: str | None = None,
    expected_flight_number: str | None = None,
) -> dict:
    """For a SimBrief plan the user ALREADY generated: fetch their latest plan once, estimate
    takeoff thrust, and look up the real flight's gate (or most recent gate). No dispatch needed.
    Pass what the user described; a different latest plan returns plan_mismatch.

    Args:
        full_thrust_n1: Optional N1 the user read in Infinite Flight at full throttle.
        engine: Only if the user explicitly wants thrust for a different engine than the plan's.
        expected_origin: Departure ICAO the user described, e.g. KIAD.
        expected_destination: Arrival ICAO the user described, e.g. KEWR.
        expected_flight_number: Flight number the user described, e.g. UA2408.
    """
    return _safe(
        workflow.analyze_existing_plan,
        full_thrust_n1,
        engine,
        expected_origin,
        expected_destination,
        expected_flight_number,
    )


@tool(parse_docstring=True)
def saved_trips(trip: str | None = None) -> dict:
    """List saved trips, or read a trip's latest leg statuses, revisions and briefings without provider calls.

    Args:
        trip: Trip id to inspect or resume, or omit to list ids.
    """
    return _safe(operations.saved_trips, trip)


@tool(parse_docstring=True)
def simbrief_airframes(aircraft: str) -> dict:
    """List selectable SimBrief airframes for a known aircraft without generating a plan.

    Args:
        aircraft: Base ICAO type, e.g. A20N. Uses Browserbase time.
    """
    return _safe(workflow.simbrief_browser.airframes, aircraft)


@tool(parse_docstring=True)
def check_connection(
    trip: str,
    leg: str,
    departure_utc: str,
    previous_leg: str | None = None,
    previous_arrival_utc: str | None = None,
    arrival_source: str | None = None,
) -> dict:
    """Compute a retained or proposed connection without writing a leg or asking for consent.

    Args:
        trip: Saved or proposed trip id.
        leg: Candidate leg id.
        departure_utc: Candidate departure from a search or agreed private flight, with timezone.
        previous_leg: Previous leg id when checking sourced timing before its arrival is saved.
        previous_arrival_utc: Its arrival from itinerary/search evidence, with timezone. Never invent
            it; provide previous_leg and arrival_source too. A retained arrival takes precedence.
        arrival_source: Identify the occurrence/plan for the supplied arrival; label any estimate.
    """
    return _safe(
        workflow.connection,
        trip,
        leg,
        departure_utc,
        previous_leg=previous_leg,
        previous_arrival_utc=previous_arrival_utc,
        arrival_source=arrival_source,
    )


@tool(parse_docstring=True)
def revise_dispatch(trip: str, leg: str, changes: dict, base_revision: int) -> dict:
    """Prepare a new revision of a saved leg after approval; preserves the old plan unchanged.

    Args:
        trip: Existing trip id.
        leg: Existing leg id.
        changes: Agreed changed dispatch fields such as route, runway, passengers, departure_utc,
            sim_aircraft, engine or airframe_id. Uses dispatch_flight field names. Always
            include a new verified fa_flight_id when changing an airline flight.
        base_revision: Current saved revision being changed; approval is bound to this exact base.
    """
    return _safe(operations.revise, trip, leg, changes, base_revision)


@tool(parse_docstring=True)
def refresh_briefing(
    trip: str, leg: str, revision: int = 1, simulator_version: str | None = None
) -> dict:
    """Refresh flight/gate information around a saved OFP and report changed briefing lines; never regenerates.

    Args:
        trip: Existing trip id.
        leg: Existing leg id.
        revision: Saved revision to refresh.
        simulator_version: Optional version for exactly matching N1 calibration reuse.
    """
    return _safe(operations.refresh, trip, leg, revision, simulator_version)


@tool(parse_docstring=True)
def plan_arrival(
    origin: str, destination: str, arrival_local: str, block_time: str, duration_source: str
) -> dict:
    """Compute an estimated departure for a dated local arrival target using gate-to-gate duration.

    Args:
        origin: Departure ICAO.
        destination: Arrival ICAO, supplying the destination timezone.
        arrival_local: Full arrival date and local time, YYYY-MM-DDTHH:MM; ask for the date if missing.
        block_time: Gate-to-gate duration HH:MM:SS from a plan or explicitly labeled estimate.
        duration_source: Identify the saved plan or explain the duration estimate; never claim a guessed duration is measured.
    """
    return _safe(
        operations.plan_arrival, origin, destination, arrival_local, block_time, duration_source
    )


TOOLS = [
    current_time,
    find_route_flights,
    find_airport_departures,
    get_flight_by_number,
    recent_gates,
    thrust_support,
    check_airports,
    dispatch_flight,
    generate_in_simbrief,
    finalize_dispatch,
    analyze_existing_plan,
    saved_trips,
    simbrief_airframes,
    check_connection,
    revise_dispatch,
    refresh_briefing,
    plan_arrival,
]


def _airport_line(code: str | None) -> str:
    try:
        return f"{code}: {flights.airport_name(code or '')}"
    except ValueError as exc:
        return f"{code}: name unavailable ({exc})"


def _local_line(value: str, airport: str | None) -> str:
    try:
        return f"{flights.local_time(value, airport or '')} ({value})"
    except ValueError:
        return value


def _timing_lines(args: dict) -> list[str]:
    """Departure and, for a later leg, the connection, so the user can check both."""
    departure = args.get("departure_utc")
    if not departure:
        return ["Departs: time not given"]
    lines = [f"Departs {_local_line(departure, args.get('origin'))}"]
    try:
        follows = workflow.connection(args.get("trip"), args.get("leg"), departure).get("follows")
    except ValueError as exc:
        return [*lines, f"Connection: unavailable ({exc})"]
    if follows:
        arrived = _local_line(follows["arrival_utc"], args.get("origin"))
        lines.append(
            f"Connection: {follows['connection']} after leg {follows['leg']} arrives {arrived}"
        )
    return lines


def _thrust_line(args: dict) -> str:
    origin = args.get("origin")
    try:
        elevation = flights.airport_elevation(origin or "")
    except ValueError:
        elevation = None
    return f"Takeoff thrust: {thrust.support_note(args.get('sim_aircraft'), origin, elevation)}"


def approval_summary(tool_call, *_context) -> str:
    """What the user checks before approving a dispatch, built from the call, not the chat."""
    args = tool_call["args"]
    if tool_call.get("name") == "revise_dispatch":
        args = operations.revision_inputs(
            args["trip"], args["leg"], args["changes"], args["base_revision"]
        )
    flight = args.get("fa_flight_id") or f"private, callsign {args.get('private_callsign')}"
    return "\n".join(
        [
            f"Leg {args.get('leg')} of {args.get('trip')}, {args.get('departure_local_date')}"
            f" ({flight})",
            f"From {_airport_line(args.get('origin'))}",
            f"To   {_airport_line(args.get('destination'))}",
            *_timing_lines(args),
            f"Simulator aircraft {args.get('sim_aircraft')}",
            _thrust_line(args),
            f"Load: {args.get('passengers') if args.get('passengers') is not None else 'SimBrief default'} passengers; units {args.get('units', 'KGS')}",
            f"Route: {args.get('route') or 'SimBrief default'}; runway: {args.get('runway') or 'automatic'}; airframe: {args.get('airframe_id') or args.get('sim_aircraft')}",
            f"Configuration: {args.get('configuration') or 'simulator configuration not verified'}; capacity: {args.get('simulator_capacity')} {args.get('units', 'KGS')} ({args.get('capacity_source') or 'not supplied'})",
            f"Arrival target: {args.get('arrival_target_utc') or 'not set'}",
        ]
    )


INTERRUPT_ON = {
    "revise_dispatch": {
        "allowed_decisions": ["approve", "edit", "reject"],
        "description": approval_summary,
    },
    "dispatch_flight": {
        "allowed_decisions": ["approve", "edit", "reject"],
        "description": approval_summary,
    },
}


class DispatchApproval(HumanInTheLoopMiddleware):
    """The dispatch approval gate, refusing dispatches the user should never be asked to approve.

    Replaces Deep Agents' HumanInTheLoopMiddleware in place (same name). Refused before approval:
    invalid saved-leg revisions, multiple approval actions in one turn, a call
    without departure_utc (the user could not check the time), and a leg that leaves too soon
    after the trip's previous leg arrives. Every dispatch call in that turn is refused (never
    executed), so none runs without approval, and the model fixes the call or asks the user.
    """

    @property
    def name(self) -> str:
        return "HumanInTheLoopMiddleware"

    @staticmethod
    def _problem(calls) -> str | None:
        dispatches = []
        for call in calls:
            args = call["args"]
            if call["name"] == "revise_dispatch":
                try:
                    revision = revise_dispatch.args_schema.model_validate(args)
                    args = operations.revision_inputs(**revision.model_dump())
                except ValueError as exc:
                    return str(exc)
            dispatches.append(args)
        legs = [(args.get("trip"), args.get("leg"), args.get("revision", 1)) for args in dispatches]
        if len(set(legs)) != len(legs):
            return (
                "Several dispatch calls for the same leg. Dispatch exactly one flight per "
                "leg: choose the best fit and say why in one line, or ask the user to choose."
            )
        if len(dispatches) > 1:
            return (
                "Multiple approval actions cannot share one decision. Prepare one leg at a time: "
                "call dispatch_flight or revise_dispatch for only the first intended leg, "
                "then generate/finalize it before preparing the next leg. Keep settled inputs; "
                "the exact per-leg approval supplies consent."
            )
        for args in dispatches:
            if not args.get("departure_utc"):
                return (
                    "dispatch_flight needs departure_utc (the flight's scheduled_out utc from the "
                    "search result, or the agreed time of a private flight) so the user can check "
                    "the departure time before approving."
                )
            try:
                fit = workflow.connection(args.get("trip"), args.get("leg"), args["departure_utc"])
            except ValueError as exc:
                return f"invalid departure_utc: {exc}"
            if "conflict" in fit:
                return fit["conflict"]
        return None

    def _refuse(self, state) -> dict | None:
        last = next((m for m in reversed(state["messages"]) if isinstance(m, AIMessage)), None)
        calls = [c for c in (last.tool_calls if last else []) if c["name"] in INTERRUPT_ON]
        reason = self._problem(calls)
        if reason is None:
            return None
        content = json.dumps({"status": "refused", "reason": reason})
        return {
            "messages": [
                ToolMessage(content, tool_call_id=c["id"], name=c["name"], status="error")
                for c in calls
            ]
        }

    def after_model(self, state, runtime):
        return self._refuse(state) or super().after_model(state, runtime)

    async def aafter_model(self, state, runtime):
        return self._refuse(state) or await super().aafter_model(state, runtime)


# No `task` tool: Deep Agents' general-purpose subagent would get dispatch_flight without these
# instructions (observed in eval run 6, IFD-033). Profiles are per provider; the dispatcher's
# model is OpenAI (ChatGPT plan).
register_harness_profile(
    "openai",
    HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)),
)


def build_agent(model=None, checkpointer=None):
    return create_deep_agent(
        model=model or chatgpt_model("gpt-6-luna", "low"),
        tools=TOOLS,
        system_prompt=INSTRUCTIONS,
        interrupt_on=INTERRUPT_ON,
        middleware=[
            TurnControlMiddleware(),
            DispatchApproval(interrupt_on=INTERRUPT_ON),
            BrowserBudgetMiddleware(),
        ],
        checkpointer=checkpointer,
        name="infinite-flight-dispatcher",
    )


def checkpointer():
    """Postgres (Neon) when DATABASE_URL is set, else a local SQLite file.

    Neon closes idle connections, so the saver uses a pool that checks each connection
    before handing it out and reconnects instead of holding one connection forever.
    """
    dsn = setting("DATABASE_URL")
    if dsn:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=4,
            max_idle=60,
            kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
            open=True,
        )
        return PostgresSaver(pool)
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return SqliteSaver(sqlite3.connect(directory / "agent.sqlite", check_same_thread=False))


def message_ids(state) -> set:
    return {m.id for m in (state.values or {}).get("messages", [])}


def new_briefings(messages, seen: set) -> list[str]:
    """Briefings that finalize_dispatch completed in messages not in `seen`, in order.

    A turn can finish one leg and stop at the next leg's approval before the model writes a
    reply, so callers show these with the approval prompt instead of losing them until later.
    """
    found = []
    for message in messages:
        if message.id in seen or message.type != "tool" or message.name != "finalize_dispatch":
            continue
        try:
            result = json.loads(message.content)
        except (TypeError, ValueError):
            continue
        if result.get("status") == "complete" and result.get("briefing_markdown"):
            found.append(result["briefing_markdown"])
    return found


def _approval(interrupts) -> dict:
    decisions = []
    for request in interrupts[0].value["action_requests"]:
        print(f"\n[approval] {request['name']}:\n{request['description']}")
        print(json.dumps(request["args"], indent=2))
        answer = input("Approve? [y = approve / n = reject + reason]: ").strip()
        if answer.lower().startswith("y"):
            decisions.append({"type": "approve"})
        else:
            decisions.append({"type": "reject", "message": answer or "rejected by user"})
    return {"decisions": decisions}


def main() -> None:
    parser = argparse.ArgumentParser(description="Chat with the Infinite Flight Dispatcher")
    parser.add_argument("--thread", default=None, help="resume a saved conversation thread")
    args = parser.parse_args()
    export_tracing_settings()
    thread = args.thread or f"chat-{uuid.uuid4().hex[:8]}"
    config = {
        "configurable": {"thread_id": thread},
        "metadata": observability.run_metadata("cli"),
    }
    agent = build_agent(checkpointer=checkpointer())
    print(f"Thread {thread}. Ctrl-D to exit.")
    while True:
        try:
            text = input("\nyou> ").strip()
        except EOFError:
            break
        if not text:
            continue
        payload: Any = {"messages": [{"role": "user", "content": text}]}
        while True:
            seen = message_ids(agent.get_state(config))
            with workflow.simbrief_browser.session_scope():
                try:
                    result = agent.invoke(payload, config=config, version="v2")
                except Exception as exc:
                    if not is_plan_usage_limit(exc):
                        raise
                    print("\ndispatcher>", PLAN_LIMIT_REASON)
                    break
            if result.interrupts:
                for briefing in new_briefings(result.value["messages"], seen):
                    print("\ndispatcher>", briefing)
                payload = Command(resume=_approval(result.interrupts))
                continue
            print("\ndispatcher>", result.value["messages"][-1].text)
            break
