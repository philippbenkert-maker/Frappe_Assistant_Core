# Continue a compacted MCP result

Large tool responses include `_mcp_continuation` with a user-bound `result_id` and an expiry time. List paths appear when they fit in the preview.

Start with the arguments in `_mcp_continuation.next.arguments`. For each subsequent call to `get_result_page`, keep the following values.

- Keep the original `result_id`.
- Copy the returned `path` and use `next_offset` as the new `offset`.
- Set `as_text` to `true` whenever the previous page returned `as_text: true`.
- Use a `limit` of 20 or less for most queries.

Automatic paging selects the largest reachable nonempty list. If no list is reachable, or its path leaves too little room to send later pages, paging starts with the whole result. To request the entire retained JSON directly, use `path: "$"` and `as_text: true`. This also covers object keys containing dots. An explicit dotted path selects a specific list, including an empty one.

A page can return fewer items than requested to stay within the result budget. If an individual row cannot fit, the result starts a text view of the entire selected list at offset zero. In that case discard any items already collected for that list. Join the `text` chunks in order, then parse the full JSON.

Continue while `has_more` is true. Results are temporary and belong to the user who created them.
