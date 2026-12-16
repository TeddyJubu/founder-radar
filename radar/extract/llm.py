"""The provider seam: one protocol, one real implementation, one replay stub.

Rules from 05-pipeline §3.3 and 02-architecture §2, all of them tested:

* **Pin a dated model snapshot, never an alias.** An alias rolls the model
  under you and turns golden tests into flaky tests. The id comes from
  `Settings.llm_model`.
* **Cache by content hash of the EXTRACTED TEXT, not the raw HTML.** Raw HTML
  changes on every load (ad slots, CSRF tokens, cache-busting params), so a raw
  hash never matches. The key is
  `sha256(prompt_version | model_id | normalised_text)`.
* **`llm_cache` records token counts** (`tokens_in`, `tokens_out`) for every
  call. There is deliberately no price ledger: what a call costs is a billing
  question for the provider, not something this pipeline tracks.
* **`ReplayLLM` hard-fails on a miss.** A silent network call in CI is worse
  than a broken test.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from radar.extract.grounding import normalise_ws
from radar.extract.schema import llm_json_schema

log = logging.getLogger(__name__)

# Bump either constant to invalidate every cache entry cleanly.
#
# The subject-selection rule changed, so cached articles must be re-read under
# the new prompt rather than silently retaining an investor or parent record.
PROMPT_VERSION = "2026-08-12.1"
DEFAULT_MODEL = "claude-haiku-4-5-20251001"  # dated snapshot, never an alias

MAX_PROMPT_WORDS = 1500  # startup articles put who/what/how-much up front
MAX_OUTPUT_TOKENS = 2048
# The OpenAI-compatible provider needs far more output headroom than the
# Anthropic one: gateways often route `kilo-auto/free`-style ids to a
# *reasoning* model, whose thinking trace can burn 2-6k tokens before the JSON
# answer appears (verified against api.kilo.ai, Aug 2026). 2048 was enough for
# Anthropic's strict server-side schema; the OpenAI provider gets this instead.
OPENAI_MAX_OUTPUT_TOKENS = 8192
NEAR_DUP_SLICE = (200, 1200)

# --------------------------------------------------------------------- errors


class LLMError(RuntimeError):
    """Base for everything this module raises."""


class ProviderDown(LLMError):
    """The provider is unreachable, rate-limited or erroring.

    This is the only failure the pipeline is allowed to swallow: it triggers
    the deterministic heuristic fallback so the run still completes.
    """


class CacheMiss(LLMError):
    """A replay client was asked for a response it does not have.

    Deliberately NOT a `ProviderDown`: this must surface as a test failure, not
    silently degrade to the heuristic extractor.
    """


class InvalidModelJSON(LLMError):
    """The model returned something that is not the agreed schema."""


# ------------------------------------------------------------------- prompts

SYSTEM_PROMPT = """\
You read one UK startup news article and return one JSON record. You do not \
decide anything else: you never score, rank, deduplicate, or judge whether a \
company is a good investment. Another system does that.

Rules:
1. Report only what the article actually says. Never infer a founder, an \
amount, a sector or a city that is not stated.
2. Every claim you make must be backed by a verbatim quote copied character \
for character from the article. If you cannot quote it, leave the field null \
and do not invent a quote. A quote that is not in the article is the worst \
possible failure.
3. Subject identity: company_name must be the operating startup that is the \
relevant subject — the company receiving the investment, being spun out, or \
whose product or milestone is being reported. Never use the parent company, \
investor, fund, university or acquirer named around it. Set company_role to \
startup for the operating company and to parent, investor, acquirer, \
university or other when company_name is one of those surrounding entities. \
If the article clearly names only a parent, investor or other non-startup, set \
is_about_single_company to false with rejection_reason not_a_startup.
4. Set is_about_single_company to false for round-ups, listicles, market \
reports, opinion pieces, accelerator cohort announcements, and anything \
covering three or more companies with no single subject. Give the matching \
rejection_reason.
5. Money: put equity funding in amount_raised_gbp only when the article states \
it in pounds. If the amount is in another currency, put the number in \
amount_original with the ISO code in amount_currency and leave \
amount_raised_gbp null. Put grants and non-dilutive awards in \
grant_amount_gbp, never in amount_raised_gbp.
6. sector and stage must be one of the listed values, or null. Never guess a \
close-enough value. pre_seed / seed / series_a for those rounds. series_b_plus \
or growth for Series B and later, a growth round, or a company approaching an \
IPO. If the article is about a public company, a stock-market listing, or an \
IPO, set is_about_single_company false with rejection_reason \
already_large_company — that is not an early-stage lead.
7. extraction_confidence is your honest confidence in the whole record: 0.85+ \
for a clear single-company funding story with named founders, 0.3-0.5 for a \
thin regional note with few facts.
8. one_line_description describes the COMPANY, not the article. Say what it \
makes or does, the way the company would say it. Never restate the news event, \
and never reuse the headline. If the article only reports that money changed \
hands and never says what the company does, leave it null.
9. Location and stage need the same proof as money. Set hq_city or \
hq_country_iso2 only when the article says where the company is based or \
headquartered, and copy that span into evidence_quote_hq; a place named only \
as a market, customer or investor location is not HQ and both fields stay \
null. Set stage only when the article names the round or stage, with the span \
in evidence_quote_stage.

Return the JSON record and nothing else."""


def truncate_words(text: str, limit: int = MAX_PROMPT_WORDS) -> str:
    """First `limit` whitespace-separated tokens, original spacing preserved."""
    tokens = list(re.finditer(r"\S+", text or ""))
    if len(tokens) <= limit:
        return text or ""
    return text[: tokens[limit - 1].end()]


def prompt_text(title: str, text: str) -> str:
    """Exactly what the model is shown, and exactly what the cache is keyed on."""
    return f"{(title or '').strip()}\n\n{truncate_words(text or '')}".strip()


def build_user_prompt(
    title: str,
    text: str,
    *,
    url: str | None = None,
    jsonld: dict | None = None,
    validation_error: str | None = None,
) -> str:
    parts = ["<article>"]
    if url:
        parts.append(f"<url>{url}</url>")
    if jsonld:
        hints = {k: v for k, v in jsonld.items() if isinstance(v, str)}
        if hints:
            parts.append("<page_metadata>" + json.dumps(hints, sort_keys=True) + "</page_metadata>")
    parts.append(prompt_text(title, text))
    parts.append("</article>")
    if validation_error:
        parts.append(
            "\nYour previous answer failed schema validation with this error. "
            "Return the corrected record.\n<validation_error>"
            f"{validation_error}</validation_error>"
        )
    return "\n".join(parts)


# --------------------------------------------------------------------- keys


def cache_key(
    text: str,
    model_id: str = DEFAULT_MODEL,
    prompt_version: str = PROMPT_VERSION,
) -> str:
    """`sha256(prompt_version | model_id | normalise_ws(text))`.

    `text` is the *extracted* article text, never the raw HTML.
    """
    blob = f"{prompt_version}|{model_id}|{normalise_ws(text)}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def near_dup_key(text: str) -> str:
    """Hash of `text[200:1200]` after whitespace normalisation.

    Kills ~80% of syndicated copies that exact hashing misses, because the
    syndicating site rewrites the headline and the first paragraph but not the
    middle of the body (05-pipeline §3.3).
    """
    body = normalise_ws(text)[NEAR_DUP_SLICE[0]: NEAR_DUP_SLICE[1]]
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ protocol


@dataclass(frozen=True)
class LLMResponse:
    """One provider call."""

    payload: dict
    model_id: str
    tokens_in: int = 0
    tokens_out: int = 0
    raw_text: str | None = None


@runtime_checkable
class LLMClient(Protocol):
    """The mock seam. Everything downstream depends on this, not on a vendor."""

    model_id: str

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse: ...


# -------------------------------------------------------------- real provider


class AnthropicLLM:
    """The one place a provider SDK is imported.

    `temperature=0`, strict JSON schema enforcement on, dated snapshot id.
    Every provider exception becomes `ProviderDown` so the caller has exactly
    one failure mode to handle.
    """
    concurrent_safe = True


    def __init__(
        self,
        model_id: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        client: Any | None = None,
    ) -> None:
        if model_id.count("-") < 3 or not re.search(r"\d{8}$", model_id):
            # Fail loud rather than let an alias roll the golden tests.
            raise ValueError(
                f"{model_id!r} is not a dated snapshot id — pin one "
                "(e.g. claude-haiku-4-5-20251001), never an alias"
            )
        self.model_id = model_id
        self.max_tokens = max_tokens
        self._api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self._client = client

    def _connect(self) -> Any:
        if self._client is None:
            try:
                import anthropic  # type: ignore
            except ImportError as exc:  # pragma: no cover - env dependent
                raise ProviderDown(f"anthropic SDK not installed: {exc}") from exc
            kwargs = {"api_key": self._api_key} if self._api_key else {}
            self._client = anthropic.Anthropic(**kwargs)
        return self._client

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        client = self._connect()
        try:
            message = client.messages.create(
                model=self.model_id,
                max_tokens=self.max_tokens,
                temperature=0,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={
                    "format": {"type": "json_schema", "schema": llm_json_schema()}
                },
            )
        except Exception as exc:  # network, 429, 5xx, timeout — all the same to us
            raise ProviderDown(f"{type(exc).__name__}: {exc}") from exc

        text = "".join(
            block.text for block in message.content if getattr(block, "type", None) == "text"
        )
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvalidModelJSON(f"not JSON: {exc}") from exc

        usage = getattr(message, "usage", None)
        tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        return LLMResponse(
            payload=payload,
            model_id=self.model_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw_text=text,
        )


class OpenAILLM:
    """OpenAI-format chat completions — OpenAI itself, or any compatible gateway.

    The second provider for the seam, for the case where the only AI credential
    on the box is an OpenAI-shaped key (08-deployment §3 reserves `LLM_PROVIDER`
    and `LLM_API_KEY` for exactly this). Same contract as `AnthropicLLM`: every
    provider exception becomes `ProviderDown`, the caller still has exactly one
    failure mode to handle.

    Two robustness details the Anthropic client does not need:

    * `response_format` json_object is sent because the prompt is already a
      strict "return only JSON" contract, but a gateway that rejects the field
      must degrade to heuristic, not crash — so the whole call is one try.
    * Reasoning models sometimes wrap the JSON in markdown fences, so fences
      are stripped before `json.loads`; and a `content: null` (the reasoning
      ate the whole token budget) is a `ProviderDown`, i.e. heuristic, not a
      quarantine.
    """
    concurrent_safe = True


    def __init__(
        self,
        model_id: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        max_tokens: int = OPENAI_MAX_OUTPUT_TOKENS,
        client: Any | None = None,
    ) -> None:
        self.model_id = model_id
        self.max_tokens = max_tokens
        self._api_key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        self._base_url = (base_url or os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self._client = client
        self._json_mode = True

    def _connect(self) -> Any:
        if self._client is None:
            try:
                import httpx  # type: ignore
            except ImportError as exc:  # pragma: no cover - env dependent
                raise ProviderDown(f"httpx not installed: {exc}") from exc
            self._client = httpx.Client(timeout=90)
        return self._client

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        client = self._connect()
        # The Anthropic client gets the schema enforced server-side via
        # `output_config`; an OpenAI-format gateway usually only honours
        # `json_object`, so the schema must be *told* to the model. Without it,
        # the free tier answers close-enough shapes (founders as strings, extra
        # keys) that fail `Extraction` validation and get quarantined.
        schema_hint = (
            "\n\nYour JSON output MUST match this exact schema — the same key "
            "names, the same types, no extra keys, no omitted required keys. "
            "Arrays keep the exact element shape shown (e.g. founders is an "
            "array of objects with name and role, never strings).\n"
            + json.dumps(llm_json_schema(), sort_keys=True)
        )
        content: str | None = None
        data: dict = {}
        json_mode = self._json_mode
        attempt = 0
        while attempt < 2:
            # A reasoning model (e.g. the free tier of a gateway) can spend the
            # whole token budget thinking and answer `content: null`. That is a
            # bad draw, not a dead provider, so one retry happens here — before
            # the pipeline's heuristic fallback — rather than degrading a whole
            # article over a coin flip.
            body = {
                "model": self.model_id,
                "max_tokens": self.max_tokens,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system + schema_hint},
                    {"role": "user", "content": user},
                ],
            }
            if json_mode:
                body["response_format"] = {"type": "json_object"}
            try:
                response = client.post(
                    f"{self._base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=body,
                )
                if json_mode and getattr(response, "status_code", None) == 400:
                    # An auto-routing gateway (Kilo `kilo-auto/free`, Oct 2026)
                    # can land on a backend without JSON mode and answer 400 to
                    # every call. The prompt already demands JSON and the reply
                    # is parsed and validated, so ask again without the field
                    # and stop sending it to this client.
                    log.warning("LLM gateway rejected response_format (400); "
                                "retrying without JSON mode")
                    json_mode = self._json_mode = False
                    continue
                response.raise_for_status()
                data = response.json()
            except Exception as exc:  # network, 4xx, 5xx, timeout — all the same
                raise ProviderDown(f"{type(exc).__name__}: {exc}") from exc
            attempt += 1

            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise ProviderDown(f"no content in completion: {exc}") from exc
            if content and str(content).strip():
                break
        if not content or not str(content).strip():
            raise ProviderDown("empty completion content on both attempts")
        content = str(content).strip()
        # A reasoning model may fence the JSON; the Anthropic client never sees
        # fences because output_config enforces the schema server-side.
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content).strip()
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise InvalidModelJSON(f"not JSON: {exc}") from exc

        usage = data.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens", 0) or 0)
        tokens_out = int(usage.get("completion_tokens", 0) or 0)
        return LLMResponse(
            payload=payload,
            model_id=self.model_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw_text=content,
        )


class HermesLLM:
    """Extraction through the operator's Hermes install, i.e. Aryan's ChatGPT plan.

    Hermes already runs Today QA on the `openai-codex` provider, so routing
    extraction through it puts every AI call on his subscription: no API key,
    no per-token bill. One `hermes chat` per article, no tools, no rules files,
    one turn — about 13 s each (measured Oct 2026). Same contract as the other
    clients: any failure to get an answer is `ProviderDown` (the caller falls
    back), an answer that is not JSON is `InvalidModelJSON`.
    """
    concurrent_safe = False


    def __init__(
        self,
        model_id: str = "hermes",
        *,
        binary: str | None = None,
        timeout: float = 120,
        runner: Any | None = None,
    ) -> None:
        self.model_id = model_id
        self._binary = binary
        self.timeout = timeout
        self._runner = runner

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        import subprocess

        from radar.qa.today import (
            _hermes_subprocess_env, _refresh_hermes_acl, hermes_argv,
            resolve_hermes_binary,
        )

        binary = self._binary or resolve_hermes_binary()
        if not binary:
            raise ProviderDown("hermes binary not found")
        prompt = (
            system
            + "\n\nYour JSON output MUST match this exact schema — the same key "
            "names, the same types, no extra keys, no omitted required keys.\n"
            + json.dumps(llm_json_schema(), sort_keys=True)
            + "\n\nDo not use any tools. Reply with the JSON object only.\n\n"
            + user
        )
        run = self._runner or subprocess.run
        _refresh_hermes_acl()
        try:
            completed = run(  # noqa: S603 - fixed argv, no shell
                # Owner launch under `radar`, like Today QA. No `--source`:
                # the Codex provider answers it with invalid_params (exit 1).
                hermes_argv(binary, [
                    "chat", "-Q", "--oneshot", "--reasoning", "low",
                    "--max-turns", "1", "--ignore-rules", "--query-file", "-"]),
                input=prompt, capture_output=True, text=True,
                timeout=self.timeout, env=_hermes_subprocess_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderDown(f"hermes: no answer after {self.timeout:g} s") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProviderDown(f"hermes: {type(exc).__name__}: {exc}") from exc
        finally:
            _refresh_hermes_acl()
        text = (completed.stdout or "").strip()
        if completed.returncode != 0 or not text:
            detail = (completed.stderr or text or "").strip().splitlines()[-1:] or [""]
            raise ProviderDown(f"hermes exit {completed.returncode}: {detail[0][:200]}")
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise InvalidModelJSON("hermes answered without a JSON object")
        try:
            payload = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise InvalidModelJSON(f"not JSON: {exc}") from exc
        return LLMResponse(payload=payload, model_id=self.model_id,
                           raw_text=text[start:end + 1])


class CodexLLM:
    """Extraction through the local Codex CLI (`codex exec`).

    Same seat on the provider seam as `HermesLLM`, but talks to Codex
    directly rather than through the operator's Hermes gateway: a ChatGPT
    sign-in in `CODEX_HOME` is all it needs, no API key and no Hermes ACL
    dance. Each article is one sandboxed `codex exec` — read-only, approvals
    never, ephemeral session, every model-visible tool disabled
    (`allow_tools=False`: no shell, no web search), output schema enforced
    CLI-side via `--output-schema`. `CodexUnavailable` becomes `ProviderDown` (the caller
    falls back); an answer that is not the agreed record is
    `InvalidModelJSON`.
    """
    concurrent_safe = True


    def __init__(
        self,
        model_id: str = "codex",
        *,
        binary: str | None = None,
        timeout: float = 120,
        runner: Any | None = None,
    ) -> None:
        self.model_id = model_id
        if runner is not None and hasattr(runner, "run"):
            self._codex = runner
        else:
            from radar.agents.codex import CodexRunner
            self._codex = CodexRunner(timeout=timeout, binary=binary, runner=runner)

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        from radar.agents.codex import CodexUnavailable

        prompt = (
            system
            + "\n\nYour JSON output MUST match this exact schema — the same key "
            "names, the same types, no extra keys, no omitted required keys.\n"
            + json.dumps(llm_json_schema(), sort_keys=True)
            + "\n\nDo not use any tools. Reply with the JSON object only.\n\n"
            + user
        )
        try:
            text = self._codex.run(
                prompt, schema=llm_json_schema(), allow_tools=False
            )
        except CodexUnavailable as exc:
            raise ProviderDown(str(exc)) from exc
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()).strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise InvalidModelJSON("codex answered without a JSON object")
        try:
            payload = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise InvalidModelJSON(f"not JSON: {exc}") from exc
        return LLMResponse(payload=payload, model_id=self.model_id,
                           raw_text=text[start:end + 1])


class FallbackLLM:
    """Primary client first; the secondary when the primary cannot answer.

    Only `ProviderDown` falls through — bad JSON is the article's problem, not
    the provider's. After `trip` provider failures in a row the primary is
    skipped for the rest of the run, so a dead Hermes costs three timeouts,
    not one per article.
    """
    concurrent_safe = False


    def __init__(self, primary: LLMClient, secondary: LLMClient, *, trip: int = 3) -> None:
        self.primary = primary
        self.secondary = secondary
        self.model_id = primary.model_id
        self._trip = trip
        self._failures = 0

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        if self._failures < self._trip:
            try:
                response = self.primary.complete(key=key, system=system, user=user)
                self._failures = 0
                return response
            except ProviderDown as exc:
                self._failures += 1
                log.warning("primary LLM unavailable (%s) — using %s",
                            exc, self.secondary.model_id)
        return self.secondary.complete(key=key, system=system, user=user)


# ------------------------------------------------------------------- factory


def build_llm(
    *,
    provider: str | None = None,
    api_key: str | None = None,
    model_id: str | None = None,
    base_url: str | None = None,
) -> LLMClient | None:
    """One client from env, or `None` for the documented heuristic-only mode.

    `LLM_PROVIDER` is `hermes` (production: the operator's Hermes, falling back
    to an OpenAI-format gateway when `LLM_API_KEY` is set), `anthropic` (the
    code default) or `openai` — any OpenAI-format chat-completions gateway.
    The generic `LLM_API_KEY` (the name 08-deployment
    §3 and the README promise) is read first, then the provider-specific key.
    No key → `None` → heuristic extraction at £0 AI cost, which is a supported
    mode, not an error (README: "with no LLM_API_KEY the system falls back to
    a deterministic heuristic extractor").
    """
    from radar.agents.providers import selected_provider

    provider = (provider or selected_provider("extraction")).lower()
    if provider == "hermes":
        # Aryan's ChatGPT plan via Hermes; an OpenAI-format gateway configured
        # with LLM_API_KEY (+ LLM_MODEL / LLM_BASE_URL) is the fallback.
        primary = HermesLLM()
        key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not key:
            return primary
        return FallbackLLM(primary, OpenAILLM(
            model_id or os.environ.get("LLM_MODEL") or "gpt-4o-mini",
            api_key=key, base_url=base_url))
    if provider == "codex":
        primary = CodexLLM()
        key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not key:
            return primary
        return FallbackLLM(primary, OpenAILLM(
            model_id or os.environ.get("LLM_MODEL") or "gpt-4o-mini",
            api_key=key, base_url=base_url))
    model_id = model_id or os.environ.get("LLM_MODEL") or DEFAULT_MODEL
    if provider in ("openai", "openai_compatible", "openai-compatible"):
        key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not key:
            return None
        return OpenAILLM(model_id, api_key=key, base_url=base_url)
    key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    return AnthropicLLM(model_id, api_key=key)


# ------------------------------------------------------------------- replay


class ReplayLLM:
    """Serves `tests/fixtures/llm_cache` and nothing else.

    A miss is a test failure, not a network call. `REFRESH_LLM=1` is the only
    path allowed to reach a provider; it records the response and returns it,
    so `REFRESH_LLM=1 pytest` re-records cleanly.
    """

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        model_id: str = DEFAULT_MODEL,
        refresh: bool | None = None,
        provider_factory: Callable[[], LLMClient] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.model_id = model_id
        self.refresh = os.environ.get("REFRESH_LLM") == "1" if refresh is None else refresh
        self._provider_factory = provider_factory or (lambda: AnthropicLLM(model_id))
        self.calls: list[str] = []

    def path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        self.calls.append(key)
        path = self.path_for(key)
        if path.is_file():
            record = json.loads(path.read_text())
            return LLMResponse(
                payload=record["payload"],
                model_id=record.get("model_id", self.model_id),
                tokens_in=int(record.get("tokens_in", 0)),
                tokens_out=int(record.get("tokens_out", 0)),
            )

        if not self.refresh:
            raise CacheMiss(
                f"LLM cache miss for {key}. Re-record with REFRESH_LLM=1 pytest, "
                f"or rebuild keys offline with tests/fixtures/rekey_llm_cache.py "
                f"(looked in {self.cache_dir})."
            )

        response = self._provider_factory().complete(key=key, system=system, user=user)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "prompt_version": PROMPT_VERSION,
                    "model_id": response.model_id,
                    "tokens_in": response.tokens_in,
                    "tokens_out": response.tokens_out,
                    "payload": response.payload,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        return response


class StubLLM:
    """A canned client for unit tests that do not need a recorded fixture."""

    def __init__(self, payload: dict | list[dict] | Exception, model_id: str = DEFAULT_MODEL):
        self.model_id = model_id
        self._payloads = payload if isinstance(payload, list) else [payload]
        self.calls: list[dict] = []

    def complete(self, *, key: str, system: str, user: str) -> LLMResponse:
        self.calls.append({"key": key, "system": system, "user": user})
        item = self._payloads[min(len(self.calls) - 1, len(self._payloads) - 1)]
        if isinstance(item, Exception):
            raise item
        return LLMResponse(
            payload=item, model_id=self.model_id, tokens_in=900, tokens_out=180,
        )


# ------------------------------------------------------------------- cache


@dataclass
class CacheEntry:
    payload: dict
    tokens_in: int = 0
    tokens_out: int = 0


class LlmCache:
    """The `llm_cache` table: response payloads keyed by content hash."""

    def __init__(self, db: Any | None) -> None:
        self.db = db

    def get(self, key: str) -> CacheEntry | None:
        if self.db is None:
            return None
        row = self.db.one(
            "SELECT response_json, tokens_in, tokens_out FROM llm_cache WHERE key = ?",
            (key,),
        )
        if row is None:
            return None
        try:
            payload = json.loads(row["response_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        return CacheEntry(
            payload=payload,
            tokens_in=row["tokens_in"] or 0,
            tokens_out=row["tokens_out"] or 0,
        )

    def put(self, key: str, response: LLMResponse) -> None:
        if self.db is None:
            return
        from radar.store.db import now_iso

        self.db.execute(
            """INSERT OR REPLACE INTO llm_cache
               (key, response_json, tokens_in, tokens_out, created_at)
               VALUES (?,?,?,?,?)""",
            (
                key,
                json.dumps(response.payload, sort_keys=True),
                response.tokens_in,
                response.tokens_out,
                now_iso(),
            ),
        )


def quarantine(
    db: Any | None,
    *,
    source_key: str,
    source_url: str | None,
    raw: Any,
    error: str,
) -> None:
    """Keep the bad record for inspection rather than silently dropping it."""
    if db is None:
        return
    from radar.store.db import now_iso

    db.execute(
        "INSERT INTO quarantine (source_key, source_url, raw_json, error, created_at) "
        "VALUES (?,?,?,?,?)",
        (source_key, source_url, json.dumps(raw, default=str), error[:2000], now_iso()),
    )
