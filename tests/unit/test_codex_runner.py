"""The shared Codex CLI runner used by every codex-backed agent.

`CodexRunner` shells out to `codex exec` — fixed argv, prompt on stdin, a
read-only sandbox, no approvals, an ephemeral session in an isolated empty
working directory, and a filtered environment. Everything here injects the
subprocess callable, so the suite never spawns a real codex.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from radar.agents.codex import CodexRunner, CodexUnavailable, resolve_codex_binary


class _Done:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def _write_last_message(argv, text):
    out_path = argv[argv.index("--output-last-message") + 1]
    with open(out_path, "w") as fh:
        fh.write(text)


def _record(answer="the answer", returncode=0, stderr=""):
    seen = {}

    def runner(argv, **kw):
        seen.update(argv=list(argv), **kw)
        _write_last_message(seen["argv"], answer)
        return _Done("", returncode, stderr)

    return runner, seen


def test_resolve_codex_binary_prefers_codex_bin_env(monkeypatch, tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(binary))
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: "/usr/bin/codex")
    assert resolve_codex_binary() == str(binary)


def test_resolve_codex_binary_falls_back_to_path_when_env_unset(monkeypatch):
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(
        "radar.agents.codex.shutil.which",
        lambda name: "/usr/local/bin/codex" if name == "codex" else None,
    )
    assert resolve_codex_binary() == "/usr/local/bin/codex"


def test_resolve_codex_binary_invalid_env_path_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_BIN", str(tmp_path / "missing"))
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: "/usr/bin/codex")
    assert resolve_codex_binary() is None


def test_resolve_codex_binary_nonexecutable_env_path_fails_closed(monkeypatch, tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    monkeypatch.setenv("CODEX_BIN", str(binary))
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: "/usr/bin/codex")
    assert resolve_codex_binary() is None


def test_resolve_codex_binary_returns_none_when_absent(monkeypatch):
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: None)
    assert resolve_codex_binary() is None


def test_run_invokes_codex_exec_readonly_with_prompt_on_stdin():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("PROMPT")

    argv = seen["argv"]
    assert argv[0] == "/bin/codex"
    exec_idx = argv.index("exec")
    assert exec_idx > 0
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--ask-for-approval") + 1] == "never"
    assert argv.index("--ask-for-approval") < exec_idx
    assert "--no-daemon" in argv and argv.index("--no-daemon") < exec_idx
    assert "--ephemeral" in argv
    assert "--skip-git-repo-check" in argv
    assert argv[-1] == "-"
    assert seen["input"] == "PROMPT"
    assert seen["timeout"] == 120
    assert seen["text"] is True and seen["capture_output"] is True


def test_run_places_global_options_before_exec_subcommand():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p")

    argv = seen["argv"]
    exec_idx = argv.index("exec")
    global_flags = {arg for arg in argv[1:exec_idx] if arg.startswith("--")}
    assert global_flags == {"--ask-for-approval", "--no-daemon"}
    exec_only_flags = {"--ask-for-approval", "--no-daemon"}
    assert not exec_only_flags.intersection(argv[exec_idx + 1:])


def test_run_isolates_user_config_rules_and_workspace():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p")

    argv = seen["argv"]
    assert "--ignore-user-config" in argv
    assert "--ignore-rules" in argv
    workdir = argv[argv.index("--cd") + 1]
    assert seen["cwd"] == workdir
    assert workdir != os.getcwd()
    out_path = argv[argv.index("--output-last-message") + 1]
    assert out_path.startswith(workdir + "/")


def test_run_never_requests_sandbox_bypass():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p")
    argv = seen["argv"]
    banned = {"--yolo", "--dangerously-bypass-approvals-and-sandbox",
              "danger-full-access", "workspace-write"}
    assert not banned.intersection(argv)


def test_run_default_keeps_tools_available():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p")

    argv = seen["argv"]
    assert "--disable" not in argv
    assert "-c" not in argv
    assert not any(arg.startswith("web_search") for arg in argv)


def test_run_allow_tools_false_disables_tool_surfaces():
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p", allow_tools=False)

    argv = seen["argv"]
    exec_idx = argv.index("exec")
    tail = argv[exec_idx + 1:]
    disabled = {tail[i + 1] for i, a in enumerate(tail)
                if a == "--disable" and i + 1 < len(tail)}
    for feature in ("shell_tool", "unified_exec", "browser_use",
                    "computer_use", "image_generation", "view_image",
                    "apps", "plugins", "hooks", "multi_agent",
                    "multi_agent_v2", "sleep_tool", "skill_search",
                    "tool_suggest", "goals"):
        assert feature in disabled
    configs = [tail[i + 1] for i, arg in enumerate(tail) if arg == "-c"]
    assert 'web_search="disabled"' in configs
    assert "tools.experimental_request_user_input.enabled=false" in configs
    assert argv[-1] == "-"


def test_run_web_only_disables_every_local_tool_surface():
    from radar.agents.codex import _NO_TOOL_FEATURES

    runner, seen = _record()
    result = CodexRunner(binary="/bin/codex", runner=runner).run(
        "p", schema=None, allow_tools=False, allow_web_search=True,
    )
    argv = seen["argv"]
    disabled = {argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable"}
    assert disabled == set(_NO_TOOL_FEATURES)
    configs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
    assert configs == ["tools.experimental_request_user_input.enabled=false", 'web_search="live"']
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--ask-for-approval") + 1] == "never"
    assert "--ignore-user-config" in argv
    assert "--ignore-rules" in argv
    assert result == "the answer"


def test_run_allow_tools_false_still_reads_last_message_and_schema():
    seen = {}

    def runner(argv, **kw):
        seen["argv"] = list(argv)
        assert "--disable" in argv
        schema_path = argv[argv.index("--output-schema") + 1]
        with open(schema_path) as fh:
            seen["schema"] = json.load(fh)
        _write_last_message(seen["argv"], '{"a": 1}')
        return _Done("")

    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    result = CodexRunner(binary="/bin/codex", runner=runner).run(
        "p", schema=schema, allow_tools=False
    )
    assert result == '{"a": 1}'
    assert seen["schema"] == schema


def test_run_returns_the_last_message_file_not_stdout():
    def runner(argv, **kw):
        _write_last_message(list(argv), "clean answer")
        return _Done("noisy stdout\nnot the answer")

    result = CodexRunner(binary="/bin/codex", runner=runner).run("p")
    assert result == "clean answer"


def test_run_with_schema_writes_schema_inside_workspace():
    seen = {}

    def runner(argv, **kw):
        seen["argv"] = list(argv)
        schema_path = argv[argv.index("--output-schema") + 1]
        with open(schema_path) as fh:
            seen["schema"] = json.load(fh)
        _write_last_message(seen["argv"], '{"verdict": "ok"}')
        return _Done("")

    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}}
    result = CodexRunner(binary="/bin/codex", runner=runner).run("p", schema=schema)

    assert result == '{"verdict": "ok"}'
    assert seen["schema"] == schema
    workdir = seen["argv"][seen["argv"].index("--cd") + 1]
    schema_path = seen["argv"][seen["argv"].index("--output-schema") + 1]
    assert schema_path.startswith(workdir + "/")


def test_run_missing_binary_is_codex_unavailable(monkeypatch):
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: None)
    with pytest.raises(CodexUnavailable):
        CodexRunner(runner=lambda *a, **k: _Done("x")).run("p")


def test_run_invalid_codex_bin_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_BIN", str(tmp_path / "missing"))
    monkeypatch.setattr("radar.agents.codex.shutil.which", lambda name: "/usr/bin/codex")
    with pytest.raises(CodexUnavailable):
        CodexRunner(runner=lambda *a, **k: _Done("x")).run("p")


def test_run_nonzero_exit_is_sanitised_and_never_leaks_stderr():
    secret = "sk-proj-9f8e7d6c5b4a"
    runner, _ = _record(returncode=1, stderr=f"auth failed for {secret}\nmore detail")
    with pytest.raises(CodexUnavailable) as err:
        CodexRunner(binary="/bin/codex", runner=runner).run("p")
    assert "exit 1" in str(err.value)
    assert secret not in str(err.value)
    assert "auth failed" not in str(err.value)


def test_run_timeout_is_codex_unavailable():
    def runner(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    with pytest.raises(CodexUnavailable, match="120"):
        CodexRunner(binary="/bin/codex", runner=runner).run("p")


def test_run_empty_answer_is_codex_unavailable():
    runner, _ = _record("   ")
    with pytest.raises(CodexUnavailable):
        CodexRunner(binary="/bin/codex", runner=runner).run("p")


def test_run_launch_error_is_codex_unavailable_without_leaking():
    def runner(argv, **kw):
        raise OSError("secret-bearing detail")

    with pytest.raises(CodexUnavailable) as err:
        CodexRunner(binary="/bin/codex", runner=runner).run("p")
    assert "secret-bearing detail" not in str(err.value)


def test_run_env_is_filtered_and_never_carries_parent_secrets(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("LLM_API_KEY", "sk-llm-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("CODEX_HOME", "/home/op/.codex")
    monkeypatch.setenv("LC_TIME", "en_GB.UTF-8")
    runner, seen = _record()
    CodexRunner(binary="/bin/codex", runner=runner).run("p")

    env = seen["env"]
    assert env["CODEX_HOME"] == "/home/op/.codex"
    assert env["LC_TIME"] == "en_GB.UTF-8"
    assert "PATH" in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "LLM_API_KEY" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "OPENAI_API_KEY" not in env


def test_custom_timeout_is_honoured():
    runner, seen = _record()
    CodexRunner(timeout=7.5, binary="/bin/codex", runner=runner).run("p")
    assert seen["timeout"] == 7.5
