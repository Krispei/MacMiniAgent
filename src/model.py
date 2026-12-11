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

        # An explicit reasoning_effort overrides the one derived from `think`.
        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort

        return await self.client.chat.completions.create(
            model=self.model_name,
            messages=messages,
            **kwargs,
        )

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
