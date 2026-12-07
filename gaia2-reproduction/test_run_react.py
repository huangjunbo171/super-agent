"""Offline checks for the baseline transport and effective agent budget."""

import os
import io
import json
import sys
import unittest
from collections import Counter
from contextlib import redirect_stderr
from threading import Lock
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import run_react
from are.simulation.agents.agent_builder import AgentBuilder
from are.simulation.agents.are_simulation_agent_config import (
    ARESimulationReactAgentConfig,
    ARESimulationReactBaseAgentConfig,
    LLMEngineConfig,
)
from are.simulation.agents.default_agent import agent_factory
from are.simulation.agents.llm.litellm.litellm_engine import LiteLLMEngine, LiteLLMModelConfig
from are.simulation.agents.llm.llm_engine_builder import LLMEngineBuilder
from are.simulation.time_manager import TimeManager
from are.simulation.agents.llm.litellm import litellm_engine
from litellm.types.utils import ModelResponse


class BaselineRuntimeTests(unittest.TestCase):
    def setUp(self):
        # Hooks are process-local; restore them so tests cannot stack adapters.
        for owner, name in (
            (AgentBuilder, "build"),
            (LLMEngineBuilder, "_create_concrete_engine"),
            (agent_factory, "are_simulation_react_json_agent"),
            (LiteLLMEngine, "chat_completion"),
        ):
            self.addCleanup(setattr, owner, name, getattr(owner, name))
        self.reference_completion = LiteLLMEngine.chat_completion
        self.counts = Counter()
        self.runtime = {}
        run_react.install_runtime_hooks(
            "minimal", self.counts, Lock(), deepseek_thinking="disabled",
            request_timeout=45, judge_request_timeout=180, runtime_info=self.runtime,
        )

    def test_real_are_builder_preserves_200_steps_at_both_levels(self):
        config = ARESimulationReactAgentConfig(
            agent_name="default",
            base_agent_config=ARESimulationReactBaseAgentConfig(
                llm_engine_config=LLMEngineConfig(
                    model_name="deepseek-test", provider="local", endpoint="http://invalid.local/v1",
                ),
                use_custom_logger=False,
            ),
        )
        env = SimpleNamespace(
            time_manager=TimeManager(), append_to_world_logs=lambda *args: None,
            pause=lambda: None, resume_with_offset=lambda *args: None,
        )
        with patch.object(LiteLLMEngine, "chat_completion", side_effect=AssertionError("No API calls")):
            agent = AgentBuilder().build(config, env)
        self.assertEqual(agent.max_iterations, 200)
        self.assertEqual(agent.react_agent.max_iterations, 200)
        self.assertEqual(self.counts["agents_with_verified_step_limit"], 1)
        self.assertEqual(self.counts["agent_calls"], 0)
        self.assertEqual(self.runtime["constructed_agents"], [
            {"main_agent_max_steps": 200, "react_agent_max_steps": 200},
        ])

    def test_deepseek_request_preserves_literals_and_records_identity(self):
        engine = LiteLLMEngine(LiteLLMModelConfig(
            model_name="deepseek-v4-flash-ascend", provider="openai", endpoint="https://invalid.local/v1",
            api_key="offline-test-only",
        ))
        engine.gaia2_repro_agent = True
        prefix = 'Thought: True and False are literal names.\nAction: {"content":"TrueFalse"}'
        client = MagicMock()
        client.chat.completions.create.return_value = SimpleNamespace(
            model="deepseek-v4-flash-ascend",
            choices=[SimpleNamespace(message=SimpleNamespace(content=prefix + "<end_action>ignored"), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
        )
        with patch("openai.OpenAI", return_value=client) as constructor:
            answer, usage = engine.chat_completion(
                [{"role": "user", "content": "Return the literal names."}], stop_sequences=["<end_action>"],
            )
        self.assertEqual(answer, prefix)
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertEqual(request["temperature"], 0.5)
        self.assertEqual(request["max_tokens"], 16000)
        self.assertEqual(constructor.call_args.kwargs["timeout"], 45)
        self.assertEqual(constructor.call_args.kwargs["max_retries"], 0)
        self.assertEqual(usage["completion_tokens"], 20)
        self.assertEqual(self.runtime["response_metadata"], [{
            "role": "agent", "requested_model": "deepseek-v4-flash-ascend",
            "returned_model": "deepseek-v4-flash-ascend", "finish_reason": "stop",
        }])

    def test_formal_judge_matches_native_transport_for_saved_responses(self):
        engine = LiteLLMEngine(LiteLLMModelConfig(
            model_name=run_react.JUDGE_MODEL, provider="openai", api_key="offline",
        ))
        messages = [{"role": "user", "content": "Evaluate the saved response."}]
        for marker in ("[[True]]", "[[False]]", "[[TRUE]]", "[[Success]]", "[[Failure]]"):
            with self.subTest(marker=marker):
                response = ModelResponse(
                    model=run_react.JUDGE_MODEL,
                    choices=[{"message": {"role": "assistant", "content": marker + "<end>tail"}}],
                )
                with patch.object(litellm_engine, "completion", return_value=response) as reference:
                    native, _ = self.reference_completion(engine, messages, ["<end>"])
                with patch("openai.OpenAI") as constructor:
                    client = constructor.return_value
                    engine.gaia2_openai_client = client
                    client.chat.completions.create.return_value = response
                    actual, _ = engine.chat_completion(messages, ["<end>"])
                self.assertEqual(actual, {"[[TRUE]]": "[[True]]"}.get(marker, marker))
                request = client.chat.completions.create.call_args.kwargs
                native_request = reference.call_args.kwargs
                self.assertEqual(request, {k: native_request[k] for k in ("model", "messages")})

    def test_temporary_deepseek_judge_disables_thinking_and_keeps_temperature_zero(self):
        parameters = run_react.request_parameters(
            "judge", "deepseek-v4-flash-ascend", "minimal", [], "disabled",
        )
        self.assertEqual(parameters, {
            "temperature": 0, "extra_body": {"thinking": {"type": "disabled"}},
        })
        self.assertEqual(
            run_react.request_parameters("judge", run_react.JUDGE_MODEL, "minimal", []),
            {},
        )


    def test_actor_and_judge_use_separate_credentials_without_logging_them(self):
        clients = []

        def client_factory(**kwargs):
            client = MagicMock()
            client.chat.completions.create.return_value = SimpleNamespace(
                model="offline-model",
                choices=[SimpleNamespace(message=SimpleNamespace(content="[[True]]"), finish_reason="stop")],
                usage=None,
            )
            clients.append((kwargs, client))
            return client

        actors = [
            ("agent", "https://actor.example/v1", None, "actor-test-only"),
            ("judge", "http://127.0.0.1:8001/v1", None, "judge-test-only"),
            ("judge", "http://127.0.0.1:8001/v1", "explicit-test-only", "explicit-test-only"),
        ]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "actor-test-only", "JUDGE_API_KEY": "judge-test-only"}, clear=True), patch("openai.OpenAI", side_effect=client_factory):
            for role, endpoint, explicit_key, expected in actors:
                engine = LiteLLMEngine(LiteLLMModelConfig(
                    model_name="offline-model", provider="openai", endpoint=endpoint, api_key=explicit_key,
                ))
                engine.gaia2_repro_agent = role == "agent"
                engine.chat_completion([{"role": "user", "content": "synthetic"}])
                self.assertEqual(clients[-1][0]["timeout"], 45 if role == "agent" else 180)
                self.assertEqual(clients[-1][0]["api_key"], expected)
                self.assertEqual(clients[-1][0]["base_url"], endpoint)
        recorded = json.dumps(self.runtime)
        for key in ("actor-test-only", "judge-test-only", "explicit-test-only"):
            self.assertNotIn(key, recorded)

    def test_separate_judge_service_rejected_before_execution_without_key(self):
        args = [
            "run_react.py", "--capability", "execution", "--output-dir", "runs/not-created",
            "--provider", "openai", "--endpoint", "https://actor.example/v1",
            "--judge-provider", "openai", "--judge-endpoint", "http://127.0.0.1:8001/v1",
            "--concurrency", "2", "--execute",
        ]
        stderr = io.StringIO()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "actor-test-only"}, clear=True), patch.object(sys, "argv", args), patch("openai.OpenAI") as client, redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                run_react.main()
        self.assertEqual(raised.exception.code, 2)
        client.assert_not_called()
        self.assertIn("JUDGE_API_KEY", stderr.getvalue())
        self.assertNotIn("actor-test-only", stderr.getvalue())



    def test_strip_post_action_degeneration_and_custom_max_tokens(self):
        clean = 'Thought: Check contacts.\n\nAction:\n{\n  "action": "Contacts__get_contacts",\n  "action_input": {"offset": 0}\n}'
        for garbage in (
            "\n</parameter>\n</parameter>\n</parameter>",
            "\n\n<｜DSML｜ calls>\n</｜DSML｜ invoke>\n</｜DSML｜ calls>",
            "\n<system_warning>You have reached the maximum number of steps.</system_warning>",
        ):
            self.assertEqual(run_react.strip_post_action_degeneration(clean + garbage), clean)
        self.assertEqual(run_react.strip_post_action_degeneration(clean), clean)
        params = run_react.request_parameters(
            "agent", "deepseek-v4-flash-ascend", "minimal", ["<end_action>", "Observation:"],
            "disabled", max_completion_tokens=2048,
        )
        self.assertEqual(params["max_tokens"], 2048)
        self.assertEqual(params["stop"], ["<end_action>", "Observation:", "</end_action>", "</parameter>"])

    def test_post_action_boundaries_observed_in_option_a(self):
        action = '{"action":"lookup","action_input":{"query":"</system> [OUTPUT OF STEP 2]"}}'
        plain = "Action: " + action
        fenced = "Action: ```json\n" + action + "\n```"
        for prefix in (plain, fenced):
            for suffix in ("<system>\n</system>", "</system>", "</arg_value>", "</user>", "</｜DSML｜ parameter>",
                           "[OUTPUT OF STEP 3]", "user[OUTPUT OF STEP 3]", "</\n"):
                with self.subTest(prefix=prefix, suffix=suffix):
                    self.assertEqual(run_react.strip_post_action_degeneration(prefix + "\n" + suffix), prefix)
        for text in (plain, plain + "\nDone.", plain[:-1] + "</arg_value>"):
            self.assertEqual(run_react.strip_post_action_degeneration(text), text)


class EndpointCredentialTests(unittest.TestCase):
    def test_actor_key_reuse_requires_same_endpoint_not_just_same_host(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "actor-test-only"}, clear=True):
            self.assertEqual(run_react.openai_api_key(
                "judge", "https://EXAMPLE.com:443/v1/", actor_endpoint="https://example.com/v1",
            ), "actor-test-only")
            for endpoint in ("http://example.com/v1", "https://example.com/v2", "https://other.example/v1"):
                with self.assertRaisesRegex(ValueError, "JUDGE_API_KEY"):
                    run_react.openai_api_key("judge", endpoint, actor_endpoint="https://example.com/v1")

    def test_sdk_base_url_environment_is_used_for_endpoint_comparison(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "actor-test-only", "OPENAI_BASE_URL": "https://example.com/v1"}, clear=True):
            self.assertEqual(run_react.openai_api_key(
                "judge", "https://example.com/v1/", actor_endpoint=None,
            ), "actor-test-only")
            with self.assertRaisesRegex(ValueError, "JUDGE_API_KEY"):
                run_react.openai_api_key("judge", "https://api.openai.com/v1", actor_endpoint=None)


if __name__ == "__main__":
    unittest.main()
