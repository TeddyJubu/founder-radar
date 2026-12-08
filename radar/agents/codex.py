"""A shared harness around `codex exec`, the Codex CLI's non-interactive mode.

One `codex exec` per call, fixed argv, the prompt on stdin (`codex exec -`),
never through a shell. The sandbox is pinned to `read-only` with approvals
`never` — the runner answers questions, it does not edit, and no
bypass-sandbox flag is ever emitted. Sessions are `--ephemeral` (no rollout
files) and the workspace root is a fresh empty directory (`--cd`), so Codex
cannot pick up repository context or project-scoped config.

`--ignore-user-config` keeps `$CODEX_HOME/config.toml` out of the run —
no operator-configured MCP servers, tool toggles or model settings leak in —
while authentication still uses `CODEX_HOME` as documented.
`--ignore-rules` additionally excludes user/project execpolicy rules.

The final message is always read back from `--output-last-message`, never
parsed out of stdout, so progress noise cannot pollute the answer. With a
`schema`, `--output-schema` constrains the final message to that JSON
Schema; the schema file lives inside the same throwaway workspace.

The child process gets a filtered environment (see `_ENV_ALLOWLIST`), not a
copy of the parent's — API keys and similar secrets held in this process's
environment are not handed to Codex or to any shell command it may run.
`CODEX_HOME` passes through because that is where Codex keeps its own
sign-in. This is a mitigation, not a guarantee: a read-only sandbox still
permits the agent to read world-readable files inside it, and any credential
stored under `CODEX_HOME` is necessarily reachable.

Every failure mode (binary missing, non-zero exit, timeout, empty answer)
collapses to `CodexUnavailable` carrying a sanitised status — stderr is
deliberately not embedded, because a CLI can echo prompt or credential
material there and callers may log the exception.

`run(..., allow_tools=False)` additionally strips every model-visible tool
surface: `--disable shell_tool` resolves to `ConfigShellToolType::Disabled`
(codex-rs `tools/spec.rs`), which removes both the classic shell tool and the
unified-exec `exec_command`/`write_stdin` pair, and the other `--disable`
flags remove browser/computer use, image tools, connectors, plugins, hooks
and agent-spawning. `-c web_search="disabled"` removes the web-search tool
(the CLI default is `"cached"`, so extraction would otherwise still ship a
search tool). This is a tool-availability guarantee inside the CLI's own
config machinery, not OS confinement — the read-only sandbox stays on as
defence in depth.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Callable


class CodexUnavailable(RuntimeError):
    """The Codex CLI could not produce an answer.

    The only failure this module raises: missing binary, non-zero exit,
    timeout, or an empty reply all land here so a caller can treat a dead
    agent exactly like a dead provider. Messages carry exit status or
    timeout only, never captured output — captured output can contain
    secrets.
    """


_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "CODEX_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

_ENV_PREFIXES = ("LC_",)

_NO_TOOL_FEATURES = (
    "shell_tool",
    "unified_exec",
    "browser_use",
    "computer_use",
    "image_generation",
    "view_image",
    "apps",
    "plugins",
    "hooks",
    "multi_agent",
    "multi_agent_v2",
    "sleep_tool",
    "skill_search",
    "tool_suggest",
    "goals",
)

_NO_TOOLS_ARGV = [
    arg
    for feature in _NO_TOOL_FEATURES
    for arg in ("--disable", feature)
] + ["-c", "tools.experimental_request_user_input.enabled=false", "-c", 'web_search="disabled"']


def _subprocess_env() -> dict[str, str]:
    from radar.agents.providers import DEFAULT_HOME

    env = {
        name: value
        for name, value in os.environ.items()
        if name in _ENV_ALLOWLIST or name.startswith(_ENV_PREFIXES)
    }
    env.setdefault("CODEX_HOME", DEFAULT_HOME)
    return env


def resolve_codex_binary() -> str | None:
    env_bin = (os.environ.get("CODEX_BIN") or "").strip()
    if env_bin:
        if os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
            return env_bin
        return None
    return shutil.which("founder-radar-codex") or shutil.which("codex")


class CodexRunner:
    """One bounded, sandboxed `codex exec` per `run()` call.

    `runner` is the subprocess seam: injectable in tests, `subprocess.run`
    in production. It must accept the same kwargs as `subprocess.run`
    (argv, input, capture_output, text, timeout, env, cwd).
    """

    def __init__(
        self,
        timeout: float = 120,
        binary: str | None = None,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.timeout = timeout
        self._binary = binary
        self._runner = runner or subprocess.run

    def run(
        self,
        prompt: str,
        *,
        schema: dict | None = None,
        allow_tools: bool = True,
        allow_web_search: bool = False,
    ) -> str:
        binary = self._binary or resolve_codex_binary()
        if not binary:
            raise CodexUnavailable(
                "codex binary not found (CODEX_BIN unset or invalid, not on PATH)"
            )

        with tempfile.TemporaryDirectory(prefix="codex-agent-") as workdir:
            out_path = os.path.join(workdir, "last-message.txt")
            argv = [
                binary,
                "--ask-for-approval",
                "never",
                "--no-daemon",
                "exec",
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--ignore-rules",
                "--cd",
                workdir,
                "--output-last-message",
                out_path,
            ]
            if not allow_tools:
                argv += _NO_TOOLS_ARGV[:-2] + [
                    "-c", 'web_search="live"' if allow_web_search else 'web_search="disabled"',
                ]
            if schema is not None:
                schema_path = os.path.join(workdir, "output-schema.json")
                with open(schema_path, "w", encoding="utf-8") as fh:
                    json.dump(schema, fh)
                argv += ["--output-schema", schema_path]
            argv.append("-")

            try:
                completed = self._runner(
                    argv,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    env=_subprocess_env(),
                    cwd=workdir,
                )
            except subprocess.TimeoutExpired as exc:
                raise CodexUnavailable(
                    f"codex: no answer after {self.timeout:g} s"
                ) from exc
            except (OSError, subprocess.SubprocessError) as exc:
                raise CodexUnavailable(
                    f"codex: could not launch ({type(exc).__name__})"
                ) from exc

            if completed.returncode != 0:
                raise CodexUnavailable(f"codex exit {completed.returncode}")

            try:
                with open(out_path, encoding="utf-8") as fh:
                    text = fh.read().strip()
            except OSError:
                text = ""

            if not text:
                raise CodexUnavailable("codex returned an empty answer")
            return text
