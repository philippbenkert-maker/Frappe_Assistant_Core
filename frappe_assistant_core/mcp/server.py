# Frappe Assistant Core - AI Assistant integration for Frappe Framework
# Copyright (C) 2025 Paul Clinton
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
Custom MCP Server Implementation

A streamlined MCP server that fixes serialization issues and provides
full control over the implementation. Based on the MCP specification
with Frappe-specific optimizations.

Key improvements over frappe-mcp:
- Proper JSON serialization with `default=str` (handles datetime, Decimal, etc.)
- No Pydantic dependency (simpler, faster)
- Full error tracebacks for debugging
- Optional Bearer token authentication
- Frappe-native integration
"""

import json
import traceback
from collections import OrderedDict
from typing import Any, Dict, Optional

from werkzeug.wrappers import Request, Response


class MCPServer:
    """
    Lightweight MCP server for Frappe.

    This class implements the Model Context Protocol (MCP) specification
    for tool calling with StreamableHTTP transport.

    Example:
        ```python
        from frappe_assistant_core.mcp.server import MCPServer
        from frappe_assistant_core.mcp.tool_adapter import register_base_tool
        from frappe_assistant_core.plugins.core.tools.list_documents import DocumentList

        mcp = MCPServer("my-server")

        @mcp.register()
        def handle_mcp():
            # Import and register BaseTool instances
            register_base_tool(mcp, DocumentList())
        ```

    Note:
        Tools are implemented as BaseTool subclasses and registered using
        the tool_adapter. The @mcp.tool decorator pattern is not supported.
    """

    def __init__(self, name: str = "frappe-assistant-core"):
        """
        Initialize MCP server.

        Args:
            name: Server name for identification
        """
        self.name = name
        self._tool_registry = OrderedDict()
        self._entry_fn = None

    def register(
        self,
        allow_guest: bool = False,
        xss_safe: bool = True,
        methods: list = None,
    ):
        """
        Decorator to register MCP endpoint with Frappe.

        This creates a whitelisted Frappe endpoint that handles MCP requests.

        Args:
            allow_guest: If True, allows unauthenticated access
            xss_safe: If True, response will not be sanitized for XSS
            methods: List of allowed HTTP methods (default: ["POST"])

        Example:
            ```python
            @mcp.register()
            def handle_mcp():
                # Import tool modules here
                pass
            ```
        """
        import frappe

        if methods is None:
            methods = ["POST"]

        whitelister = frappe.whitelist(
            allow_guest=allow_guest,
            xss_safe=xss_safe,
            methods=methods,
        )

        def decorator(fn):
            if self._entry_fn is not None:
                raise Exception("Only one MCP endpoint allowed per MCPServer instance")

            self._entry_fn = fn

            def wrapper() -> Response:
                # Run user's function to perform auth checks and build the
                # per-request tool registry. The registry is returned to keep it
                # off any shared/global state, so concurrent requests stay
                # isolated (see issue #197).
                result = fn()

                # If fn() returned a Response (e.g., 401 auth failure), use that.
                if isinstance(result, Response):
                    return result

                # Otherwise fn() returns the per-request tool registry (a dict),
                # or None to fall back to the shared registry.
                tool_registry = result if isinstance(result, dict) else None

                # Handle MCP request
                request = frappe.request
                response = Response()
                return self.handle(request, response, tool_registry=tool_registry)

            return whitelister(wrapper)

        return decorator

    def handle(self, request: Request, response: Response, tool_registry: Optional[Dict] = None) -> Response:
        """
        Handle MCP request - main entry point.

        Processes JSON-RPC 2.0 requests according to MCP specification.

        Args:
            request: Werkzeug Request object
            response: Werkzeug Response object
            tool_registry: Per-request tool registry (name -> tool_dict). When
                provided, all tool routing for this request reads from it instead
                of the shared ``self._tool_registry``. This is what keeps
                concurrent requests isolated: each request builds its own
                registry on the call stack rather than mutating a process-global
                one. Falls back to ``self._tool_registry`` when not supplied
                (e.g. tools registered directly via ``add_tool``).

        Returns:
            Populated Response object with MCP response
        """
        import frappe

        # Per-request registry isolates concurrent requests. Never mutate the
        # shared singleton during request handling.
        if tool_registry is None:
            tool_registry = self._tool_registry

        # Only POST allowed
        if request.method != "POST":
            response.status_code = 405
            return response

        # Parse JSON request
        try:
            data = request.get_json(force=True)
        except Exception as exc:
            frappe.logger().error(f"MCP Parse Error: {type(exc).__name__}")
            return self._error_response(response, None, -32700, "Parse error")

        if not isinstance(data, dict) or not isinstance(data.get("method"), str):
            return self._error_response(response, None, -32600, "Invalid Request")

        frappe.logger().debug(f"MCP Request: method={data.get('method')}, id={data.get('id')}")

        # Populate correlation ids on frappe.local so downstream audit logging
        # can tag every tool execution with the MCP session and client. See
        # _populate_correlation_ids for header/initialize param fallback order.
        self._populate_correlation_ids(request, data)

        # Check if notification (no response needed)
        if self._is_notification(data):
            response.status_code = 202  # Accepted
            # Echo MCP-Protocol-Version header if present (2025-06-18 spec)
            incoming_version = frappe.request.headers.get("mcp-protocol-version")
            if incoming_version:
                response.headers["mcp-protocol-version"] = incoming_version
            return response

        # Get request ID
        request_id = data.get("id")
        if request_id is None:
            return self._error_response(response, None, -32600, "Invalid Request: missing id")

        # Route method
        method = data.get("method")
        params = data.get("params", {})

        result = None

        try:
            if method == "initialize":
                result = self._handle_initialize(params)
            elif method == "tools/list":
                result = self._handle_tools_list(params, tool_registry)
            elif method == "tools/call":
                call_arguments = params.get("arguments", {})
                argument_keys = sorted(call_arguments) if isinstance(call_arguments, dict) else []
                frappe.logger().info(
                    f"MCP tools/call: tool={params.get('name')}, argument_keys={argument_keys}"
                )
                result = self._handle_tools_call(params, tool_registry)
            elif method == "resources/list":
                result = self._handle_resources_list(params, request_id)
            elif method == "resources/read":
                result = self._handle_resources_read(params, request_id)
            elif method == "resources/templates/list":
                result = {"resourceTemplates": []}
            elif method == "prompts/list":
                result = self._handle_prompts_list(params, request_id)
            elif method == "prompts/get":
                result = self._handle_prompts_get(params, request_id)
            elif method == "ping":
                result = {}
            else:
                frappe.logger().warning(f"MCP Unknown method: {method}")
                return self._error_response(response, request_id, -32601, f"Method not found: {method}")
        except Exception as e:
            # Log unexpected errors
            frappe.logger().error(
                f"MCP Handler Error for method '{method}': {str(e)}\n{traceback.format_exc()}"
            )
            return self._error_response(response, request_id, -32603, f"Internal error: {str(e)}")

        # Success response
        return self._success_response(response, request_id, result)

    def add_tool(self, tool_dict: Dict):
        """
        Programmatically add a tool.

        Used by tool_adapter to register BaseTool instances.

        Args:
            tool_dict: Dict with keys: name, description, inputSchema, fn, annotations
        """
        self._tool_registry[tool_dict["name"]] = tool_dict

    def _populate_correlation_ids(self, request: Request, data: Dict):
        """
        Set `frappe.local.assistant_session_id` and `assistant_client_id`.

        Resolution order for session id:
            1. `Mcp-Session-Id` request header (MCP streamable HTTP transport)
            2. `X-Assistant-Session-Id` request header (explicit override)
            3. A freshly-generated UUID4 (per-request fallback)

        Resolution order for client id:
            1. `X-Assistant-Client-Id` request header
            2. `clientInfo.name` from the `initialize` params when present
            3. `None`
        """
        import uuid

        import frappe

        session_id = (
            request.headers.get("Mcp-Session-Id")
            or request.headers.get("X-Assistant-Session-Id")
            or str(uuid.uuid4())
        )

        client_id = request.headers.get("X-Assistant-Client-Id")
        if not client_id:
            params = data.get("params") or {}
            client_info = params.get("clientInfo") or {}
            client_id = client_info.get("name")

        frappe.local.assistant_session_id = session_id
        frappe.local.assistant_client_id = client_id

    def _handle_initialize(self, params: Dict) -> Dict:
        """
        Handle initialize request.

        Declares server capabilities according to MCP 2025-06-18 spec.
        The server exposes tools, database-driven prompts, and deployable
        skill resources. Sampling remains client-side.
        """
        import frappe

        from frappe_assistant_core import __version__

        # Get protocol version from settings
        protocol_version = "2025-06-18"  # Default
        try:
            settings = frappe.get_single("Assistant Core Settings")
            protocol_version = settings.mcp_protocol_version or protocol_version
        except Exception:
            pass

        return {
            "protocolVersion": protocol_version,
            "capabilities": {
                # Tool profiles and installed KT apps can change at deploy or
                # migrate time. Advertising listChanged prevents clients from
                # treating a stale discovery snapshot as a permanent contract.
                "tools": {"listChanged": True},
                "prompts": {},  # We support prompts (database-driven templates)
                "resources": {"listChanged": True},  # Skills are deployable resources
            },
            "serverInfo": {"name": self.name, "version": __version__},
        }

    def _handle_tools_list(self, params: Dict, tool_registry: Optional[Dict] = None) -> Dict:
        """Handle tools/list request with optional token optimization."""
        import frappe

        from frappe_assistant_core.mcp.token_optimizer import (
            concise_description,
            get_optimization_config,
        )

        if tool_registry is None:
            tool_registry = self._tool_registry

        tools_list = []

        optimization_config = get_optimization_config(frappe.session.user)

        # Check skill_mode for token optimization
        skill_replace_map = {}
        try:
            settings = frappe.get_single("Assistant Core Settings")
            if getattr(settings, "skill_mode", "supplementary") == "replace":
                from frappe_assistant_core.api.handlers.resources import get_skill_manager

                skill_replace_map = get_skill_manager().get_tool_skill_map(user=frappe.session.user)
        except Exception:
            pass

        for tool in tool_registry.values():
            description = tool["description"]

            # In replace mode, minimize descriptions for tools with linked skills
            if skill_replace_map and tool["name"] in skill_replace_map:
                skill_info = skill_replace_map[tool["name"]]
                description = f"{tool['name']}: {skill_info['description']}. Detailed guidance: fac://skills/{skill_info['skill_id']}"

            if optimization_config.enabled and optimization_config.concise_descriptions:
                description = concise_description(description, optimization_config.max_description_chars)

            # An explicit hook profile is a stricter transport contract than
            # the site-wide optimizer. Apply it last because skill ``replace``
            # mode may have substituted a longer description above.
            profile_description_limit = tool.get("_max_description_chars")
            if profile_description_limit:
                description = concise_description(description, profile_description_limit)

            tool_spec = {
                "name": tool["name"],
                "description": description,
                "inputSchema": tool["inputSchema"],
            }

            # Add annotations if present
            if tool.get("annotations"):
                tool_spec["annotations"] = tool["annotations"]

            tools_list.append(tool_spec)

        return {"tools": tools_list}

    def _handle_tools_call(self, params: Dict, tool_registry: Optional[Dict] = None) -> Dict:
        """
        Handle tools/call request.

        This is the CRITICAL method that fixes the serialization issue.
        Uses json.dumps with default=str to handle datetime, Decimal, etc.
        """
        import frappe

        from frappe_assistant_core.mcp.token_optimizer import (
            compact_tool_result,
            get_optimization_config,
            update_audit_metrics,
        )

        if tool_registry is None:
            tool_registry = self._tool_registry

        tool_name = params.get("name")
        arguments = params.get("arguments", {})

        argument_keys = sorted(arguments) if isinstance(arguments, dict) else []
        frappe.logger().debug(f"MCP _handle_tools_call: tool={tool_name}, argument_keys={argument_keys}")

        # Check tool exists
        if tool_name not in tool_registry:
            error_msg = f"Tool '{tool_name}' is not available for the current user or tool profile."
            frappe.logger().error(f"MCP Tool Not Found: {error_msg}")
            return {
                "content": [{"type": "text", "text": error_msg}],
                "isError": True,
            }

        tool = tool_registry[tool_name]
        fn = tool["fn"]

        try:
            # Avoid attaching wire metrics to a previous call when a tool exits
            # before BaseTool can create its own audit row (for example, a
            # dependency check failure).
            frappe.local.last_assistant_audit_log_name = None

            # Execute tool
            frappe.logger().info(f"MCP Executing tool: {tool_name}")
            result = fn(**arguments)
            frappe.logger().info(
                f"MCP Tool {tool_name} executed successfully, result type: {type(result).__name__}"
            )

            is_error = False
            if tool.get("safeExecuteEnvelope") and isinstance(result, dict):
                if result.get("success") is True and "result" in result:
                    result = result["result"]
                elif result.get("success") is False:
                    is_error = True
                    inner = result.get("result")
                    result = (
                        inner
                        if isinstance(inner, dict)
                        else {
                            "success": False,
                            "error": result.get("error") or "Tool execution failed",
                            "error_type": result.get("error_type") or "ExecutionError",
                        }
                    )

            # Extract image content for vision API (e.g., screenshot tool).
            # Tools can include _image_content in their result to have the LLM
            # see the image directly via vision, rather than just getting metadata.
            image_content = None
            if isinstance(result, dict):
                image_content = result.pop("_image_content", None)

            # Enforce one central response budget for every current and future
            # tool. The complete value is retained briefly for continuation.
            optimization_config = get_optimization_config(frappe.session.user)
            result, metrics = compact_tool_result(result, frappe.session.user, optimization_config)

            # Serialize the text result (default=str handles datetime, Decimal, etc.)
            if isinstance(result, str):
                result_text = result
            else:
                json_kwargs = {"default": str, "ensure_ascii": False}
                if optimization_config.compact_json:
                    json_kwargs["separators"] = (",", ":")
                else:
                    json_kwargs["indent"] = 2
                result_text = json.dumps(result, **json_kwargs)

            metrics["transmitted_bytes"] = len(result_text.encode("utf-8"))
            update_audit_metrics(tool_name, arguments, metrics)

            # Build MCP content blocks
            content = [{"type": "text", "text": result_text}]

            # Add image block for vision API if tool provided one
            if image_content and isinstance(image_content, dict):
                mime_map = {
                    "jpeg": "image/jpeg",
                    "jpg": "image/jpeg",
                    "png": "image/png",
                    "gif": "image/gif",
                    "webp": "image/webp",
                }
                fmt = image_content.get("format", "jpeg")
                content.append(
                    {
                        "type": "image",
                        "mimeType": mime_map.get(fmt, f"image/{fmt}"),
                        "data": image_content["data"],
                    }
                )

            return {"content": content, "isError": is_error}

        except Exception as e:
            # Keep full tracebacks in server logs, never in the paid model
            # context where they are noisy and may expose implementation data.
            traceback_text = traceback.format_exc()
            error_text = f"Error executing {tool_name}: {str(e)}"
            frappe.logger().error(f"MCP Tool Execution Error: {error_text}\n{traceback_text}")

            return {"content": [{"type": "text", "text": error_text}], "isError": True}

    def _success_response(self, response: Response, request_id: Any, result: Dict) -> Response:
        """Create JSON-RPC success response."""
        import frappe

        response_data = {"jsonrpc": "2.0", "id": request_id, "result": result}

        # Use default=str here too for consistency
        response.data = json.dumps(response_data, default=str)
        response.mimetype = "application/json"
        response.status_code = 200

        # Echo MCP-Protocol-Version header if present (2025-06-18 spec)
        incoming_version = frappe.request.headers.get("mcp-protocol-version")
        if incoming_version:
            response.headers["mcp-protocol-version"] = incoming_version

        return response

    def _error_response(
        self, response: Response, request_id: Optional[Any], code: int, message: str
    ) -> Response:
        """Create JSON-RPC error response."""
        import frappe

        response_data = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

        response.data = json.dumps(response_data)
        response.mimetype = "application/json"
        response.status_code = 400

        # Echo MCP-Protocol-Version header if present (2025-06-18 spec)
        incoming_version = frappe.request.headers.get("mcp-protocol-version")
        if incoming_version:
            response.headers["mcp-protocol-version"] = incoming_version

        return response

    def _handle_prompts_list(self, params: Dict, request_id: Any) -> Dict:
        """
        Handle prompts/list request.

        Returns available prompt templates from the database.
        """
        from frappe_assistant_core.api.handlers.prompts import handle_prompts_list

        # The handler returns a full JSON-RPC response, extract just the result
        response = handle_prompts_list(request_id)
        if "result" in response:
            return response["result"]
        # If there's an error, return empty prompts list
        return {"prompts": []}

    def _handle_prompts_get(self, params: Dict, request_id: Any) -> Dict:
        """
        Handle prompts/get request.

        Returns a specific prompt template rendered with provided arguments.
        """
        from frappe_assistant_core.api.handlers.prompts import handle_prompts_get

        # The handler returns a full JSON-RPC response, extract just the result
        response = handle_prompts_get(params, request_id)
        if "result" in response:
            return response["result"]
        # If there's an error, re-raise it
        if "error" in response:
            raise Exception(response["error"].get("message", "Unknown prompt error"))
        return {}

    def _handle_resources_list(self, params: Dict, request_id: Any) -> Dict:
        """
        Handle resources/list request.

        Returns available skill documents as MCP resources.
        """
        from frappe_assistant_core.api.handlers.resources import handle_resources_list

        return handle_resources_list(request_id)

    def _handle_resources_read(self, params: Dict, request_id: Any) -> Dict:
        """
        Handle resources/read request.

        Returns the content of a specific skill resource by URI.
        """
        from frappe_assistant_core.api.handlers.resources import handle_resources_read

        return handle_resources_read(params, request_id)

    def _is_notification(self, data: Dict) -> bool:
        """Check if request is a notification (no response needed)."""
        method = data.get("method", "")
        return isinstance(method, str) and method.startswith("notifications/")
