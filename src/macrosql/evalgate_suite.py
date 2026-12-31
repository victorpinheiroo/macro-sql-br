"""The golden set as an evalgate suite (https://github.com/victorpinheiroo/evalgate-br).

    uv run evalgate run --suite macrosql.evalgate_suite:MacroSqlSuite --all-models

Each question goes through `ask()` exactly as the API runs it; evalgate owns models, records and
statistics. evalgate is a dev dependency: nothing the app runs imports this module.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from evalgate.suite import Case, Verdict, fingerprint

from macrosql.ask import Answer, Context, ask
from macrosql.golden import load_cases
from macrosql.llm import LLMClient, make_client
from macrosql.plan import PROMPTS, load_prompt
from macrosql.plan_eval import check

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "evals" / "golden.jsonl"
# Asking back and declining: few cases each, so the gate checks them one by one.
CRITICAL = ("clarify", "unavailable", "out_of_scope")


class MacroSqlSuite:
    name = "macro-sql"
    scoring = "1"  # bump when `score` changes; the golden set's content is hashed

    def __init__(self):
        self.version = f"{self.scoring}-{fingerprint(GOLDEN)}"
        self.golden = {c.id: c for c in load_cases(GOLDEN)}
        self.fresh = False  # evalgate sets it to skip the cache
        self._clients: dict[tuple[str, bool], LLMClient] = {}

    def prompts(self) -> dict[str, str]:
        return {
            n: f"{load_prompt(n).version}-{fingerprint(PROMPTS / f'{n}.yml')}"
            for n in ("planner", "freesql")
        }

    def cases(self) -> list[Case]:
        return [
            Case(
                id=c.id,
                input=c.question,
                target={"path": c.expected_path, "values": c.expected},
                meta={"trap": c.trap, "difficulty": c.difficulty},
                critical=c.expected_path in CRITICAL,
            )
            for c in self.golden.values()
        ]

    def client(self, model_id: str) -> LLMClient:
        """evalgate's "provider/model" -> this project's "provider:model".

        One client per model: signing in to Databricks takes seconds, too long to repeat per case.
        """
        key = (model_id, self.fresh)
        if key not in self._clients:
            cache = None if self.fresh else ROOT / ".cache" / "llm"
            self._clients[key] = make_client(model_id.replace("/", ":", 1), cache_dir=cache)
        return self._clients[key]

    def _ask(self, case_id: str, model_id: str) -> Answer:
        c = self.golden[case_id]
        # A context per case: cases run in parallel threads and a DuckDB connection is not shared.
        ctx = Context.from_snapshot(
            ROOT / "data" / "snapshot", self.client(model_id), metrics=ROOT / "metrics"
        )
        try:
            return ask(c.question, ctx, today=c.as_of)
        finally:
            ctx.con.close()

    async def solve(self, case: Case, model_id: str) -> dict:
        a = await asyncio.to_thread(self._ask, case.id, model_id)
        if a.path == "error" and (a.message or "").startswith("planner unavailable"):
            raise RuntimeError(a.message)  # provider failure: retried, not a wrong answer
        return a.model_dump(mode="json")

    def score(self, case: Case, output: dict) -> Verdict:
        a = Answer.model_validate(output)
        correct, value = check(self.golden[case.id], a)
        return Verdict(
            correct=correct,
            score=float(correct),
            answer=a.path if value is None else f"{a.path}: {value:.4f}",
            detail={
                "route_ok": a.path == case.target["path"],
                "expected": case.target,
                "value": value,
                "plan": a.plan.model_dump(mode="json") if a.plan else None,
                "sql": a.sql if a.path in ("free_sql", "error") else None,
                "message": a.message,
            },
            latency_ms=a.llm_latency_ms or None,
        )
