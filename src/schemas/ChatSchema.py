from typing import Any, List, Literal, Optional
from pydantic import BaseModel, Field

class Message(BaseModel):
    role: Literal["system","user","assistant","tool"]
    content: Any
    tool_calls: Optional[List[dict[str, Any]]] = None
    tool_call_id: Optional[str] = None

class ChatRequest(BaseModel):
    model: Optional[str] = None
    messages: List[Message] = Field(default_factory=list)
    stream: bool = False
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    max_tokens: Optional[int] = None
    repeat_penalty: Optional[float] = None
    stop: Optional[Any] = None
    seed: Optional[int] = None
    system_prompt: Optional[str] = None
    abstracted: bool = True
    abstract_tool_use: bool = False
    thinking: bool = False
    grammar: Optional[str] = None
    tools: list[dict[str, Any]] = []
    tool_choice: Literal["required", "auto", "none"] = "none"
    is_tool_call_request: bool = False
    cloud: bool = False
    local_vision: Optional[bool] = None
    extra_images: list[dict[str, str]] = Field(default_factory=list)