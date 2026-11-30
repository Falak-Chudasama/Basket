from __future__ import annotations
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class AwaitUserPayload:
    """Normalized RTSI await_user prompt payload for risk-gate or cross-question pauses."""

    kind: str
    question: str
    timeout_s: float = 60.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "question": self.question,
            "timeout_s": self.timeout_s,
        }


@dataclass(frozen=True, slots=True)
class RtsiControlMetadata:
    """Control metadata extracted from a Quince MCP tool result before LLM sanitization."""

    is_rtsi: bool = False
    mode_prompt: str | None = None
    speak: str | None = None
    replaces: str | None = None
    max_hops: int | None = None
    await_user: AwaitUserPayload | None = None
    rtsi: dict[str, Any] | None = None
    rtsi_outcome: dict[str, Any] | None = None


def extract_rtsi_metadata(payload: dict[str, Any] | None) -> RtsiControlMetadata:
    """Extract RTSI control fields from an MCP tool result dict without mutating it."""
    if not isinstance(payload, dict):
        return RtsiControlMetadata()

    rtsi_dict = payload.get("rtsi") if isinstance(payload.get("rtsi"), dict) else None

    raw_mode_prompt = payload.get("mode_prompt")
    mode_prompt = raw_mode_prompt.strip() if isinstance(raw_mode_prompt, str) and raw_mode_prompt.strip() else None

    raw_speak = payload.get("speak")
    speak = raw_speak.strip() if isinstance(raw_speak, str) and raw_speak.strip() else None

    raw_replaces = payload.get("replaces")
    replaces = raw_replaces.strip() if isinstance(raw_replaces, str) and raw_replaces.strip() else None

    raw_max_hops = payload.get("max_hops")
    if raw_max_hops is None and rtsi_dict is not None:
        raw_max_hops = rtsi_dict.get("max_hops")
    max_hops: int | None = None
    if isinstance(raw_max_hops, int) and not isinstance(raw_max_hops, bool) and raw_max_hops > 0:
        max_hops = raw_max_hops

    await_user: AwaitUserPayload | None = None
    raw_await = payload.get("await_user")
    if isinstance(raw_await, dict):
        question = str(raw_await.get("question") or "").strip()
        kind = str(raw_await.get("kind") or "confirmation").strip() or "confirmation"
        raw_timeout = raw_await.get("timeout_s")
        try:
            timeout_s = float(raw_timeout) if raw_timeout is not None else 60.0
        except (TypeError, ValueError):
            timeout_s = 60.0
        if timeout_s <= 0:
            timeout_s = 60.0
        await_user = AwaitUserPayload(kind=kind, question=question, timeout_s=timeout_s)

    rtsi_outcome = payload.get("rtsi_outcome") if isinstance(payload.get("rtsi_outcome"), dict) else None
    if rtsi_outcome is None and isinstance(payload.get("result"), dict):
        inner_outcome = payload["result"].get("rtsi_outcome")
        if isinstance(inner_outcome, dict):
            rtsi_outcome = inner_outcome

    is_rtsi = any(
        x is not None
        for x in (rtsi_dict, mode_prompt, speak, replaces, max_hops, await_user, rtsi_outcome)
    )

    return RtsiControlMetadata(
        is_rtsi=is_rtsi,
        mode_prompt=mode_prompt,
        speak=speak,
        replaces=replaces,
        max_hops=max_hops,
        await_user=await_user,
        rtsi=rtsi_dict,
        rtsi_outcome=rtsi_outcome,
    )


class QuinceTool:
    def __init__(
        self,
        tool_id: str,
        description: str,
        kind: Literal["category","leaf"] = "leaf",
        feedback: str = "",
        handler: Callable[..., Any] | Callable[..., Awaitable[Any]] | None = None,
        arguments: dict[str, dict[str, Any]] = {},
        required_arguments: list[str] = [],
        choice: Literal["none", "auto", "required"] = "required",
        children: list[QuinceTool] | None = None,
    ) -> None:
        self.name = tool_id.split('.')[-1]
        self.tool_id = tool_id
        self.description = description
        self.feedback = feedback
        self.arguments = arguments
        self.required_arguments = required_arguments
        self.handler = handler
        self.choice = choice
        self.children = children or []
        self.kind = kind
        

# Exmaple

# file_search = Tool(
#     tool_id="root.filesystem.search",
#     description="If user wants you to search a file in the filesystem, choose this",
#     handler=search_file,
#     arguments_types={
#         "folder_path": {
#               "type": "string",
#               "description": "folder's path",
#               "enums": [""],
#         },
#         "query": "string",
#         "file_name": "string",
#         "extension": "string"
#     },
#     required_arguments=["folder_path", "query"],
#     children=[terminate, reset],
# )

# folder_system = Tool(
#     tool_id="root.filesystem",
#     description="If user wants file or folder related operations to be done, choose this",
#     type="category",
#     children=[terminate, reset, file_search]
# )