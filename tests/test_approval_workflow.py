import json
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from holmes.core.llm import LLM, ContextWindowUsage
from holmes.core.models import StructuredToolResult, StructuredToolResultStatus
from holmes.core.tool_calling_llm import ToolCallingLLM
from holmes.core.tools_utils.tool_executor import ToolExecutor
from holmes.utils.stream import StreamEvents
from server import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("server.ENABLE_CHAT_API_TOOL_APPROVAL", True)
    return TestClient(app)


def create_mock_llm_response(
    content="I need to run a dangerous command", tool_calls=None
):
    """Create a mock LLM response"""
    mock_response = MagicMock()
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message = MagicMock()
    mock_response.choices[0].message.content = content
    mock_response.choices[0].message.tool_calls = tool_calls
    mock_response.choices[0].message.reasoning_content = None
    mock_response.choices[0].message.model_dump.return_value = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in (tool_calls or [])
        ]
        if tool_calls
        else None,
    }
    mock_response.to_json.return_value = json.dumps(
        {"choices": [{"message": {"content": content}}]}
    )
    return mock_response


def create_mock_tool_call(
    tool_call_id="tool_call_123", tool_name="kubectl_delete", arguments=None
):
    """Create a mock tool call object"""
    mock_tool_call = MagicMock()
    mock_tool_call.id = tool_call_id
    mock_tool_call.function = MagicMock()
    mock_tool_call.function.name = tool_name
    mock_tool_call.function.arguments = json.dumps(
        arguments or {"command": "kubectl delete pod dangerous-pod"}
    )
    return mock_tool_call


@patch("holmes.core.supabase_dal.SupabaseDal._SupabaseDal__load_robusta_config")
@patch("holmes.config.Config.create_toolcalling_llm")
@patch("holmes.core.supabase_dal.SupabaseDal.get_global_instructions_for_account")
def test_streaming_chat_approval_workflow_requires_approval(
    mock_get_global_instructions,
    mock_create_toolcalling_llm,
    mock_load_robusta_config,
    client,
):
    """Test that streaming chat requests approval for dangerous commands"""

    # Setup mocks
    mock_load_robusta_config.return_value = None
    mock_get_global_instructions.return_value = []

    # Create real ToolCallingLLM with mocked dependencies
    mock_llm = MagicMock(spec=LLM)
    mock_tool_executor = MagicMock(spec=ToolExecutor)

    # Create the actual ToolCallingLLM instance
    ai = ToolCallingLLM(
        tool_executor=mock_tool_executor,
        max_steps=5,
        llm=mock_llm,
        tool_results_dir=None,
    )

    # Mock LLM methods
    mock_llm.count_tokens.return_value = ContextWindowUsage(
        total_tokens=100,
        system_tokens=0,
        tools_to_call_tokens=0,
        tools_tokens=0,
        user_tokens=0,
        assistant_tokens=0,
        other_tokens=0,
    )
    mock_llm.get_context_window_size.return_value = 128000
    mock_llm.get_maximum_output_token.return_value = 4096
    mock_llm.get_max_token_count_for_single_tool.return_value = 20000
    mock_llm.model = "gpt-4o"

    # Mock the LLM completion to return a tool call
    mock_tool_call = create_mock_tool_call()
    mock_llm_response = create_mock_llm_response(
        content="I need to run a dangerous command", tool_calls=[mock_tool_call]
    )
    mock_llm.completion.return_value = mock_llm_response

    # Mock tool executor
    mock_tool_executor.get_all_tools_openai_format.return_value = [
        {
            "type": "function",
            "function": {
                "name": "kubectl_delete",
                "description": "Delete Kubernetes resources",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                },
            },
        }
    ]

    # Create a proper toolset mock with status
    mock_toolset = MagicMock()
    mock_toolset.name = "kubectl"
    mock_toolset.status = MagicMock()
    mock_toolset.status.value = "enabled"
    mock_tool_executor.toolsets = [mock_toolset]

    # Mock _invoke_tool to return approval required

    def mock_invoke_tool(
        tool_name: str,
        tool_params: dict,
        user_approved: bool,
        tool_call_id: str,
        tool_number: Optional[int] = None,
        session_approved_prefixes: Optional[List[str]] = None,
        request_context: Optional[Dict[str, Any]] = None,
    ) -> StructuredToolResult:
        return StructuredToolResult(
            status=StructuredToolResultStatus.APPROVAL_REQUIRED,
            data="Command requires approval",
            params=tool_params,
        )

    ai._directly_invoke_tool_call = mock_invoke_tool

    mock_create_toolcalling_llm.return_value = ai

    # Make streaming request
    payload = {
        "ask": "Delete the dangerous pod",
        "conversation_history": [
            {"role": "system", "content": "You are a helpful assistant."}
        ],
        "stream": True,
        "enable_tool_approval": True,
    }

    response = client.post("/api/chat", json=payload)
    assert response.status_code == 200

    # Parse streaming response
    events = []
    for line in response.text.split("\n"):
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
                events.append((event_type, data))
            except json.JSONDecodeError:
                pass

    # Verify we got the expected events
    event_types = [event[0] for event in events]
    assert StreamEvents.START_TOOL.value in event_types
    assert StreamEvents.TOOL_RESULT.value in event_types
    assert StreamEvents.APPROVAL_REQUIRED.value in event_types

    # Find the approval required event
    approval_event = next(
        (
            event[1]
            for event in events
            if event[0] == StreamEvents.APPROVAL_REQUIRED.value
        ),
        None,
    )
    assert approval_event is not None
    assert approval_event["requires_approval"] is True
    assert "pending_approvals" in approval_event
    assert len(approval_event["pending_approvals"]) == 1

    pending_approval = approval_event["pending_approvals"][0]
    assert pending_approval["tool_call_id"] == "tool_call_123"
    assert pending_approval["tool_name"] == "kubectl_delete"


@patch("holmes.core.supabase_dal.SupabaseDal._SupabaseDal__load_robusta_config")
@patch("holmes.config.Config.create_toolcalling_llm")
@patch("holmes.core.supabase_dal.SupabaseDal.get_global_instructions_for_account")
def test_streaming_chat_approval_workflow_approve_and_execute(
    mock_get_global_instructions,
    mock_create_toolcalling_llm,
    mock_load_robusta_config,
    client,
):
    """Test that streaming chat executes approved commands"""

    # Setup mocks
    mock_load_robusta_config.return_value = None
    mock_get_global_instructions.return_value = []

    # Create real ToolCallingLLM with mocked dependencies
    mock_llm = MagicMock(spec=LLM)
    mock_tool_executor = MagicMock(spec=ToolExecutor)

    # Create the actual ToolCallingLLM instance
    ai = ToolCallingLLM(
        tool_executor=mock_tool_executor,
        max_steps=5,
        llm=mock_llm,
        tool_results_dir=None,
    )

    # Mock LLM methods - Return final answer after tool execution
    mock_llm.count_tokens.return_value = ContextWindowUsage(
        total_tokens=100,
        system_tokens=0,
        tools_to_call_tokens=0,
        tools_tokens=0,
        user_tokens=0,
        assistant_tokens=0,
        other_tokens=0,
    )
    mock_llm.get_context_window_size.return_value = 128000
    mock_llm.get_maximum_output_token.return_value = 4096
    mock_llm.get_max_token_count_for_single_tool.return_value = 20000
    mock_llm.model = "gpt-4o"

    mock_llm_response = create_mock_llm_response(
        content="Command executed successfully. The dangerous pod has been deleted.",
        tool_calls=None,  # No more tools to call
    )
    mock_llm.completion.return_value = mock_llm_response

    # Mock tool executor
    mock_tool_executor.get_all_tools_openai_format.return_value = [
        {
            "type": "function",
            "function": {
                "name": "kubectl_delete",
                "description": "Delete Kubernetes resources",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                },
            },
        }
    ]

    # Create a proper toolset mock with status
    mock_toolset = MagicMock()
    mock_toolset.name = "kubectl"
    mock_toolset.status = MagicMock()
    mock_toolset.status.value = "enabled"
    mock_tool_executor.toolsets = [mock_toolset]

    # Mock _execute_tool_decisions to simulate approval and execution
    ai._execute_tool_decisions = MagicMock(
        side_effect=lambda messages, tool_decisions, request_context=None, trace_span=None: (
            messages
            + [
                {
                    "tool_call_id": "tool_call_123",
                    "role": "tool",
                    "name": "kubectl_delete",
                    "content": "pod 'dangerous-pod' deleted",
                }
            ],
            [],  # Empty list for StreamMessages
        )
    )

    mock_create_toolcalling_llm.return_value = ai

    # Request with approval decision
    approval_payload = {
        "ask": "Delete the dangerous pod",
        "conversation_history": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Delete the dangerous pod"},
            {
                "role": "assistant",
                "content": "I need to run a dangerous command. Let me check if this is allowed.",
                "tool_calls": [
                    {
                        "id": "tool_call_123",
                        "type": "function",
                        "function": {
                            "name": "kubectl_delete",
                            "arguments": json.dumps(
                                {"command": "kubectl delete pod dangerous-pod"}
                            ),
                        },
                    }
                ],
                "pending_approval": True,
            },
        ],
        "stream": True,
        "enable_tool_approval": True,
        "tool_decisions": [{"tool_call_id": "tool_call_123", "approved": True}],
    }

    response = client.post("/api/chat", json=approval_payload)
    assert response.status_code == 200

    # Parse streaming response
    events = []
    for line in response.text.split("\n"):
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
                events.append((event_type, data))
            except json.JSONDecodeError:
                pass

    # Verify execution completed
    event_types = [event[0] for event in events]
    assert StreamEvents.ANSWER_END.value in event_types

    # Find the answer end event
    answer_event = next(
        (event[1] for event in events if event[0] == StreamEvents.ANSWER_END.value),
        None,
    )
    assert answer_event is not None
    assert "Command executed successfully" in answer_event["analysis"]

    # Verify tool execution was called
    ai._execute_tool_decisions.assert_called_once()
    args, kwargs = ai._execute_tool_decisions.call_args
    tool_decisions = args[1]  # Second argument is tool_decisions
    assert len(tool_decisions) == 1
    assert tool_decisions[0].tool_call_id == "tool_call_123"
    assert tool_decisions[0].approved is True


@patch("holmes.core.supabase_dal.SupabaseDal._SupabaseDal__load_robusta_config")
@patch("holmes.config.Config.create_toolcalling_llm")
@patch("holmes.core.supabase_dal.SupabaseDal.get_global_instructions_for_account")
def test_streaming_chat_approval_workflow_reject_command(
    mock_get_global_instructions,
    mock_create_toolcalling_llm,
    mock_load_robusta_config,
    client,
):
    """Test that streaming chat handles rejected commands"""

    # Setup mocks
    mock_load_robusta_config.return_value = None
    mock_get_global_instructions.return_value = []

    # Create real ToolCallingLLM with mocked dependencies
    mock_llm = MagicMock(spec=LLM)
    mock_tool_executor = MagicMock(spec=ToolExecutor)

    # Create the actual ToolCallingLLM instance
    ai = ToolCallingLLM(
        tool_executor=mock_tool_executor,
        max_steps=5,
        llm=mock_llm,
        tool_results_dir=None,
    )

    # Mock LLM methods - Return final answer after tool rejection
    mock_llm.count_tokens.return_value = ContextWindowUsage(
        total_tokens=100,
        system_tokens=0,
        tools_to_call_tokens=0,
        tools_tokens=0,
        user_tokens=0,
        assistant_tokens=0,
        other_tokens=0,
    )
    mock_llm.get_context_window_size.return_value = 128000
    mock_llm.get_maximum_output_token.return_value = 4096
    mock_llm.get_max_token_count_for_single_tool.return_value = 20000
    mock_llm.model = "gpt-4o"

    mock_llm_response = create_mock_llm_response(
        content="I understand. I won't execute the dangerous command as you denied the request.",
        tool_calls=None,  # No more tools to call
    )
    mock_llm.completion.return_value = mock_llm_response

    # Mock tool executor
    mock_tool_executor.get_all_tools_openai_format.return_value = [
        {
            "type": "function",
            "function": {
                "name": "kubectl_delete",
                "description": "Delete Kubernetes resources",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                },
            },
        }
    ]

    # Create a proper toolset mock with status
    mock_toolset = MagicMock()
    mock_toolset.name = "kubectl"
    mock_toolset.status = MagicMock()
    mock_toolset.status.value = "enabled"
    mock_tool_executor.toolsets = [mock_toolset]

    # Mock _execute_tool_decisions to simulate rejection
    ai._execute_tool_decisions = MagicMock(
        side_effect=lambda messages, tool_decisions, request_context=None, trace_span=None: (
            messages
            + [
                {
                    "tool_call_id": "tool_call_123",
                    "role": "tool",
                    "name": "kubectl_delete",
                    "content": "Tool execution was denied by the user.",
                }
            ],
            [],  # Empty list for StreamMessages
        )
    )

    mock_create_toolcalling_llm.return_value = ai

    # Request with rejection
    rejection_payload = {
        "ask": "Delete the dangerous pod",
        "conversation_history": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Delete the dangerous pod"},
            {
                "role": "assistant",
                "content": "I need to run a dangerous command. Let me check if this is allowed.",
                "tool_calls": [
                    {
                        "id": "tool_call_123",
                        "type": "function",
                        "function": {
                            "name": "kubectl_delete",
                            "arguments": json.dumps(
                                {"command": "kubectl delete pod dangerous-pod"}
                            ),
                        },
                    }
                ],
                "pending_approval": True,
            },
        ],
        "stream": True,
        "enable_tool_approval": True,
        "tool_decisions": [{"tool_call_id": "tool_call_123", "approved": False}],
    }

    response = client.post("/api/chat", json=rejection_payload)
    assert response.status_code == 200

    # Parse streaming response to verify rejection was handled
    events = []
    for line in response.text.split("\n"):
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
                events.append((event_type, data))
            except json.JSONDecodeError:
                pass

    # Verify execution completed
    event_types = [event[0] for event in events]
    assert StreamEvents.ANSWER_END.value in event_types

    # Find the answer end event
    answer_event = next(
        (event[1] for event in events if event[0] == StreamEvents.ANSWER_END.value),
        None,
    )
    assert answer_event is not None
    assert "won't execute" in answer_event["analysis"]

    # Verify tool processing was called
    ai._execute_tool_decisions.assert_called_once()
    args, kwargs = ai._execute_tool_decisions.call_args
    tool_decisions = args[1]  # Second argument is tool_decisions
    assert len(tool_decisions) == 1
    assert tool_decisions[0].tool_call_id == "tool_call_123"
    assert tool_decisions[0].approved is False


@patch("holmes.core.supabase_dal.SupabaseDal._SupabaseDal__load_robusta_config")
@patch("holmes.config.Config.create_toolcalling_llm")
@patch("holmes.core.supabase_dal.SupabaseDal.get_global_instructions_for_account")
def test_chat_with_empty_ask_and_tool_decisions_does_not_append_empty_user_message(
    mock_get_global_instructions,
    mock_create_toolcalling_llm,
    mock_load_robusta_config,
    client,
):
    """Frontend resumes a tool-approval flow by sending ask='' + tool_decisions.

    The /api/chat endpoint must NOT append an empty user message to the
    conversation_history in that case — otherwise the LLM sees a content-less
    user turn and replies with something like "looks like your question is
    empty, how can I help?".
    """

    mock_load_robusta_config.return_value = None
    mock_get_global_instructions.return_value = []

    mock_llm = MagicMock(spec=LLM)
    mock_tool_executor = MagicMock(spec=ToolExecutor)

    ai = ToolCallingLLM(
        tool_executor=mock_tool_executor,
        max_steps=5,
        llm=mock_llm,
        tool_results_dir=None,
    )

    mock_llm.count_tokens.return_value = ContextWindowUsage(
        total_tokens=100,
        system_tokens=0,
        tools_to_call_tokens=0,
        tools_tokens=0,
        user_tokens=0,
        assistant_tokens=0,
        other_tokens=0,
    )
    mock_llm.get_context_window_size.return_value = 128000
    mock_llm.get_maximum_output_token.return_value = 4096
    mock_llm.get_max_token_count_for_single_tool.return_value = 20000
    mock_llm.model = "gpt-4o"

    mock_tool_executor.get_all_tools_openai_format.return_value = []
    mock_toolset = MagicMock()
    mock_toolset.name = "kubectl"
    mock_toolset.status = MagicMock()
    mock_toolset.status.value = "enabled"
    mock_tool_executor.toolsets = [mock_toolset]

    captured: Dict[str, Any] = {}

    def fake_call_stream(msgs, **kwargs):
        captured["msgs"] = list(msgs)
        captured["tool_decisions"] = kwargs.get("tool_decisions")
        return iter([])

    ai.call_stream = MagicMock(side_effect=fake_call_stream)
    ai.with_executor = MagicMock(return_value=ai)
    mock_create_toolcalling_llm.return_value = ai

    conversation_history: List[Dict[str, Any]] = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Delete the dangerous pod"},
        {
            "role": "assistant",
            "content": "I need to run a dangerous command. Let me check if this is allowed.",
            "tool_calls": [
                {
                    "id": "tool_call_123",
                    "type": "function",
                    "function": {
                        "name": "kubectl_delete",
                        "arguments": json.dumps(
                            {"command": "kubectl delete pod dangerous-pod"}
                        ),
                    },
                }
            ],
            "pending_approval": True,
        },
    ]

    resume_payload: Dict[str, Any] = {
        "ask": "",
        "conversation_history": conversation_history,
        "stream": True,
        "enable_tool_approval": True,
        "tool_decisions": [{"tool_call_id": "tool_call_123", "approved": True}],
    }

    response = client.post("/api/chat", json=resume_payload)
    assert response.status_code == 200
    # Drain the streaming body so the route's finally-blocks run.
    _ = response.text

    assert "msgs" in captured, "call_stream was not invoked"
    msgs = captured["msgs"]

    # The messages passed to the LLM must equal the conversation_history that
    # was sent in — no extra empty user turn appended at the end.
    assert msgs == conversation_history, (
        f"Expected msgs to equal conversation_history (resume_only path), "
        f"got: {msgs}"
    )

    assert not any(
        m.get("role") == "user" and not m.get("content")
        for m in msgs
    ), "An empty user message was appended to messages on resume_only path"


@patch("holmes.core.supabase_dal.SupabaseDal._SupabaseDal__load_robusta_config")
@patch("holmes.config.Config.create_toolcalling_llm")
@patch("holmes.core.supabase_dal.SupabaseDal.get_global_instructions_for_account")
def test_chat_tool_approval_setting_off(
    mock_get_global_instructions,
    mock_create_toolcalling_llm,
    mock_load_robusta_config,
    monkeypatch,
):
    monkeypatch.setattr("server.ENABLE_CHAT_API_TOOL_APPROVAL", False)
    mock_load_robusta_config.return_value = None
    mock_get_global_instructions.return_value = []

    captured: Dict[str, Any] = {}

    def fake_call_stream(msgs, **kwargs):
        captured.update(kwargs)
        return iter([])

    ai = MagicMock()
    ai.call_stream = MagicMock(side_effect=fake_call_stream)
    ai.with_executor = MagicMock(return_value=ai)
    mock_create_toolcalling_llm.return_value = ai

    payload: Dict[str, Any] = {
        "ask": "List the pods",
        "conversation_history": [
            {"role": "system", "content": "You are a helpful assistant."}
        ],
        "stream": True,
        "enable_tool_approval": True,
        "tool_decisions": [{"tool_call_id": "tool_call_123", "approved": True}],
        "user_id": "user-1",
    }

    with patch("holmes.config.Config.get_skill_catalog") as mock_get_skill_catalog:
        response = TestClient(app).post("/api/chat", json=payload)
        _ = response.text

    assert response.status_code == 200
    assert captured["enable_tool_approval"] is False
    assert captured["tool_decisions"] is None
    mock_get_skill_catalog.assert_called_once_with(user_id=None)
