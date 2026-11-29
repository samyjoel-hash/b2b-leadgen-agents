import unittest

from leadgen.llm import Agent, AgentError, AgentRefused, AgentSpec, Tool, schema

from fakes import FakeClient, final_json, response, text_block, tool_use


def spec(**kw):
    base = dict(name="t", model="claude-opus-5-5", system="sys",
                tools=[Tool("add", "add numbers", schema({"a": {"type": "integer"}, "b": {"type": "integer"}}),
                            lambda a, b: {"sum": a + b})],
                output_schema=schema({"answer": {"type": "integer"}}))
    base.update(kw)
    return AgentSpec(**base)


class AgentLoopTests(unittest.TestCase):
    def test_tool_round_trip_and_json_output(self):
        client = FakeClient([response([tool_use("add", {"a": 2, "b": 3})], "tool_use"), final_json({"answer": 5})])
        usage = []
        res = Agent(client, spec(), on_usage=lambda m, i, o: usage.append((m, i, o))).run("2+3?")
        self.assertEqual(res.data, {"answer": 5})
        self.assertEqual(res.turns, 2)
        second = client.requests[1]["messages"]
        result = second[-1]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertEqual(result["tool_use_id"], "tu_1")
        self.assertIn('"sum": 5', result["content"])
        self.assertEqual(len(usage), 2)

    def test_request_shape(self):
        client = FakeClient([final_json({"answer": 1})])
        Agent(client, spec(web_search_uses=5)).run("x")
        req = client.requests[0]
        self.assertEqual(req["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", req["betas"])
        self.assertEqual(req["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(req["output_config"]["format"]["type"], "json_schema")
        self.assertIn({"type": "web_search_20260209", "name": "web_search", "max_uses": 5}, req["tools"])
        self.assertNotIn("temperature", req)

    def test_haiku_has_no_fallbacks(self):
        client = FakeClient([final_json({"answer": 1})])
        Agent(client, spec(model="claude-haiku-5-5", tools=[])).run("x")
        self.assertNotIn("fallbacks", client.requests[0])
        self.assertNotIn("tools", client.requests[0])

    def test_tool_error_is_reported_not_raised(self):
        boom = Tool("boom", "fails", schema({}), lambda: 1 / 0)
        client = FakeClient([response([tool_use("boom", {})], "tool_use"), final_json({"answer": 0})])
        Agent(client, spec(tools=[boom])).run("x")
        result = client.requests[1]["messages"][-1]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("ZeroDivisionError", result["content"])

    def test_pause_turn_continues(self):
        client = FakeClient([response([text_block("searching")], "pause_turn"), final_json({"answer": 7})])
        self.assertEqual(Agent(client, spec()).run("x").data["answer"], 7)
        self.assertEqual(len(client.requests), 2)

    def test_refusal_and_limits(self):
        with self.assertRaises(AgentRefused):
            Agent(FakeClient([response([], "refusal")]), spec()).run("x")
        with self.assertRaises(AgentError):
            Agent(FakeClient([response([text_block("{")])]), spec()).run("x")
        loop = [response([tool_use("add", {"a": 1, "b": 1})], "tool_use")] * 5
        with self.assertRaises(AgentError):
            Agent(FakeClient(loop), spec(max_turns=3)).run("x")


if __name__ == "__main__":
    unittest.main()
