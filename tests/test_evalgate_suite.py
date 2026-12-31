"""The evalgate adapter, offline: real golden set, layer and runner; scripted model."""

import json

import httpx
import pytest
from evalgate.runner import run
from evalgate.store import Store

from macrosql.evalgate_suite import MacroSqlSuite
from macrosql.llm import CachedClient, GeminiClient, Message, Response, parse_json
from macrosql.plan import PlannerOutput


class Scripted:
    """Answers with the golden plan, except for the cases it is told to get wrong or fail."""

    provider, model = "fake", "fake-1"

    def __init__(self, golden, wrong=(), down=()):
        self.golden = {c.question: c for c in golden.values()}
        self.wrong, self.down = wrong, down

    def complete(self, messages, schema=None, tools=None, cache_key=None):
        c = self.golden[messages[-1].content]
        if c.id in self.down:
            raise httpx.ConnectError("down")
        plan = c.plan.model_dump(mode="json")
        if c.id in self.wrong:
            plan |= {"start": "2015-01-01", "end": "2015-12-31"}
        text = json.dumps({"action": "answer", "options": [], **plan})
        parsed, err = parse_json(text, schema)
        return Response(
            text=text, parsed=parsed, parse_error=err, provider="f", model="f", latency_ms=11
        )


def test_runner_scores_the_real_pipeline(tmp_path):
    s = MacroSqlSuite()
    s.client = lambda model_id: Scripted(s.golden, wrong={"g02"}, down={"g03"})
    db = tmp_path / "runs.sqlite"
    r = run(s, "mockllm/model", db=db, limit=4)  # g01-g04: IPCA by year
    assert (r.total, r.correct, r.errors) == (4, 2, 1)
    rows = Store(db).results(r.run_id)
    assert rows["g01"]["correct"] == 1 and rows["g01"]["latency_ms"] == 11
    assert rows["g02"]["correct"] == 0 and rows["g02"]["error"] is None
    assert rows["g03"]["correct"] is None  # provider down: no verdict, retried on resume


def test_every_golden_case_is_exposed_with_unique_ids():
    s = MacroSqlSuite()
    assert len({c.id for c in s.cases()}) == len(s.golden) == 43
    assert set(s.prompts()) == {"planner", "freesql"}


def test_gemini_client_speaks_the_openai_payload(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-value")
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content), auth=req.headers["authorization"], url=str(req.url))
        content = '{"action":"clarify","metrics":[],"start":"","end":"","options":["a"]}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    c = GeminiClient("gemini-x")
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    r = c.complete([Message(role="user", content="oi")], schema=PlannerOutput)
    assert r.parsed["action"] == "clarify" and r.provider == "google"
    assert seen["model"] == "gemini-x" and seen["auth"] == "Bearer test-value"
    assert seen["url"].startswith("https://generativelanguage.googleapis.com/")


def test_gemini_client_needs_a_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(KeyError):
        GeminiClient("gemini-x")


def test_asking_back_and_declining_are_critical():
    assert sum(c.critical for c in MacroSqlSuite().cases()) == 9


def test_a_second_attempt_bypasses_the_cache(monkeypatch):
    class Offline:
        provider, model = "databricks", "x"

        def __init__(self, model):
            pass

    monkeypatch.setattr("macrosql.llm.CLIENTS", {"databricks": Offline})
    s = MacroSqlSuite()
    assert isinstance(s.client("databricks/x"), CachedClient)
    s.fresh = True
    assert isinstance(s.client("databricks/x"), Offline)
