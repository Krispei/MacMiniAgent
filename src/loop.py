import inspect
import json
import time

from memory.working import WorkingMemory
from memory.semantic import SemanticMemory

from registry import ToolRegistry

from tools.calculator import calculate
from tools.semantic_memory_tools import MemoryTools
from tools.filesystem_tools import FilesystemTools

from filesystem.filesystem import FileSystem
from mail.accounts import AccountStore
from tools.mailbox_tools import MailboxTools

from logger import logger
from prompts import SYSTEM_PROMPT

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

        self.registry.register_native(func=filesystem_tools.list_files)
        self.registry.register_native(func=filesystem_tools.read_file)
        self.registry.register_native(func=filesystem_tools.create_file)
        self.registry.register_native(func=filesystem_tools.edit_file)
        
        self.email_accounts = AccountStore(database)
        mailbox_tools = MailboxTools(self.email_accounts)
        self.registry.register_native(func=mailbox_tools.search_mailbox)
        self.registry.register_native(func=mailbox_tools.read_mailbox)
        self.registry.register_native(func=mailbox_tools.send_mailbox)

        self.max_tool_limit = max_tool_limit

    async def register_mcp_tools(self):
        await self.registry.register_mcp_tools()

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
                {"role": "system", "content": SYSTEM_PROMPT},
                *self.workingMemory.get_context(),
                *self.workingMemory.current_task,
            ]

            start = time.perf_counter()
            response = await self.model.generate(
                messages=conversation,
                tools=self.registry.get_schema(),
            )
            elapsed = time.perf_counter() - start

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
                    result = await self.registry.execute(
                        name=name,
                        arguments=arguments
                    )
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
