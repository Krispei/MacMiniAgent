from logger import logger

def create_report(tool_call: str, success: bool, error: str | None, output: any = None) -> dict:

    report = {
        "success": success,
        "error": error,
        "output": output
    }

    if success:
        logger.info("Tool call %s SUCCESS: %s", tool_call, report)
    else:
        logger.info("Tool call %s FAILED: %s", tool_call, report)

    return report


def format_result(result) -> str:
    """Turns a tool's return value into the text the model reads.

    Plain text instead of str(dict): no {'success': True, 'error': None, ...} wrapper on
    every result, and no repr escaping of newlines and quotes in file contents. MCP results
    are reduced to their text content; their repr also carries meta, annotations and a
    second, structured copy of the same data.
    Failures always start with "Error: ", which compaction uses to spot them.
    """
    import json

    def dump(value) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))

    # Native tools: create_report dicts.
    if isinstance(result, dict) and {"success", "error", "output"} <= result.keys():
        if not result["success"]:
            return f"Error: {result['error'] or 'the tool failed without a message'}"
        out = result["output"]
        return "OK" if out is None else dump(out)

    # MCP tools: CallToolResult. The SDK spells its fields is_error / structured_content
    # (mcp 2.x) or isError / structuredContent (1.x); accept both.
    content = getattr(result, "content", None)
    is_error = getattr(result, "is_error", getattr(result, "isError", None))
    structured = getattr(result, "structured_content", getattr(result, "structuredContent", None))
    if isinstance(content, list) and is_error is not None:
        parts = []
        for item in content:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(text)
            else:  # images, resources: name the type instead of dumping bytes
                parts.append(f"[{getattr(item, 'type', 'content')} omitted]")
        text = "\n".join(parts).strip()
        if not text and structured is not None:
            text = dump(structured)
        text = text or "(no output)"
        return f"Error: {text}" if is_error else text

    return dump(result)
