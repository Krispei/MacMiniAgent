import inspect
import asyncio
from logger import logger

_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}


def _parse_docstring(doc: str) -> tuple[str, dict]:
    """Splits a Google-style docstring into (description, {arg: description})."""

    lines = inspect.cleandoc(doc or "").splitlines()
    description, arg_docs, section, current = [], {}, None, None

    for line in lines:
        stripped = line.strip()

        if stripped.endswith(":") and stripped[:-1] in ("Args", "Returns", "Restrictions", "Raises"):
            section, current = stripped[:-1], None
            continue

        if section is None:
            description.append(line)
        elif section == "Args":
            head, sep, rest = stripped.partition(":")
            name = head.split("(")[0].strip()
            if sep and name.isidentifier():
                current = name
                arg_docs[name] = rest.strip()
            elif current and stripped:
                arg_docs[current] += " " + stripped

    return "\n".join(description).strip(), arg_docs


def function_to_schema(func) -> dict:
    """Builds an OpenAI-style tool schema from a function's signature and docstring."""

    description, arg_docs = _parse_docstring(func.__doc__)
    properties, required = {}, []

    for name, param in inspect.signature(func).parameters.items():
        if name in ("self", "cls"):
            continue

        prop = {"type": _JSON_TYPES.get(param.annotation, "string")}
        if name in arg_docs:
            prop["description"] = arg_docs[name]
        properties[name] = prop

        if param.default is inspect.Parameter.empty:
            required.append(name)

    return {
        "type": "function",
        "function": {
            "name": func.__name__,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


class ToolRegistry:
    def __init__(self, mcp_manager=None):
        self.native_tools = {}
        self.native_schemas = {}
        self.mcp_manager = mcp_manager
        self.mcp_tool_names = set()
        self.mcp_schemas = []

    def register_native(self, func):
        """Registers native (non MCP) tools
        """
        if func.__name__ in self.native_tools:
            raise ValueError(f"Duplicate native tools: {func.__name__}")

        logger.info("Registered native tool: %s", func.__name__)
        
        self.native_tools[func.__name__] = func
        self.native_schemas[func.__name__] = function_to_schema(func)

    def get_schema(self):
        return [*self.native_schemas.values(), *self.mcp_schemas]

    async def register_mcp_tools(self, hidden_servers: frozenset = frozenset()):
        """ Registers MCP tools
        Tools of `hidden_servers` stay callable through the MCP manager (native wrapper
        tools use them) but are not offered to the model.
        TODO: add duplicate checking / collision with native tools
        """

        if self.mcp_manager is None:
            return

        self.mcp_schemas = [
            t for t in await self.mcp_manager.get_ollama_tools()
            if t["function"]["name"].split("__", 1)[0] not in hidden_servers
        ]

        mcp_tool_names = []

        for tool in self.mcp_schemas:
            mcp_tool_names.append(tool["function"]["name"])
            logger.info("Registered MCP tool: %s", tool["function"]["name"])
        
        self.mcp_tool_names = set(mcp_tool_names)

    async def execute(self, name, arguments):

        logger.info("Attempting to execute function: %s with arguments: %s", name, arguments)

        if name in self.native_tools:
            func = self.native_tools[name]

            if inspect.iscoroutinefunction(func):
                return await func(**arguments)

            return await asyncio.to_thread(
                func, **arguments
            ) 

        if name in self.mcp_tool_names:
            return await self.mcp_manager.call_tool(
                name, arguments
            )

        raise ValueError(f"Unknown tool: {name}")