# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import datetime
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Set, Union
from urllib.parse import unquote, urlparse
import litellm
import urllib3
from docker.errors import DockerException

from pathlib import Path

from patchwise import PACKAGE_NAME, SANDBOX_PATH
from patchwise.docker import DockerManager
from patchwise.patch_review.ai_agent.tool_definitions import (
    BASH_MAX_TIMEOUT,
    NAVIGATION_TOOLS,
    SUBSYSTEM_GUIDE_TOOLS,
    TOOLS,
)
from patchwise.patch_review.ai_review.review_prompts import (
    _load_subsystem_guide,
    list_subsystem_guides,
)
from patchwise.patch_review.ai_review.ts_cache import TsCache
from patchwise.patch_review.ai_review.ts_indexer import TsIndex
from patchwise.ui import events
from patchwise.utils.config import ModelConfig, parse_config
from patchwise.utils.decorators import retry
from patchwise.utils.sandbox import append_line_locked

urllib3.disable_warnings()

# Silence litellm's "Provider List: https://docs.litellm.ai/docs/providers"
# banner (and the rest of its on-exception debug info) — it prints directly to
# the console, repeatedly, and corrupts the live dashboard.
litellm.suppress_debug_info = True
os.environ["OTEL_SDK_DISABLED"] = "true"
litellm.ssl_verify = False

DEFAULT_MODEL = "openai/responses/Pro"
DEFAULT_API_BASE = "https://api.openai.com/v1"
AGENT_MAX_ITERATIONS = 50

# Per-completion output-token cap. A 4096 default may truncate a full final
# synthesis (root cause + unified diff) mid-generation and leave
# run_agent_loop with an empty answer.
AGENT_MAX_OUTPUT_TOKENS = int(os.environ.get("PATCHWISE_MAX_OUTPUT_TOKENS") or 16384)


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw and raw.isdigit() and int(raw) > 0 else default


def build_system_message(*segments: str) -> dict:
    """Build a system message split into independently reusable segments.

    Each segment boundary becomes a provider cache breakpoint (_inject_prompt_caching
    marks every block but the last), so providers can reuse whichever leading run
    of segments a phase shares.
    
    Without the breakpoints a prefix shared only *inside* a message may not be reusable:
    OpenAI's implicit breakpoint lands at the end of the latest eligible
    message (a user message or tool response), which sits past the whole system
    prompt, so changing anything after the shared part misses.
    """
    blocks = [{"type": "text", "text": s} for s in segments if s]
    return {"role": "system", "content": blocks}


# @retry binds max_retries at decoration time, so it must be a constant read at import.
DEFAULT_MAX_API_RETRIES = _positive_int_env("PATCHWISE_MAX_API_RETRIES", 10)

# Corrective re-prompts complete_until_json spends on validation errors
AGENT_JSON_RETRIES = 5

_TOOL_LOG_LOCK = threading.Lock()


def uri_to_path(uri: str) -> str:
    """Convert a file:// URI to file path."""
    return unquote(urlparse(uri).path)


class Agent:
    model: str = DEFAULT_MODEL
    api_base: str = DEFAULT_API_BASE
    api_key: Optional[str] = None
    reasoning_effort: Optional[str] = None
    extra_headers: Optional[dict[str, str]] = None
    docs_dir: Optional[str] = None
    _tools: tuple[str, ...] = ()
    _allowed_tools: tuple[str, ...] = ()
    _final_tool: Optional[str] = None
    # State changes must finish before later calls read or change the same state.
    _SERIAL_TOOLS: frozenset[str] = frozenset(
        {"record_finding", "record_verdict", "write_file_str"}
    )
    SUBAGENT_ITER_CAP: int = 25
    _READONLY_SUBAGENT_TOOLS: frozenset[str] = (
        frozenset(NAVIGATION_TOOLS) | frozenset(SUBSYSTEM_GUIDE_TOOLS) | {"bash_timeout"}
    )
    SUBAGENT_INSTRUCTIONS = """
# Read-Only Investigation Subagent

You are investigating a focused question on behalf of another agent. You have
read-only access to the workspace through the allowed navigation tools and
read-only `bash`. You cannot modify files, record findings, or spawn further
subagents.

The caller sees only your final response, not your tool calls or intermediate
reasoning. Answer the question directly and completely, grounded in the code,
documentation, or git history you inspected. If anything could not be verified,
say so explicitly rather than guessing.

## Output

Structure your response with two sections:

### Answer
Direct answer to the question, noting any unresolved gaps.

### Evidence
The code, documentation, or git history that supports your answer, with
workspace-relative paths, line numbers, and relevant excerpts.
"""

    @classmethod
    def get_logger(cls) -> logging.Logger:
        return logging.getLogger(f"{PACKAGE_NAME}.{cls.__name__.lower()}")

    # TODO: remove kernel_path and use docker instead
    def __init__(
        self,
        kernel_path: str,
        docker_manager: DockerManager,
        enable_edit_tools: bool = False,
        docs_subdir: Optional[str] = None,
        *,
        tools: Sequence[str] = (),
        allowed_tools: Optional[Sequence[str]] = None,
        final_tool: Optional[str] = None,
        role: Optional[str] = None,
        model_config: ModelConfig = ModelConfig(),
        max_parallel_subagents: Optional[int] = None,
        ts_cache: Optional[TsCache] = None,
    ):
        self._tools = tuple(tools)
        self._allowed_tools = (
            tuple(allowed_tools) if allowed_tools is not None else self._tools
        )
        self._final_tool = final_tool
        self._max_parallel_subagents = max_parallel_subagents
        self._validate_tools()
        self.role = role
        # Empty fields keep the class's model config.
        self.model = model_config.model or Agent.model
        self.reasoning_effort = model_config.reasoning_effort or Agent.reasoning_effort
        provider = model_config.provider
        if provider is not None:
            self.api_base = provider.url
            self.api_key = provider.api_key
            self.extra_headers = provider.extra_headers
        self.logger = self.get_logger()
        self.docker_manager = docker_manager
        self.enable_edit_tools = enable_edit_tools
        self._state_lock = threading.Lock()
        self._subagent_semaphore = (
            threading.Semaphore(max_parallel_subagents)
            if max_parallel_subagents and max_parallel_subagents > 0
            else None
        )
        self.subagents: List["Agent"] = []
        self._subagent_counter: int = 0
        self.shared_user_prompt: str = ""
        self.seen_files: Set[str] = set()

        # Connect to the Redis ts-cache and set up the host-side index
        blocklist = parse_config()["indexing"]["blocklist"]
        self._ts_cache = ts_cache if ts_cache is not None else TsCache()
        self._ts_index = TsIndex(
            docker_manager=docker_manager, cache=self._ts_cache, blocklist=blocklist
        )
        # Summed for observability; there is no run-wide token cap.
        self.tokens_used: int = 0
        self.input_tokens: int = 0
        self.cached_tokens: int = 0
        self.reasoning_tokens: int = 0
        self.output_tokens: int = 0
        self.api_retries: int = 0
        self.hit_iteration_cap: bool = False
        # True while the tool calls of a loop's forced last turn (after the
        # iteration cap or budget) run; no further turn follows them.
        self.final_turn: bool = False

        # Cumulative wall-clock seconds spent waiting for API responses.
        self.time_waiting_for_ai_response: float = 0.0

        # Per-phase ceiling on tokens_used, deliberately not a run-wide total: a
        # shared total lets a heavy phase starve a later one. None disables it.
        self.token_budget: Optional[int] = None

        # Context-window guard (distinct from token_budget, which is cumulative
        # cost). context_token_limit caps the *per-request input size* — the
        # prompt tokens of a single completion, which is what the model's context
        # window (e.g. 1M for gpt-5) actually bounds. last_prompt_tokens /
        # peak_prompt_tokens track the input size the provider reported.
        self.context_token_limit: Optional[int] = None
        self.last_prompt_tokens: int = 0
        self.peak_prompt_tokens: int = 0

        # Label and iteration of the current phase/subtask (e.g. "planner",
        # "exec:t2"), tagged onto every tool-call log line so per-subtask tool
        # usage is traceable. Set per-loop by run_agent_loop. The review runs the
        # phases sequentially on this one Agent, so plain instance attributes
        # suffice.
        self.current_label: str = ""
        self.current_iteration: int = 0

        self.seen_files |= self._files_in_diff()

        self.kernel_path = kernel_path
        if docs_subdir is None:
            docs_subdir = (
                self._check_docs_dir(self.docs_dir)
                if self.docs_dir
                else self._detect_docs_tree()
            )
        self._docs_subdir = docs_subdir

    def _validate_tools(self) -> None:
        unknown = set(self._tools + self._allowed_tools) - TOOLS.keys()
        if unknown:
            raise ValueError(f"Unknown tools: {sorted(unknown)}")
        if not set(self._allowed_tools) <= set(self._tools):
            raise ValueError("allowed_tools must be a subset of tools")
        names = [TOOLS[k]["function"]["name"] for k in self._tools]
        if len(names) != len(set(names)):
            raise ValueError("Tool function names must be unique")
        if self._final_tool is not None and self._final_tool not in self._allowed_tools:
            raise ValueError("The final tool must be an executable tool")
        if "agent" in self._allowed_tools and (
            self._max_parallel_subagents is None or self._max_parallel_subagents <= 0
        ):
            raise ValueError(
                "max_parallel_subagents must be positive when 'agent' is allowed"
            )

    @retry(
        max_retries=DEFAULT_MAX_API_RETRIES,
        exceptions=(
            litellm.Timeout,
            litellm.RateLimitError,
            litellm.InternalServerError,
            litellm.OpenAIError,
        ),
    )
    def completion_with_retry(self, **kwargs) -> Any:
        if "tools" in kwargs:
            raise ValueError("Configure tools when constructing the agent")
        schemas = self.get_tools()
        if schemas:
            kwargs["tools"] = schemas
            if self._allowed_tools:
                kwargs.setdefault("tool_choice", "auto")
            else:
                kwargs["tool_choice"] = "none"
            allowed = list(kwargs.get("allowed_openai_params") or [])
            kwargs["allowed_openai_params"] = list(
                dict.fromkeys(allowed + ["tools", "tool_choice"])
            )
        else:
            kwargs.pop("tool_choice", None)
        kwargs.setdefault("model", self.model)
        kwargs.setdefault("api_base", self.api_base)
        kwargs.setdefault("api_key", self.api_key)
        configured_headers = self.extra_headers or {}
        request_headers = kwargs.get("extra_headers") or {}
        if configured_headers or request_headers:
            kwargs["extra_headers"] = {**configured_headers, **request_headers}
        if self.reasoning_effort:
            kwargs.setdefault("reasoning_effort", self.reasoning_effort)
        self._inject_prompt_caching(kwargs)
        self.logger.debug(
            "Making API call with model: %s, api_base: %s",
            kwargs["model"],
            kwargs["api_base"],
        )
        t0 = time.monotonic()
        response = litellm.completion(**kwargs)
        self.time_waiting_for_ai_response += time.monotonic() - t0
        usage = getattr(response, "usage", None)
        if usage is not None:
            total_tokens = getattr(usage, "total_tokens", 0) or 0
            self.tokens_used += total_tokens
            if total_tokens:
                events.emit(events.TOKENS, delta=total_tokens)
            pt = getattr(usage, "prompt_tokens", 0) or 0
            self.last_prompt_tokens = pt
            self.peak_prompt_tokens = max(self.peak_prompt_tokens, pt)
            self.input_tokens += pt
            ct = getattr(usage, "prompt_tokens_details", None)
            self.cached_tokens += (getattr(ct, "cached_tokens", 0) or 0) if ct else 0
            cd = getattr(usage, "completion_tokens_details", None)
            self.reasoning_tokens += (
                (getattr(cd, "reasoning_tokens", 0) or 0) if cd else 0
            )
            self.output_tokens += getattr(usage, "completion_tokens", 0) or 0
        return response

    # Anthropic rejects a request carrying more than this many cache_control blocks.
    ANTHROPIC_BREAKPOINT_CAP = 4

    @staticmethod
    def _segment_breakpoints(kwargs: dict) -> List[dict]:
        """The system-prompt blocks to cache, outermost prefix first.

        Every block but the last, since a build_system_message segment boundary
        is exactly where one phase's shared prefix can end.
        """
        system = next(
            (m for m in kwargs["messages"] if m.get("role") == "system"), None
        )
        segments = system.get("content") if system else None
        if not isinstance(segments, list):
            return []
        return [b for b in segments[:-1] if isinstance(b, dict)]

    @staticmethod
    def _inject_prompt_caching(kwargs: dict) -> None:
        """Translate segment boundaries into the provider's own cache markers.

        Dispatch on the litellm provider prefix.
        """
        marked = Agent._segment_breakpoints(kwargs)
        model = kwargs["model"].lower()
        if model.startswith("anthropic"):
            Agent._mark_anthropic(kwargs, marked)
        elif model.startswith("openai"):
            Agent._mark_openai(kwargs, marked)

    @staticmethod
    def _mark_openai(kwargs: dict, marked: List[dict]) -> None:
        if not marked:
            return
        # TODO: LiteLLM's openai/responses/ bridge drops these markers as of
        # 1.105.4. Remove this note once upstream preserves the breakpoints.
        for block in marked:
            # OpenAI honors a per-block breakpoint only if the request opts in.
            block["prompt_cache_breakpoint"] = {"mode": "explicit"}
        # Keep the provider's own breakpoint on the newest user/tool message, so the
        # growing conversation tail stays cached alongside our breakpoints.
        kwargs.setdefault("prompt_cache_options", {"mode": "implicit"})

    @staticmethod
    def _mark_anthropic(kwargs: dict, marked: List[dict]) -> None:
        """Anthropic caches only a prefix ending at an explicit cache_control.

        Without one, Claude re-prefills the whole growing conversation every turn.
        """
        messages = kwargs["messages"]
        # The conversation list is reused and grows across turns, so a mark left on
        # a prior turn's last message persists and they soon exceed the cap (a hard
        # 400). Clear all, then re-derive the ones this turn wants.
        for m in messages:
            content = m.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        block.pop("cache_control", None)

        def mark(message: dict) -> None:
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = [{"type": "text", "text": content}]
                content = message["content"]
            if isinstance(content, list) and content and isinstance(content[-1], dict):
                content[-1]["cache_control"] = {"type": "ephemeral"}

        # Spend the cap newest-first: the tail mark is the one that pays off.
        mark(messages[-1])
        for block in reversed(marked[: Agent.ANTHROPIC_BREAKPOINT_CAP - 1]):
            block["cache_control"] = {"type": "ephemeral"}

    def budget_remaining(self) -> bool:
        """True while the current phase's token ceiling is unset or not yet hit."""
        return self.token_budget is None or self.tokens_used < self.token_budget

    def _log_final_response(self, response: Any, content: str) -> None:
        """Record the terminating turn's finish_reason + token usage so an empty
        final answer is diagnosable."""
        choice = response.choices[0]
        usage = getattr(response, "usage", None)
        reasoning = getattr(choice.message, "reasoning_content", None) or ""
        detail = (
            f"[{self.current_label}] final answer: "
            f"finish_reason={getattr(choice, 'finish_reason', None)}, "
            f"content_chars={len(content)}, reasoning_chars={len(reasoning)}, "
            f"completion_tokens={getattr(usage, 'completion_tokens', None)}"
        )
        if content.strip():
            self.logger.info(f"{detail}\n{content}")
        elif self.current_label.startswith("fp-filter"):
            # The filter answers through record_verdict, so no text is expected.
            self.logger.debug(detail)
        else:
            self.logger.warning(f"empty final answer — {detail}")

    # TODO: rename to loop()
    def run_agent_loop(
        self,
        messages: list[dict],
        max_iterations: Optional[int] = None,
        label: Optional[str] = None,
    ) -> str:
        """Run the agent loop, calling the LLM iteratively until it stops requesting tools.

        Args:
            messages: Initial message list (system + user turns).
            max_iterations: Per-call iteration cap (defaults to AGENT_MAX_ITERATIONS).
                The multi-phase review uses smaller caps for plan/critic/filter
                loops than for execution subagents.
            label: Phase/subtask label for tool-call logging. Defaults to the
                current instance `current_label` if not given.

        Returns:
            The final assistant text response.
        """
        # Logging context for this loop (phases run sequentially on one Agent).
        if label is not None:
            self.current_label = label
        self.current_iteration = 0
        self.hit_iteration_cap = False

        active_tools = self._allowed_tools
        # Without a tool to call the first reply is final
        max_iters = (max_iterations or AGENT_MAX_ITERATIONS) if active_tools else 1

        completion_kwargs: dict = {
            "messages": messages,
            "stream": False,
            "max_tokens": AGENT_MAX_OUTPUT_TOKENS,
        }

        completion_kwargs["tool_choice"] = "auto" if active_tools else "none"

        for iteration in range(1, max_iters + 1):
            self.current_iteration = iteration
            self.logger.debug(f"Agent iteration {iteration}/{max_iters}")
            events.emit(
                events.ITERATION,
                label=self.current_label,
                n=iteration,
                cap=max_iters,
                tokens=self.tokens_used,
                budget=self.token_budget,
                peak=self.peak_prompt_tokens,
            )

            if not self.budget_remaining():
                self.logger.warning(
                    f"Phase token budget hit ({self.tokens_used}/{self.token_budget}). "
                    "Forcing final response without tools."
                )
                break

            # Context-window guard: stop before the next request's input would
            # approach the model's context limit. last_prompt_tokens is the input
            # size the provider reported for the previous call; the next call is
            # strictly larger (it appends the new tool calls + results), so this
            # is a conservative pre-check.
            if (
                self.context_token_limit is not None
                and self.last_prompt_tokens >= self.context_token_limit
            ):
                self.logger.warning(
                    f"Context window near limit (prompt={self.last_prompt_tokens} "
                    f">= {self.context_token_limit}). Forcing final response without tools."
                )
                break

            response = self.completion_with_retry(**completion_kwargs)
            msg = response.choices[0].message
            # Bedrock rejects toolUse.name outside [a-zA-Z0-9_-]; scrub here so a
            # hallucinated name with invalid chars cannot poison replayed history.
            for tool_call in msg.tool_calls or []:
                tool_call.function.name = re.sub(
                    r"[^a-zA-Z0-9_-]", "_", tool_call.function.name
                )
            messages.append(msg.model_dump())

            if not msg.tool_calls:
                content = msg.content or ""
                self._log_final_response(response, content)
                return content

            # Dispatch each tool call and append results
            self._dispatch_tool_calls(msg.tool_calls, messages, active_tools)

        # Max iterations (or budget) reached. Allow the final tool only.
        self.logger.warning(
            f"Agent reached max iterations ({max_iters}) or budget. Forcing final response."
        )

        self.hit_iteration_cap = True
        flush_tool = self._final_tool
        active_tools = (flush_tool,) if flush_tool else ()
        if flush_tool:
            completion_kwargs["tool_choice"] = "auto"
            final_prompt = (
                "Maximum tool iterations reached. If you confirmed a result you "
                f"have not yet recorded, call `{flush_tool}` now to persist it. "
                "No further investigation is allowed."
            )
        else:
            completion_kwargs["tool_choice"] = "none"
            final_prompt = (
                "Maximum tool iterations reached. Please provide your final "
                "response based on the available information."
            )

        messages.append({"role": "user", "content": final_prompt})
        response = self.completion_with_retry(**completion_kwargs)
        msg = response.choices[0].message
        messages.append(msg.model_dump())
        if msg.tool_calls:
            self.final_turn = True
            try:
                self._dispatch_tool_calls(msg.tool_calls, messages, active_tools)
            finally:
                self.final_turn = False
        content = msg.content or ""
        self._log_final_response(response, content)
        return content

    # JSON replies

    @staticmethod
    def extract_json(text: str) -> Optional[Any]:
        """Lenient extraction of a JSON value from possibly-fenced model text.

        Decodes at every '{' / '[' (raw_decode stops at the value's end, so a
        code fence or trailing prose is ignored) and keeps the widest value.
        Widest-wins means an object wrapping an array isn't mistaken for the
        inner array, and a stray `{}`/`[]` in prose can't shadow the real
        answer. Returns the value or None.
        """
        decoder = json.JSONDecoder()
        best_span, best_val = -1, None
        for m in re.finditer(r"[{\[]", text or ""):
            try:
                val, end = decoder.raw_decode(text, m.start())
            except ValueError:
                continue
            if end - m.start() > best_span:
                best_span, best_val = end - m.start(), val
        return best_val

    def complete_until_json(
        self,
        messages: List[dict],
        validate: Callable[[Any], bool],
        corrective: str = (
            "Your previous response could not be parsed. Return ONLY the "
            "requested JSON value inside one ```json fence, with no prose and "
            "no tool calls."
        ),
    ) -> Optional[Any]:
        """Return the JSON value of the latest assistant reply in `messages`
        once `validate` accepts it, or None after AGENT_JSON_RETRIES retries.

        `messages` normally ends with the reply to check (run_agent_loop
        appends its final message); when it ends with any other turn, a
        completion is requested first.
        """
        for attempt in range(AGENT_JSON_RETRIES + 1):
            if messages[-1].get("role") != "assistant":
                response = self.completion_with_retry(
                    messages=messages,
                    stream=False,
                    max_tokens=AGENT_MAX_OUTPUT_TOKENS,
                    tool_choice="none",
                )
                messages.append(response.choices[0].message.model_dump())
            value = self.extract_json(messages[-1].get("content") or "")
            if validate(value):
                return value
            if attempt < AGENT_JSON_RETRIES:
                self.logger.warning(
                    f"[json] {self.current_label}: reply failed validation "
                    f"(retry {attempt + 1}/{AGENT_JSON_RETRIES})."
                )
                messages.append({"role": "user", "content": corrective})
        return None

    def _run_parsed_tool_call(
        self,
        name: str,
        tool_id: Optional[str],
        args: Any,
        allowed: Set[str],
    ) -> dict:
        self.logger.debug(f"Tool call: {name}({args})")
        try:
            if tool_id in allowed:
                result = self.dispatch_tool(tool_id, args)
            else:
                result = self.__blocked_tool(name, allowed)
        except Exception as e:
            self.logger.error(f"Error executing tool '{name}': {e}")
            result = {
                "ok": False,
                "error": f"Internal error executing tool '{name}({args})'",
            }
        self._log_tool_call(name, args, result)
        self.logger.debug(f"Tool result: {name} -> {result}")
        return result

    def _execute_tool_call(
        self,
        tool_call: Any,
        tool_ids: Dict[str, str],
        allowed: Set[str],
    ) -> dict:
        """Run one tool call (or block it) and return its tool message."""
        name = tool_call.function.name
        tool_id = tool_ids.get(name)
        raw_args = tool_call.function.arguments
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError as e:
            self.logger.error(f"Error parsing tool args for '{name}': {e}")
            result = {
                "ok": False,
                "error": f"Invalid JSON arguments `{raw_args}` for tool '{name}'",
            }
        else:
            result = self._run_parsed_tool_call(name, tool_id, args, allowed)
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "name": name,
            "content": json.dumps(result),
        }

    def _group_tool_calls(
        self, tool_calls: list, tool_ids: Dict[str, str]
    ) -> List[list]:
        """Partition tool calls into parallel batches and serial singletons."""
        groups: List[list] = []
        parallel: list = []
        for tool_call in tool_calls:
            if tool_ids.get(tool_call.function.name) in self._SERIAL_TOOLS:
                if parallel:
                    groups.append(parallel)
                    parallel = []
                groups.append([tool_call])
            else:
                parallel.append(tool_call)
        if parallel:
            groups.append(parallel)
        return groups

    def _dispatch_tool_calls(
        self,
        tool_calls: list,
        messages: list[dict],
        permitted: Optional[Sequence[str]] = None,
    ) -> None:
        """Dispatch requested tool calls, running non-serial tools in parallel.

        Results are appended to `messages` in the original call order. A call
        to a tool outside the loop's allowed tools is blocked, not run.
        """
        allowed = set(self._allowed_tools)
        if permitted is not None:
            allowed.intersection_update(permitted)
        tool_ids = {TOOLS[k]["function"]["name"]: k for k in self._tools}

        for batch in self._group_tool_calls(tool_calls, tool_ids):
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = [
                    pool.submit(self._execute_tool_call, tc, tool_ids, allowed)
                    for tc in batch
                ]
                for future in futures:
                    messages.append(future.result())

    def __blocked_tool(self, name: str, permitted: Set[str]) -> dict:
        allowed = sorted(TOOLS[k]["function"]["name"] for k in permitted)
        return {
            "ok": False,
            "error": f"tool '{name}' is blocked; "
            f"allowed tools: {', '.join(allowed) or 'none'}",
        }

    def _kernel_rel(self, path_or_uri: str) -> str:
        """Normalize any path/URI to a kernel-relative POSIX string."""
        s = path_or_uri
        if s.startswith("file://"):
            s = uri_to_path(s)
        kernel_dir = str(self.docker_manager.kernel_dir)
        if s.startswith(kernel_dir + "/"):
            s = s[len(kernel_dir) + 1 :]
        kp = str(self.kernel_path).rstrip("/")
        if s.startswith(kp + "/"):
            s = s[len(kp) + 1 :]
        if s.startswith("a/") or s.startswith("b/"):
            s = s[2:]
        return s.lstrip("/")

    def _abs_in_kernel(self, rel: str) -> Path:
        """Safe-join a kernel-relative path under kernel_path, rejecting .. escapes."""
        rel_norm = self._kernel_rel(rel)
        target = (Path(self.kernel_path) / rel_norm).resolve()
        base = Path(self.kernel_path).resolve()
        if target != base and base not in target.parents:
            raise ValueError(f"Path escapes kernel tree: {rel}")
        return target

    def _container_kernel_path(self, rel: str) -> str:
        """Return a kernel-relative path anchored at the container kernel root."""
        return str(self.docker_manager.kernel_dir / rel)

    def _check_docs_dir(self, docs_dir: str) -> str:
        """Return the configured docs dir, raising unless it holds Documentation/."""
        docs = self.docker_manager.kernel_dir / docs_dir / "Documentation"
        found = self.docker_manager.exec_command(["test", "-d", str(docs)], cwd=None)
        if found.exit_code != 0:
            raise ValueError(
                f"--docs-dir must be a directory under --repo-path that holds "
                f"Documentation/: {docs_dir}"
            )
        return docs_dir

    def _detect_docs_tree(self) -> str:
        """Workspace-relative dir of the Linux Documentation/, detected in-container.

        The commit under review may sit in a sparse vendor tree while the real
        docs live in the base kernel, so the doc tools anchor here rather than at
        the commit's subtree. Prefers the commit's own tree when it too carries
        full docs, else the first match."""
        # Sentinel files in order of kernel era. Try each in turn; the first
        # match identifies Documentation/ regardless of kernel age.
        sentinels = [
            ("Documentation/index.rst",               "The Linux Kernel documentation"),
            ("Documentation/process/coding-style.rst","Linux kernel coding style"),
            ("Documentation/CodingStyle",             "Linux kernel coding style"),
            ("Documentation/SubmittingPatches",       ""),
        ]
        blocklist = parse_config()["indexing"]["blocklist"]
        for leaf, content_marker in sentinels:
            rg_args = ["rg", "-l"]
            for entry in blocklist:
                rg_args += ["--glob", f"!{entry}"]
            if content_marker:
                rg_args += ["--glob", leaf.split("/")[-1], content_marker]
            else:
                rg_args += ["-g", leaf.split("/")[-1], "."]
            rg_args.append(str(self.docker_manager.kernel_dir))
            result = self.docker_manager.exec_command(rg_args, cwd=None)
            stdout, stderr = result.stdout_text(), result.stderr_text()
            if stderr and stderr.strip():
                self.logger.warning(
                    f"rg for sentinel {leaf!r} wrote to stderr "
                    f"(rc={result.exit_code}): {stderr.strip()}"
                )
            trees: List[str] = []
            for line in (stdout or "").splitlines():
                rel = self._kernel_rel(line.strip())
                if rel == leaf:
                    trees.append("")
                elif rel.endswith("/" + leaf):
                    trees.append(rel[: -len(leaf)].rstrip("/"))
            if trees:
                subdir = self.docker_manager.git_subdir
                return subdir if subdir in trees else sorted(trees)[0]
        raise RuntimeError(
            "kernel Documentation/ not found in the workspace; --repo-path is "
            "likely not a kernel tree"
        )

    def _doc_container_path(self, sub: str = "") -> str:
        """Container path of `Documentation/<sub>` in the detected Linux docs tree."""
        rel = "/".join(
            filter(None, [self._docs_subdir, "Documentation", sub.strip("/")])
        )
        return str(self.docker_manager.kernel_dir / rel)

    def _validate_existing_kernel_path(self, path: str) -> str:
        """Validate and normalize a kernel-relative path that must exist."""
        self._abs_in_kernel(path)

        rel = self._kernel_rel(path)
        container_path = self._container_kernel_path(rel)
        result = self.docker_manager.exec_command(
            ["test", "-e", container_path], cwd=None
        )
        if result.exit_code != 0:
            raise ValueError(f"path not found: {rel}")
        return rel

    def _git_command(self, *args: str) -> List[str]:
        """Run git with paging disabled so tool output is deterministic."""
        return ["git", "--no-pager", *args]

    def _snippet_for_range(
        self, rel_path: str, start_line: int, end_line: int, ctx: int = 2
    ) -> str:
        """Return lines [start-ctx, end+ctx] for a kernel-relative path, capped at 200 lines."""
        # TODO: silently returns "" on a path-escape/missing-path failure; the
        # model gets an empty snippet with no indication of why.
        try:
            self._abs_in_kernel(rel_path)
        except ValueError:
            return ""
        rel = self._kernel_rel(rel_path)
        container_path = str(self.docker_manager.kernel_dir / rel)
        content = self.docker_manager.read_file(container_path)
        if content is False:
            return ""
        lines = content.splitlines(keepends=True)
        if not lines:
            return ""
        lo = max(0, start_line - 1 - ctx)
        hi = min(len(lines), end_line + ctx)
        if hi - lo > 200:
            hi = lo + 200
        return "".join(lines[lo:hi])

    # -----------------------------------------------------------------------
    # Tree-sitter query wrappers — delegate to TsIndex
    # -----------------------------------------------------------------------

    @property
    def index_cached(self) -> int:
        return self._ts_index.cached

    @property
    def index_parsed(self) -> int:
        return self._ts_index.parsed

    def _ts_lookup(self, name: str) -> List[Dict[str, Any]]:
        return self._ts_index.lookup(name)

    def _ts_constructs_in_files(
        self, rel_paths: List[str], sha_by_rel: Optional[Dict[str, str]] = None
    ) -> Dict[str, List[Dict[str, Any]]]:
        return self._ts_index.constructs_in_files(rel_paths, sha_by_rel)

    def _ts_callees_batch(
        self, specs: List[Tuple[str, int, int]]
    ) -> List[List[Dict[str, Any]]]:
        return self._ts_index.callees_batch(specs)

    @staticmethod
    def _strip_type_keyword(name: str) -> str:
        """Drop a leading C tag keyword the model often includes (struct/union/enum foo → foo)."""
        return re.sub(r"^\s*(?:struct|union|enum)\s+", "", name.strip())

    def _split_file_arg(self, file: Optional[Union[str, List[str]]]) -> List[str]:
        """Parse a `file` argument into normalized kernel-relative paths.

        The name-taking tools take `file` as an array of paths — one path per
        element, so any character (including the commas in DT binding names like
        `qcom,apr.yaml`) is literal, with no separator to escape. A bare string
        is still accepted and whitespace-split for back-compat. Used as a
        ranking/scope hint, so no existence check here.
        """
        if not file:
            return []
        toks = file if isinstance(file, list) else re.split(r"\s+", file.strip())
        return [self._kernel_rel(t) for t in toks if t]

    def _record_seen_files(self, *paths: str) -> None:
        with self._state_lock:
            self.seen_files.update(paths)

    def _rank_candidates(
        self, candidates: List[Dict[str, Any]], file_hints: List[str]
    ) -> List[Dict[str, Any]]:
        """Sort candidates by disambiguation tier (1 = best).

        file_hints are kernel-relative paths the caller passed (where the symbol
        was seen); an exact hit on any of them is the strongest signal, and the
        hints also feed the directory/subsystem proximity tiers.
        """
        hints = set(file_hints)
        with self._state_lock:
            seen = self.seen_files | hints

        # TO-DO: add a tier for "#include files of a seen file

        def _prefixes(p: str) -> Set[str]:
            """Same subsystem (drivers/mtd, net/ipv4, drivers/gpio)"""
            parts = p.split("/")
            return {"/".join(parts[:k]) for k in range(2, len(parts) + 1)}

        same_dirs: Set[str] = set()
        seen_prefixes: Set[str] = set()
        for f in seen:
            same_dirs.add(os.path.dirname(f))
            seen_prefixes |= _prefixes(f)

        def tier(cand: Dict[str, Any]) -> int:
            cf = cand["file"]
            if cf in hints:
                return 1
            if cf in seen:
                return 2
            if os.path.dirname(cf) in same_dirs:
                return 3
            if _prefixes(cf) & seen_prefixes:
                return 4
            return 5

        return sorted(
            candidates,
            key=lambda c: (tier(c), c["file"], c["start_line"]),
        )

    def get_tools(self) -> Optional[List[Dict[str, Any]]]:
        return [deepcopy(TOOLS[k]) for k in self._tools] or None

    _DEFINITION_LIMIT = 50
    _CALLEES_LIMIT = 200
    _CALLERS_LIMIT = 100  # max caller entries and max file-scope references each
    _GREP_LIMIT = 100  # max grep hits returned
    _READ_MAX_LINES = 256  # max lines returned per read_file call

    def _tool_find_definition(
        self, name: str, file: Optional[Union[str, List[str]]] = None
    ) -> Dict[str, Any]:
        # Pure tree-sitter: return EVERY definition of `name` across the tree —
        # all arch/#ifdef variants — ranked by proximity to files already seen.
        # We deliberately do not collapse to the config-active variant: a kernel
        # review must weigh all of them, not just what one defconfig compiles.
        name = self._strip_type_keyword(name)
        candidates = self._ts_lookup(name)
        if not candidates:
            return {"ok": False, "error": f"symbol '{name}' not found in index"}
        ranked = self._rank_candidates(candidates, self._split_file_arg(file))
        total = len(ranked)
        definitions: List[Dict[str, Any]] = []
        for c in ranked[: self._DEFINITION_LIMIT]:
            self._record_seen_files(c["file"])
            definitions.append(
                {
                    "name": c["name"],
                    "kind": c["kind"],
                    "path": c["file"],
                    # The definition spans [line, end]; read_file(path, line,
                    # end) returns it whole instead of guessing a window.
                    "line": c["start_line"],
                    "end": c["end_line"],
                    "snippet": self._snippet_for_range(
                        c["file"], c["start_line"], c["end_line"], ctx=0
                    ),
                }
            )
        return {
            "ok": True,
            "result": definitions,
            "total": total,
            "truncated": total > self._DEFINITION_LIMIT,
        }

    # TODO: This is almost the same as grep(), remove if models don't call this often
    def _tool_find_callers(
        self, name: str, file: Optional[Union[str, List[str]]] = None
    ) -> Dict[str, Any]:
        # Callers = every function whose body references `name`. ripgrep the bare
        # identifier tree-wide (or within `file`) and split each hit on its
        # enclosing construct: a hit inside a function body is a caller (grouped
        # by function); anything else — file scope, or wiring like `.release =
        # name` inside an ops table, a macro body, a struct — is a `reference`,
        # since that wiring is often how `name` actually gets invoked. Both come
        # straight off `enclosing`, so there is no caller-specific plumbing.
        name = self._strip_type_keyword(name)
        pattern = rf"\b{re.escape(name)}\b"
        hits, error, skipped = self._rg_search(pattern, file, glob=None)
        if error is not None:
            return {"ok": False, "error": error}
        callers: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        references: List[Dict[str, Any]] = []
        for h in hits:
            enc = h["enclosing"]
            if enc is None or enc["kind"] != "function":
                ref = {"path": h["path"], "line": h["line"], "snippet": h["snippet"]}
                # Annotate wiring with the construct it sits in (ops table, macro,
                # struct), when there is one.
                if enc is not None:
                    ref["enclosing"] = enc
                references.append(ref)
                continue
            # Key on the definition line too: #ifdef/#else variants share a name
            # in one file but are distinct functions — keep them as separate
            # callers rather than merging their call sites.
            key = (h["path"], enc["name"], enc["start"])
            entry = callers.get(key)
            if entry is None:
                entry = {
                    "function": enc["name"],
                    "path": h["path"],
                    # Full range of the calling function, so read_file(path,
                    # function_start, function_end) returns it whole.
                    "function_start": enc["start"],
                    "function_end": enc["end"],
                    "lines": [],
                    "snippet": h["snippet"],
                }
                callers[key] = entry
            entry["lines"].append(h["line"])
        caller_list = list(callers.values())
        limit = self._CALLERS_LIMIT
        self._record_seen_files(*(c["path"] for c in caller_list[:limit]))
        out: Dict[str, Any] = {
            "ok": True,
            "result": {
                "callers": caller_list[:limit],
                "references": references[:limit],
            },
            "total_callers": len(caller_list),
            "total_references": len(references),
            "truncated": len(caller_list) > limit or len(references) > limit,
        }
        if skipped:
            out["skipped_paths"] = [rel for _, rel in skipped]
        return out

    # TODO: Do models prefer reading the whole function with read_file()?
    def _tool_find_callees(
        self, name: str, file: Optional[Union[str, List[str]]] = None
    ) -> Dict[str, Any]:
        # Callees = the calls made inside `name`'s own body. Local and purely
        # syntactic: locate the function definition(s) in the tree-sitter index
        # and extract their call expressions — direct `foo()` and indirect
        # `ops->fn()` alike (the latter is the dominant kernel call style, which
        # a semantic call graph would miss).
        name = self._strip_type_keyword(name)
        candidates = self._ts_lookup(name)
        funcs = [c for c in candidates if c.get("kind") == "function"]
        hints = self._split_file_arg(file)
        if hints:
            scoped = [c for c in funcs if c["file"] in set(hints)]
            funcs = scoped or funcs
        if not funcs:
            return {
                "ok": False,
                "error": f"no function definition named '{name}' in index",
            }
        ranked = self._rank_candidates(funcs, hints)
        top = ranked[:10]
        callees_lists = self._ts_callees_batch(
            [(c["file"], c["start_line"], c["end_line"]) for c in top]
        )
        definitions: List[Dict[str, Any]] = []
        for c, callees in zip(top, callees_lists):
            self._record_seen_files(c["file"])
            definitions.append(
                {
                    "path": c["file"],
                    "line": c["start_line"],
                    "callees": callees[: self._CALLEES_LIMIT],
                    "truncated": len(callees) > self._CALLEES_LIMIT,
                }
            )
        return {
            "ok": True,
            "result": definitions,
            "total_definitions": len(ranked),
        }

    def _search_path_kind(self, rel: str) -> str:
        """Classify a workspace-relative path in the container."""
        result = self.docker_manager.exec_command(
            [
                "sh",
                "-c",
                (
                    'if [ -f "$1" ]; then echo file; '
                    'elif [ -d "$1" ]; then echo dir; '
                    "else echo missing; fi"
                ),
                "sh",
                self._container_kernel_path(rel),
            ],
            cwd=None,
        )
        return result.stdout_text().strip()

    def _rg_search(
        self,
        pattern: str,
        file: Optional[Union[str, List[str]]] = None,
        glob: Optional[str] = None,
        count_only: bool = False,
    ) -> tuple[list[dict[str, Any]] | int | None, str | None, list[tuple[str, str]]]:
        """Run ripgrep and attribute each hit to its innermost enclosing construct.

        Returns (hits, None, skipped) on success or (None, error_message,
        skipped). `skipped` pairs each absent input path with its relative path.
        Each hit is {path, enclosing, line, snippet},
        deduped by (path, line); `enclosing` is {name, kind, start, end} for the
        innermost construct (function/struct/enum/union/typedef/macro/initializer)
        containing the hit, or None at file scope outside every indexed construct.
        No result cap — callers truncate as they see fit.
        """
        # ripgrep validates the pattern itself (Rust regex dialect). We do NOT
        # pre-validate with Python's `re`: its dialect differs (lookaround and
        # backrefs compile in Python but ripgrep rejects them, and vice versa),
        # so a Python precheck both false-rejects rg-valid patterns and lets
        # rg-invalid ones through. Let rg be the authority.

        # `file` is an array of paths — rg takes multiple search roots natively,
        # one per argv element, so any character (including the commas in DT
        # binding names like `qcom,apr.yaml`) is literal with nothing to escape.
        # A bare string is accepted and whitespace-split for back-compat.
        file_paths: List[str] = []  # validated, kernel-relative, existing
        skipped: list[tuple[str, str]] = []
        any_dir = False
        if file:
            toks = file if isinstance(file, list) else re.split(r"\s+", file.strip())
            for tok in (t for t in toks if t):
                try:
                    self._abs_in_kernel(tok)
                except ValueError as e:
                    return None, str(e), []
                rel = self._kernel_rel(tok)
                kind = self._search_path_kind(rel)
                if kind == "missing":
                    # Drop a missing path and keep going: the model routinely
                    # passes several roots, and one stale path should not throw
                    # away the others' hits. Reported back via `skipped` so the
                    # model can correct it.
                    skipped.append((tok, rel))
                    continue
                if kind == "dir":
                    any_dir = True
                file_paths.append(rel)
            # Every named path was missing — falling back to a tree-wide search
            # would silently change the question, so fail with the list instead.
            if skipped and not file_paths:
                missing = ", ".join(rel for _, rel in skipped)
                return None, f"file not found: {missing}", skipped

        kernel_dir = self.docker_manager.kernel_dir

        rg_args: List[str] = []
        if count_only:
            rg_args += ["--count", "--with-filename"]
        else:
            rg_args += [
                "--line-number",
                "--no-heading",
                "--with-filename",
                "--max-count",
                "500",
            ]
        # \n in a pattern requires multiline mode.
        if "\\n" in pattern:
            rg_args.append("--multiline")
        # Apply glob filters when searching a directory (or the whole tree). When
        # every path is a concrete file, search them directly so a glob can't
        # filter an explicitly-named file out.
        if any_dir or not file_paths:
            globs = [g.strip() for g in glob.split(",")] if glob else ["*.c", "*.h"]
            for g in globs:
                rg_args += ["--glob", g]
            blocklist = parse_config()["indexing"]["blocklist"]
            for entry in blocklist:
                rg_args += ["--glob", f"!{entry}"]
        rg_args += ["-e", pattern]
        if file_paths:
            rg_args += [str(kernel_dir / p) for p in file_paths]
        else:
            rg_args.append(str(kernel_dir))

        # Hashing the hit files in the same exec saves a docker round-trip;
        # --count needs no constructs, so it skips hashing.
        result = self._ts_index.rg(rg_args, hash_files=not count_only)
        output, err = result.stdout, result.stderr
        # rg exit codes: 0 = matches, 1 = no matches, 2 = error (e.g. bad regex).
        # Surface a real error rather than silently returning zero hits — a
        # silent 0 on a malformed pattern reads as "nothing found".
        if result.exit_code == 2:
            detail = (err or "").strip().splitlines()
            return (
                None,
                f"invalid regex or search error: {detail[0] if detail else ''}",
                [],
            )

        if count_only:
            count = 0
            for raw in output.splitlines():
                try:
                    count += int(raw.rsplit(":", 1)[-1])
                except ValueError:
                    continue
            return count, None, skipped

        # Parse rg output once, up front, so every hit file's constructs can be
        # resolved in one batch (a fixed number of execs) instead of a docker
        # exec per file -- a tree-wide grep can hit hundreds of files, and
        # per-file execs dominated the wall clock.
        parsed_lines: List[Tuple[str, int, str]] = []
        seen_hits: Set[Tuple[str, int]] = set()
        for raw in output.splitlines():
            parts = raw.split(":", 2)
            if len(parts) != 3:
                continue
            hit_path, line_no_str, text = parts
            try:
                hit_line = int(line_no_str)
            except ValueError:
                continue
            rel = self._kernel_rel(hit_path)
            if (rel, hit_line) in seen_hits:
                continue
            seen_hits.add((rel, hit_line))
            parsed_lines.append((rel, hit_line, text))

        constructs_by_file = self._ts_constructs_in_files(
            list(dict.fromkeys(rel for rel, _, _ in parsed_lines)), result.sha_by_rel
        )
        file_to_constructs: Dict[str, List[Tuple[int, int, str, str]]] = {
            rel: [(c["start_line"], c["end_line"], c["name"], c["kind"]) for c in cs]
            for rel, cs in constructs_by_file.items()
        }

        hits: List[Dict[str, Any]] = []
        for rel, hit_line, text in parsed_lines:
            # Attribute the hit to the INNERMOST construct that contains it
            # (smallest span), of any kind — function, struct, enum, union,
            # typedef, macro, or ops-table initializer. Consumers split on
            # `enclosing["kind"]` (e.g. find_callers treats kind=="function" as a
            # caller and everything else as a file-scope reference); two
            # #ifdef/#else variants share a name in one file but have distinct
            # [start, end] ranges, so the range keeps them apart and lets a caller
            # read the whole construct in one precise read.
            enclosing: Optional[Dict[str, Any]] = None
            enclosing_span: Optional[int] = None
            for s, e, cname, ckind in file_to_constructs.get(rel, []):
                if not (s <= hit_line <= e):
                    continue
                span = e - s
                if enclosing_span is None or span < enclosing_span:
                    enclosing_span = span
                    enclosing = {"name": cname, "kind": ckind, "start": s, "end": e}

            hits.append(
                {
                    "path": rel,
                    # Innermost enclosing construct {name, kind, start, end}, or
                    # None at file scope outside every indexed construct.
                    "enclosing": enclosing,
                    "line": hit_line,
                    "snippet": text.strip()[:240],
                }
            )
        return hits, None, skipped

    def _grep_path_suggestions(self, skipped: list[tuple[str, str]]) -> dict[str, str]:
        suggestions: dict[str, str] = {}
        for path, _ in skipped:
            trimmed = path.strip()
            if not trimmed or trimmed == path:
                continue
            try:
                self._abs_in_kernel(trimmed)
            except (OSError, RuntimeError, ValueError) as error:
                self.logger.debug(
                    "Cannot resolve grep path suggestion %r: %s", trimmed, error
                )
                continue
            rel = self._kernel_rel(trimmed)
            if not rel:
                continue
            try:
                kind = self._search_path_kind(rel)
            except (
                DockerException,
                OSError,
                RuntimeError,
                urllib3.exceptions.HTTPError,
            ) as error:
                self.logger.warning(
                    "Cannot check grep path suggestion %r in Docker: %s", trimmed, error
                )
                continue
            if kind in ("file", "dir"):
                suggestions[path] = trimmed
        return suggestions

    def _tool_grep(
        self,
        pattern: str,
        file: Optional[Union[str, List[str]]] = None,
        path: Optional[Union[str, List[str]]] = None,
        glob: Optional[str] = None,
        count_only: bool = False,
    ) -> Dict[str, Any]:
        # `path` is an alias for `file`.
        if path and not file:
            file = path
        search_result, error, skipped = self._rg_search(
            pattern, file, glob, count_only=count_only
        )
        suggestions = self._grep_path_suggestions(skipped)
        if error is not None:
            if suggestions:
                replacements = ", ".join(
                    f"{path!r} -> {trimmed!r}" for path, trimmed in suggestions.items()
                )
                error = f"{error}. Retry without surrounding whitespace: {replacements}"
            return {"ok": False, "error": error}

        path_details: dict[str, Any] = {}
        if skipped:
            path_details["skipped_paths"] = [rel for _, rel in skipped]
        if suggestions:
            path_details["path_suggestions"] = suggestions
        if count_only:
            return {"ok": True, "count": int(search_result or 0), **path_details}
        hits = search_result or []
        total = len(hits)
        # Project to grep's documented schema: `enclosing` gives the innermost
        # construct (name/kind/start/end), so the model can read the whole
        # construct in one precise read_file instead of guessing a window.
        results = [
            {
                "path": h["path"],
                "enclosing": h["enclosing"],
                "line": h["line"],
                "snippet": h["snippet"],
            }
            for h in hits[: self._GREP_LIMIT]
        ]
        self._record_seen_files(*(r["path"] for r in results))
        return {
            "ok": True,
            "result": results,
            "total": total,
            "truncated": total > self._GREP_LIMIT,
            **path_details,
        }

    def _tool_read_file(
        self, path: str, start: int = 1, end: Optional[int] = None
    ) -> Dict[str, Any]:
        if end is not None and start > end:
            return {
                "ok": False,
                "error": f"start must be <= end (got start={start}, end={end})",
            }
        try:
            # Validation only, rejects "../" escapes
            self._abs_in_kernel(path)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        rel = self._kernel_rel(path)
        container_path = str(self.docker_manager.kernel_dir / rel)
        content = self.docker_manager.read_file(container_path)
        if content is False:
            return {"ok": False, "error": f"not a file: {path}"}

        lines = content.splitlines(keepends=True)
        total_lines = len(lines)
        start_1 = max(1, start)
        cap_end = start_1 + self._READ_MAX_LINES - 1
        request_end = end if end is not None else cap_end
        effective_end = min(request_end, cap_end, total_lines)
        content = "".join(lines[start_1 - 1 : effective_end])
        self._record_seen_files(rel)
        return {
            "ok": True,
            "result": {
                "path": rel,
                "start": start_1,
                "end": effective_end,
                # Position triple: you have lines start..end of `total`. end <
                # total means more remains; end == total is end-of-file. This
                # subsumes a separate truncated flag (which couldn't tell a cap
                # clip from EOF anyway).
                "total": total_lines,
                "content": content,
            },
        }

    def _tool_read_doc(self, path: str) -> Dict[str, Any]:
        """Read a whole kernel `Documentation/` file. Scoped to Documentation/, so
        a caller given only this tool cannot read source. No line cap."""
        try:
            self._abs_in_kernel(path)  # validation only; reject "../" escapes
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        rel = self._kernel_rel(path)
        # Re-anchor under the docs tree: strip a leading tree prefix, ensure the
        # Documentation/ prefix (the model often drops it), then prepend the tree.
        subdir = self._docs_subdir
        if subdir and (rel == subdir or rel.startswith(subdir + "/")):
            rel = rel[len(subdir) :].lstrip("/")
        if not (rel == "Documentation" or rel.startswith("Documentation/")):
            rel = "Documentation/" + rel
        rel = "/".join(filter(None, [subdir, rel]))
        container_path = str(self.docker_manager.kernel_dir / rel)
        content = self.docker_manager.read_file(container_path)
        if content is False:
            return {
                "ok": False,
                "error": (
                    f"not found: {path}. Use search_docs(<topic>) to locate a "
                    f"Documentation/ file, or read_binding(<compatible>) for a "
                    f"devicetree binding."
                ),
            }
        self._record_seen_files(rel)
        return {"ok": True, "result": {"path": rel, "content": content}}

    def _tool_read_binding(self, compatible: Union[str, List[str]]) -> Dict[str, Any]:
        """Resolve a devicetree `compatible` pattern to its binding docs.

        The compatible is in the diff; the binding is one ripgrep away under
        Documentation/devicetree/bindings/. Greps that subtree for the
        compatible — a ripgrep regex, so a literal compatible matches itself and
        a pattern like `qcom,sm8[0-9]50-.*-adsp-pas` (or an alternation
        `qcom,foo|qcom,bar`) matches several — and reads the matching yaml(s)
        whole, so the model reads the bindings it needs without guessing the
        path. Returns {matches: [{path, content}]}, deduped by path. A list is
        tolerated and joined as an alternation."""
        # Canonical form is a single rg regex; tolerate a list by OR-joining it.
        if isinstance(compatible, list):
            compatible = "|".join(
                c.strip() for c in compatible if isinstance(c, str) and c.strip()
            )
        compatible = compatible.strip() if isinstance(compatible, str) else ""
        if not compatible:
            return {"ok": False, "error": "compatible must be a non-empty string"}

        bindings_abs = self._doc_container_path("devicetree/bindings")
        cmd = ["rg", "-l", "--glob", "*.yaml", "-e", compatible, bindings_abs]
        result = self.docker_manager.exec_command(
            cmd, cwd=str(self.docker_manager.kernel_dir)
        )
        out, err = result.stdout_text(), result.stderr_text()
        # rg exit codes: 0 = matches, 1 = none, 2 = error (e.g. bad regex).
        if result.exit_code == 2:
            detail = (err or "").strip().splitlines()
            return {
                "ok": False,
                "error": f"invalid pattern or search error: {detail[0] if detail else ''}",
            }
        rels = sorted({self._kernel_rel(p) for p in out.splitlines() if p.strip()})
        if not rels:
            return {
                "ok": False,
                "error": (
                    f"no binding matches {compatible!r} under "
                    f"Documentation/devicetree/bindings/"
                ),
            }

        # Inline the content of the first few matches (bindings are small); list
        # the rest by path so an over-broad set does not flood context.
        matches: List[Dict[str, Any]] = []
        for rel in rels[:5]:
            content = self.docker_manager.read_file(self._container_kernel_path(rel))
            self._record_seen_files(rel)
            entry: Dict[str, Any] = {"path": rel}
            if content is not False:
                entry["content"] = content
            matches.append(entry)
        for rel in rels[5:]:
            matches.append({"path": rel})
        return {"ok": True, "result": {"matches": matches}}

    def _tool_search_docs(self, query: str) -> Dict[str, Any]:
        """Search the Documentation/ tree for a topic, symbol, or compatible.

        The model knows what it is looking for but not the exact Documentation/
        path, so guessing the path misses often. search_docs greps the whole
        Documentation/ tree (a thin scope over the existing grep) and returns
        matching {path, line, snippet} so the model reads the right file with
        read_doc instead of guessing. Empty is a successful empty list."""
        query = (query or "").strip()
        if not query:
            return {"ok": False, "error": "query must be a non-empty string"}
        # _rg_search attributes hits to their enclosing construct via the
        # tree-sitter daemon, so boot it first (the critic, which runs before
        # any navigation tool, would otherwise hit it cold).
        doc_rel = "/".join(filter(None, [self._docs_subdir, "Documentation"]))
        hits, error, _ = self._rg_search(query, file=[doc_rel], glob="*")
        if error:
            return {"ok": False, "error": error}
        capped = hits[:50]
        return {
            "ok": True,
            "result": [
                {"path": h["path"], "line": h["line"], "snippet": h["snippet"]}
                for h in capped
            ],
            "total": len(hits),
            "truncated": len(hits) > 50,
        }

    def _tool_search_subsystem_guides(
        self, query: str, subsystem_files: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Search cached subsystem review guides with a case-insensitive Python regex."""
        query = (query or "").strip()
        if not query:
            return {"ok": False, "error": "query must be a non-empty string"}
        try:
            pattern = re.compile(query, re.IGNORECASE | re.MULTILINE)
        except re.error as e:
            return {"ok": False, "error": f"invalid Python regex {query!r}: {e}"}

        available = list_subsystem_guides()
        available_set = set(available)
        if subsystem_files:
            unknown = [name for name in subsystem_files if name not in available_set]
            if unknown:
                avail_str = ", ".join(available)
                return {
                    "ok": False,
                    "error": (
                        f"unknown subsystem guide(s): {', '.join(unknown)}; "
                        f"available: {avail_str}"
                    ),
                }
            guides = tuple(dict.fromkeys(subsystem_files))
        else:
            guides = available

        hits: List[Dict[str, Any]] = []
        for name in guides:
            content = _load_subsystem_guide(name)
            if not content:
                continue
            matches = list(pattern.finditer(content))
            if not matches:
                continue
            lines = content.splitlines()
            line_no = 1
            pos = 0
            for match in matches:
                start = match.start()
                line_no += content.count("\n", pos, start)
                pos = start
                hits.append(
                    {
                        "subsystem_file": name,
                        "line": line_no,
                        "snippet": lines[line_no - 1].strip(),
                    }
                )
        return {
            "ok": True,
            "result": hits,
            "total": len(hits),
        }

    def _tool_read_subsystem_guide(
        self,
        subsystem_file: str,
        start: int = 1,
        end: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Read a line slice of a subsystem review guide."""
        available = list_subsystem_guides()
        avail_str = ", ".join(available)
        safe_name = os.path.basename(subsystem_file)
        if safe_name != subsystem_file or not safe_name.endswith(".md"):
            return {
                "ok": False,
                "error": (
                    f"subsystem_file must be a bare .md filename "
                    f"(got {subsystem_file!r}); available: {avail_str}"
                ),
            }
        content = _load_subsystem_guide(safe_name)
        if content is None:
            self.logger.warning(
                f"requested subsystem guide {safe_name!r} does not exist; "
                f"available: {avail_str}"
            )
            return {
                "ok": False,
                "error": (
                    f"no subsystem guide named {safe_name!r}; "
                    f"available: {avail_str}"
                ),
            }
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)
        start_1 = max(1, start)
        cap_end = start_1 + self._READ_MAX_LINES - 1
        request_end = end if end is not None else cap_end
        effective_end = min(request_end, cap_end, total_lines)
        sliced = "".join(lines[start_1 - 1 : effective_end])
        return {
            "ok": True,
            "result": {
                "subsystem_file": safe_name,
                "start": start_1,
                "end": effective_end,
                "total": total_lines,
                "content": sliced,
            },
        }

    def _log_tool_call(self, name: str, args: dict, result: dict) -> None:
        """Append a tool-call record to SANDBOX_PATH/tool_calls.log.

        Always written (a dedicated file, one line per call) and tagged with the
        active phase/subtask label so per-subtask tool usage is traceable.
        """
        log_path = SANDBOX_PATH / "tool_calls.log"
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        label = self.current_label or "-"
        iteration = self.current_iteration
        try:
            args_json = json.dumps(args, ensure_ascii=False)
        except Exception:
            args_json = str(args)
        ok = bool(result.get("ok"))
        events.emit(
            events.TOOL_CALL, label=label, iter=iteration, name=name, args=args, ok=ok
        )
        line = f"{ts} | task={label} | iter={iteration} | call={name}({args_json}) | ok={ok}\n"
        try:
            with _TOOL_LOG_LOCK:
                append_line_locked(log_path, line)
        except Exception as e:
            self.logger.debug(f"Failed to write tool_calls.log: {e}")

    _BASH_OUTPUT_CAP = 20_000  # chars of merged stdout+stderr per call
    _BASH_TIMEOUT = 120  # seconds per call

    def _tool_bash(self, command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """`bash`: run `command` with the fixed _BASH_TIMEOUT."""
        return self._run_bash(command, cwd, self._BASH_TIMEOUT)

    def _tool_bash_timeout(
        self, command: str, timeout: int, cwd: Optional[str] = None
    ) -> Dict[str, Any]:
        """`bash_timeout`: run `command` with the caller's timeout, clamped to
        [1, BASH_MAX_TIMEOUT]."""
        timeout = max(1, min(int(timeout), BASH_MAX_TIMEOUT))
        return self._run_bash(command, cwd, timeout)

    def _run_bash(
        self, command: str, cwd: Optional[str], timeout: int
    ) -> Dict[str, Any]:
        """Run a shell command in the container (one-shot, like `docker exec`).

        No path vetting: a shell command's reachable set is decided by what the
        container has mounted, not by anything inspectable in the command string.
        Loops that must not reach the source tree omit `bash` from their
        allowed_tools rather than relying on argument checks here.

        `ok` mirrors the exit code, so `grep`/`test` failures read as intended;
        dispatch-level errors still surface through `dispatch_tool`.

        The timeout is enforced by `timeout` inside the container, not just here:
        killing the host `docker exec` client leaves the command running, so a
        runaway would spin for the rest of the review. stdin is closed so a
        command that reads it fails instead of blocking forever.
        """
        workdir = (
            self._container_kernel_path(self._kernel_rel(cwd))
            if cwd
            else str(self.docker_manager.kernel_dir)
        )
        wrapped = ["timeout", "-k", "5", str(timeout), "sh", "-c", command]
        # No stdin attachment means EOF in the container. The client wait is
        # separate from the in-container deadline; an expired wait does not
        # establish that the command was killed or provide a complete result.
        result = self.docker_manager.exec_command(
            wrapped, cwd=workdir, wait_timeout=timeout + 15
        )
        output = result.stdout_text() + result.stderr_text()
        truncated = len(output) > self._BASH_OUTPUT_CAP
        if truncated:
            output = output[: self._BASH_OUTPUT_CAP]
        timed_out = result.exit_code in (124, 137)
        if timed_out:
            output += (
                f"\n[timed out after {timeout}s and was killed. "
                f"Narrow the command — scope a search to a subdirectory, or "
                f"split it into steps.]"
            )
        return {
            "ok": result.exit_code == 0,
            "result": output,
            "exit_code": result.exit_code,
            "truncated": truncated,
            "timed_out": timed_out,
        }

    def _tool_run_checkpatch(self, file_path: Optional[str] = None) -> Dict[str, Any]:
        """Run scripts/checkpatch.pl on current changes to verify fixes."""
        # Validate optional kernel-relative path (for future filtering)
        if file_path:
            try:
                self._validate_existing_kernel_path(file_path)
            except ValueError as e:
                return {"ok": False, "error": str(e)}

        # Run inside the kernel git tree (a subdirectory of the mount when
        # reviewing a broader workspace), where scripts/checkpatch.pl lives.
        git_wd = self.docker_manager._git_workdir

        try:
            # Ensure checkpatch.pl exists in the container kernel tree
            checkpatch_path = os.path.join(git_wd, "scripts", "checkpatch.pl")
            result = self.docker_manager.exec_command(
                ["test", "-x", checkpatch_path],
                cwd=None,
            )
            if result.exit_code != 0:
                return {"ok": False, "error": "checkpatch.pl not found in kernel tree"}

            sha = self.docker_manager.commit_sha

            def git_output(args: List[str], input_text: Optional[str] = None) -> str:
                result = self.docker_manager.exec_command(
                    ["git", "--no-pager", *args],
                    cwd=git_wd,
                    input=input_text,
                )
                if result.exit_code != 0:
                    raise RuntimeError(
                        f"git {args[0]} failed: {result.stderr_text()}"
                    )
                return result.stdout_text()

            if self.enable_edit_tools:
                # Fixers may amend HEAD or leave staged/unstaged changes. Keep
                # the original patch's parent as the baseline, so verification
                # covers the complete candidate rather than the obsolete SHA.
                parents = git_output(["rev-list", "--parents", "-n", "1", sha]).split()
                if not parents:
                    raise RuntimeError("Cannot resolve the reviewed commit")
                base = (
                    parents[1]
                    if len(parents) > 1
                    else git_output(["mktree"], input_text="").strip()
                )
                diff = git_output(
                    ["diff", "--binary", "--no-ext-diff", "--no-textconv", base, "--"]
                )
                message = git_output(["show", "--no-patch", "--format=email", "HEAD"])
                patch_text = message.rstrip("\n") + "\n\n---\n" + diff if diff else ""
            else:
                # Read-only reviews can point at a commit other than HEAD.
                patch_text = git_output(["format-patch", "-1", "--stdout", sha])

            if not patch_text:
                return {"ok": True, "result": "No changes to check."}

            # Keep Git and checkpatch separate: a failed Git command must not
            # become an empty successful check through a shell pipeline.
            result = self.docker_manager.exec_command(
                [checkpatch_path, "-"],
                cwd=git_wd,
                input=patch_text,
            )
            if result.exit_code not in (0, 1) or result.stderr:
                return {
                    "ok": False,
                    "error": f"checkpatch failed (exit {result.exit_code}): {result.stderr_text() or result.stdout_text()}",
                }
            output_str = result.stdout_text() or ""

            if not output_str.strip():
                if result.exit_code != 0:
                    return {
                        "ok": False,
                        "error": "checkpatch reported failure without diagnostics",
                    }
                return {
                    "ok": True,
                    "result": "No checkpatch diagnostics.",
                }

            if "total: 0 errors, 0 warnings" in output_str:
                return {
                    "ok": True,
                    "result": "✓ SUCCESS: All checkpatch issues fixed! No errors or warnings remain.",
                }
            return {
                "ok": True,
                "result": (
                    f"Checkpatch output:\n{output_str}\n\n"
                    "Issues remain. Please fix them and run checkpatch again."
                ),
            }
        except Exception as e:
            self.logger.error(f"Error running checkpatch: {e}")
            return {"ok": False, "error": f"Error running checkpatch: {e}"}

    def _tool_run_sparse(self, file_paths: Optional[List[str]] = None) -> Dict[str, Any]:
        """Run sparse on modified C files to verify fixes."""
        kernel_dir = self.docker_manager.kernel_dir
        build_dir = self.docker_manager.build_dir

        # Validate any explicitly requested files and normalize to kernel-relative paths.
        rel_files: List[str] = []
        if file_paths:
            for fp in file_paths:
                try:
                    rel_files.append(self._validate_existing_kernel_path(fp))
                except ValueError as e:
                    return {"ok": False, "error": str(e)}

        try:
            result = self.docker_manager.exec_command(
                ["git", "diff", "--name-only", "HEAD~1"],
                cwd=str(kernel_dir),
            )
            if result.exit_code != 0:
                return {"ok": False, "error": "Failed to get modified files"}

            lines = result.stdout_text().splitlines()

            modified_files = [f.strip() for f in lines if f.strip()]

            if rel_files:
                for f in rel_files:
                    if f not in modified_files:
                        return {
                            "ok": False,
                            "error": (
                                f"The file_path you gave is not part of the diff files: "
                                f"{modified_files}"
                            ),
                        }
                # Only .c files can be compiled to .o targets; reject .h requests.
                c_files = [f for f in rel_files if f.endswith(".c")]
                if not c_files:
                    return {
                        "ok": False,
                        "error": (
                            "run_sparse only accepts .c files; .h files cannot be "
                            "compiled directly to object targets. Call run_sparse "
                            "without arguments to check all modified C files."
                        ),
                    }
                files_to_check = c_files
            else:
                # When headers changed, run sparse over all modified .c files so
                # the header's effects on every translation unit are captured.
                files_to_check = [
                    f for f in modified_files if f.endswith(".c")
                ]

            if not files_to_check:
                return {"ok": True, "result": "No C files to check"}

            obj_targets = [f.replace(".c", ".o") for f in files_to_check]

            sparse_cmd = [
                "make",
                "-C", str(kernel_dir),
                f"O={build_dir}",
                f"-j{os.cpu_count()}",
                "ARCH=arm64",
                "LLVM=1",
                "C=1",
                "-s",
                "CHECK=sparse",
                *obj_targets,
            ]

            result = self.docker_manager.exec_command(
                sparse_cmd,
                cwd=str(build_dir),
            )
            output = result.stdout_text() + result.stderr_text()

            if result.exit_code != 0:
                return {
                    "ok": False,
                    "error": (
                        f"make exited with code {result.exit_code}. "
                        f"Output:\n{output}"
                    ),
                }

            if "warning:" in output or "error:" in output:
                return {
                    "ok": True,
                    "result": (
                        f"Sparse output:\n{output}\n\n"
                        "Issues remain. Please fix them and run sparse again."
                    ),
                }
            return {
                "ok": True,
                "result": "✓ SUCCESS: All sparse issues fixed! No warnings or errors remain.",
            }
        except Exception as e:
            self.logger.error(f"Error running sparse: {e}")
            return {"ok": False, "error": f"Error running sparse: {e}"}

    def _read(self, container_path: str) -> str:
        text = self.docker_manager.read_file(container_path)
        if text is False:
            raise RuntimeError(f"Failed to read {container_path} from container")
        return text

    def _write(self, container_path: str, content: str) -> None:
        if not self.docker_manager.write_file(container_path, content):
            raise RuntimeError(f"Failed to write {container_path} in container")

    def _tool_write_file_str(
        self, file: str, old_content: str, new_content: str
    ) -> dict:
        """Replace old_content with new_content in a container file (exact match)."""
        self._abs_in_kernel(file)
        container_path = self._container_kernel_path(self._kernel_rel(file))
        existing = self._read(container_path)

        count = existing.count(old_content)
        if count == 0:
            return {"ok": False, "error": "old_content not found in file"}
        if count > 1:
            return {
                "ok": False,
                "error": f"old_content matches {count} times; be more specific",
            }

        self._write(container_path, existing.replace(old_content, new_content, 1))
        return {"ok": True}

    @staticmethod
    def _sandbox_file(prefix: str, label: str, suffix: str) -> Path:
        """Per-process sandbox file for `label`, guarding against path escapes."""
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", label or "unit")
        base = Path(SANDBOX_PATH).resolve()
        path = (base / f"{prefix}_{os.getpid()}_{safe}{suffix}").resolve()
        if path.parent != base:
            raise ValueError(f"{prefix} path escapes sandbox: {path}")
        return path

    @classmethod
    def findings_path_for(cls, label: str) -> Path:
        """Per-process findings file for `label`."""
        return cls._sandbox_file("findings", label, ".md")

    def _tool_record_finding(
        self, finding: str, location: str = "", dimension: str = ""
    ) -> dict:
        """Append one confirmed review finding to the per-phase findings file in
        the sandbox, so findings are persisted as the reviewer works rather than
        only returned in one block at the end. The file is keyed by the active
        phase/subtask label (the same label `_log_tool_call` uses), so a single
        reviewer's findings accumulate in one file."""
        path = self.findings_path_for(self.current_label or "unit")
        head = " ".join(
            p for p in (f"[{dimension}]" if dimension else "", location) if p
        )
        block = f"### {head}\n\n{finding}\n\n" if head else f"{finding}\n\n"
        with open(path, "a") as f:
            f.write(block)
        events.emit(
            events.FINDING,
            label=self.current_label,
            dimension=dimension,
            location=location,
            text=finding,
        )
        return {"ok": True, "recorded": location or dimension or "finding"}

    @classmethod
    def verdicts_path_for(cls, label: str) -> Path:
        """Per-process verdicts file (JSONL) for `label`."""
        return cls._sandbox_file("verdicts", label, ".jsonl")

    @classmethod
    def tasks_path_for(cls, label: str) -> Path:
        """Per-process checklist file (JSONL) for `label`."""
        return cls._sandbox_file("tasks", label, ".jsonl")

    def _tool_task_add(self, id: str, description: str = "") -> dict:
        """Append one task-add event to the per-phase tasks file. Callable at
        any point in the review to track pre-planned units, mid-review
        follow-ups, or sub-questions spun off from another task."""
        path = self.tasks_path_for(self.current_label or "unit")
        record = {"event": "add", "id": id, "description": description}
        with self._state_lock:
            with open(path, "a") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.logger.info(
            f"[tasks] add id={id!r} desc={description[:80]!r} (label={self.current_label})"
        )
        events.emit(events.TASK, label=self.current_label,
                    action="add", id=id, description=description)
        return {"ok": True, "added": id}

    def _tool_task_complete(self, id: str, result: str = "", note: str = "") -> dict:
        """Append one task-complete event to the per-phase tasks file. `result`
        is a one-word outcome such as 'done', 'clean', 'found' or 'abandoned'.
        task_list reads the file back so the model can see which tasks are
        still open."""
        path = self.tasks_path_for(self.current_label or "unit")
        record = {"event": "complete", "id": id, "result": result, "note": note}
        with self._state_lock:
            with open(path, "a") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.logger.info(
            f"[tasks] complete id={id!r} result={result!r} note={note[:80]!r} "
            f"(label={self.current_label})"
        )
        events.emit(events.TASK, label=self.current_label,
                    action="complete", id=id, result=result, note=note)
        return {"ok": True, "completed": id}

    def _tool_task_list(self) -> dict:
        """Reads the per-phase tasks file and returns the current checklist:
        every task_add so far and whether each has been marked complete. This
        is the read-side counterpart to task_add/task_complete — the model
        calls it to remember what is still open when the transcript is long."""
        path = self.tasks_path_for(self.current_label or "unit")
        adds: OrderedDict[str, str] = OrderedDict()
        completes: Dict[str, dict] = {}
        with self._state_lock:
            raw_lines = path.read_text().splitlines() if path.exists() else []
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            tid = rec.get("id")
            if not tid:
                continue
            if rec.get("event") == "add":
                adds.setdefault(tid, rec.get("description", ""))
            elif rec.get("event") == "complete":
                completes[tid] = {
                    "result": rec.get("result", ""),
                    "note": rec.get("note", ""),
                }
        tasks = []
        open_ids = []
        for tid, desc in adds.items():
            c = completes.get(tid)
            status = "complete" if c else "open"
            entry = {"id": tid, "description": desc, "status": status}
            if c:
                entry["result"] = c["result"]
                entry["note"] = c["note"]
            else:
                open_ids.append(tid)
            tasks.append(entry)
        self.logger.info(
            f"[tasks] list: {len(adds)} added, {len(completes)} completed, "
            f"{len(open_ids)} open (label={self.current_label})"
        )
        return {"total": len(adds), "open": open_ids, "tasks": tasks}

    def _tool_record_verdict(
        self,
        finding: str,
        impact: str = "",
        verdict: str = "",
        reason: str = "",
        proof: str = "",
    ) -> dict:
        """Record one false-positive-filter verdict as the filter works through
        the findings one at a time. Each call appends a structured JSON line to
        the per-phase verdicts file, so verdicts are durable and read back
        reliably (no giant array to parse, no markdown to re-split).
        `impact` is its severity; `verdict` is keep/drop; `proof` substantiates a
        drop. The keep/drop policy is applied by the review."""
        path = self.verdicts_path_for(self.current_label or "unit")
        record = {
            "finding": finding,
            "impact": impact,
            "verdict": verdict,
            "reason": reason,
            "proof": proof,
        }
        with open(path, "a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        events.emit(
            events.VERDICT,
            label=self.current_label,
            finding=finding,
            impact=impact,
            verdict=verdict,
            reason=reason,
        )
        return {"ok": True, "recorded": verdict or "verdict"}

    def _subagent_iter_cap(self) -> int:
        raw = os.environ.get("PATCHWISE_SUBAGENT_ITER_CAP")
        return (
            int(raw)
            if raw and raw.isdigit() and int(raw) > 0
            else self.SUBAGENT_ITER_CAP
        )

    def _build_subagent(self) -> "Agent":
        """Construct a fresh read-only subagent sharing this agent's tool list."""
        allowed = [
            t for t in self._allowed_tools if t in self._READONLY_SUBAGENT_TOOLS
        ]
        return Agent(
            self.kernel_path,
            self.docker_manager.as_readonly(),
            docs_subdir=self._docs_subdir,
            tools=self._tools,
            allowed_tools=allowed,
            role="subagent",
            ts_cache=self._ts_cache,
        )

    def subagent_system_prompt(self) -> Tuple[str, ...]:
        """Return system-prompt segments used when this agent runs as a subagent."""
        return (self.SUBAGENT_INSTRUCTIONS,)

    def _run_subagent(self, description: str, prompt: str) -> Dict[str, Any]:
        with self._state_lock:
            self._subagent_counter += 1
            label = f"subagent:{self._subagent_counter}"
        subagent = self._build_subagent()
        with self._state_lock:
            self.subagents.append(subagent)
        self.logger.info(f"[{label}] start: {description}")
        user_content = (
            f"{self.shared_user_prompt.rstrip()}\n\n{prompt}"
            if self.shared_user_prompt.strip()
            else prompt
        )
        messages = [
            build_system_message(*subagent.subagent_system_prompt()),
            {"role": "user", "content": user_content},
        ]
        answer = (
            subagent.run_agent_loop(
                messages,
                max_iterations=self._subagent_iter_cap(),
                label=label,
            )
            or ""
        ).strip()
        self.logger.info(
            f"[{label}] done ({subagent.current_iteration} iter(s), "
            f"{len(answer)} chars, cap_hit={subagent.hit_iteration_cap})."
        )
        if not answer:
            self.logger.warning(f"[{label}] returned an empty response.")
            return {
                "ok": False,
                "error": "Subagent returned an empty response.",
            }
        return {
            "ok": True,
            "result": answer,
        }

    def _tool_agent(self, description: str, prompt: str) -> Dict[str, Any]:
        """Spawn a read-only subagent, bounded by `max_parallel_subagents`."""
        description = (description or "").strip()
        prompt = (prompt or "").strip()
        if not description:
            return {"ok": False, "error": "description must be a non-empty string"}
        if not prompt:
            return {"ok": False, "error": "prompt must be a non-empty string"}
        with self._subagent_semaphore:
            return self._run_subagent(description, prompt)

    def dispatch_tool(self, name: str, args: dict) -> dict:
        """Dispatch an agent tool by TOOLS id. Returns {ok, ...}."""
        read_tools = {
            "find_definition": self._tool_find_definition,
            "find_callers": self._tool_find_callers,
            "find_callees": self._tool_find_callees,
            "grep": self._tool_grep,
            "read_file": self._tool_read_file,
            "read_doc": self._tool_read_doc,
            "read_binding": self._tool_read_binding,
            "search_docs": self._tool_search_docs,
            "search_subsystem_guides": self._tool_search_subsystem_guides,
            "read_subsystem_guide": self._tool_read_subsystem_guide,
            "bash": self._tool_bash,
            "bash_timeout": self._tool_bash_timeout,
            "run_checkpatch": self._tool_run_checkpatch,
            "run_sparse": self._tool_run_sparse,
            "agent": self._tool_agent,
            "record_finding": self._tool_record_finding,
            "record_verdict": self._tool_record_verdict,
            "task_add": self._tool_task_add,
            "task_complete": self._tool_task_complete,
            "task_list": self._tool_task_list,
        }
        tool_fn = read_tools.get(name)

        if tool_fn is None:
            if self.enable_edit_tools:
                write_tools = {
                    "write_file_str": self._tool_write_file_str,
                }
                tool_fn = write_tools.get(name)

        if tool_fn is None:
            result = {"ok": False, "error": f"unknown tool: {name}"}
        else:
            try:
                result = tool_fn(**args)
            except TypeError as e:
                result = {"ok": False, "error": f"bad arguments for '{name}': {e}"}
            except Exception as e:
                self.logger.error(f"tool '{name}' raised: {e}")
                result = {"ok": False, "error": str(e)}
        return result

    def _files_in_diff(self) -> Set[str]:
        """Return the set of mount-relative file paths touched by the commit.

        Git runs in the kernel git tree (which may be a subdirectory of the
        mounted root when reviewing inside a broader workspace), and the
        tree-relative paths it reports are prefixed with that subdirectory so they
        match the paths the agent's read/grep tools use (which are relative to the
        mounted root). With no subdirectory this is exactly `git diff` at the
        root.

        By SHA, not HEAD: a downstream tree isn't reset, so HEAD may not be the
        reviewed commit."""
        git_wd = self.docker_manager._git_workdir
        sha = self.docker_manager.commit_sha
        log_cmd = [*self._git_command("diff"), "--name-only", f"{sha}^..{sha}"]
        result = self.docker_manager.exec_command(log_cmd, cwd=git_wd)
        prefix = self.docker_manager.git_subdir
        return {
            f"{prefix}/{f}" if prefix else f
            for f in result.stdout_text().strip().splitlines()
        }
