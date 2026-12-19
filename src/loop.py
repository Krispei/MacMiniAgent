import asyncio
import inspect
import json
import time

from memory.working import WorkingMemory
from memory.semantic import SemanticMemory

from registry import ToolRegistry

from tools.calculator import calculate
from tools.semantic_memory_tools import MemoryTools
from tools.filesystem_tools import FilesystemTools
from tools.tool_reporter import format_result
from tools.email_tools import EmailTools
from tools.shell_tools import ShellTools
from tools.calendar_tools import CalendarStore, CalendarTools

from filesystem.filesystem import FileSystem
from mail.accounts import AccountStore
from tools.mailbox_tools import MailboxTools

from logger import logger
from prompts import system_prompt

class Agent:
    def __init__(self, model, max_tool_limit, MCPManager, database):
        self.model=model
        self.database = database
        self.workingMemory = WorkingMemory(max_messages=50, model=model)
        self.semanticMemory = SemanticMemory(database=self.database)
        self.FileSystem = FileSystem(vault_path="/Users/wonupark/Desktop/vault")
        self.registry = ToolRegistry(mcp_manager=MCPManager)

        #Registering tools
        semantic_memory_tools = MemoryTools(SemanticMemory=self.semanticMemory)
        filesystem_tools = FilesystemTools(self.FileSystem)

        self.registry.register_native(func=semantic_memory_tools.save_memory)
        self.registry.register_native(func=semantic_memory_tools.remove_memory)
        self.registry.register_native(func=semantic_memory_tools.update_memory)
        self.registry.register_native(func=semantic_memory_tools.search_memory)

        for tool in (
            filesystem_tools.list_files,
            filesystem_tools.read_file,
            filesystem_tools.search_files,
            filesystem_tools.write_file,
            filesystem_tools.edit_file,
            filesystem_tools.create_directory,
            filesystem_tools.move_path,
            filesystem_tools.delete_path,
        ):
            self.registry.register_native(func=tool)

        # Shell commands, sandboxed to the same vault (macOS only: needs sandbox-exec).
        if ShellTools.available():
            self.registry.register_native(func=ShellTools(self.FileSystem).run_command)
        else:
            logger.warning("run_command not registered: sandbox-exec is not available")

        # Calendar, through the Mac's calendar store (macOS syncs it with Google and the rest).
        if CalendarStore.available():
            calendar_tools = CalendarTools(CalendarStore())
            for tool in (calendar_tools.list_events, calendar_tools.save_event, calendar_tools.delete_event):
                self.registry.register_native(func=tool)
        else:
            logger.warning("calendar tools not registered: needs macOS with swiftc")
        
        self.email_accounts = AccountStore(database)
        mailbox_tools = MailboxTools(self.email_accounts)
        self.registry.register_native(func=mailbox_tools.search_mailbox)
        self.registry.register_native(func=mailbox_tools.read_mailbox)
        self.registry.register_native(func=mailbox_tools.send_mailbox)

        self.max_tool_limit = max_tool_limit

        self.system_tokens = None  # counted once, on the first request
        self.tool_tokens = None    # {group: tokens}, counted with it
        self._static_tokens_failed = False

    async def register_mcp_tools(self):
        hidden = set()
        mcp = self.registry.mcp_manager
        if mcp is not None and "outlook" in mcp.clients:
            # Outlook's own schemas are far too large for the context window; the model
            # gets EmailTools' compact wrappers instead.
            email_tools = EmailTools(mcp)
            for tool in (email_tools.list_emails, email_tools.read_email,
                         email_tools.draft_email, email_tools.draft_reply):
                if tool.__name__ not in self.registry.native_tools:
                    self.registry.register_native(func=tool)
            hidden.add("outlook")
        await self.registry.register_mcp_tools(hidden_servers=frozenset(hidden))

    async def run(self, user_input: str, on_event=None) -> str:
        """Runs one task. `on_event`, if given, is called (sync or async) with a dict
        for each step: thinking, text, tool_call, tool_result. It only observes."""

        async def emit(event: dict):
            if on_event is not None:
                result = on_event(event)
                if inspect.isawaitable(result):
                    await result

        self.workingMemory.add_to_current_task({
            "role": "user",
            "content": user_input
        })

        logger.info("MESSAGE CONTEXT: %s", self.workingMemory.get_context())

        for _ in range(self.max_tool_limit):

            conversation = [
                {"role": "system", "content": system_prompt()},
                *self.workingMemory.get_context(),
                *self.workingMemory.current_task,
            ]

            await self.count_static_tokens()

            start = time.perf_counter()
            response = await self.model.generate(
                messages=conversation,
                tools=self.registry.get_schema(),
            )
            elapsed = time.perf_counter() - start

            u = response.usage
            if u is not None:
                await emit({
                    "type": "usage",
                    "prompt_tokens": u.prompt_tokens,
                    "completion_tokens": u.completion_tokens,
                    "system_tokens": self.system_tokens,
                    "tool_tokens": self.tool_tokens,
                })
            
            content, thinking, tool_calls = self.model.parse_message(response)

            self.log_response(response, content, thinking, elapsed)

            if thinking:
                await emit({"type": "thinking", "text": thinking})
            if content:
                await emit({"type": "text", "text": content})

            msg = {"role": "assistant", "content": content}

            if not tool_calls:
                self.workingMemory.add_to_current_task(msg)
                self.workingMemory.add_task_to_history()
                return content

            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in tool_calls
            ]
            self.workingMemory.add_to_current_task(msg)

            for tool_call in tool_calls:
                name = tool_call.function.name

                await emit({
                    "type": "tool_call",
                    "id": tool_call.id,
                    "name": name,
                    "arguments": tool_call.function.arguments,
                })

                try:
                    arguments = json.loads(tool_call.function.arguments or "{}")
                    result = format_result(await self.registry.execute(
                        name=name,
                        arguments=arguments
                    ))
                except Exception as e:
                    result = f"Tool error: {e}"

                await emit({
                    "type": "tool_result",
                    "id": tool_call.id,
                    "name": name,
                    "content": str(result),
                })

                self.workingMemory.add_to_current_task({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": str(result)
                })

        self.workingMemory.add_task_to_history()
        return "Tool iteration limit reached."

    async def count_static_tokens(self):
        """Counts, once on the first request, what never changes between requests: the
        system prompt and the tool schemas. Tools are grouped by MCP server (the part
        of the name before "__"; native tools are "native"). The chat template adds a
        fixed preamble whenever tools are present, so that is reported as "template"
        instead of being charged to whichever group happened to be measured first.
        A failure leaves both as None and is not retried."""
        if self.system_tokens is not None or self._static_tokens_failed:
            return
        try:
            count = self.model.count_tokens
            base_msgs = [{"role": "system", "content": system_prompt()}]
            self.system_tokens = await count(base_msgs, add_generation_prompt=False)

            tools = self.registry.get_schema()
            if tools:
                base = await count(base_msgs)
                total = await count(base_msgs, tools=tools) - base
                # A tool's own cost = what a second copy of it adds.
                each = await asyncio.gather(*[
                    count(base_msgs, tools=[t]) for t in tools
                ])
                twice = await asyncio.gather(*[
                    count(base_msgs, tools=[t, t]) for t in tools
                ])
                groups = {}
                for t, one, two in zip(tools, each, twice):
                    name = t["function"]["name"]
                    group = name.split("__")[0] if "__" in name else "native"
                    groups[group] = groups.get(group, 0) + (two - one)
                groups["template"] = max(total - sum(groups.values()), 0)
                self.tool_tokens = groups
        except Exception as e:
            self._static_tokens_failed = True
            logger.warning("Could not count system prompt / tool tokens: %s", e)

    def log_response(self, response, content: str, thinking: str, elapsed: float):

        logger.info("Thinking content:\n%s", thinking.replace("\\n", "\n"))
        logger.info("Output content:\n%s", content.replace("\\n", "\n"))
        logger.info("Model: %s", response.model)

        usage = response.usage

        if usage is None:
            logger.info("Total duration: %.2fs (no usage reported)", elapsed)
            return

        logger.info(
            "Input tokens: %d | Output tokens: %d | Total duration: %.2fs | %.2f output tok/sec (incl. prefill)",
            usage.prompt_tokens,
            usage.completion_tokens,
            elapsed,
            usage.completion_tokens / elapsed if elapsed > 0 else 0.0,
        )
