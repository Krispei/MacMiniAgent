import time

from logger import logger
from openai import AsyncOpenAI
from typing import Literal


class Model:
    def __init__(
        self, 
        model_name: str,
        base_url: str,
        api_key: str,
        think: bool | None = None,
        provider: Literal["ollama", "omlx"] = "omlx",
        reasoning_effort: str | None = None,
    ):

        self.think = think
        self.provider = provider
        self.model_name = model_name
        self.reasoning_effort = reasoning_effort

        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
        )

    async def generate(self, messages: list[dict], tools=None):
        """Calls the OpenAI-compatible chat completions endpoint and returns the raw ChatCompletion."""

        kwargs = {}

        if tools:
            kwargs["tools"] = tools

        if self.think is not None:
            if self.provider == "ollama":
                kwargs["reasoning_effort"] = "medium" if self.think else "none"

            elif self.provider == "omlx":
                kwargs["extra_body"] = {
                    "chat_template_kwargs": {"enable_thinking": self.think}
                }

        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort

        return await self.client.chat.completions.create(
            model=self.model_name,
            messages=messages,
            **kwargs,
        )

    async def count_tokens(self, messages: list[dict], add_generation_prompt: bool = True, tools=None) -> int:
        """Asks the server to tokenize `messages` (and `tools`) with the model's chat template."""
        body = {
            "model": self.model_name,
            "messages": messages,
            "add_generation_prompt": add_generation_prompt,
        }
        if tools:
            body["tools"] = tools
        result = await self.client.post(
            "/tokenize",
            body=body,
            cast_to=object,
        )

        return result["count"]

    CONTEXT_WINDOW_TTL = 15.0  # seconds; omlx's admin settings can change it at any time

    async def context_window(self) -> int | None:
        """The model's maximum context length, as the server enforces it right now
        (omlx's max_model_len: the model's own setting, else the global default).
        Re-read every CONTEXT_WINDOW_TTL seconds so a change in omlx's admin settings
        shows up without restarting the agent. If the server can't be reached, the
        last known value is returned (None if there never was one)."""
        now = time.monotonic()
        if now - getattr(self, "_context_window_at", float("-inf")) >= self.CONTEXT_WINDOW_TTL:
            try:
                result = await self.client.post(
                    "/tokenize",
                    body={"model": self.model_name, "messages": [{"role": "user", "content": "."}]},
                    cast_to=object,
                )
                value = result.get("max_model_len")
                if value != getattr(self, "_context_window", value):
                    logger.info("Context window changed: %s -> %s", self._context_window, value)
                self._context_window, self._context_window_at = value, now
            except Exception:
                pass  # server down or no such endpoint: keep the last value, try again next time
        return getattr(self, "_context_window", None)

    @staticmethod
    def parse_message(response) -> tuple[str, str, list]:
        """Returns (content, thinking, tool_calls) from a ChatCompletion.

        Reasoning may arrive in `reasoning_content` / `reasoning` (when the server
        runs a reasoning parser) or inline as <think>...</think> in the content.
        """

        message = response.choices[0].message
        content = message.content or ""

        thinking = (
            getattr(message, "reasoning_content", None)
            or getattr(message, "reasoning", None)
            or ""
        )

        if "</think>" in content:
            inline, _, content = content.partition("</think>")
            thinking = thinking or inline.replace("<think>", "")
            content = content.lstrip()

        return content, thinking.strip(), list(message.tool_calls or [])

    async def close(self):
        await self.client.close()
