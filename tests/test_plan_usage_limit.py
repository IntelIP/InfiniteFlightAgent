import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import browserbase
import httpx
import openai
import pytest

from ifdispatcher import agent, progress, remote
from ifdispatcher.siwc import is_plan_usage_limit


def status_error(error_type, status, body, message="request failed"):
    response = httpx.Response(status, request=httpx.Request("POST", "https://test.invalid"))
    return error_type(message, response=response, body=body)


@pytest.mark.parametrize(
    "error,expected",
    [
        (status_error(openai.RateLimitError, 429, {"code": "usage_limit_reached"}), True),
        (status_error(openai.APIStatusError, 429, {}, "You have hit your usage limit."), True),
        (
            status_error(openai.RateLimitError, 429, {"error": {"type": "usage_limit_reached"}}),
            True,
        ),
        (status_error(openai.RateLimitError, 429, {"code": "rate_limit_exceeded"}), False),
        (status_error(openai.AuthenticationError, 401, {"message": "usage limit reached"}), False),
        (status_error(browserbase.RateLimitError, 429, {"message": "Usage limit reached"}), False),
        (TimeoutError("usage limit reached"), False),
    ],
)
def test_classifier(error, expected):
    assert is_plan_usage_limit(error) is expected


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
def test_wrapped_plan_error(link):
    wrapper = RuntimeError("model failed")
    setattr(
        wrapper, link, status_error(openai.RateLimitError, 429, {"message": "Usage limit reached"})
    )
    assert is_plan_usage_limit(wrapper)


@pytest.fixture
def limited_agent():
    fake = Mock()
    fake.get_state.return_value = SimpleNamespace(values={})
    fake.invoke.side_effect = status_error(
        openai.RateLimitError, 429, {"code": "usage_limit_reached"}
    )
    return fake


def test_remote_pauses_and_keeps_result_after_restart(monkeypatch, limited_agent):
    monkeypatch.setattr(remote, "_get_agent", lambda: limited_agent)
    monkeypatch.setattr(remote, "paid_operations_enabled", lambda: True)
    monkeypatch.setattr(remote.observability, "trace_link", lambda rid: {"run_id": rid})
    thread = "plan-limit"
    result = asyncio.run(remote.plan_flight("continue", thread))
    assert result["status"] == "paused"
    assert result["reason_code"] == "chatgpt_plan_usage_limit"
    assert result["reason"] == "The trip is paused because the ChatGPT plan hit its usage limit."
    assert (
        result["next"] == "Completed legs are kept. Try again after the plan's usage limit resets."
    )
    record = progress.read(thread)
    assert record["status"] == "paused" and record["finished_at"]
    assert result["trace"] == record["trace"] == {"run_id": result["run_id"]}
    monkeypatch.delitem(remote._turns, thread)
    assert asyncio.run(remote.turn_status(thread)) == result
    limited_agent.invoke.assert_called_once()


def test_cli_prints_pause_and_prompts_again(monkeypatch, capsys, limited_agent):
    monkeypatch.setattr("sys.argv", ["ifd-chat"])
    monkeypatch.setattr(agent, "checkpointer", lambda: None)
    monkeypatch.setattr(agent, "export_tracing_settings", lambda: None)
    monkeypatch.setattr(agent, "build_agent", lambda checkpointer: limited_agent)
    prompt = Mock(side_effect=["continue", EOFError()])
    monkeypatch.setattr("builtins.input", prompt)
    agent.main()
    assert (
        "The trip is paused because the ChatGPT plan hit its usage limit."
        in capsys.readouterr().out
    )
    assert [call.args for call in prompt.call_args_list] == [("\nyou> ",), ("\nyou> ",)]
    limited_agent.invoke.assert_called_once()
