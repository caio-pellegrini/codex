#!/usr/bin/env python3
"""Exercise a real binary using local mock responses and disposable credentials."""
import argparse
import base64
import datetime
import http.server
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import tempfile
import threading
import time


class Backend(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.calls = []
        self.limit = None
        self.request_shell = False
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def reply(self, status, value, content_type="application/json"):
        data = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        account = self.headers.get("ChatGPT-Account-ID")
        if path.endswith("/accounts/check"):
            return self.reply(200, {"accounts": [{
                "id": account, "workspace_backend_origin": "https://chatgpt.com",
                "account_routing_override": "NO_CONSTRAINT",
            }]})
        if path.endswith("/wham/usage"):
            return self.reply(200, {"account_id": account, "plan_type": "plus", "rate_limit": {
                "allowed": True, "limit_reached": False,
                "primary_window": {"used_percent": 20, "limit_window_seconds": 18000,
                                   "reset_after_seconds": 300, "reset_at": int(time.time()) + 300},
                "secondary_window": {"used_percent": 20, "limit_window_seconds": 604800,
                                     "reset_after_seconds": 300, "reset_at": int(time.time()) + 300},
            }})
        if path.endswith("/models"):
            return self.reply(200, {"models": []})
        if path.endswith("/responses"):
            return self.reply(426, {})
        return self.reply(404, {})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if not path.endswith("/responses"):
            return self.reply(404, {})
        account = self.headers.get("ChatGPT-Account-ID")
        self.server.calls.append((account, body))
        if account == self.server.limit:
            return self.reply(429, {
                "error": {"type": "usage_limit_reached", "message": "Synthetic usage limit",
                          "plan_type": "plus", "resets_at": int(time.time()) + 300},
            })
        response_id = f"fixture-{len(self.server.calls)}"
        events = [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": {
                "id": "message-" + response_id, "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Synthetic reply"}],
            }},
            {"type": "response.completed", "response": {"id": response_id}},
        ]
        if self.server.request_shell:
            self.server.request_shell = False
            events[1] = {"type": "response.output_item.done", "item": {
                "type": "function_call", "call_id": "fixture-shell", "name": "exec_command",
                "arguments": json.dumps({"cmd": "git status --short", "login": False}),
            }}
        result = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        self.reply(200, result, "text/event-stream")


def synthetic_auth(alias):
    workspace = f"workspace-{alias}"
    payload = {
        "https://api.openai.com/auth": {
            "chatgpt_user_id": f"user-{alias}", "chatgpt_account_id": workspace,
            "chatgpt_plan_type": "plus",
        },
        "email": f"{alias}@example.invalid",
        "exp": int(time.time()) + 86400,
    }
    token = "e30." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".fixture"
    return {
        "auth_mode": "chatgpt",
        "tokens": {"id_token": token, "access_token": token,
                   "refresh_token": f"refresh-{alias}", "account_id": workspace},
        "last_refresh": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def run_fixture(binary, root, server, previous=None, rtk=None):
    home = root / "codex"
    profiles = home / "account-routing/profiles"
    profiles.mkdir(parents=True)
    cwd = root / "project"
    nested = cwd / "restricted"
    nested.mkdir(parents=True)
    base = f"http://127.0.0.1:{server.server_port}"
    config = home / "config.toml"
    config.write_text(
        f'chatgpt_base_url = "{base}/backend-api/"\n'
        f'openai_base_url = "{base}/v1"\n'
        'cli_auth_credentials_store = "file"\n'
        'check_for_update_on_startup = false\n'
        'model = "gpt-5.2"\n'
        'approval_policy = "never"\n'
        '[features]\nenable_request_compression = false\n'
        f'[projects.{json.dumps(str(cwd))}]\ntrust_level = "trusted"\n'
        '[account_routing]\naccounts = ["alpha", "beta"]\n'
        f'[account_routing.folders]\n{json.dumps(str(nested))} = ["beta"]\n'
    )
    for alias, directory in (("default", home), ("alpha", profiles / "alpha"), ("beta", profiles / "beta")):
        directory.mkdir(exist_ok=True)
        (directory / "auth.json").write_text(json.dumps(synthetic_auth(alias)))
    default_auth = (home / "auth.json").read_bytes()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CODEX_", "OPENAI_", "CHATGPT_"))}
    env.update(
        CODEX_HOME=str(home), TERM="xterm-256color",
        XDG_CONFIG_HOME=str(root / "xdg-config"), XDG_DATA_HOME=str(root / "xdg-data"),
        XDG_CACHE_HOME=str(root / "xdg-cache"), XDG_STATE_HOME=str(root / "xdg-state"),
        HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
        ALL_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1",
        http_proxy="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9",
        all_proxy="http://127.0.0.1:9", no_proxy="127.0.0.1",
        CODEX_REFRESH_TOKEN_URL_OVERRIDE=f"{base}/fixture/token",
        CODEX_REVOKE_TOKEN_URL_OVERRIDE=f"{base}/fixture/revoke",
    )

    def run(*args, success=True):
        result = subprocess.run(
            [str(binary), *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=60,
        )
        assert (result.returncode == 0) == success, (args, result.stdout, result.stderr)
        return result

    listing = run("accounts", "list").stdout
    assert all(f"{alias}\tprofile present" in listing for alias in ("alpha", "beta")), listing
    status = run("accounts", "login", "alpha", "status")
    assert "Logged in" in status.stdout + status.stderr, status
    denied = run("--account", "alpha", "exec", "-C", str(nested), "blocked", success=False)
    assert "not enabled for this directory" in denied.stderr
    run("--account", "../unsafe", "login", success=False)
    assert not server.calls
    print("PASS login isolado, listagem e regras por pasta", flush=True)

    flags = ("--json", "--skip-git-repo-check")
    if previous:
        original_config = config.read_text()
        # Start through the old default login to exercise its persisted session
        # format without invoking its automatic account selection.
        config.write_text(original_config.split("[account_routing]", 1)[0])
        (home / "auth.json").write_text(json.dumps(synthetic_auth("alpha")))
        try:
            initial = subprocess.run(
                [str(previous), "exec", *flags, "First synthetic message"],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=60,
            )
            assert initial.returncode == 0, (initial.stdout, initial.stderr)
        finally:
            config.write_text(original_config)
            (home / "auth.json").write_bytes(default_auth)
    else:
        initial = run("--account", "alpha", "exec", *flags, "First synthetic message")
    events = [json.loads(line) for line in initial.stdout.splitlines()]
    thread = next(event["thread_id"] for event in events if event["type"] == "thread.started")
    run("--account", "alpha", "exec", *flags, "resume", thread, "Continue same session")
    flow = json.dumps(server.calls[-1][1])
    assert "First synthetic message" in flow and "Continue same session" in flow, flow
    run("--account", "alpha", "exec", *flags, "resume", "--last", "Continue most recent")
    assert "Continue same session" in json.dumps(server.calls[-1][1])
    assert all(account == "workspace-alpha" for account, _ in server.calls)
    count = len(server.calls)
    for action in ("resume", "fork"):
        denied = run("--account", "beta", "exec", *flags, action, thread, "Wrong account", success=False)
        assert "different ChatGPT account or workspace" in denied.stderr + denied.stdout
    assert len(server.calls) == count
    print("PASS retomada pelo ID e --last com a conta original", flush=True)

    server.limit = "workspace-alpha"
    run("--account", "alpha", "exec", *flags, "At synthetic usage limit", success=False)
    assert len(server.calls) > count and all(account == "workspace-alpha" for account, _ in server.calls)
    assert (home / "auth.json").read_bytes() == default_auth
    print("PASS limite respeitado e credencial padrão preservada", flush=True)

    if rtk:
        check_rtk(rtk, root)
        server.limit = None
        fixture_bin = root / "bin"
        fixture_bin.mkdir()
        wrapper = fixture_bin / "rtk"
        calls = cwd / "rtk-calls"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
            f"exec {shlex.quote(str(rtk))} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        env["PATH"] = f"{fixture_bin}{os.pathsep}{env['PATH']}"
        env["RTK_DB_PATH"] = str(root / "rtk.sqlite")
        subprocess.run(["git", "init", "--quiet", str(cwd)], check=True, env=env)
        (home / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [{
            "matcher": "^Bash$", "hooks": [{
                "type": "command", "command": f"{shlex.quote(str(rtk))} hook codex",
            }],
        }]}}))
        trust_fixture_hook(binary, cwd, env, config)
        server.request_shell = True
        run("--account", "alpha", "exec", *flags, "Invoke the synthetic shell tool")
        assert calls.read_text().splitlines() == ["git status --short"]
        print("PASS Codex executou o comando reescrito pelo hook RTK", flush=True)


def trust_fixture_hook(binary, cwd, env, config):
    with subprocess.Popen(
        [str(binary), "app-server", "--listen", "stdio://"], cwd=cwd, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
    ) as process:
        def send(method, params=None, request_id=None):
            message = {"method": method}
            if params is not None:
                message["params"] = params
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write((json.dumps(message) + "\n").encode())

        def receive(request_id):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if not select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                line = process.stdout.readline()
                if not line:
                    break
                reply = json.loads(line)
                if reply.get("id") == request_id:
                    return reply["result"]
            raise AssertionError(f"Hook fixture RPC {request_id} timed out")

        try:
            send("initialize", {"clientInfo": {"name": "rtk-fixture", "version": "1"}}, 1)
            receive(1)
            send("initialized")
            send("hooks/list", {"cwds": [str(cwd)]}, 2)
            listing = receive(2)["data"]
        finally:
            process.terminate()
    hook, = [entry for item in listing for entry in item["hooks"]
             if entry["eventName"] in ("PreToolUse", "preToolUse") and "hook codex" in entry.get("command", "")]
    with config.open("a") as file:
        file.write(f'\n[hooks.state.{json.dumps(hook["key"])}]\n')
        file.write(f'trusted_hash = {json.dumps(hook["currentHash"])}\n')


def check_rtk(binary, cwd):
    event = {
        "hook_event_name": "PreToolUse", "permission_mode": "default", "tool_name": "Bash",
        "cwd": str(cwd), "session_id": "00000000-0000-0000-0000-000000000001",
        "transcript_path": str(cwd / "synthetic.jsonl"),
        "tool_input": {"command": "git status --short"},
    }
    result = subprocess.run(
        [str(binary), "hook", "codex"], input=json.dumps(event), capture_output=True,
        text=True, check=True, timeout=15,
    )
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "allow"
    assert output["updatedInput"]["command"] == "rtk git status --short"
    print("PASS RTK PreToolUse nativo", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--rtk", type=Path)
    parser.add_argument("--previous-binary", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="codex-caio-test-") as temporary, Backend() as server:
        root = Path(temporary).resolve()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            rtk = args.rtk.resolve(strict=True) if args.rtk else None
            run_fixture(args.binary.resolve(strict=True), root, server, args.previous_binary, rtk)
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
