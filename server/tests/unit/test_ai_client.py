import json
import logging

import httpx
import pytest

from quinio_server.api.ai_schemas import BookInsightPayload
from quinio_server.core.ai.client import AIClient, ProviderParseError, ProviderTimeout


def _make_chat_response(content: str) -> dict:
    return {
        "id": "x",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "model": "test-model",
    }


@pytest.mark.asyncio
async def test_chat_structured_returns_validated_payload():
    payload = {
        "schema_version": 2,
        "intro": "A foundational sci-fi novel.",
        "confidence": "high",
    }
    handler = httpx.MockTransport(
        lambda req: httpx.Response(200, json=_make_chat_response(json.dumps(payload)))
    )
    client = AIClient(
        base_url="http://fake/v1",
        api_key="k",
        model="test-model",
        transport=handler,
    )
    result = await client.chat_structured(
        system="sys",
        user="usr",
        schema=BookInsightPayload,
        timeout_s=5.0,
    )
    assert isinstance(result, BookInsightPayload)
    assert result.intro == "A foundational sci-fi novel."


@pytest.mark.asyncio
async def test_chat_structured_retries_once_on_validation_error():
    bad = {"schema_version": 2, "intro": 42}  # intro must be str|None
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body["messages"][-1]["content"])  # remember the last user-side message
        content = json.dumps(bad if len(seen) == 1 else good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    out = await client.chat_structured(
        system="s", user="u", schema=BookInsightPayload, timeout_s=5.0
    )
    assert out.intro == "ok"
    assert len(seen) == 2
    assert "validation" in seen[1].lower()


@pytest.mark.asyncio
async def test_chat_structured_raises_after_two_validation_failures():
    bad = {"schema_version": 2, "intro": 42}
    handler = httpx.MockTransport(
        lambda req: httpx.Response(200, json=_make_chat_response(json.dumps(bad)))
    )
    client = AIClient(base_url="http://fake/v1", api_key=None, model="m", transport=handler)
    with pytest.raises(ProviderParseError):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)


@pytest.mark.asyncio
async def test_chat_structured_translates_timeout():
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("boom")

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ProviderTimeout):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=0.5)


@pytest.mark.asyncio
async def test_authorization_header_sent_when_key_present():
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key="sk-abc",
        model="m",
        transport=httpx.MockTransport(handler),
    )
    await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)
    assert seen["auth"] == "Bearer sk-abc"


@pytest.mark.asyncio
async def test_no_auth_header_when_key_absent():
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)
    assert seen["auth"] is None


@pytest.mark.asyncio
async def test_4xx_raises_provider_rejected_with_status():
    from quinio_server.core.ai.client import ProviderRejected

    handler = httpx.MockTransport(lambda req: httpx.Response(429, json={"error": "rate_limited"}))
    client = AIClient(base_url="http://fake/v1", api_key=None, model="m", transport=handler)
    with pytest.raises(ProviderRejected) as exc:
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_5xx_raises_provider_unreachable():
    from quinio_server.core.ai.client import ProviderUnreachable

    handler = httpx.MockTransport(lambda req: httpx.Response(503, text="upstream down"))
    client = AIClient(base_url="http://fake/v1", api_key=None, model="m", transport=handler)
    with pytest.raises(ProviderUnreachable):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)


@pytest.mark.asyncio
async def test_connect_timeout_is_unreachable_not_slow():
    """A firewall or a wrong host fails the 10 s connect phase (issue #102).
    That is not the model being slow, so it must not point at the timeout."""
    from quinio_server.core.ai.client import ProviderUnreachable

    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("simulated")

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ProviderUnreachable):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)


def _bodies(requests: list[httpx.Request]) -> list[dict]:
    return [json.loads(r.content) for r in requests]


@pytest.mark.asyncio
async def test_schema_is_enforced_by_the_provider_not_pasted_into_the_prompt():
    """Issue #102: a 1B model handed a schema in the prompt echoed the schema back.

    The schema now travels in ``response_format``, where the provider can
    constrain the tokens, and the system prompt no longer carries it.
    """
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    body = _bodies(seen)[0]
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == "BookInsightPayload"
    assert fmt["json_schema"]["strict"] is True
    assert fmt["json_schema"]["schema"] == BookInsightPayload.model_json_schema()
    system_content = body["messages"][0]["content"]
    assert "properties" not in system_content
    assert "$defs" not in system_content


@pytest.mark.asyncio
async def test_provider_that_cannot_do_json_schema_falls_back_to_json_object():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if len(seen) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "response_format.type 'json_schema' is not supported"}},
            )
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    out = await client.chat_structured(
        system="s", user="u", schema=BookInsightPayload, timeout_s=5.0
    )
    assert isinstance(out, BookInsightPayload)

    bodies = _bodies(seen)
    assert len(bodies) == 2
    assert bodies[0]["response_format"]["type"] == "json_schema"
    assert bodies[1]["response_format"] == {"type": "json_object"}
    assert "properties" in bodies[1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_provider_that_refuses_json_object_too_gets_no_response_format():
    # Anthropic's OpenAI-compatible endpoint, verbatim: it refuses schemas with
    # free-form maps under strict mode, and refuses every non-json_schema type.
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        fmt = json.loads(req.content).get("response_format")
        if fmt and fmt["type"] == "json_schema":
            message = (
                "response_format.json_schema.schema: For 'object' type, "
                "'additionalProperties: object' is not supported."
            )
        elif fmt:
            message = "response_format.type: Input should be 'json_schema'"
        else:
            return httpx.Response(
                200,
                json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
            )
        return httpx.Response(
            400, json={"error": {"code": "invalid_request_error", "message": message}}
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    for _ in range(2):
        out = await client.chat_structured(
            system="s", user="u", schema=BookInsightPayload, timeout_s=5.0
        )
        assert isinstance(out, BookInsightPayload)

    bodies = _bodies(seen)
    modes = [b.get("response_format", {}).get("type") for b in bodies]
    assert modes == ["json_schema", "json_object", None, None]
    assert "properties" in bodies[2]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_the_downgrade_is_remembered_so_the_next_call_skips_the_probe():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = json.loads(req.content)
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": "unknown parameter: response_format"})
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    for _ in range(2):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    modes = [b["response_format"]["type"] for b in _bodies(seen)]
    assert modes == ["json_schema", "json_object", "json_object"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (401, {"error": {"message": "invalid api key"}}),
        (404, {"error": {"message": 'model "llama3.2:1b" not found, try pulling it first'}}),
        (429, {"error": "rate limited"}),
    ],
)
async def test_a_real_rejection_is_never_mistaken_for_a_missing_mode(status, payload):
    from quinio_server.core.ai.client import ProviderRejected

    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(status, json=payload)

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ProviderRejected) as exc:
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)
    assert exc.value.status_code == status
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_malformed_output_retries_in_place_without_downgrading():
    """A provider that accepts the mode but answers badly keeps the retry path."""
    seen: list[httpx.Request] = []
    bad = {"schema_version": 2, "intro": 42}
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        content = json.dumps(bad if len(seen) == 1 else good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    out = await client.chat_structured(
        system="s", user="u", schema=BookInsightPayload, timeout_s=5.0
    )
    assert out.intro == "ok"
    modes = [b["response_format"]["type"] for b in _bodies(seen)]
    assert modes == ["json_schema", "json_schema"]


def _schema_in_prompt(body: dict) -> bool:
    return "properties" in body["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_provider_that_ignores_the_schema_gets_it_in_the_prompt(caplog):
    """Ollama's cloud models accept json_schema mode, answer 200 and never apply it.

    The model then invents its own shape, which a provider that enforced the
    schema could not have produced. The retry spells the schema out in the
    prompt and still asks in json_schema mode.
    """
    seen: list[httpx.Request] = []
    invented = {"title": "Dune", "author": {"name": "Frank Herbert"}}
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        content = json.dumps(invented if len(seen) == 1 else good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.INFO, logger="quinio_server.core.ai.client"):
        out = await client.chat_structured(
            system="s", user="u", schema=BookInsightPayload, timeout_s=5.0
        )

    assert out.intro == "ok"
    bodies = _bodies(seen)
    assert [b["response_format"]["type"] for b in bodies] == ["json_schema", "json_schema"]
    assert [_schema_in_prompt(b) for b in bodies] == [False, True]
    assert "ai.client.schema_in_prompt" in caplog.text


@pytest.mark.asyncio
async def test_once_the_schema_was_ignored_every_later_call_spells_it_out():
    seen: list[httpx.Request] = []
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        content = json.dumps({"title": "Dune"} if len(seen) == 1 else good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    for _ in range(2):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    assert [_schema_in_prompt(b) for b in _bodies(seen)] == [False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_answer",
    [
        json.dumps({"schema_version": 2, "intro": 42}),
        '{"schema_version": 2, "intro": "cut off in the middle of a sent',
    ],
    ids=["wrong-value", "cut-off"],
)
async def test_a_slip_inside_the_schema_keeps_the_prompt_short(first_answer):
    """Only a missing key or a key the schema forbids proves it was ignored.

    Those are the two things any enforcing runtime rules out. A wrong value or a
    cut-off answer is left to the retry's error message, because spelling the
    schema out roughly triples every later prompt, and a CPU-only model pays
    for that in seconds.
    """
    seen: list[httpx.Request] = []
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        content = first_answer if len(seen) == 1 else json.dumps(good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    for _ in range(2):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    assert [_schema_in_prompt(b) for b in _bodies(seen)] == [False, False, False]


@pytest.mark.asyncio
async def test_validation_retry_log_carries_no_provider_output(caplog):
    """The operator log gets facts, not the model's answer (issue #102)."""
    marker = "LEAKED-PROVIDER-TEXT"
    bad = {"schema_version": 2, "intro": {"note": marker}}
    good = {"schema_version": 2, "intro": "ok", "confidence": "low"}
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        content = json.dumps(bad if calls["n"] == 1 else good)
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.INFO, logger="quinio_server.core.ai.client"):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "ai.client.validation_retry" in logged
    assert "error_class=ValidationError" in logged
    assert "errors=1" in logged
    assert marker not in logged
    assert "input_value" not in logged


@pytest.mark.asyncio
async def test_parse_failure_names_kinds_but_never_provider_output(caplog):
    """Both failed attempts are diagnosable from the log and the exception
    (issue #102), and neither carries a byte of what the model wrote."""
    marker = "LEAKED-PROVIDER-TEXT"
    answers = [
        # Cut off mid-string, the way a model that runs out of tokens answers.
        '{"schema_version": 2, "intro": "' + marker,
        # Wrong type, an invented key and a free-form dict key, all carrying the marker.
        json.dumps(
            {
                "schema_version": 2,
                "intro": {"note": marker},
                marker: 1,
                "theme_analysis": {marker: 5},
            }
        ),
    ]
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        content = answers[calls["n"]]
        calls["n"] += 1
        return httpx.Response(200, json=_make_chat_response(content))

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with (
        caplog.at_level(logging.INFO, logger="quinio_server.core.ai.client"),
        pytest.raises(ProviderParseError) as exc,
    ):
        await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    message = str(exc.value)
    for text in (logged, message):
        assert marker not in text
        assert "input_value" not in text
        assert "json_invalid@root[EOF while parsing a string" in text
        assert "string_type@intro" in text
        assert "extra_forbidden@*" in text
        assert "string_type@theme_analysis.*" in text
    assert "ai.client.validation_retry" in logged
    assert "ai.client.validation_failed" in logged
    assert f"chars={len(answers[0])}" in logged
    assert f"chars={len(answers[1])}" in logged
    # Nothing chained either: a traceback would print the ValidationError in full.
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, 0.2),
        ({"temperature": None}, None),
        ({"temperature": 0.0}, 0.0),
        ({"temperature": 0.7}, 0.7),
    ],
)
@pytest.mark.asyncio
async def test_chat_structured_sends_optional_temperature(kwargs, expected):
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json=_make_chat_response(json.dumps({"schema_version": 2, "confidence": "low"})),
        )

    client = AIClient(
        base_url="http://fake/v1",
        api_key=None,
        model="m",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )
    await client.chat_structured(system="s", user="u", schema=BookInsightPayload, timeout_s=5.0)

    body = json.loads(seen[0].content)
    if expected is None:
        assert "temperature" not in body
    else:
        assert body["temperature"] == expected
