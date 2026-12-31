"""Exercise the MCP list and continuation against disposable Frappe data."""

import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import frappe
from werkzeug.wrappers import Request

from frappe_assistant_core.core.security_config import get_user_primary_role
from frappe_assistant_core.mcp.server import MCPServer
from frappe_assistant_core.mcp.token_optimizer import MCPOptimizationConfig, _cache_key
from frappe_assistant_core.mcp.tool_adapter import register_base_tool
from frappe_assistant_core.plugins.core.tools.get_result_page import GetResultPage
from frappe_assistant_core.plugins.core.tools.list_documents import DocumentList


class TestMCPScopedListNative(unittest.TestCase):
    def setUp(self):
        if frappe.local.site != "test_site" or not frappe.flags.in_test:
            message = "Requires the disposable Frappe CI test site"
            if os.environ.get("FAC_REQUIRE_NATIVE_SCOPE_TEST") == "1":
                self.fail(message)
            self.skipTest(message)
        self.original_user = frappe.session.user
        if hasattr(frappe, "in_test"):
            self.enterContext(patch.object(frappe, "in_test", True))
        self.marker = uuid4().hex[:12]
        self.savepoint = f"fac_mcp_scope_{self.marker}"
        self.results = []
        frappe.set_user("Administrator")
        frappe.db.savepoint(self.savepoint)
        self.addCleanup(self.cleanup_fixture)
        self.server = MCPServer("fac-disposable")
        for tool in (DocumentList(), GetResultPage()):
            register_base_tool(self.server, tool)
        self.config = MCPOptimizationConfig(
            compact_json=False,
            max_result_chars=2000,
            max_result_items=2,
            max_list_rows=20,
        )

    def cleanup_fixture(self):
        frappe.set_user("Administrator")
        try:
            for result_id in self.results:
                frappe.cache.delete_value(_cache_key(result_id))
        finally:
            try:
                frappe.db.rollback(save_point=self.savepoint)
            finally:
                frappe.set_user(self.original_user)

    def create_user(self, label):
        return (
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": f"fac-{label}-{self.marker}@example.invalid",
                    "first_name": f"FAC synthetic {label}",
                    "user_type": "System User",
                    "enabled": 1,
                    "assistant_enabled": 1,
                    "send_welcome_email": 0,
                    "roles": [{"role": "Assistant User"}],
                }
            )
            .insert(ignore_permissions=True)
            .name
        )

    def create_todo(self, user, label, status="Open"):
        return (
            frappe.get_doc(
                {
                    "doctype": "ToDo",
                    "allocated_to": user,
                    "assigned_by": "Administrator",
                    "status": status,
                    "description": f"{label}-{self.marker} " + "Wärmepumpe " * 85,
                }
            )
            .insert(ignore_permissions=True)
            .name
        )

    def call(self, name, arguments, *, is_error=False):
        with patch(
            "frappe_assistant_core.mcp.token_optimizer.get_optimization_config",
            return_value=self.config,
        ):
            reply = self.server._handle_tools_call({"name": name, "arguments": arguments})
        text = reply["content"][0]["text"]
        self.assertLessEqual(len(text), self.config.max_result_chars)
        payload = json.loads(text)
        continuation = payload.get("_mcp_continuation", {})
        if continuation.get("result_id"):
            self.results.append(continuation["result_id"])
        self.assertEqual(reply["isError"], is_error)
        return payload

    def test_profile_and_visible_rows_are_independent_of_json_content_type(self):
        from frappe_assistant_core.api import fac_endpoint

        reader = self.create_user("endpoint")
        other = self.create_user("other")
        visible = self.create_todo(reader, "visible")
        foreign = self.create_todo(other, "foreign")
        frappe.set_user(reader)
        self.assertTrue(fac_endpoint._check_assistant_enabled(reader))

        # Supply the authenticated identity and a synthetic hook profile. The
        # endpoint must still select tools per request and run the real query.
        self.enterContext(patch.object(fac_endpoint, "_authenticate_mcp_request", return_value=reader))
        registry = self.enterContext(
            patch("frappe_assistant_core.core.tool_registry.get_tool_registry")
        ).return_value
        registry.get_tool_profile.side_effect = {"scoped": {"tools": ["list_documents"]}}.get
        tools = {"list_documents": DocumentList(), "get_result_page": GetResultPage()}
        registry.get_available_tool_instances.side_effect = lambda user, tool_names: {
            name: tools[name] for name in tool_names
        }
        self.enterContext(
            patch(
                "frappe_assistant_core.mcp.token_optimizer.get_optimization_config", return_value=self.config
            )
        )
        for field in (
            "request",
            "assistant_session_id",
            "assistant_client_id",
            "last_assistant_audit_log_name",
        ):
            self.enterContext(patch.object(frappe.local, field, None, create=True))

        def post(method, content_type, profile="scoped", params=None):
            payload = {"jsonrpc": "2.0", "id": 42, "method": method, "params": params or {}}
            frappe.local.request = Request.from_values(
                method="POST",
                data=json.dumps(payload),
                content_type=content_type,
                headers={"X-Assistant-Tool-Profile": profile},
            )
            response = fac_endpoint.handle_mcp()
            self.assertEqual(response.status_code, 200)
            message = response.get_json()
            self.assertEqual(message["id"], 42)
            return message["result"]

        for content_type in ("application/json", "text/plain", None):
            with self.subTest(content_type=content_type):
                listed = post("tools/list", content_type)
                self.assertCountEqual([item["name"] for item in listed["tools"]], tools)
                registry.get_available_tool_instances.assert_called_with(
                    user=reader, tool_names=["list_documents", "get_result_page"]
                )
                arguments = {
                    "doctype": "ToDo",
                    "fields": ["name"],
                    "filters": {"name": ["in", [visible, foreign]]},
                }
                call = {"name": "list_documents", "arguments": arguments}
                reply = post("tools/call", content_type, params=call)
                self.assertFalse(reply["isError"])
                result = json.loads(reply["content"][0]["text"])
                self.assertEqual(result["data"], [{"name": visible}])
                self.assertEqual(result["total_count"], 1)
                self.assertEqual(post("tools/list", content_type, "unknown")["tools"], [])
                self.assertTrue(post("tools/call", content_type, "unknown", call)["isError"])

    def test_assistant_role_filters_and_continuation_respect_native_permissions(self):
        reader = self.create_user("reader")
        other = self.create_user("other")
        allowed = sorted(self.create_todo(reader, f"visible-{index}") for index in range(4))
        closed = self.create_todo(reader, "closed", status="Closed")
        foreign = self.create_todo(other, "foreign")
        arguments = {
            "doctype": "ToDo",
            "fields": ["name", "description"],
            "filters": {"name": ["in", [*allowed, closed, foreign]], "status": "Open"},
            "order_by": "name asc",
            "limit": 10,
        }

        frappe.set_user(reader)
        self.assertEqual(get_user_primary_role(reader), "Assistant User")
        rejected = self.call(
            "list_documents", {**arguments, "filters": {"wrong_status_field": "Open"}}, is_error=True
        )
        self.assertEqual(rejected["error_type"], "invalid_query_fields")
        result = self.call("list_documents", arguments)
        self.assertEqual((result["count"], result["total_count"]), (4, 4))
        self.assertEqual((result["count_status"], result["has_more"]), ("verified", False))
        self.assertEqual(result["data"][0]["name"], allowed[0])
        result_id = result["_mcp_continuation"]["result_id"]

        limited = self.call("list_documents", {**arguments, "fields": ["name"], "limit": 1})
        self.assertEqual(limited["data"], [{"name": allowed[0]}])
        self.assertEqual((limited["count"], limited["total_count"], limited["has_more"]), (1, 4, True))

        for offset, name in enumerate(allowed):
            page = self.call(
                "get_result_page", {"result_id": result_id, "path": "data", "offset": offset, "limit": 1}
            )
            self.assertEqual([record["name"] for record in page["items"]], [name])
            self.assertEqual(page["total_items"], 4)

        frappe.set_user(other)
        self.assertEqual(get_user_primary_role(other), "Assistant User")
        rejection = self.call("get_result_page", {"result_id": result_id, "path": "data"}, is_error=True)
        self.assertNotIn("items", rejection)
        own_result = self.call("list_documents", {**arguments, "fields": ["name"]})
        self.assertEqual(own_result["data"], [{"name": foreign}])
        self.assertEqual(own_result["total_count"], 1)
        self.assertEqual(own_result["count_status"], "verified")
        inaccessible = self.call(
            "list_documents",
            {**arguments, "fields": ["name"], "filters": {"name": ["in", allowed]}},
        )
        self.assertEqual(inaccessible["data"], [])
        self.assertEqual((inaccessible["total_count"], inaccessible["count_status"]), (0, "verified"))
