"""Tests for joke_eval.py: heuristics, Elo/analytics, arena matchmaker, and HTTP API + mock LLM."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools import joke_eval


class UnitTests(unittest.TestCase):
    def test_analyze_joke_heuristics(self) -> None:
        clean = joke_eval.analyze_joke("My gym membership is just a monthly donation to a building I drive past.")
        self.assertTrue(clean["format_clean"])
        self.assertEqual(clean["cliche_hits"], [])
        self.assertGreater(clean["words"], 10)

        bloated = joke_eval.analyze_joke(
            "Sure! Here's a joke: Why don't scientists trust atoms? Because they make up everything!\nExplanation: It's a pun."
        )
        self.assertFalse(bloated["format_clean"])
        self.assertTrue(bloated["has_preamble"])
        self.assertTrue(bloated["has_explanation"])
        self.assertIn("atoms_make_up", bloated["cliche_hits"])

        dev_cliche = joke_eval.analyze_joke("That crash? Relax, it's a feature, not a bug.")
        self.assertIn("feature_not_bug", dev_cliche["cliche_hits"])

    def test_elo_and_analytics_and_diversity(self) -> None:
        run = {
            "id": "r1",
            "name": "Test Run",
            "created_at": 1.0,
            "status": "completed",
            "samples": 2,
            "system_prompts": [
                {"id": "sp1", "name": "Minimal"},
                {"id": "sp2", "name": "Standup"},
            ],
            "models": [
                {"id": "m1", "label": "Model A", "model_id": "mock/a"},
                {"id": "m2", "label": "Model B", "model_id": "mock/b"},
            ],
            "test_prompts": [
                {"id": "tp1", "category": "One-Liner", "lang": "en", "prompt": "Gym joke"},
            ],
            "results": {
                "c1": {
                    "id": "c1", "sys_prompt_id": "sp1", "model_id": "m1", "test_prompt_id": "tp1", "sample_idx": 0,
                    "status": "done", "text": "Why did the chicken cross the road?", "ms": 400,
                    "usage": {"completion_tokens": 12, "cost": 0.001},
                    "heuristics": joke_eval.analyze_joke("Why did the chicken cross the road?"),
                    "human": {"funniness": 2, "originality": 1, "timing": 2, "adherence": 3, "overall": 2.0},
                    "judge": {"funniness": 3, "originality": 3, "timing": 3, "adherence": 3, "overall": 3.0},
                },
                "c2": {
                    "id": "c2", "sys_prompt_id": "sp1", "model_id": "m1", "test_prompt_id": "tp1", "sample_idx": 1,
                    "status": "done", "text": "Why did the chicken cross the road?", "ms": 450,
                    "usage": {"completion_tokens": 12, "cost": 0.001},
                    "heuristics": joke_eval.analyze_joke("Why did the chicken cross the road?"),
                    "human": None,
                    "judge": {"funniness": 2, "originality": 1, "timing": 2, "adherence": 3, "overall": 2.0},
                },
                "c3": {
                    "id": "c3", "sys_prompt_id": "sp2", "model_id": "m2", "test_prompt_id": "tp1", "sample_idx": 0,
                    "status": "done", "text": "I bought running shoes so my closet looks more athletic.", "ms": 600,
                    "usage": {"completion_tokens": 18, "cost": 0.002},
                    "heuristics": joke_eval.analyze_joke("I bought running shoes so my closet looks more athletic."),
                    "human": {"funniness": 5, "originality": 5, "timing": 5, "adherence": 5, "overall": 5.0},
                    "judge": {"funniness": 4, "originality": 5, "timing": 5, "adherence": 5, "overall": 4.75},
                },
            },
            "votes": [
                {"id": "v1", "at": 2.0, "test_prompt_id": "tp1", "left_id": "c1", "right_id": "c3", "winner": "right"},
            ],
        }

        combined = joke_eval.compute_analytics(run, source="combined")
        self.assertEqual(combined["matrix"]["sp2"]["m2"]["overall"], 5.0)
        self.assertEqual(combined["matrix"]["sp1"]["m1"]["overall"], 2.0)
        # Identical samples -> 0% diversity for sp1::m1
        self.assertEqual(combined["matrix"]["sp1"]["m1"]["diversity_pct"], 0.0)
        self.assertGreater(combined["matrix"]["sp2"]["m2"]["elo"], combined["matrix"]["sp1"]["m1"]["elo"])

        judge_only = joke_eval.compute_analytics(run, source="judge")
        self.assertEqual(judge_only["matrix"]["sp2"]["m2"]["overall"], 4.75)

        human_only = joke_eval.compute_analytics(run, source="human")
        self.assertEqual(human_only["matrix"]["sp1"]["m1"]["scored"], 1)

    def test_arena_matchmaker_modes(self) -> None:
        run = {
            "system_prompts": [{"id": "sp1", "name": "A"}, {"id": "sp2", "name": "B"}],
            "models": [{"id": "m1", "label": "M1"}, {"id": "m2", "label": "M2"}],
            "test_prompts": [{"id": "tp1", "category": "Tech", "prompt": "p"}],
            "results": {
                "a": {"id": "a", "sys_prompt_id": "sp1", "model_id": "m1", "test_prompt_id": "tp1", "status": "done", "text": "joke 1"},
                "b": {"id": "b", "sys_prompt_id": "sp2", "model_id": "m1", "test_prompt_id": "tp1", "status": "done", "text": "joke 2"},
                "c": {"id": "c", "sys_prompt_id": "sp1", "model_id": "m2", "test_prompt_id": "tp1", "status": "done", "text": "joke 3"},
            },
            "votes": [],
        }
        p_pair = joke_eval.pick_arena_pair(run, mode="prompts")
        self.assertIsNotNone(p_pair)
        self.assertEqual({p_pair["left"]["id"], p_pair["right"]["id"]}, {"a", "b"})

        m_pair = joke_eval.pick_arena_pair(run, mode="models")
        self.assertIsNotNone(m_pair)
        self.assertEqual({m_pair["left"]["id"], m_pair["right"]["id"]}, {"a", "c"})

    def test_parse_json_object(self) -> None:
        raw = '```json\n{"funniness": 4, "originality": 5, "timing": 4, "adherence": 5, "verdict": "sharp", "critique": "Clean pivot."}\n```'
        d = joke_eval.parse_json_object(raw)
        self.assertEqual(d["originality"], 5)


class IntegrationAPITests(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmp = tempfile.TemporaryDirectory()

        # Spin up a tiny mock OpenAI-compatible server on an ephemeral local port
        mock_app = web.Application()

        async def mock_models(request: web.Request) -> web.Response:
            return web.json_response({"data": [{"id": "mock-fast"}, {"id": "mock-smart"}]})

        async def mock_chat(request: web.Request) -> web.Response:
            body = await request.json()
            model = body.get("model", "mock")
            sys_msg = next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
            if "Return ONLY valid JSON" in sys_msg:
                content = json.dumps({
                    "funniness": 4, "originality": 5, "timing": 4, "adherence": 5,
                    "verdict": "tight punch", "critique": "Lands cleanly without over-explaining.",
                })
            else:
                content = f"[{model}] My smart bulb requires a firmware update just to stay off."
            return web.json_response({
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 16, "total_tokens": 58},
            })

        mock_app.router.add_get("/v1/models", mock_models)
        mock_app.router.add_post("/v1/chat/completions", mock_chat)
        self._mock_runner = web.AppRunner(mock_app)
        await self._mock_runner.setup()
        self._mock_site = web.TCPSite(self._mock_runner, "127.0.0.1", 0)
        await self._mock_site.start()
        port = self._mock_site._server.sockets[0].getsockname()[1]

        cfg_path = os.path.join(self._tmp.name, "config.yaml")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(
                f"providers:\n  mock:\n    base_url: http://127.0.0.1:{port}/v1\n    api_key: test-key\n"
                f"models:\n  mock/mock-fast:\n    temperature: 0.8\n"
            )

        joke_eval._clients.clear()
        self.store = joke_eval.EvalStore(data_dir=os.path.join(self._tmp.name, "eval_data"), config_path=cfg_path)
        self.store.workspace["models"].append(
            {"id": "m_2", "label": "Mock Smart", "model_id": "mock/mock-smart", "params": {}, "notes": ""}
        )
        self.store.save_workspace()
        return joke_eval.make_app(self.store)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        await self._mock_runner.cleanup()
        self._tmp.cleanup()

    async def test_end_to_end_benchmark_flow(self) -> None:
        # 1. Serve HTML and bootstrap
        r_html = await self.client.get("/")
        self.assertEqual(r_html.status, 200)
        html = await r_html.text()
        self.assertIn("Joke Eval", html)

        r_boot = await self.client.get("/api/bootstrap")
        self.assertEqual(r_boot.status, 200)
        boot = await r_boot.json()
        self.assertEqual(boot["providers"][0]["name"], "mock")

        # 2. Browse provider models & ping test
        r_mods = await self.client.get("/api/providers/mock/models")
        self.assertEqual(r_mods.status, 200)
        self.assertIn("mock/mock-fast", (await r_mods.json())["models"])

        r_ping = await self.client.post("/api/models/test", json={"model_id": "mock/mock-fast", "params": {}})
        self.assertEqual(r_ping.status, 200)
        self.assertTrue((await r_ping.json())["ok"])

        # 3. Import bee.py prompts
        r_bee = await self.client.post("/api/workspace/import-bee")
        self.assertEqual(r_bee.status, 200)
        self.assertEqual((await r_bee.json())["added"], 2)

        # 4. Launch a 2 prompts x 2 models x 1 test prompt run
        sp_ids = [s["id"] for s in boot["workspace"]["system_prompts"][:2]]
        m_ids = [m["id"] for m in boot["workspace"]["models"][:2]]
        tp_ids = [boot["workspace"]["test_prompts"][0]["id"]]
        r_run = await self.client.post(
            "/api/runs",
            json={"name": "E2E Matrix", "sys_prompt_ids": sp_ids, "model_ids": m_ids, "test_prompt_ids": tp_ids, "samples": 1, "concurrency": 4},
        )
        self.assertEqual(r_run.status, 200)
        run_id = (await r_run.json())["run_id"]
        await self.store.active_tasks[run_id]

        # Verify all 4 cells finished
        r_get = await self.client.get(f"/api/runs/{run_id}")
        data = await r_get.json()
        self.assertEqual(data["summary"]["done"], 4)
        self.assertEqual(data["summary"]["errors"], 0)

        # 5. Run LLM Judge
        r_judge = await self.client.post(f"/api/runs/{run_id}/judge", json={"only_unjudged": True})
        self.assertEqual(r_judge.status, 200)
        await self.store.judge_tasks[run_id]

        r_get2 = await self.client.get(f"/api/runs/{run_id}")
        data2 = await r_get2.json()
        self.assertEqual(data2["summary"]["judged"], 4)
        self.assertEqual(data2["analytics"]["summary"]["overall"], 4.5)

        # 6. Human rating override
        first_cid = next(iter(data2["run"]["results"]))
        r_rate = await self.client.post(
            f"/api/runs/{run_id}/cells/{first_cid}/rate",
            json={"funniness": 5, "originality": 5, "timing": 5, "adherence": 5, "note": "great!"},
        )
        self.assertEqual(r_rate.status, 200)
        self.assertEqual((await r_rate.json())["cell"]["human"]["overall"], 5.0)

        # 7. Blind Arena matchup + vote + undo
        r_pair = await self.client.get(f"/api/runs/{run_id}/arena/next?mode=models")
        pair = (await r_pair.json())["pair"]
        self.assertIsNotNone(pair)

        r_vote = await self.client.post(
            f"/api/runs/{run_id}/arena/vote",
            json={"left_id": pair["left"]["id"], "right_id": pair["right"]["id"], "winner": "left"},
        )
        vote_res = await r_vote.json()
        self.assertTrue(vote_res["ok"])
        self.assertIn("left", vote_res["reveal"])
        self.assertEqual(vote_res["summary"]["votes"], 1)

        # 8. Export CSV and JSON
        r_csv = await self.client.get(f"/api/runs/{run_id}/export?format=csv")
        self.assertEqual(r_csv.status, 200)
        self.assertIn("judge_critique", await r_csv.text())

        r_json = await self.client.get(f"/api/runs/{run_id}/export?format=json")
        self.assertEqual(r_json.status, 200)
        self.assertIn("analytics", await r_json.json())

        # 9. Undo vote & delete run
        r_undo = await self.client.post(f"/api/runs/{run_id}/arena/undo")
        self.assertEqual((await r_undo.json())["summary"]["votes"], 0)

        r_del = await self.client.delete(f"/api/runs/{run_id}")
        self.assertEqual(r_del.status, 200)


if __name__ == "__main__":
    unittest.main()
