"""AeroAPI normalization tests. AeroAPI responses here are SYNTHETIC (mocked _get)."""

from datetime import datetime, timezone

import httpx
import pytest

from ifdispatcher import flights


def occurrence(day, gate, actual_out=True, origin="KIAD"):
    return {
        "ident_iata": "UA495",
        "origin": {"code_icao": origin, "timezone": "America/New_York"},
        "scheduled_out": f"2026-10-{day}T02:10:00Z",
        "actual_out": f"2026-10-{day}T02:15:00Z" if actual_out else None,
        "gate_origin": gate,
        "aircraft_type": "A21N",
        "registration": "N14507",
    }


def test_recent_gates_uses_latest_completed_occurrence_with_gate(monkeypatch):
    rows = [
        occurrence(27, "B26"),
        occurrence(29, "C27"),
        occurrence(30, None),  # completed but no gate recorded
        occurrence(31, "C9", actual_out=False),  # not departed yet
        occurrence(28, "Z1", origin="KBDL"),  # other leg of the same number
    ]
    monkeypatch.setattr(flights, "_get", lambda path, params=None: {"flights": rows})
    result = flights.recent_gates("UA495", "KIAD")
    assert result["status"] == "ok"
    assert result["data"]["most_recent"]["gate"] == "C27"
    assert result["data"]["most_recent"]["date_local"] == "2026-10-28"  # 02:10Z = prior evening EDT
    assert [r["gate"] for r in result["data"]["recent"]] == ["C27", "B26"]
    assert "not an assignment" in result["note"]


def test_recent_gates_none_found(monkeypatch):
    monkeypatch.setattr(flights, "_get", lambda path, params=None: {"flights": []})
    assert flights.recent_gates("UA495", "KIAD")["status"] == "no_flights"


def test_kill_switch_blocks_flightaware_and_fails_closed(monkeypatch):
    monkeypatch.setenv("IFD_AIRPORT_CACHE_DIR", "disabled")
    flights._cache.clear()
    for value in ("false", "maybe"):
        monkeypatch.setenv("IFD_PAID_OPERATIONS_ENABLED", value)
        try:
            flights._get("/airports/KIAD")
        except ValueError as exc:
            assert "paid_operations_disabled" in str(exc)
        else:
            raise AssertionError("kill switch did not block the call")


def test_rate_limiter_waits_instead_of_exceeding(monkeypatch):
    slept = []
    clock = [1000.0]
    monkeypatch.setattr(flights.time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(flights.time, "sleep", fake_sleep)
    flights._recent[:] = [(clock[0] - 10, 9)]  # 9 sets used 10 s ago
    flights._wait_for_rate_limit(3)  # would make 12 > 10
    assert slept and 50 <= slept[0] <= 51
    flights._recent.clear()


@pytest.fixture
def board(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, 12, tzinfo=timezone.utc).astimezone(tz)

    calls = []
    response = {"num_pages": 1}

    def get(path, params=None):
        if path == "/airports/KJFK":
            return {"timezone": "America/New_York"}
        calls.append((path, params))
        return response

    monkeypatch.setattr(flights, "datetime", FixedClock)
    monkeypatch.setattr(flights, "_get", get)
    return calls, response


def test_full_day_departures(board):
    calls, response = board
    response["scheduled_departures"] = [{"scheduled_out": "2026-12-07T11:00:00Z"}]
    result = flights.find_airport_departures("KJFK", "2026-12-07", "00:00", "00:00")
    assert result["status"] == "ok"
    assert len(result["data"]) == 1
    assert result["coverage"] == {
        "requested": {"start": "2026-12-07T00:00:00-05:00", "end": "2026-12-08T00:00:00-05:00"},
        "queried": {"start": "2026-12-07T04:45:00Z", "end": "2026-12-08T06:00:00Z"},
        "pages": 1,
        "complete": True,
        "missing": [],
    }
    assert calls[0][1]["max_pages"] == 3


def test_unsupported_departure_windows_do_not_query_board(board):
    calls, _ = board
    result = flights.find_airport_departures("KJFK", "2026-12-09", "06:00", "09:00")
    assert result["status"] == "unsupported_window"
    assert result["coverage"]["queried"] is None
    # The New York fall-back day spans 25 elapsed hours.
    result = flights.find_airport_departures("KJFK", "2026-11-01", "00:00", "00:00")
    assert result["missing_inputs"] == ["window must be 24 hours or less"]
    assert calls == []


def test_departure_window_spanning_now(board):
    calls, _ = board
    result = flights.find_airport_departures("KJFK", "2026-12-06", "00:00", "00:00")
    assert result["status"] == "partial"
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["missing"] == [
        {
            "reason": "already_departed",
            "start": "2026-12-06T05:00:00Z",
            "end": "2026-12-06T12:00:00Z",
        }
    ]
    past = flights.find_airport_departures("KJFK", "2026-12-06", "00:00", "07:00")
    assert past["status"] == "no_flights" and past["coverage"]["complete"]
    assert [path for path, _ in calls] == [
        "/airports/KJFK/flights/scheduled_departures",
        "/airports/KJFK/flights/departures",
    ]


def test_future_departure_window_without_departed_gap(board):
    result = flights.find_airport_departures("KJFK", "2026-12-06", "07:05", "09:00")
    assert result["status"] == "no_flights"
    assert result["coverage"]["complete"] and result["coverage"]["missing"] == []


@pytest.mark.parametrize("with_rows", [True, False])
def test_partial_departures_and_cursor(board, with_rows):
    from ifdispatcher.agent import find_airport_departures

    calls, response = board
    response.update(num_pages=3, links={"next": "/board?cursor=abc%2B123%3D&foo=1"})
    if with_rows:
        response["scheduled_departures"] = [
            {"scheduled_out": "2026-12-07T14:10:00Z"},  # outside gate window
            {"scheduled_out": "2026-12-07T12:00:00Z"},
        ]
    args = dict(airport="KJFK", local_date="2026-12-07", start_local="06:00", end_local="09:00")
    result = find_airport_departures.invoke(args)
    assert result["status"] == "partial"
    assert len(result["data"]) == int(with_rows)
    assert result["truncated"] is True
    coverage = result["coverage"]
    assert coverage["complete"] is False and coverage["pages"] == 3
    assert coverage["missing"] == [
        {
            "reason": "more_pages",
            "cursor": "abc+123=",
            "last_returned_scheduled_out_utc": "2026-12-07T14:10:00Z" if with_rows else None,
        }
    ]
    path = "/airports/KJFK/flights/scheduled_departures"
    params = {
        "type": "Airline",
        "airline": None,
        "start": "2026-12-07T10:45:00Z",
        "end": "2026-12-07T15:00:00Z",
        "max_pages": 3,
    }
    response.clear()
    response.update(num_pages=1)
    result = find_airport_departures.invoke({**args, "cursor": coverage["missing"][0]["cursor"]})
    assert calls == [(path, params), (path, {**params, "cursor": "abc+123="})]
    assert result["status"] == "no_flights" and result["coverage"]["complete"] is True


@pytest.mark.parametrize(
    ("day", "local_start", "board_name", "query", "gap"),
    [
        ("2026-11-26", "06:00", "departures", ("12:00", "15:00"), ("11:00", "12:00")),
        ("2026-12-08", "05:00", "scheduled_departures", ("09:45", "12:00"), ("11:00", "14:00")),
        ("2026-12-08", "06:30", "scheduled_departures", ("11:15", "12:00"), ("11:30", "14:00")),
    ],
)
def test_departures_clips_overlap(board, day, local_start, board_name, query, gap):
    calls, _ = board
    result = flights.find_airport_departures("KJFK", day, local_start, "09:00")
    assert result["status"] == "partial" and result["data"] == []
    coverage = result["coverage"]
    assert coverage["complete"] is False
    assert coverage["missing"] == [
        {
            "reason": "outside_window",
            "start": f"{day}T{gap[0]}:00Z",
            "end": f"{day}T{gap[1]}:00Z",
        }
    ]
    path, params = calls[0]
    assert path.endswith("/" + board_name)
    assert coverage["queried"] == {"start": params["start"], "end": params["end"]}
    assert (params["start"], params["end"]) == tuple(f"{day}T{t}:00Z" for t in query)


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("30", 30),
        ("90", 90),
        (None, 60),
        ("bad", 60),
        ("0", 1),
        ("999", 300),
    ],
)
def test_429_cooldown(monkeypatch, header, delay):
    from ifdispatcher.agent import _safe

    monkeypatch.setenv("IFD_PAID_OPERATIONS_ENABLED", "true")
    monkeypatch.setenv("AEROAPI_KEY", "dummy")
    monkeypatch.setattr(flights, "_cache", {})
    monkeypatch.setattr(flights, "_recent", [])
    monkeypatch.setattr(flights, "_cooldown_until", 0.0)
    measured = {}
    monkeypatch.setattr(flights, "event", lambda *args, **kwargs: measured)
    clock = [1000.0]
    sleeps = []
    requests = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": header} if header else {})
        return httpx.Response(200, json={"num_pages": 1})

    monkeypatch.setattr(flights.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(flights.time, "sleep", sleep)
    transport = httpx.MockTransport(respond)
    path = "/airports/KJFK/flights/scheduled_departures"
    message = f"rate_limited: AeroAPI rate limit; retry after {delay} s; no retry performed"
    with pytest.raises(ValueError) as exc:
        flights._get(path, transport=transport)
    assert str(exc.value) == message
    assert measured["outcome"] == "rate_limited"
    assert len(requests) == 1 and not sleeps
    result = _safe(flights._get, path, transport=transport)
    if delay > 60:
        assert result == {"status": "error", "error": message}
        assert len(requests) == 1 and not sleeps
    else:
        assert result == {"num_pages": 1}
        assert len(requests) == 2 and sleeps == [delay]
