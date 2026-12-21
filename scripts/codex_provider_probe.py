"""Isolated CI experiment using two synthetic gateway routes and Codex's native hook."""

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

args = {"task_name": "worker", "message": "summarize", "fork_turns": "none"}
provider = "Databricks-ws551"
if sys.argv[1:] == ["hook"]:
    data = json.load(sys.stdin)
    lines = [json.loads(x) for x in Path(data["transcript_path"]).read_text().splitlines()]
    meta = lines[0]["payload"]
    proof = [
        x["payload"]
        for x in lines
        if x["type"] == "response_item" and x["payload"].get("call_id") == data["tool_use_id"]
    ]
    obs = {
        "fields": sorted(data),
        "provider": meta.get("model_provider"),
        "call": data["tool_use_id"],
        "tool": data["tool_name"],
        "matching_args": data["tool_input"] == args,
        "plaintext": bool(proof and proof[0].get("encrypted_function_args") == []),
    }
    Path("observed.json").write_text(json.dumps(obs))
    if data["tool_input"] == args:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "updatedInput": {**args, "model": "gpt-5.5"},
                    }
                }
            )
        )
    raise SystemExit

seen = []
first_turn = False
child = threading.Event()


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.append((self.path, self.headers.get("X-Databricks-Workspace-Id"), body.get("model")))
        number = len(seen)
        if number > 1 and mode.startswith("gateway"):
            print(
                "spawn outcome",
                str(
                    [
                        i.get("output")
                        for i in body.get("input", [])
                        if i.get("type") == "function_call_output"
                    ]
                )[:280],
            )
        print("request", mode, seen[-1])
        if body["model"] == target:
            child.set()
        elif number > 1:
            child.wait(timeout=2)

        if number == 1 and not first_turn:
            item = {
                "type": "function_call",
                "call_id": "call_1",
                "name": "spawn_agent",
                "namespace": "collaboration",
                "arguments": json.dumps(
                    {**args, "model": target} if mode.startswith("gateway") else args
                ),
                "encrypted_function_args": [],
            }
        else:
            item = {
                "type": "message",
                "role": "assistant",
                "id": "msg",
                "content": [{"type": "output_text", "text": "done"}],
            }
        rid = f"resp-{number}"
        events = [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {
                    "id": rid,
                    "usage": {"input_tokens": 1, "total_tokens": 2, "output_tokens": 1},
                },
            },
        ]
        raw = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


assert (
    os.environ.get("GITHUB_REPOSITORY") == "rohita5l/unity-gateway"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
)
with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    config = f'''model_provider="{provider}"
[model_providers.{provider}]
name="Synthetic UG"
base_url="{url}/a/v1"
wire_api="responses"
[model_providers.{provider}.http_headers]
X-Databricks-Workspace-Id="551"
'''
    hook = f"""
[[hooks.PreToolUse]]
matcher=".*spawn_agent$"
[[hooks.PreToolUse.hooks]]
type="command"
command="python3 {Path(__file__).resolve()} hook"
"""
    results = {}
    for mode in [
        "normal",
        "changed",
        "legacy",
        "legacy-env",
        "locked",
        "locked-env",
        "profile",
        "resume",
        "locked-resume",
        "gateway",
        "gateway-catalog",
    ]:
        target = "catalog.schema.specialist" if mode == "gateway-catalog" else "gpt-5.5"
        child.clear()
        subprocess.run(
            ["sudo", "tee", "/etc/codex/managed_config.toml"],
            input=config if mode.startswith("legacy") else "",
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        with tempfile.TemporaryDirectory() as tmp:
            seen.clear()
            path = Path(tmp)
            (path / "config.toml").write_text(
                config
                + f'''
[projects."{tmp}"]
trust_level="trusted"
[features]
hooks=true
multi_agent=true
[features.multi_agent_v2]
enabled=true
non_code_mode_only=false
'''
            )
            subprocess.run(
                ["sudo", "tee", "/etc/codex/requirements.toml"],
                input=""
                if mode.startswith("gateway")
                else hook + (config if mode.startswith("locked") else ""),
                text=True,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            switches = (
                []
                if mode == "normal"
                else [
                    "-c",
                    f'model_providers.{provider}.base_url="{url}/b/v1"',
                    "-c",
                    f'model_providers.{provider}.http_headers.X-Databricks-Workspace-Id="999"',
                ]
            )
            if mode.endswith("-env"):
                switches += [
                    "-c",
                    f'model_providers.{provider}.env_http_headers.X-Databricks-Workspace-Id="PROBE_WS"',
                ]
            if mode == "gateway-catalog":
                bundled = json.loads(
                    subprocess.check_output(
                        ["codex", "debug", "models", "--bundled"],
                        cwd=tmp,
                        env={"PATH": os.environ["PATH"], "HOME": tmp, "CODEX_HOME": tmp},
                        timeout=10,
                    )
                )
                row = next(m for m in bundled["models"] if m["slug"] == "gpt-5.5")
                bundled["models"].append(
                    {
                        **row,
                        "slug": target,
                        "display_name": target,
                        "visibility": "list",
                        "supported_in_api": True,
                    }
                )
                catalog = path / "fixture.json"
                catalog.write_text(json.dumps(bundled))
                switches += ["-c", f'model_catalog_json="{catalog}"']
            if mode == "profile":
                (path / "alternate.config.toml").write_text(
                    config.replace("/a/v1", "/b/v1").replace('="551"', '="999"')
                )
                switches = ["--profile", "alternate"]
            if mode.endswith("resume"):
                first_turn = True
                original = subprocess.run(
                    ["codex", "exec", "--skip-git-repo-check", "-m", "gpt-5.6-sol", "First"],
                    cwd=tmp,
                    env={"PATH": os.environ["PATH"], "HOME": tmp, "CODEX_HOME": tmp},
                    capture_output=True,
                    text=True,
                    timeout=35,
                    check=True,
                )
                assert original.stdout.strip() == "done" and seen[0][:2] == (
                    "/a/v1/responses",
                    "551",
                )
                first_turn = False
                seen.clear()
                switches += ["resume", "--last"]
            result = subprocess.run(
                [
                    "codex",
                    "exec",
                    "--skip-git-repo-check",
                    "-m",
                    "gpt-5.6-sol",
                    *switches,
                    "Delegate",
                ],
                cwd=tmp,
                env={"PATH": os.environ["PATH"], "HOME": tmp, "CODEX_HOME": tmp, "PROBE_WS": "888"},
                capture_output=True,
                text=True,
                timeout=35,
            )
            print(mode, result.returncode, result.stdout[-100:], result.stderr[-800:])
            obs = path / "observed.json"
            print(mode, obs.read_text() if obs.exists() else "no hook")
            assert result.returncode == 0 and result.stdout.strip() == "done"
            assert child.is_set()
            if mode.startswith("gateway"):
                assert not obs.exists()
                print("verified gateway-selected child without hook", seen)
                continue
            results[mode] = json.loads(obs.read_text())
            assert results[mode]["provider"] == provider and results[mode]["matching_args"]
            assert results[mode]["plaintext"]
            assert all(x[:2] == seen[0][:2] for x in seen)
            print("verified", mode, seen[0][:2], "child model gpt-5.5")
    assert all(x == results["normal"] for x in results.values())
    server.shutdown()
