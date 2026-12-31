"""Exercise MCP routing with a real Werkzeug request and no Frappe site."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from werkzeug.wrappers import Request, Response

from frappe_assistant_core.mcp import token_optimizer

ROOT = Path(__file__).resolve().parents[1] / "frappe_assistant_core"
VERSION = "2025-06-18"


@pytest.fixture
def endpoint(monkeypatch):
    frappe = ModuleType("frappe")
    frappe._ = lambda text: text
    frappe.whitelist = lambda **options: lambda fn: fn
    frappe.session = SimpleNamespace(user="tester")
    frappe.local = SimpleNamespace()
    frappe.conf = {}
    frappe.logger = Mock()
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    discovery = SimpleNamespace(get_public_base_url=lambda: "https://example.invalid")
    registry = SimpleNamespace(get_tool_registry=Mock())
    monkeypatch.setitem(sys.modules, "frappe_assistant_core.api.oauth_discovery", discovery)
    monkeypatch.setitem(sys.modules, "frappe_assistant_core.core.tool_registry", registry)
    monkeypatch.setattr(
        token_optimizer, "get_optimization_config", lambda user: token_optimizer.MCPOptimizationConfig()
    )
    monkeypatch.setattr(token_optimizer, "update_audit_metrics", Mock())

    spec = importlib.util.spec_from_file_location("endpoint_under_test", ROOT / "api/fac_endpoint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._authenticate_mcp_request = Mock(return_value=frappe.session.user)
    module._check_assistant_enabled = Mock(return_value=True)
    tool = {
        "name": "echo",
        "description": "Return the supplied value",
        "inputSchema": {"type": "object"},
        "fn": lambda value: {"echo": value},
    }
    module._build_tool_registry = Mock(return_value={"echo": tool})
    return module


def send(endpoint, body, content_type="application/json", method="POST"):
    request = Request.from_values(
        method=method,
        data=body,
        content_type=content_type,
        headers={"MCP-Protocol-Version": VERSION, "X-Assistant-Tool-Profile": "example"},
    )
    request.get_json = Mock(wraps=request.get_json)
    endpoint.frappe.request = endpoint.frappe.local.request = request
    return endpoint.handle_mcp()


@pytest.mark.parametrize("content_type", ["application/json", "text/plain", None])
@pytest.mark.parametrize("method", ["tools/list", "tools/call"])
def test_tool_methods_use_the_request_profile(endpoint, method, content_type):
    params = {"name": "echo", "arguments": {"value": "Grüezi"}} if method == "tools/call" else {}
    body = json.dumps({"jsonrpc": "2.0", "id": 12, "method": method, "params": params})
    response = send(endpoint, body, content_type)
    assert response.status_code == 200
    assert response.headers["MCP-Protocol-Version"] == VERSION
    endpoint._authenticate_mcp_request.assert_called_once_with()
    endpoint._check_assistant_enabled.assert_called_once_with("tester")
    endpoint._build_tool_registry.assert_called_once_with(profile_name="example")
    message = response.get_json()
    assert message["id"] == 12
    if method == "tools/list":
        assert [tool["name"] for tool in message["result"]["tools"]] == ["echo"]
    else:
        assert message["result"]["isError"] is False
        assert json.loads(message["result"]["content"][0]["text"]) == {"echo": "Grüezi"}


@pytest.mark.parametrize("body, code", [("{", -32700), ("[1]", -32600), ('{"id":1,"method":[]}', -32600)])
def test_invalid_request_is_a_protocol_error_without_tool_discovery(endpoint, body, code):
    response = send(endpoint, body)
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == code
    endpoint._build_tool_registry.assert_not_called()


def test_ping_does_not_build_tools(endpoint):
    response = send(endpoint, '{"jsonrpc":"2.0","id":1,"method":"ping"}', "text/plain")
    assert response.get_json()["result"] == {}
    endpoint._build_tool_registry.assert_not_called()


@pytest.mark.parametrize("method, status", [("HEAD", 401), ("GET", 405)])
def test_non_post_methods_do_not_parse_or_build_tools(endpoint, method, status):
    response = send(endpoint, '{"method":"tools/list"}', method=method)
    assert response.status_code == status
    endpoint.frappe.request.get_json.assert_not_called()
    endpoint._build_tool_registry.assert_not_called()


def test_authentication_failure_precedes_body_parsing(endpoint):
    failure = Response(status=401)
    endpoint._authenticate_mcp_request.return_value = failure
    assert send(endpoint, '{"method":"tools/list"}', "text/plain") is failure
    endpoint.frappe.request.get_json.assert_not_called()
    endpoint._check_assistant_enabled.assert_not_called()
    endpoint._build_tool_registry.assert_not_called()


def test_disabled_assistant_precedes_body_parsing(endpoint):
    endpoint._check_assistant_enabled.return_value = False
    endpoint.frappe.PermissionError = PermissionError
    endpoint.frappe.throw = Mock(side_effect=PermissionError)
    with pytest.raises(PermissionError):
        send(endpoint, '{"method":"tools/list"}')
    endpoint._authenticate_mcp_request.assert_called_once_with()
    endpoint._check_assistant_enabled.assert_called_once_with("tester")
    endpoint.frappe.request.get_json.assert_not_called()
    endpoint._build_tool_registry.assert_not_called()


def test_malformed_json_does_not_echo_or_log_the_request_body(endpoint):
    response = send(endpoint, '{"private":"test-marker",')
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == -32700
    assert "test-marker" not in response.get_data(as_text=True)
    logged = endpoint.frappe.logger.return_value.error
    logged.assert_called_once()
    assert "test-marker" not in repr(logged.call_args)
