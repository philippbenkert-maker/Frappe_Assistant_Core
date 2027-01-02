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
Document Listing Tool for Core Plugin.
Lists and searches Frappe documents with filtering capabilities.
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Dict, List

import frappe
from frappe import _

from frappe_assistant_core.core.base_tool import BaseTool

# Operators Frappe accepts as the first element of a list-style filter value.
# Anything else in that position means the list is a set of values, not [op, value].
FILTER_OPERATORS = {
    "=",
    "!=",
    ">",
    "<",
    ">=",
    "<=",
    "like",
    "not like",
    "in",
    "not in",
    "is",
    "between",
    "descendants of",
    "not descendants of",
    "ancestors of",
    "not ancestors of",
}


STANDARD_QUERY_FIELDS = {
    "name",
    "owner",
    "creation",
    "modified",
    "modified_by",
    "docstatus",
    "idx",
    "_assign",
    "_comments",
    "_liked_by",
    "_seen",
    "_user_tags",
}
SIMPLE_FIELDNAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NON_QUERYABLE_FIELD_TYPES = {
    "Section Break",
    "Column Break",
    "Tab Break",
    "HTML",
    "Button",
    "Heading",
    "Fold",
}


def _normalise_field_term(value: Any) -> str:
    """Return a stable comparison form for field names and translated labels."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(character for character in text if not unicodedata.combining(character))
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")


def _field_exists(meta: Any, fieldname: Any) -> bool:
    """Check simple query fields without rejecting Frappe's advanced expressions."""
    fieldname = str(fieldname or "").strip()
    if not fieldname:
        return False
    if fieldname in STANDARD_QUERY_FIELDS or fieldname == "*":
        return True
    if not SIMPLE_FIELDNAME.fullmatch(fieldname):
        # Aggregates, aliases and qualified expressions remain Frappe's responsibility.
        return True
    try:
        field = meta.get_field(fieldname)
        return bool(field) and str(getattr(field, "fieldtype", "") or "") not in NON_QUERYABLE_FIELD_TYPES
    except Exception:
        return False


def _filter_fieldnames(filters: Any) -> List[str]:
    if isinstance(filters, dict):
        return [str(fieldname) for fieldname in filters]
    if not isinstance(filters, (list, tuple)) or not filters:
        return []
    if isinstance(filters[0], str):
        return [str(filters[1] if len(filters) >= 4 else filters[0])]
    fieldnames = []
    for condition in filters:
        if not isinstance(condition, (list, tuple)) or not condition:
            continue
        fieldnames.append(str(condition[1] if len(condition) >= 4 else condition[0]))
    return fieldnames


def _order_fieldnames(order_by: Any) -> List[str]:
    if not isinstance(order_by, str) or order_by == "KEEP_DEFAULT_ORDERING":
        return []
    return [part.strip().split()[0] for part in order_by.split(",") if part.strip()]


def field_suggestions(meta: Any, unknown: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Rank exact field names so a caller can repair a malformed query immediately."""
    query = _normalise_field_term(unknown)
    candidates = []
    try:
        fields = list(meta.fields or [])
    except Exception:
        fields = []

    for field in fields:
        fieldname = str(getattr(field, "fieldname", "") or "").strip()
        fieldtype = str(getattr(field, "fieldtype", "") or "")
        if (
            not fieldname
            or not SIMPLE_FIELDNAME.fullmatch(fieldname)
            or fieldtype in NON_QUERYABLE_FIELD_TYPES
        ):
            continue
        label = str(getattr(field, "label", "") or "")
        field_score = SequenceMatcher(None, query, _normalise_field_term(fieldname)).ratio()
        label_score = SequenceMatcher(None, query, _normalise_field_term(label)).ratio()
        score = max(field_score, label_score)
        if query.endswith("_name") and fieldname == "title":
            score += 0.80
        if query == "customer" and fieldname in {"party_name", "customer_name"}:
            score += 0.35
        candidates.append(
            (
                score,
                {
                    "fieldname": fieldname,
                    "label": label or fieldname,
                    "fieldtype": fieldtype,
                },
            )
        )

    candidates.sort(key=lambda item: (-item[0], item[1]["fieldname"]))
    return [candidate for score, candidate in candidates[:limit] if score >= 0.50]


def validate_query_fields(doctype: str, filters: Any, fields: Any, order_by: Any) -> Dict[str, Any]:
    """Reject invented simple field names before Frappe reports them as permissions errors."""
    try:
        meta = frappe.get_meta(doctype)
    except Exception:
        return {}

    invalid_filters = sorted(
        {fieldname for fieldname in _filter_fieldnames(filters) if not _field_exists(meta, fieldname)}
    )
    invalid_fields = sorted(
        {str(fieldname) for fieldname in (fields or []) if not _field_exists(meta, fieldname)}
    )
    invalid_order_by = sorted(
        {fieldname for fieldname in _order_fieldnames(order_by) if not _field_exists(meta, fieldname)}
    )
    invalid = sorted(set(invalid_filters + invalid_fields + invalid_order_by))
    if not invalid:
        return {}

    suggestions = {fieldname: field_suggestions(meta, fieldname) for fieldname in invalid}
    locations = []
    if invalid_filters:
        locations.append("filters")
    if invalid_fields:
        locations.append("fields")
    if invalid_order_by:
        locations.append("order_by")
    return {
        "success": False,
        "doctype": doctype,
        "error_type": "invalid_query_fields",
        "error": (
            f"Unknown field name(s) in {', '.join(locations)}: {', '.join(invalid)}. "
            "Retry with exact fieldname values from field_suggestions, or call "
            "get_doctype_info when the intended field is unclear."
        ),
        "invalid_filters": invalid_filters,
        "invalid_fields": invalid_fields,
        "invalid_order_by": invalid_order_by,
        "field_suggestions": suggestions,
        "retryable": True,
    }


def is_submittable(doctype: str) -> bool:
    """Whether the DocType carries docstatus semantics (draft/submitted/cancelled)."""
    try:
        return bool(frappe.get_meta(doctype).is_submittable)
    except Exception:
        # Missing or virtual DocTypes are treated as non-submittable — the caller's
        # filters are then passed through untouched and Frappe reports the real error.
        return False


def filters_reference_docstatus(filters: Any) -> bool:
    """True when the caller already constrained docstatus, in any supported filter form."""
    return "docstatus" in _filter_fieldnames(filters)


def normalize_docstatus_filter(filters: Any) -> Any:
    """Accept a bare list of docstatus values, e.g. [0, 1], as an `in` filter.

    Frappe reads a list filter value as [operator, value], so an explicit
    {"docstatus": [0, 1]} would otherwise be parsed as the operator "0".
    """
    if not isinstance(filters, dict):
        return filters

    value = filters.get("docstatus")
    if not isinstance(value, (list, tuple)) or not value:
        return filters

    first = value[0]
    if isinstance(first, str) and first.lower() in FILTER_OPERATORS:
        return filters

    normalized = dict(filters)
    normalized["docstatus"] = ["in", list(value)]
    return normalized


def apply_default_docstatus(doctype: str, filters: Any) -> tuple:
    """Default submittable DocTypes to submitted documents only.

    Without this, cancelled (docstatus=2) and draft (docstatus=0) documents are
    returned alongside submitted ones with their monetary fields intact, and any
    consumer aggregating the result set gets a silently wrong total.

    Returns (filters, applied) where `applied` says whether the default was added.
    """
    if isinstance(filters, (list, tuple)) and filters and isinstance(filters[0], str):
        filters = [list(filters)]

    if not is_submittable(doctype):
        return filters, False

    if filters_reference_docstatus(filters):
        return normalize_docstatus_filter(filters), False

    if isinstance(filters, dict):
        defaulted = dict(filters)
        defaulted["docstatus"] = 1
        return defaulted, True

    if isinstance(filters, (list, tuple)):
        return [*filters, ["docstatus", "=", 1]], True

    return {"docstatus": 1}, True


# Ranked candidates offered per unmatched Link filter value.
MAX_LINK_SUGGESTIONS = 5


def equality_filter_pairs(filters: Any) -> List[tuple]:
    """(fieldname, value) pairs for filters compared to a single value by equality.

    Only these can be checked for existence — an operator like `like` or `in`
    already expresses that the caller does not know the exact value.
    """
    pairs = []

    if isinstance(filters, dict):
        for fieldname, value in filters.items():
            if isinstance(value, str):
                pairs.append((fieldname, value))
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                operator, operand = value
                if isinstance(operator, str) and operator == "=" and isinstance(operand, str):
                    pairs.append((fieldname, operand))
        return pairs

    if isinstance(filters, (list, tuple)):
        conditions = [filters] if filters and isinstance(filters[0], str) else filters
        for condition in conditions:
            if not isinstance(condition, (list, tuple)) or len(condition) < 3:
                continue
            # ["doctype", "fieldname", op, value] or ["fieldname", op, value]
            fieldname, operator, value = condition[1:4] if len(condition) >= 4 else condition[0:3]
            if operator == "=" and isinstance(value, str):
                pairs.append((fieldname, value))

    return pairs


def link_filter_targets(doctype: str, filters: Any) -> Dict[str, tuple]:
    """Map fieldname -> (target DocType, value) for Link fields filtered by equality."""
    pairs = equality_filter_pairs(filters)
    if not pairs:
        return {}

    try:
        meta = frappe.get_meta(doctype)
    except Exception:
        return {}

    targets = {}
    for fieldname, value in pairs:
        if not value:
            continue
        field = meta.get_field(fieldname)
        if not field or field.fieldtype != "Link" or not field.options:
            continue
        targets[fieldname] = (field.options, value)

    return targets


def link_suggestions(target_doctype: str, value: str) -> List[str]:
    """Ranked candidate names for an unmatched Link value, via search_link resolution.

    Falls back to the first word of a multi-word value, since search_link matches
    on substrings and a typo late in the value would otherwise return nothing.
    """
    from .search_tools import SearchTools

    queries = [value]
    words = value.split()
    if words and words[0] != value:
        queries.append(words[0])

    for query in queries:
        response = SearchTools.search_link(doctype=target_doctype, query=query)
        if not response.get("success"):
            return []

        suggestions = [
            candidate.get("value") for candidate in response.get("results") or [] if candidate.get("value")
        ]
        if suggestions:
            return suggestions[:MAX_LINK_SUGGESTIONS]

    return []


def resolve_unmatched_link_filters(doctype: str, filters: Any) -> Dict[str, Dict[str, Any]]:
    """Explain a zero-row result caused by Link filter values that match no record.

    "No records" and "that entity does not exist" are indistinguishable to a
    consumer otherwise, so an approximate name passed straight into a filter reads
    as a legitimate business answer. Only called when the result set is empty.
    """
    unresolved = {}

    for fieldname, (target_doctype, value) in link_filter_targets(doctype, filters).items():
        try:
            if not frappe.db.exists("DocType", target_doctype):
                continue

            # Without read access on the target, neither existence nor candidates
            # are ours to report.
            if not frappe.has_permission(target_doctype, "read"):
                continue

            # The value resolves — zero rows is a real answer, not a bad filter.
            if frappe.db.exists(target_doctype, value):
                continue

            unresolved[fieldname] = {
                "value": value,
                "matched": False,
                "target_doctype": target_doctype,
                "suggestions": link_suggestions(target_doctype, value),
            }
        except Exception as e:
            # Diagnostics must never turn a successful query into a failure.
            frappe.log_error(
                title=_("Link Filter Resolution Error"),
                message=f"Error resolving {doctype}.{fieldname}: {str(e)}",
            )

    return unresolved


class DocumentList(BaseTool):
    """
    Tool for listing and searching Frappe documents.

    Provides capabilities for:
    - Searching documents with filters
    - Pagination support
    - Field selection
    - Permission checking
    """

    def __init__(self):
        super().__init__()
        self.name = "list_documents"
        self.description = "Search and list Frappe documents with optional filtering. Use this when users want to find records, get lists of documents, or search for data. This is the primary tool for data exploration and discovery. For submittable DocTypes (invoices, orders, entries) only submitted documents are returned unless you pass docstatus explicitly. If a query returns nothing because a Link filter value matches no record, the response carries unresolved_filters with ranked suggestions — check it before reporting that no data exists."
        self.requires_permission = None  # Permission checked dynamically per DocType

        self.inputSchema = {
            "type": "object",
            "properties": {
                "doctype": {
                    "type": "string",
                    "description": "The Frappe DocType to search (e.g., 'Customer', 'Sales Invoice', 'Item', 'User'). Must match exact DocType name.",
                },
                "filters": {
                    "anyOf": [{"type": "object"}, {"type": "array"}],
                    "default": {},
                    "description": "AND filters using exact field names. Pass a mapping such as {'status': 'Active'}, a condition [field, operator, value], or a list of conditions. Conditions may include a DocType as the first item. Invalid field names return field_suggestions. For submittable DocTypes, docstatus=1 is the default unless explicitly filtered.",
                },
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact DocType field names to retrieve. Examples: ['name', 'customer_name', 'email'], ['name', 'item_name', 'item_code']. Invalid names return field_suggestions. Leave empty to get standard fields.",
                },
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "maximum": 1000,
                    "description": "Maximum records requested. The site MCP row limit is enforced server-side.",
                },
                "order_by": {
                    "type": "string",
                    "description": "Order results by exact DocType field name. Examples: 'creation desc', 'name asc', 'modified desc'. Invalid names return field_suggestions. Leave empty to use Frappe default ordering.",
                },
            },
            "required": ["doctype"],
        }

    def validate_arguments(self, arguments: Dict[str, Any]) -> None:
        super().validate_arguments(arguments)
        filters = arguments.get("filters", {})
        if isinstance(filters, dict):
            return
        if isinstance(filters, list):
            conditions = [filters] if filters and isinstance(filters[0], str) else filters
            if all(
                isinstance(condition, list)
                and len(condition) in (3, 4)
                and all(isinstance(part, str) for part in condition[:-1])
                for condition in conditions
            ):
                return
        frappe.throw(
            _("Filters must be a mapping or a list of Frappe AND conditions."), frappe.ValidationError
        )

    def execute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """List documents with filters"""
        doctype = arguments.get("doctype")
        filters = arguments.get("filters", {})
        fields = arguments.get("fields", ["name", "creation", "modified"])
        from frappe_assistant_core.mcp.token_optimizer import get_optimization_config

        configured_limit = get_optimization_config(frappe.session.user).max_list_rows
        try:
            limit = max(1, min(int(arguments.get("limit", 20)), configured_limit))
        except (TypeError, ValueError):
            limit = min(20, configured_limit)
        # Use Frappe's sentinel so it applies its own intelligent default ordering.
        # Also guard against empty string from API clients.
        order_by = arguments.get("order_by") or "KEEP_DEFAULT_ORDERING"

        # Get current user context

        current_user = frappe.session.user

        # Import security validation
        from frappe_assistant_core.core.security_config import (
            filter_sensitive_fields,
            validate_document_access,
        )

        # Validate document access with comprehensive permission checking
        validation_result = validate_document_access(
            user=frappe.session.user,
            doctype=doctype,
            name=None,  # No specific document for list operation
            perm_type="read",
        )

        if not validation_result["success"]:
            return validation_result

        user_role = validation_result["role"]

        query_validation = validate_query_fields(doctype, filters, fields, order_by)
        if query_validation:
            return query_validation

        # Submittable DocTypes default to submitted documents only, so cancelled and
        # draft records never reach a consumer that is summing monetary fields.
        filters, docstatus_defaulted = apply_default_docstatus(doctype, filters)

        try:
            # Keep the caller's conditions and intersect them with their own User record.
            if doctype == "User" and user_role in ["Assistant User", "Default"]:
                if isinstance(filters, dict) and "name" in filters:
                    filters = [
                        [field, value[0], value[1]]
                        if isinstance(value, (list, tuple))
                        else [field, "=", value]
                        for field, value in filters.items()
                    ]
                if isinstance(filters, (list, tuple)) and filters:
                    filters = [*filters, ["name", "=", current_user]]
                else:
                    filters = {**(filters or {}), "name": current_user}

            # Filter sensitive fields from requested fields for Assistant Users
            from frappe_assistant_core.core.security_config import ADMIN_ONLY_FIELDS, SENSITIVE_FIELDS

            if user_role == "Assistant User":
                # Get restricted fields
                restricted_fields = set()
                restricted_fields.update(SENSITIVE_FIELDS.get("all_doctypes", []))
                restricted_fields.update(SENSITIVE_FIELDS.get(doctype, []))
                restricted_fields.update(ADMIN_ONLY_FIELDS.get("all_doctypes", []))

                doctype_admin_fields = ADMIN_ONLY_FIELDS.get(doctype, [])
                if doctype_admin_fields != "*":
                    restricted_fields.update(doctype_admin_fields)

                # Filter out restricted fields from requested fields
                filtered_fields = [field for field in fields if field not in restricted_fields]
                if not filtered_fields:
                    filtered_fields = ["name"]  # Always allow name field
                fields = filtered_fields

            # Get documents with Frappe's permission-aware list API.
            documents = frappe.get_list(
                doctype,
                filters=filters,
                fields=fields,
                limit=limit,
                order_by=order_by,
                ignore_permissions=False,  # Ensure permission checking
            )

            # Filter sensitive fields from document data
            filtered_documents = []
            for doc in documents:
                filtered_doc = filter_sensitive_fields(doc, doctype, user_role)
                filtered_documents.append(filtered_doc)

            # v16 rejects SQL function strings; v15 uses the legacy query
            # engine. Both queries retain exactly the row query's scope and
            # permissions. A failed count is unknown, never a zero-row result.
            total_count = None
            try:
                major_version = int(str(frappe.__version__).split(".", 1)[0])
                count_field = (
                    {"COUNT": "name", "as": "count"} if major_version >= 16 else "count(name) as count"
                )
                count_result = frappe.get_list(
                    doctype,
                    filters=filters,
                    fields=[count_field],
                    limit=1,
                    ignore_permissions=False,
                )
                value = count_result[0].get("count") if count_result else None
                # Reject missing/malformed counts and a count that contradicts
                # the rows just returned (including concurrent deletions).
                if type(value) is int and value >= len(filtered_documents):
                    total_count = value
            except Exception:
                pass

            message = f"Found {len(filtered_documents)} {doctype} records"
            if docstatus_defaulted:
                message += (
                    " (submitted only — docstatus=1 applied by default; "
                    "pass docstatus explicitly to include drafts or cancelled documents)"
                )
            if total_count is None:
                message += "; total count unavailable — do not treat this result as a complete list"

            result = {
                "success": True,
                "doctype": doctype,
                "data": filtered_documents,
                "count": len(filtered_documents),
                "total_count": total_count,
                "count_status": "verified" if total_count is not None else "unavailable",
                "has_more": total_count > len(filtered_documents) if total_count is not None else None,
                "filters_applied": filters,
                "message": message,
            }

            # A zero-row result may mean the filter value itself never existed.
            # Additive metadata only — the query still succeeded.
            if not filtered_documents:
                unresolved_filters = resolve_unmatched_link_filters(doctype, filters)
                if unresolved_filters:
                    result["unresolved_filters"] = unresolved_filters
                    result["message"] += (
                        f" — but these filter values match no record: "
                        f"{', '.join(sorted(unresolved_filters))}. This is an unresolved filter, "
                        "not an empty result. See unresolved_filters for candidates."
                    )

            # Log successful access
            return result

        except Exception as e:
            frappe.log_error(title=_("Document List Error"), message=f"Error listing {doctype}: {str(e)}")

            return {"success": False, "error": str(e), "doctype": doctype}


# Make sure class name matches file name for discovery
document_list = DocumentList
