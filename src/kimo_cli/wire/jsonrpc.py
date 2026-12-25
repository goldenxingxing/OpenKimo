from __future__ import annotations

import time
from typing import Annotated, Any, Literal

from kosong.utils.typing import JsonType
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_serializer,
    field_validator,
    model_serializer,
)

from kimo_cli.wire.serde import serialize_wire_message
from kimo_cli.wire.types import (
    ContentPart,
    Event,
    Request,
    is_event,
    is_request,
)


class _MessageBase(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"

    model_config = ConfigDict(extra="ignore")


class JSONRPCErrorObject(BaseModel):
    code: int
    message: str
    data: JsonType | None = None


class JSONRPCMessage(_MessageBase):
    """The generic JSON-RPC message format used for validation."""

    method: str | None = None
    id: str | None = None
    params: JsonType | None = None
    result: JsonType | None = None
    error: JSONRPCErrorObject | None = None

    def method_is_inbound(self) -> bool:
        return self.method in JSONRPC_IN_METHODS

    def is_request(self) -> bool:
        return self.method is not None and self.id is not None

    def is_notification(self) -> bool:
        return self.method is not None and self.id is None

    def is_response(self) -> bool:
        return self.method is None and self.id is not None


class JSONRPCSuccessResponse(_MessageBase):
    id: str
    result: JsonType


class JSONRPCErrorResponse(_MessageBase):
    id: str
    error: JSONRPCErrorObject


class JSONRPCErrorResponseNullableID(_MessageBase):
    id: str | None
    error: JSONRPCErrorObject


class ClientInfo(BaseModel):
    name: str
    version: str | None = None


class ExternalTool(BaseModel):
    name: str
    description: str
    parameters: dict[str, JsonType]


class ClientCapabilities(BaseModel):
    """Capabilities declared by the Wire client during initialization."""

    supports_question: bool = False
    """Whether the client can handle QuestionRequest messages."""
    supports_plan_mode: bool = False
    """Whether the client supports plan mode (EnterPlanMode / ExitPlanMode)."""


class WireHookSubscription(BaseModel):
    """Hook event subscription from the wire client."""

    id: str
    """Unique subscription ID — referenced in HookRequest."""
    event: str
    """Which event to subscribe to."""
    matcher: str = ""
    """Regex filter. Empty matches everything."""
    timeout: int = 30
    """Seconds to wait for client response."""


class JSONRPCInitializeMessage(_MessageBase):
    class Params(BaseModel):
        protocol_version: str
        client: ClientInfo | None = None
        external_tools: list[ExternalTool] | None = None
        hooks: list[WireHookSubscription] | None = None
        capabilities: ClientCapabilities | None = None

    method: Literal["initialize"] = "initialize"
    id: str
    params: Params


class JSONRPCPromptMessage(_MessageBase):
    class Params(BaseModel):
        user_input: str | list[ContentPart]

    method: Literal["prompt"] = "prompt"
    id: str
    params: Params

    @model_serializer()
    def _serialize(self) -> dict[str, Any]:
        raise NotImplementedError("Prompt message serialization is not implemented.")


class JSONRPCReplayMessage(_MessageBase):
    method: Literal["replay"] = "replay"
    id: str
    params: JsonType | None = None


class JSONRPCPrepareReplayMessage(_MessageBase):
    """Ask the worker to flush its in-memory wire merge buffer to wire.jsonl.

    The web gateway replays history straight from the file when a client
    attaches; in-progress streamed segments (thinking, text) live only in
    the worker's merge buffer until their segment ends. This request makes
    the worker flush that buffer and acknowledge only once the recorder has
    written everything, so the replay that follows is complete.
    """

    method: Literal["prepare_replay"] = "prepare_replay"
    id: str
    params: JsonType | None = None


class JSONRPCSteerMessage(_MessageBase):
    class Params(BaseModel):
        user_input: str | list[ContentPart]

    method: Literal["steer"] = "steer"
    id: str
    params: Params

    @model_serializer()
    def _serialize(self) -> dict[str, Any]:
        raise NotImplementedError("Steer message serialization is not implemented.")


class _SetPlanModeParams(BaseModel):
    enabled: bool

    model_config = ConfigDict(extra="ignore")


class JSONRPCSetPlanModeMessage(_MessageBase):
    method: Literal["set_plan_mode"] = "set_plan_mode"
    id: str
    params: _SetPlanModeParams


class _SetYoloParams(BaseModel):
    enabled: bool

    model_config = ConfigDict(extra="ignore")


class JSONRPCSetYoloMessage(_MessageBase):
    """Set YOLO (auto-approve everything) explicitly, rather than toggling.

    A toggle would drift out of sync whenever the state changes behind the
    client's back — ``/yolo`` typed in the terminal, or a second UI.
    """

    method: Literal["set_yolo"] = "set_yolo"
    id: str
    params: _SetYoloParams


class _SetCompactionRatioParams(BaseModel):
    """The share of the context window that may fill before auto-compaction."""

    ratio: float = Field(ge=0.5, le=0.99)

    model_config = ConfigDict(extra="ignore")


class JSONRPCSetCompactionRatioMessage(_MessageBase):
    method: Literal["set_compaction_ratio"] = "set_compaction_ratio"
    id: str
    params: _SetCompactionRatioParams


class JSONRPCCancelMessage(_MessageBase):
    method: Literal["cancel"] = "cancel"
    id: str
    params: JsonType | None = None

    @model_serializer()
    def _serialize(self) -> dict[str, Any]:
        raise NotImplementedError("Cancel message serialization is not implemented.")


class JSONRPCEventMessage(_MessageBase):
    method: Literal["event"] = "event"
    params: Event
    timestamp: float = Field(default_factory=time.time)

    @field_serializer("params")
    def _serialize_params(self, params: Event) -> dict[str, JsonType]:
        return serialize_wire_message(params)

    @field_validator("params", mode="before")
    @classmethod
    def _validate_params(cls, value: Any) -> Event:
        if is_event(value):
            return value
        raise ValueError("Event message deserialization is not implemented.")


class JSONRPCRequestMessage(_MessageBase):
    method: Literal["request"] = "request"
    id: str
    params: Request

    @field_serializer("params")
    def _serialize_params(self, params: Request) -> dict[str, JsonType]:
        return serialize_wire_message(params)

    @field_validator("params", mode="before")
    @classmethod
    def _validate_params(cls, value: Any) -> Request:
        if is_request(value):
            return value
        raise ValueError("Request message deserialization is not implemented.")


type JSONRPCInResponse = JSONRPCSuccessResponse | JSONRPCErrorResponse

type JSONRPCInRequest = (
    JSONRPCInitializeMessage
    | JSONRPCPromptMessage
    | JSONRPCSteerMessage
    | JSONRPCReplayMessage
    | JSONRPCPrepareReplayMessage
    | JSONRPCSetPlanModeMessage
    | JSONRPCSetYoloMessage
    | JSONRPCSetCompactionRatioMessage
    | JSONRPCCancelMessage
)

type JSONRPCInMessage = JSONRPCInResponse | JSONRPCInRequest

_JSONRPCInRequestAdapter = TypeAdapter(Annotated[JSONRPCInRequest, Field(discriminator="method")])
_JSONRPCInResponseAdapter = TypeAdapter[JSONRPCInResponse](JSONRPCInResponse)
_JSONObjectAdapter = TypeAdapter[dict[str, Any]](dict[str, Any])


class _JSONRPCInMessageAdapter:
    """Validate inbound frames by shape instead of smart-union scoring.

    Responses carry no ``method``; requests must carry an explicit ``method`` tag so
    that a frame can never validate as a request type it does not declare, and a
    request frame can never be mistaken for a response.
    """

    def validate_python(self, value: Any) -> JSONRPCInMessage:
        if isinstance(value, BaseModel):
            return value  # type: ignore[return-value]
        payload = _JSONObjectAdapter.validate_python(value)
        if "method" in payload:
            return _JSONRPCInRequestAdapter.validate_python(payload)
        return _JSONRPCInResponseAdapter.validate_python(payload)

    def validate_json(self, value: str | bytes) -> JSONRPCInMessage:
        return self.validate_python(_JSONObjectAdapter.validate_json(value))


JSONRPCInMessageAdapter = _JSONRPCInMessageAdapter()
JSONRPC_IN_METHODS = {
    "initialize",
    "prompt",
    "steer",
    "replay",
    "prepare_replay",
    "set_plan_mode",
    "set_yolo",
    "set_compaction_ratio",
    "cancel",
}

type JSONRPCOutMessage = (
    JSONRPCSuccessResponse
    | JSONRPCErrorResponse
    | JSONRPCErrorResponseNullableID
    | JSONRPCEventMessage
    | JSONRPCRequestMessage
)


class ErrorCodes:
    # Predefined JSON-RPC 2.0 error codes
    PARSE_ERROR = -32700
    """Invalid JSON was received by the server."""
    INVALID_REQUEST = -32600
    """The JSON sent is not a valid Request object."""
    METHOD_NOT_FOUND = -32601
    """The method does not exist / is not available."""
    INVALID_PARAMS = -32602
    """Invalid method parameter(s)."""
    INTERNAL_ERROR = -32603
    """Internal JSON-RPC error."""

    INVALID_STATE = -32000
    """The server is in an invalid state to process the request."""
    LLM_NOT_SET = -32001
    """The LLM is not set."""
    LLM_NOT_SUPPORTED = -32002
    """The specified LLM is not supported."""
    CHAT_PROVIDER_ERROR = -32003
    """There was an error from the chat provider."""
    AUTH_EXPIRED = -32004
    """Authentication has expired; user should re-login."""
    PROMPT_NOT_NOW = -32005
    """The turn cannot be interrupted right now; hold the prompt and run it
    after the current turn instead of failing it."""


class Statuses:
    FINISHED = "finished"
    """The agent run has finished successfully."""
    CANCELLED = "cancelled"
    """The agent run was cancelled by the user."""
    MAX_STEPS_REACHED = "max_steps_reached"
    """The agent run reached the maximum number of steps."""
    STEERED = "steered"
    """A steer message was queued for injection into the active turn."""
