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
        self.calls = []
        self.refresh_calls = []
        self.refresh_received = threading.Event()
        self.refresh_release = threading.Event()
        self.refresh_delay = 0
        self.refresh_rejected = False
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.endswith("/wham/usage"):
            alias = self.headers.get("ChatGPT-Account-ID", "").removeprefix("fake-workspace-")
            self.server.calls.append(alias)
            if alias in self.server.unauthorized:
                return self.reply(401, {"error": "synthetic unauthorized"})
            if alias not in self.server.limits or alias in self.server.failed:
                return self.reply(503, {})
            short, long = self.server.limits[alias]
            self.reply(200, {
                "account_id": f"fake-workspace-{alias}",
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
            self.reply(200, {"models": []})
        else:
            self.reply(404, {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path != "/test/token":
            return self.reply(200 if self.path == "/test/revoke" else 404, {})

        token = json.loads(body)["refresh_token"]
        self.server.refresh_calls.append(token)
        self.server.refresh_received.set()
        if self.server.refresh_rejected:
            return self.reply(401, {"error": {"code": "refresh_token_invalidated"}})
        if token != "fake-refresh-alpha" or len(self.server.refresh_calls) != 1:
            return self.reply(401, {"error": {"code": "refresh_token_reused"}})
        self.server.refresh_release.wait(timeout=8)
        time.sleep(self.server.refresh_delay)
        return self.reply(200, {
            "access_token": synthetic_auth("alpha")["tokens"]["access_token"],
            "refresh_token": "fake-refresh-rotated",
        })

    @staticmethod
    def window(percent, seconds):
        return {
            "used_percent": percent,
            "limit_window_seconds": seconds,
            "reset_after_seconds": 300,
            "reset_at": int(time.time()) + 300,
        }

    def reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def synthetic_auth(alias, expires_in=86400):
    payload = {"https://api.openai.com/auth": {
        "chatgpt_user_id": f"fake-user-{alias}",
        "chatgpt_account_id": f"fake-workspace-{alias}",
        "chatgpt_plan_type": "plus",
    }, "email": f"{alias}@example.invalid", "exp": int(time.time()) + expires_in}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": f"e30.{encoded}.fake",
            "access_token": f"e30.{encoded}.fake",
            "refresh_token": f"fake-refresh-{alias}",
            "account_id": f"fake-workspace-{alias}",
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


def smoke(binary, root, server):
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
        'check_for_update_on_startup = false\n'
        'model = "gpt-5.1-codex"\n'
        'approval_policy = "never"\n'
        '[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
    )
    config = home / "config.toml"
    config.write_text(settings)
    default_auth = home / "auth.json"
    default_auth.write_text(json.dumps(synthetic_auth("default")))
    default_before = default_auth.read_bytes()
    for alias in ("alpha", "beta"):
        directory = home / "account-routing" / "profiles" / alias
        directory.mkdir(parents=True)
        (directory / "auth.json").write_text(json.dumps(synthetic_auth(alias)))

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
    before = (profiles / "delta" / "auth.json").read_bytes()
    statuses = list_accounts()
    assert statuses["alpha"] == "40% available in its tightest window", statuses
    assert statuses["beta"].startswith("at its usage limit"), statuses
    assert statuses["delta"] == "usage unavailable (server rejected the credential)", statuses
    assert statuses["epsilon"] == "usage unavailable", statuses
    assert statuses["gamma"] == "signed out or needs a new login", statuses
    assert (profiles / "delta" / "auth.json").read_bytes() == before
    server.limits["beta"] = (10, 90)
    server.unauthorized.clear()
    print("PASS account list reports live quota, rejected credentials, unavailable usage and missing sign-in", flush=True)

    config.write_text(settings + '\n[account_routing]\naccounts = ["alpha", "beta"]\n'
                      '[account_routing.folders]\n' + json.dumps(str(nested)) + ' = ["beta"]\n')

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
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Number or Enter to cancel:")
        terminal.expect("at its usage limit (reset:")
        terminal.send(b"\n")
        terminal.expect("No Codex account selected")
        assert b"Codex account:" not in terminal.output
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Number or Enter to cancel:")
        terminal.send(b"2\n")
        terminal.expect("Codex account: beta")
        binding = home / "account-routing" / "bindings" / f"{existing}.json"
        terminal.wait_for(binding.exists, timeout=30)
        assert json.loads(binding.read_text())["alias"] == "beta"
    print("PASS exhausted-account picker, cancellation and persisted reassignment", flush=True)

    server.limits["alpha"] = (0, 0)
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Codex account: beta")
        terminal.wait_for(lambda: terminal.shows_account_footer("beta"), timeout=30)
    print("PASS resumed session shows its saved account despite a higher-ranked alternative", flush=True)

    beta_auth = home / "account-routing" / "profiles" / "beta" / "auth.json"
    beta_before = beta_auth.read_bytes()
    server.unauthorized.add("beta")
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Number or Enter to cancel:")
        assert b"beta | usage unavailable (server rejected the credential)" in terminal.output, terminal.output
        assert b"needs a new login" not in terminal.output
    assert beta_auth.read_bytes() == beta_before
    server.unauthorized.clear()
    print("PASS quota 401 leaves credentials alone and reports unavailable usage", flush=True)

    logout = subprocess.run([binary, "accounts", "logout", "beta"], cwd=cwd, env=env,
                            text=True, capture_output=True, timeout=15)
    assert logout.returncode == 0, logout.stderr
    assert not beta_auth.exists()
    assert default_auth.read_bytes() == default_before
    with launch(binary, env, cwd, "resume", existing) as terminal:
        terminal.expect("Number or Enter to cancel:")
        terminal.expect("needs a new login")
    print("PASS session whose linked account needs login", flush=True)

    unowned = str(uuid.uuid4())
    metadata = dict(existing_line["payload"], id=unowned, session_id=unowned)
    for key in ("account_scoped", "creator_user_id", "creator_account_id"):
        metadata.pop(key)
    (rollouts / f"rollout-{stamp}-{unowned}.jsonl").write_text(
        json.dumps(dict(existing_line, payload=metadata)) + "\n" + json.dumps(test_item) + "\n"
    )
    with launch(binary, env, cwd, "resume", unowned) as terminal:
        terminal.expect("the session has no matching account")
        terminal.send(b"1\n")
        terminal.expect("Codex account: alpha")
        binding = home / "account-routing" / "bindings" / f"{unowned}.json"
        terminal.wait_for(binding.exists, timeout=30)
        assert json.loads(binding.read_text())["alias"] == "alpha"
    print("PASS legacy session with no account is assigned on first successful opening", flush=True)

    verify_refresh(binary, env, cwd, home, server)

    config.write_text(settings)
    with launch(binary, env, cwd) as terminal:
        terminal.wait_for(lambda: b"gpt-5.1-codex" in terminal.output or b"Codex v0.172.0" in terminal.output,
                          timeout=30)
        assert b"Codex account:" not in terminal.output
        assert not terminal.shows_account_footer("default")
    assert default_auth.read_bytes() == default_before
    print("PASS opt-out and original credential isolation", flush=True)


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
    args = parser.parse_args()
    server = QuotaServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="codex-routing-test-") as workspace:
            smoke(args.binary.resolve(strict=True), Path(workspace), server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    main()
