#!/usr/bin/env python3
"""Exercise the compiled Codex against fake credentials and a loopback backend."""

import argparse
import base64
from contextlib import contextmanager
import datetime
import errno
import fcntl
import http.server
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import uuid


class QuotaServer(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.limits = {"alpha": (60, 10), "beta": (10, 90)}
        self.failed = set()
        self.unauthorized = set()
        self.rejected_access_tokens = set()
        self.calls = []
        self.inference_calls = []
        self.inference_failures = {}
        model_file = Path(__file__).resolve().parents[1] / "codex-rs/models-manager/models.json"
        self.models = json.loads(model_file.read_text())["models"][:2]
        self.refresh_calls = []
        self.refresh_received = threading.Event()
        self.refresh_release = threading.Event()
        self.refresh_delay = 0
        self.refresh_rejected = False
        self.refresh_unavailable = set()
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    @property
    def access_token(self):
        return self.headers.get("Authorization", "").removeprefix("Bearer ")

    def account_alias(self):
        payload = self.access_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims["https://api.openai.com/auth"]["chatgpt_user_id"].removeprefix("fake-user-")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.endswith("/wham/usage"):
            alias = self.account_alias()
            self.server.calls.append(alias)
            if self.access_token in self.server.rejected_access_tokens:
                return self.reply(401, {"detail": {"code": "token_revoked"}},
                                  {"x-request-id": "req_0123456789abcdef"})
            if alias in self.server.unauthorized:
                return self.reply(401, {"error": "synthetic unauthorized"})
            if alias not in self.server.limits or alias in self.server.failed:
                return self.reply(503, {})
            short, long = self.server.limits[alias]
            self.reply(200, {
                "account_id": self.headers.get("ChatGPT-Account-ID"),
                "user_id": f"fake-user-{alias}",
                "plan_type": "plus",
                "rate_limit": {
                    "allowed": max(short, long) < 100,
                    "limit_reached": max(short, long) >= 100,
                    "primary_window": self.window(short, 18000),
                    "secondary_window": self.window(long, 604800),
                },
            })
        elif path.endswith("/accounts/check"):
            self.reply(200, {"accounts": [{
                "id": self.headers.get("ChatGPT-Account-ID"),
                "workspace_backend_origin": "https://chatgpt.com",
                "account_routing_override": "NO_CONSTRAINT",
            }]})
        elif path.endswith("/models"):
            self.reply(200, {"models": self.server.models})
        elif path.endswith("/responses"):
            self.reply(426, {})
        else:
            self.reply(404, {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.split("?", 1)[0].endswith("/responses"):
            return self.respond_to_inference(json.loads(body))
        if self.path != "/test/token":
            return self.reply(200 if self.path == "/test/revoke" else 404, {})

        token = json.loads(body)["refresh_token"]
        self.server.refresh_calls.append(token)
        self.server.refresh_received.set()
        if token in self.server.refresh_unavailable:
            return self.reply(503, {})
        if self.server.refresh_rejected:
            return self.reply(401, {"error": {"code": "refresh_token_invalidated"}})
        if token != "fake-refresh-alpha" or len(self.server.refresh_calls) != 1:
            return self.reply(401, {"error": {"code": "refresh_token_reused"}})
        self.server.refresh_release.wait(timeout=8)
        time.sleep(self.server.refresh_delay)
        return self.reply(200, {
            "access_token": synthetic_auth("alpha", expires_in=172800)["tokens"]["access_token"],
            "refresh_token": "fake-refresh-rotated",
        })

    def respond_to_inference(self, request):
        alias = self.account_alias()
        self.server.inference_calls.append((alias, request))
        if alias in self.server.inference_failures:
            return self.reply(*self.server.inference_failures[alias])
        response_id = f"response-{len(self.server.inference_calls)}"
        events = [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": {
                "type": "message", "role": "assistant", "id": f"message-{response_id}",
                "content": [{"type": "output_text", "text": "Fixture reply"}],
            }},
            {"type": "response.completed", "response": {"id": response_id}},
        ]
        payload = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    @staticmethod
    def window(percent, seconds):
        return {
            "used_percent": percent,
            "limit_window_seconds": seconds,
            "reset_after_seconds": 300,
            "reset_at": int(time.time()) + 300,
        }

    def reply(self, status, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def synthetic_auth(alias, expires_in=86400, workspace=None):
    workspace_id = f"fake-workspace-{workspace or alias}"
    payload = {"https://api.openai.com/auth": {
        "chatgpt_user_id": f"fake-user-{alias}",
        "chatgpt_account_id": workspace_id,
        "chatgpt_plan_type": "plus",
    }, "email": f"{alias}@example.invalid", "exp": int(time.time()) + expires_in}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": f"e30.{encoded}.fake",
            "access_token": f"e30.{encoded}.fake",
            "refresh_token": f"fake-refresh-{alias}",
            "account_id": workspace_id,
        },
        "last_refresh": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


class Terminal:
    def __init__(self, args, cwd, env):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.execve(args[0], args, env)
        self.output = b""
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 130, 0, 0))

    def collect(self):
        if not select.select([self.fd], [], [], 0.05)[0]:
            return
        try:
            data = os.read(self.fd, 65536)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            time.sleep(0.05)
            return
        if b"\x1b[6n" in data:
            self.send(b"\x1b[1;1R")
        self.output += data

    def send(self, keys):
        os.write(self.fd, keys)

    def expect(self, text, timeout=15):
        self.wait_for(lambda: text.encode() in self.output, timeout)

    def shows_account_footer(self, alias):
        # Ratatui can move the cursor over the blank between the label and alias.
        return re.search(rb"account(?: |\x1b\[\d+;\d+H)" + re.escape(alias.encode()), self.output)

    def wait_for(self, condition, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.collect()
            if condition():
                return
        raise AssertionError(self.output[-8000:].decode(errors="replace"))

    def wait_for_exit(self, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.collect()
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.pid = None
                return status
        raise AssertionError("Terminal did not exit after closing the picker")

    def close(self):
        if self.pid is None:
            os.close(self.fd)
            return
        try:
            os.killpg(self.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        for _ in range(20):
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                break
            time.sleep(0.05)
        else:
            os.killpg(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)


@contextmanager
def launch(binary, env, cwd, *args):
    terminal = Terminal([str(binary), *args], cwd, env)
    try:
        yield terminal
    finally:
        terminal.close()


def run_exec(binary, env, cwd, *args):
    return subprocess.run([binary, "exec", "--json", "--skip-git-repo-check", *args], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=45)


def smoke(binary, root, server, previous_binary=None):
    home = root / "codex"
    home.mkdir()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CODEX_", "OPENAI_", "CHATGPT_"))}
    env.update(CODEX_HOME=str(home), TERM="xterm-256color", XDG_CONFIG_HOME=str(root / "xdg-config"),
               XDG_DATA_HOME=str(root / "xdg-data"), XDG_CACHE_HOME=str(root / "xdg-cache"),
               HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1",
               CODEX_REVOKE_TOKEN_URL_OVERRIDE=f"http://127.0.0.1:{server.server_port}/test/revoke",
               CODEX_REFRESH_TOKEN_URL_OVERRIDE=f"http://127.0.0.1:{server.server_port}/test/token")
    cwd = root / "workspace"
    cwd.mkdir()
    nested = cwd / "nested"
    nested.mkdir()
    settings = (
        f'chatgpt_base_url = "http://127.0.0.1:{server.server_port}/backend-api/"\n'
        f'openai_base_url = "http://127.0.0.1:{server.server_port}/inference"\n'
        'check_for_update_on_startup = false\n'
        f'model = "{server.models[0]["slug"]}"\n'
        'approval_policy = "never"\n'
        '[features]\nenable_request_compression = false\n'
        '[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
    )
    routed_settings = (settings + '\n[account_routing]\naccounts = ["alpha", "beta"]\n'
                       '[account_routing.folders]\n' + json.dumps(str(nested)) + ' = ["beta"]\n')
    config = home / "config.toml"
    config.write_text(routed_settings)
    default_auth = home / "auth.json"
    default_auth.write_text(json.dumps(synthetic_auth("default")))
    default_before = default_auth.read_bytes()
    for alias in ("alpha", "beta"):
        directory = home / "account-routing" / "profiles" / alias
        directory.mkdir(parents=True)
        (directory / "auth.json").write_text(json.dumps(synthetic_auth(alias)))

    if previous_binary is not None:
        result = run_exec(previous_binary, env, cwd, "PreviousVersionFixture")
        assert result.returncode == 0, (result.stdout, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        thread = next(event["thread_id"] for event in events if event["type"] == "thread.started")
        binding = home / "account-routing" / "bindings" / f"{thread}.json"
        previous_binding = binding.read_bytes()
        result = run_exec(binary, env, cwd, "resume", thread, "UpgradeResumeFixture")
        assert result.returncode == 0 and "Codex account: alpha" in result.stderr, (result.stdout, result.stderr)
        assert binding.read_bytes() == previous_binding
        assert any(alias == "alpha" and "PreviousVersionFixture" in json.dumps(request)
                   and "UpgradeResumeFixture" in json.dumps(request)
                   for alias, request in server.inference_calls), server.inference_calls
        print("PASS upgrade resumes a real session and preserves its account binding", flush=True)

    def list_accounts():
        result = subprocess.run([binary, "accounts", "list"], cwd=cwd, env=env,
                                text=True, capture_output=True, timeout=15, check=True)
        return dict(line.split(maxsplit=1) for line in result.stdout.splitlines())

    profiles = home / "account-routing" / "profiles"
    (profiles / "gamma").mkdir()
    (profiles / "delta").mkdir()
    (profiles / "delta" / "auth.json").write_text(json.dumps(synthetic_auth("delta")))
    (profiles / "epsilon").mkdir()
    (profiles / "epsilon" / "auth.json").write_text(json.dumps(synthetic_auth("epsilon")))
    server.limits["beta"] = (10, 100)
    server.unauthorized.add("delta")
    server.refresh_unavailable.add("fake-refresh-delta")
    before = (profiles / "delta" / "auth.json").read_bytes()
    statuses = list_accounts()
    assert statuses["alpha"] == "40% available in its tightest window", statuses
    assert statuses["beta"].startswith("at its usage limit"), statuses
    assert statuses["delta"] == "usage unavailable (credential refresh temporarily unavailable)", statuses
    assert statuses["epsilon"] == "usage unavailable", statuses
    assert statuses["gamma"] == "signed out or needs a new login", statuses
    assert (profiles / "delta" / "auth.json").read_bytes() == before
    server.limits["beta"] = (10, 90)
    server.unauthorized.clear()
    server.refresh_unavailable.clear()
    print("PASS account list distinguishes unreachable refresh from missing sign-in", flush=True)

    with launch(binary, env, cwd) as terminal:
        terminal.expect("Codex account: alpha")
    print("PASS ranked by the tightest window", flush=True)

    with launch(binary, env, cwd, "account", "beta") as terminal:
        terminal.expect("Codex account: beta")
        terminal.wait_for(lambda: terminal.shows_account_footer("beta"), timeout=30)
    print("PASS explicit account wins and appears in the status line", flush=True)

    server.limits["beta"] = (10, 100)
    with launch(binary, env, cwd, "account", "beta") as terminal:
        terminal.expect("Account beta is at its usage limit")
        assert b"Codex account:" not in terminal.output
    server.limits["beta"] = (10, 90)
    print("PASS unavailable explicit account stops without switching", flush=True)

    with launch(binary, env, nested, "account", "alpha") as terminal:
        terminal.expect("Account alpha is not enabled for this folder")
        assert b"Codex account:" not in terminal.output
    print("PASS explicit account respects the folder allowlist", flush=True)

    with launch(binary, env, nested) as terminal:
        terminal.expect("Codex account: beta")
    print("PASS most specific folder rule", flush=True)

    verify_exec_and_failover(binary, env, cwd, nested, home, server)

    # These unsupported Cloud settings fail before the Cloud backend is contacted.
    # A local quota probe would show that the launcher applied the fork's local routing first.
    quota_checks = len(server.calls)
    cloud_error = "--cloud cannot apply local provider, profile, permission, or worktree options"
    result = run_exec(binary, env, cwd, "--cloud", "--sandbox", "read-only", "CloudExecFixture")
    assert result.returncode != 0 and cloud_error in result.stderr, (result.stdout, result.stderr)
    with launch(binary, env, cwd, "--cloud", "--sandbox", "read-only") as terminal:
        terminal.expect(cloud_error)
        assert b"Codex account:" not in terminal.output
    assert len(server.calls) == quota_checks, server.calls[quota_checks:]
    print("PASS interactive and scripted Cloud launches skip local account routing", flush=True)

    server.limits.update(alpha=(20, 30), beta=(20, 30))
    with launch(binary, env, cwd) as first:
        first.expect("Codex account: alpha")
        with launch(binary, env, cwd) as second:
            second.expect("Codex account: beta")
            assert os.waitpid(first.pid, os.WNOHANG)[0] == 0
            logout = subprocess.run([binary, "accounts", "logout", "alpha"], cwd=cwd, env=env,
                                    capture_output=True, timeout=15)
            assert logout.returncode and b"while it is in use" in logout.stderr
    print("PASS independent concurrent launches and login lock", flush=True)

    server.failed.add("alpha")
    with launch(binary, env, cwd) as terminal:
        terminal.expect("Codex account: beta")
    server.failed.clear()
    print("PASS failed quota lookup is skipped", flush=True)

    existing = str(uuid.uuid4())
    date = datetime.datetime.now(datetime.timezone.utc)
    rollouts = home / "sessions" / date.strftime("%Y/%m/%d")
    rollouts.mkdir(parents=True, exist_ok=True)
    stamp = date.strftime("%Y-%m-%dT%H-%M-%S")
    existing_line = {"timestamp": date.isoformat(), "type": "session_meta", "payload": {
        "id": existing, "session_id": existing, "cwd": str(cwd), "timestamp": date.isoformat(),
        "originator": "codex_cli_rs", "cli_version": "0.172.0", "source": "cli", "model_provider": "openai",
        "account_scoped": True, "creator_user_id": "fake-user-alpha", "creator_account_id": "fake-workspace-alpha",
    }}
    test_item = {"timestamp": date.isoformat(), "type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": "RoutingPickerFixture"}],
    }}
    test_event = {"timestamp": date.isoformat(), "type": "event_msg", "payload": {
        "type": "user_message", "message": "RoutingPickerFixture",
    }}
    file = rollouts / f"rollout-{stamp}-{existing}.jsonl"
    file.write_text("".join(json.dumps(item) + "\n" for item in (existing_line, test_event, test_item)))

    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Codex account: alpha")
        binding = home / "account-routing" / "bindings" / f"{existing}.json"
        terminal.wait_for(binding.exists, timeout=30)
    binding.unlink()
    print("PASS panel command matches creator identity", flush=True)

    with launch(binary, env, cwd, "resume", "--last") as terminal:
        terminal.expect("Codex account: alpha")
    print("PASS last-session lookup across accounts", flush=True)

    with launch(binary, env, cwd, "resume") as terminal:
        terminal.expect("Resume", timeout=30)
        terminal.expect("RoutingPickerFixture", timeout=30)
        assert b"Select a local Codex session:" not in terminal.output
        terminal.send(b"\r")
        terminal.expect("Codex account: alpha", timeout=30)
    print("PASS original visual picker hands the selected conversation to account routing", flush=True)

    with launch(binary, env, cwd, "resume", "--all") as terminal:
        terminal.expect("RoutingPickerFixture", timeout=30)
        terminal.send(b"\x03")
        assert os.waitstatus_to_exitcode(terminal.wait_for_exit()) == 0
        assert b"Codex account:" not in terminal.output
    print("PASS closing the visual picker exits before account selection", flush=True)

    with launch(binary, env, cwd, "resume", "--all") as terminal:
        terminal.expect("RoutingPickerFixture", timeout=30)
        terminal.send(b"\x1b")
        terminal.expect("Codex account: alpha", timeout=30)
    print("PASS Escape from the visual picker starts a fresh routed session", flush=True)

    server.limits["alpha"] = (100, 0)
    with launch(binary, env, cwd, "resume") as terminal:
        terminal.expect("RoutingPickerFixture", timeout=30)
        terminal.send(b"\r")
        terminal.expect("Codex account: beta")
        assert b"Number or Enter to cancel" not in terminal.output
        binding = home / "account-routing" / "bindings" / f"{existing}.json"
        terminal.wait_for(binding.exists, timeout=30)
        assert json.loads(binding.read_text())["alias"] == "beta"
    print("PASS resume automatically replaces an exhausted account and records the reassignment", flush=True)

    server.limits["alpha"] = (0, 0)
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Codex account: beta")
        terminal.wait_for(lambda: terminal.shows_account_footer("beta"), timeout=30)
    print("PASS resumed session shows its saved account despite a higher-ranked alternative", flush=True)

    beta_auth = home / "account-routing" / "profiles" / "beta" / "auth.json"
    beta_before = beta_auth.read_bytes()
    server.unauthorized.add("beta")
    server.refresh_unavailable.add("fake-refresh-beta")
    server.limits["alpha"] = (100, 100)
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("No Codex account selected")
        assert b"beta | usage unavailable (credential refresh temporarily unavailable)" in terminal.output, terminal.output
        assert b"needs a new login" not in terminal.output
    assert beta_auth.read_bytes() == beta_before
    server.unauthorized.clear()
    server.refresh_unavailable.clear()
    print("PASS temporary refresh failure preserves saved credentials", flush=True)

    logout = subprocess.run([binary, "accounts", "logout", "beta"], cwd=cwd, env=env,
                            text=True, capture_output=True, timeout=15)
    assert logout.returncode == 0, logout.stderr
    assert not beta_auth.exists()
    assert default_auth.read_bytes() == default_before
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("No Codex account selected")
        assert b"needs a new login" in terminal.output
    server.limits["alpha"] = (0, 0)
    print("PASS resume reports exhaustion when no saved account can continue", flush=True)

    unowned = str(uuid.uuid4())
    metadata = dict(existing_line["payload"], id=unowned, session_id=unowned)
    for key in ("account_scoped", "creator_user_id", "creator_account_id"):
        metadata.pop(key)
    (rollouts / f"rollout-{stamp}-{unowned}.jsonl").write_text(
        json.dumps(dict(existing_line, payload=metadata)) + "\n" + json.dumps(test_item) + "\n"
    )
    with launch(binary, env, cwd, "resume", unowned) as terminal:
        terminal.expect("Codex account: alpha")
        binding = home / "account-routing" / "bindings" / f"{unowned}.json"
        terminal.wait_for(binding.exists, timeout=30)
        assert json.loads(binding.read_text())["alias"] == "alpha"
    print("PASS legacy session with no account is assigned on first successful opening", flush=True)

    verify_quota_refresh(binary, env, cwd, home, server)
    verify_refresh(binary, env, cwd, home, server)

    config.write_text(settings)
    version = subprocess.check_output([binary, "--version"], env=env).strip().split()[-1]
    with launch(binary, env, cwd, "--no-daemon") as terminal:
        terminal.wait_for(lambda: server.models[0]["slug"].encode() in terminal.output.lower()
                          or b"(v" + version + b")" in terminal.output,
                          timeout=30)
        assert b"Codex account:" not in terminal.output
        assert not terminal.shows_account_footer("default")
    assert default_auth.read_bytes() == default_before
    print("PASS opt-out and original credential isolation", flush=True)


def verify_exec_and_failover(binary, env, cwd, nested, home, server):
    result = run_exec(binary, env, cwd, "ExecRoutingFixture")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "Codex account: alpha" in result.stderr, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(event["type"] == "turn.completed" for event in events), events
    assert any(alias == "alpha" and "ExecRoutingFixture" in json.dumps(request)
               for alias, request in server.inference_calls), server.inference_calls
    exec_thread = next(event["thread_id"] for event in events if event["type"] == "thread.started")
    result = run_exec(binary, env, cwd, "resume", exec_thread, "ExecResumeRoutingFixture")
    assert result.returncode == 0 and "Codex account: alpha" in result.stderr, (result.stdout, result.stderr)
    assert any(alias == "alpha" and "ExecResumeRoutingFixture" in json.dumps(request)
               for alias, request in server.inference_calls), server.inference_calls
    result = run_exec(binary, env, cwd, "-C", str(nested), "ExecFolderFixture")
    assert result.returncode == 0 and "Codex account: beta" in result.stderr, (result.stdout, result.stderr)
    server.limits.update(alpha=(100, 100), beta=(100, 100))
    result = run_exec(binary, env, cwd, "ExecUnavailableFixture")
    assert result.returncode != 0 and not result.stdout, (result.stdout, result.stderr)
    assert "No eligible Codex account has confirmed available usage" in result.stderr, result.stderr
    server.limits.update(alpha=(60, 10), beta=(10, 90))
    print("PASS exec ranks accounts, honors -C, and keeps JSON stdout machine-readable", flush=True)

    def verify_failover(prompt, response, reason):
        server.inference_calls.clear()
        server.inference_failures["alpha"] = response
        with launch(binary, env, cwd, prompt) as terminal:
            terminal.expect("Codex account: alpha")
            terminal.expect(reason, timeout=45)
            terminal.expect("Codex account: beta (resuming with ", timeout=45)
            resume_id = re.search(rb"Resuming session ([a-f0-9-]{36}) with beta", terminal.output)[1].decode()
            binding = home / "account-routing" / "bindings" / f"{resume_id}.json"
            rollout = next((home / "sessions").glob(f"*/*/*/*-{resume_id}.jsonl"))

            def continuation_completed():
                return any(json.loads(line).get("payload", {}).get("last_agent_message") == "Fixture reply"
                           for line in rollout.read_text().splitlines(keepends=True) if line.endswith("\n"))

            terminal.wait_for(continuation_completed, timeout=45)
            assert json.loads(binding.read_text())["alias"] == "beta"
        server.inference_failures.clear()
        failed_request = next(request for alias, request in server.inference_calls
                              if alias == "alpha" and prompt in json.dumps(request))
        resumed_request = next(request for alias, request in server.inference_calls
                               if alias == "beta" and "Continue the interrupted task" in json.dumps(request))
        assert prompt in json.dumps(resumed_request), resumed_request
        assert resumed_request["model"] != failed_request["model"], resumed_request["model"]

    beta_auth = home / "account-routing" / "profiles" / "beta" / "auth.json"
    original_beta_auth = beta_auth.read_bytes()
    beta_auth.write_text(json.dumps(synthetic_auth("beta", workspace="alpha")))
    try:
        verify_failover("WorkspaceFailoverFixture", (
            429, {"error": {"type": "usage_limit_reached", "plan_type": "team"}},
            {"x-codex-rate-limit-reached-type": "workspace_member_credits_depleted"},
        ), "Your workspace is out of credits")
    finally:
        beta_auth.write_bytes(original_beta_auth)
    print("PASS workspace credit failure resumes the same thread with a different user in the same workspace and a new model",
          flush=True)

    verify_failover("PersonalQuotaFailoverFixture", (
        429, {"error": {"type": "usage_limit_reached", "plan_type": "plus"}},
    ), "hit your usage limit")
    print("PASS personal usage limit follows the same continuation path", flush=True)

    server.refresh_rejected = True
    try:
        verify_failover("ExpiredLoginFailoverFixture", (401, {"error": {"code": "token_expired"}}),
                        "refresh token was revoked")
    finally:
        server.refresh_rejected = False
    print("PASS an expired access token with rejected refresh switches accounts", flush=True)


def verify_quota_refresh(binary, env, cwd, home, server):
    alpha_auth = home / "account-routing" / "profiles" / "alpha" / "auth.json"
    previous_auth = alpha_auth.read_bytes()
    auth = synthetic_auth("alpha")
    alpha_auth.write_text(json.dumps(auth))
    server.rejected_access_tokens.add(auth["tokens"]["access_token"])
    server.refresh_calls.clear()
    server.refresh_received.clear()
    server.refresh_release.clear()

    try:
        with launch(binary, env, cwd, "account", "alpha") as first:
            assert server.refresh_received.wait(10)
            with launch(binary, env, cwd, "account", "alpha") as second:
                time.sleep(1)
                server.refresh_release.set()
                first.expect("Codex account: alpha")
                second.expect("Codex account: alpha")
        assert server.refresh_calls == ["fake-refresh-alpha"], server.refresh_calls
        assert json.loads(alpha_auth.read_text())["tokens"]["refresh_token"] == "fake-refresh-rotated"
        print("PASS quota 401 refreshes an unexpired access token once across concurrent launches", flush=True)

        alpha_auth.write_text(json.dumps(auth))
        server.refresh_calls.clear()
        server.refresh_rejected = True
        with launch(binary, env, cwd, "account", "alpha") as terminal:
            terminal.expect("Account alpha is signed out or needs a new login")
        assert server.refresh_calls == ["fake-refresh-alpha"], server.refresh_calls
        assert json.loads(alpha_auth.read_text()) == auth
        diagnostic_file = home / "account-routing" / "auth-diagnostics.jsonl"
        assert diagnostic_file.stat().st_mode & 0o777 == 0o600
        log = diagnostic_file.read_text()
        record = json.loads(log.splitlines()[-1])
        datetime.datetime.fromisoformat(record["timestamp"])
        assert record["account"] == "alpha"
        assert record["failure"] == {"code": "token_revoked", "recovery": "refresh_token_invalidated",
                                     "requestId": "req_0123456789abcdef"}, record
        assert auth["tokens"]["access_token"] not in log and "fake-refresh-" not in log
        print("PASS permanent rejection logs safe diagnostic details and preserves credentials", flush=True)
    finally:
        alpha_auth.write_bytes(previous_auth)
        server.rejected_access_tokens.clear()
        server.refresh_rejected = False
        server.refresh_release.clear()


def verify_refresh(binary, env, cwd, home, server):
    alpha_auth = home / "account-routing" / "profiles" / "alpha" / "auth.json"

    def reset_credentials():
        alpha_auth.write_text(json.dumps(synthetic_auth("alpha", expires_in=60)))
        server.refresh_calls.clear()
        server.refresh_received.clear()

    reset_credentials()
    with launch(binary, env, cwd, "account", "alpha") as first:
        assert server.refresh_received.wait(10)
        with launch(binary, env, cwd, "account", "alpha") as second:
            # Give the second process time to read the old credentials while
            # the first exchange is waiting for its response.
            time.sleep(1.5)
            server.refresh_release.set()
            first.expect("Codex account: alpha", timeout=15)
            second.expect("Codex account: alpha", timeout=15)
    assert server.refresh_calls == ["fake-refresh-alpha"], server.refresh_calls
    assert json.loads(alpha_auth.read_text())["tokens"]["refresh_token"] == "fake-refresh-rotated"
    print("PASS concurrent launches redeem one refresh token and reuse the saved credentials", flush=True)

    reset_credentials()
    server.refresh_delay = 9.5
    with launch(binary, env, cwd, "account", "alpha") as terminal:
        terminal.expect("Account alpha is usage unavailable", timeout=20)
        terminal.wait_for_exit()
    assert server.refresh_calls == ["fake-refresh-alpha"]
    assert json.loads(alpha_auth.read_text())["tokens"]["refresh_token"] == "fake-refresh-rotated"
    with launch(binary, env, cwd, "account", "alpha") as terminal:
        terminal.expect("Codex account: alpha")
    assert server.refresh_calls == ["fake-refresh-alpha"]
    print("PASS quota deadline waits for a started refresh to persist its rotated token", flush=True)

    reset_credentials()
    revoked_auth = alpha_auth.read_bytes()
    server.refresh_rejected = True
    with launch(binary, env, cwd, "account", "alpha") as terminal:
        terminal.expect("Account alpha is signed out or needs a new login")
    # On rejection there is no rotated credential for the other auth managers
    # to reload. Every attempt must still target the same selected profile.
    assert set(server.refresh_calls) == {"fake-refresh-alpha"}
    assert alpha_auth.read_bytes() == revoked_auth
    print("PASS confirmed OAuth revocation asks for a new login", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--previous-binary", type=Path)
    args = parser.parse_args()
    server = QuotaServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="codex-routing-test-") as workspace:
            previous = args.previous_binary.resolve(strict=True) if args.previous_binary else None
            smoke(args.binary.resolve(strict=True), Path(workspace), server, previous)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    main()
