"""SPEC-003.1 SDK compatibility audit: how the pinned Anthropic SDK behaves, offline.

Every call goes to an in-memory transport; no request leaves the process. These pin the facts a
SPEC-003 adapter relies on, so an SDK upgrade that changes one fails here.
"""

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import anthropic
import httpx2
import pytest
from anthropic.types.beta import BetaManagedAgentsModelConfigParams

ROOT = Path(__file__).parents[2]
CALLS = {
    "messages": lambda c: c.messages.create(
        model="model", max_tokens=16, messages=[{"role": "user", "content": "x"}]
    ),
    "session": lambda c: c.beta.sessions.create(
        agent="agent_1", environment_id="env_1"
    ),
    "event": lambda c: c.beta.sessions.events.send(
        "sesn_1", events=[{"type": "user.interrupt"}]
    ),
}


def failing(status=None, headers=(), **options):
    """A client whose every request fails, and the requests it sent."""
    seen = []

    def handle(request):
        seen.append(request)
        if status is None:
            raise httpx2.ReadTimeout("no reply", request=request)
        # retry-after-ms keeps the SDK's own backoff out of the test time.
        return httpx2.Response(
            status, headers={"retry-after-ms": "1", **dict(headers)}, json={}
        )

    client = anthropic.Anthropic(
        api_key="not-a-key",
        base_url="http://provider.invalid",
        http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handle)
        ),
        **options,
    )
    return client, seen


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("status", [None, 408, 409, 429, 500])
def test_the_default_client_repeats_a_post_without_an_idempotency_key(call, status):
    client, seen = failing(status)
    with pytest.raises(anthropic.APIError):
        CALLS[call](client)
    assert len(seen) == 3
    assert {(r.method, r.content) for r in seen} == {("POST", seen[0].content)}
    assert not any("idempotency" in name for r in seen for name in r.headers)


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("status", [None, 408, 409, 429, 500, 529])
def test_max_retries_zero_sends_exactly_one_request(call, status):
    client, seen = failing(status, max_retries=0)
    with pytest.raises(anthropic.APIError):
        CALLS[call](client)
    assert len(seen) == 1


def test_a_server_asking_for_a_retry_cannot_override_max_retries_zero():
    client, seen = failing(429, {"x-should-retry": "true"}, max_retries=0)
    with pytest.raises(anthropic.RateLimitError):
        CALLS["messages"](client)
    assert len(seen) == 1


def test_the_providers_wait_stays_readable_on_the_error():
    client, _ = failing(429, {"retry-after": "7"}, max_retries=0)
    with pytest.raises(anthropic.RateLimitError) as caught:
        CALLS["messages"](client)
    assert caught.value.response.headers["retry-after"] == "7"


def test_a_managed_agent_model_takes_no_sampling_setting_or_output_cap():
    assert set(BetaManagedAgentsModelConfigParams.__annotations__) == {
        "id",
        "effort",
        "speed",
        "inference_geo",
    }


PROVIDER_PACKAGES = {
    "anthropic",
    "boto3",
    "claude_agent_sdk",
    "cohere",
    "google",
    "google_genai",
    "google_generativeai",
    "groq",
    "langchain_anthropic",
    "langchain_aws",
    "langchain_cohere",
    "langchain_google_genai",
    "langchain_google_vertexai",
    "langchain_groq",
    "langchain_mistralai",
    "langchain_openai",
    "litellm",
    "mistralai",
    "ollama",
    "openai",
}
# Required before SPEC-003 and imported by nothing under src/.
UNUSED_DEPENDENCIES = {"langchain_groq"}
ADAPTER_MODULES = {
    Path("providers/anthropic_messages.py")
}  # the only code that may import its SDK


def test_the_core_runtime_loads_no_provider_sdk():
    """SPEC-003 section 6: activation is gated, and no vendor SDK is required to run the core.

    Static imports only. 003.3 exempts its adapter module here, and nothing else.
    """
    imported = set()
    for path in (ROOT / "src" / "navora").rglob("*.py"):
        if path.relative_to(ROOT / "src" / "navora") in ADAPTER_MODULES:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {name.name.split(".")[0] for name in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert not imported & PROVIDER_PACKAGES
    required = {
        re.match(r"[\w.-]+", d)[0].lower().replace("-", "_")
        for d in project["dependencies"]
    }
    assert not required & (PROVIDER_PACKAGES - UNUSED_DEPENDENCIES)
    # The SDK stays an optional extra (D4, P02).
    assert project["optional-dependencies"]["anthropic"][0].startswith("anthropic")


def test_the_core_runs_without_the_sdk_and_the_adapter_says_which_extra_it_needs():
    """P02: with the SDK unimportable, the core still loads, and only the adapter refuses, by name."""
    code = (
        "import sys; sys.modules['anthropic'] = None; sys.modules['httpx2'] = None\n"
        "import navora.demo, navora.graph.runtime, navora.graph.baml_adapter\n"
        "try:\n"
        "    import navora.providers.anthropic_messages\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert "'anthropic' extra" in done.stdout
