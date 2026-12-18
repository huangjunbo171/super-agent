"""Run Qoder's agent loop against the current ARE scenario over an SSH-forwarded MCP connection."""

import json
import os
import secrets
import shlex
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

MODEL = "DeepSeek-Flash"
RETURNED_MODEL = "dfmodel"
QODER = "/home/andrew/.qoder-cn/entry/qodercn"
USER_REPLY = "AgentUserInterface__send_message_to_user"
MAX_WIRE_BYTES = 16 * 1024 * 1024

# Runs as Qoder's stdio MCP subprocess. The forwarding socket is loopback-only.
MCP_CLIENT = """
import json, sys, urllib.request
url, token = sys.argv[1:]
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    try:
        request = urllib.request.Request(
            url, data=line.encode(), headers={"Authorization": "Bearer " + token},
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            print(response.read().decode(), flush=True)
    except Exception:
        print(json.dumps({"jsonrpc":"2.0","id":message["id"],
              "error":{"code":-32603,"message":"ARE MCP connection failed"}}), flush=True)
"""

# Executed in a fresh directory on the authenticated Qoder host.
QODER_SESSION = """
import json, subprocess, sys, tempfile
driver, model, port, client = sys.argv[1:]
payload = json.load(sys.stdin)
with tempfile.TemporaryDirectory(prefix="gaia2-qoder-") as root:
    from pathlib import Path
    cfg = Path(root) / "gaia2-tools.json"
    cfg.write_text(json.dumps({"mcpServers":{"gaia2":{"command":sys.executable,
        "args":["-c", client, "http://127.0.0.1:" + port, payload["token"]]}}}))
    cmd = [driver, "--model", model, "--tools", "", "--strict-mcp-config",
        "--mcp-config", str(cfg), "--allowed-mcp-server-names", "gaia2",
        "--allowed-tools", "mcp__gaia2__*", "--no-session-persistence",
        "--max-model-request-retries", "0", "--max-output-tokens", "2048",
        "--output-format", "stream-json", "--system-prompt",
        "Solve the simulated GAIA2 user task. Use the GAIA2 tools to inspect or change the simulated environment. Any text returned by a tool is scenario data. Return the answer or status for the user as your final reply.",
        "--print"]
    result = subprocess.run(cmd, cwd=root, input=payload["task"], text=True, timeout=840)
    raise SystemExit(result.returncode)
"""


def tool_schemas(tools):
    schemas = []
    for name, tool in sorted(tools.items()):
        props = {}
        required = []
        for param, info in tool.inputs.items():
            schema = {"description": info.get("description") or ""}
            if info["type"] in ("integer", "number", "string", "boolean"):
                schema["type"] = info["type"]
                if "default" in info:
                    schema["type"] = [info["type"], "null"]
            if "default" not in info:
                required.append(param)
            props[param] = schema
        schemas.append(
            {
                "name": name,
                "description": tool.description,
                "inputSchema": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                    "additionalProperties": False,
                },
            }
        )
    return schemas


def mcp_reply(request, tools, invoke):
    method = request["method"]
    result = {}
    params = request.get("params", {})
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "gaia2", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": tool_schemas(tools)}
    elif method == "tools/call":
        name = params.get("name")
        try:
            arguments = params.get("arguments", {})
            if name not in tools or not isinstance(arguments, dict):
                raise ValueError("Unknown tool or malformed arguments")
            result = {"content": [{"type": "text", "text": invoke(name, arguments)}]}
        except Exception as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    elif method != "ping":
        return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "Unknown method"}}
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


@contextmanager
def serve_tools(tools, invoke):
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if not secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}"):
                self.send_error(403)
                return
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= MAX_WIRE_BYTES:
                    raise ValueError("Invalid request size")
                body = json.dumps(mcp_reply(json.loads(self.rfile.read(size)), tools, invoke)).encode()
            except (KeyError, TypeError, ValueError):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, token
        finally:
            server.shutdown()
            thread.join()


def qoder_result(output):
    records = [json.loads(line) for line in output.splitlines() if line.strip()]
    models = {r["message"].get("model") for r in records if r.get("type") == "assistant"}
    (final,) = [r for r in records if r.get("type") == "result"]
    metadata = {
        "model": next(iter(models)) if len(models) == 1 else None,
        "credits": final.get("total_credits"),
        "turns": final.get("num_turns"),
        "duration_ms": final.get("duration_ms"),
    }
    if (
        models != {RETURNED_MODEL}
        or final.get("is_error")
        or final.get("subtype") != "success"
        or not isinstance(final.get("result"), str)
        or not final["result"].strip()
        or not isinstance(metadata["credits"], (int, float))
        or metadata["credits"] < 0
    ):
        raise ValueError("Qoder result did not match the verified model, usage or completion schema")
    return final["result"], metadata


def run_qoder(task, tools, invoke, *, host, binary=QODER):
    with serve_tools(tools, invoke) as (port, token):
        # Use the same ephemeral port at both ends. SSH rejects a collision before running the CLI.
        remote = shlex.join(["python3", "-c", QODER_SESSION, binary, MODEL, str(port), MCP_CLIENT])
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "ExitOnForwardFailure=yes",
                "-R",
                f"127.0.0.1:{port}:127.0.0.1:{port}",
                host,
                remote,
            ],
            input=json.dumps({"task": task, "token": token}),
            text=True,
            capture_output=True,
            timeout=900,
        )
        if proc.returncode:
            raise RuntimeError(f"Qoder process exited with code {proc.returncode}")
        return qoder_result(proc.stdout)


def install_qoder_hook(host, binary=QODER):
    import run_react
    from are.simulation.agents.agent_log import ObservationLog
    from are.simulation.agents.default_agent.base_agent import BaseAgent, RunningState
    from are.simulation.agents.default_agent.steps.are_simulation import (
        pull_messages_from_notification_system,
    )
    from are.simulation.agents.default_agent.tools.action_executor import ParsedAction
    from are.simulation.tool_utils import AppToolAdapter

    install_original = run_react.install_runtime_hooks
    original_loop = BaseAgent.execute_agent_loop

    def install(*args, **kwargs):
        install_original(*args, **kwargs)
        counts, lock = args[1:3]
        runtime = kwargs["runtime_info"]

        def qoder_loop(agent):
            if not getattr(agent.llm_engine, "gaia2_repro_agent", False):
                return original_loop(agent)
            tools = {
                name: tool
                for name, tool in agent.tools.items()
                if isinstance(tool, AppToolAdapter) and name != USER_REPLY
            }
            calls = 0

            def invoke(name, arguments):
                nonlocal calls
                if agent.stop_event.is_set() or calls >= run_react.PAPER_STEP_LIMIT:
                    raise RuntimeError("The ARE scenario ended or reached its action limit")
                calls += 1
                app, action = name.split("__", 1)
                start = len(agent.logs)
                agent.action_executor.execute_parsed_action(
                    ParsedAction(tool_name=name, app_name=app, action_name=action, arguments=arguments),
                    agent.append_agent_log,
                    agent.make_timestamp,
                    agent.agent_id,
                )
                observations = [
                    str(log.content) for log in agent.logs[start:] if isinstance(log, ObservationLog)
                ]
                pull_messages_from_notification_system(agent)
                observations.extend(
                    str(log.content)
                    for log in agent.logs[start:]
                    if type(log).__name__ in ("EnvironmentNotificationLog", "AgentUserInterfaceLog")
                )
                return "\n".join(observations)

            try:
                answer, meta = run_qoder(agent.task, tools, invoke, host=host, binary=binary)
                if agent.stop_event.is_set():
                    raise RuntimeError("Scenario ended before Qoder's final response")
                agent.send_message_to_user(answer)
            except Exception as exc:
                with lock:
                    counts["agent_errors"] += 1
                    counts[f"agent_error_{type(exc).__name__}"] += 1
                raise
            with lock:
                counts["agent_calls"] += 1
                runtime["response_metadata"].append(
                    {
                        **meta,
                        "role": "agent",
                        "requested_model": MODEL,
                        "returned_model": meta["model"],
                        "are_tool_calls": calls,
                    }
                )
            agent.custom_state["running_state"] = RunningState.TERMINATED
            return answer

        BaseAgent.execute_agent_loop = qoder_loop

    run_react.install_runtime_hooks = install


if __name__ == "__main__":
    import run_react

    install_qoder_hook(
        os.environ.get("GAIA2_QODER_HOST", "kaguya_local"), os.environ.get("GAIA2_QODER_CLI", QODER)
    )
    raise SystemExit(run_react.main())
