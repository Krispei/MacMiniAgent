from prompts import COMPACTOR_PROMPT
from logger import logger
import ast
import json
import time

class WorkingMemory:
    def __init__(self, max_messages: int=20, model=None):
        '''Initializes working memory manager'''

        self.history = []
        self.current_task = []
        self.max_messages=max_messages
        self.model = model

    def add_to_history(self, message):
        '''Adds message to history, adding proper metadata. add_to_history 
        assumes that message is uncompacted, and is not a task chain'''

        self.history.append({
            "message": message,
            "compacted": False,
            "task": False
        })

        self.history = self.history[-self.max_messages:]
    
    def add_to_current_task(self, message):
        self.current_task.append(message)

    def add_task_to_history(self):
        '''Adds current task to history with proper metadata. Assumes that the task has not been compacted'''
        self.history.append({
            "message": self.current_task,
            "compacted": False,
            "task": True
        })

        self.reset_current_task()

    def reset_current_task(self):
        """Resets current task to an empty array. Use only after the task has been added to history"""

        self.current_task = []

    def get_context(self):
        """Unpacks history, strips metadata"""

        out = []

        for item in self.history:
            if item["task"]:
                for message in item['message']:
                    out.append(message)
            else:
                out.append(item['message'])

        return out

    def clear_history(self):
        self.history.clear()

    @staticmethod
    def is_compactable(item) -> bool:
        """A finished task chain that used tools and hasn't been compacted yet.
        Plain question/answer tasks are skipped: a summary would be longer than them."""
        return (
            item["task"]
            and not item["compacted"]
            and any(m.get("role") == "tool" or m.get("tool_calls") for m in item["message"])
        )

    def compactable_count(self) -> int:
        return sum(1 for item in self.history if self.is_compactable(item))

    async def compact(self) -> dict:
        """
        Compacts all uncompacted task chains that used tools.

        A task that ended with a final answer needs no model call: it becomes its
        user message plus one assistant message holding a one-line-per-call tool
        log and the final answer, verbatim. The answer is what the user saw and
        already sums up the work, and nothing in it can be invented.

        A task with no final answer (it hit the tool limit) is summarized by the
        model from a plain transcript, using the short COMPACTOR_PROMPT format.

        Returns {"compacted": n, "skipped": n, "elapsed": seconds, "calls": [...]},
        where each call has the summary request's prompt/completion tokens and time.
        """

        start = time.perf_counter()
        compacted = skipped = 0
        calls = []  # one entry per summary request: tokens and time

        for i in range(len(self.history)):
            item = self.history[i]

            if not self.is_compactable(item):
                continue

            messages = item["message"]
            final = final_answer(messages)

            if final is not None:
                summary = f"{COMPACTED_HEADER}\n{tool_log(messages)}\n\n{final}"
            else:
                summary = await self._summarize(i, calls)
                # Never replace a task with nothing: keep it as is and move on.
                if not summary.strip():
                    logger.warning("Compactor returned an empty summary; task %d kept as is", i)
                    skipped += 1
                    continue

            item["message"] = [messages[0], {"role": "assistant", "content": summary}]
            item["compacted"] = True
            compacted += 1

        elapsed = time.perf_counter() - start
        logger.info("Compacted %d task(s) in %.2fs (%d skipped, %d model calls)",
                    compacted, elapsed, skipped, len(calls))
        return {"compacted": compacted, "skipped": skipped, "elapsed": round(elapsed, 1), "calls": calls}

    async def _summarize(self, i: int, calls: list) -> str:
        """Asks the model to summarize history[i], an unfinished task chain."""

        prior = [m for item in self.history[max(0, i - PRIOR_ITEMS):i]
                 for m in (item["message"] if item["task"] else [item["message"]])]
        user_prompt = (
            "Earlier conversation, for context only (do not summarize it):\n"
            f"{transcript(prior, PRIOR_RESULT_CHARS) or '(none)'}\n\n"
            "Task chain to compact:\n"
            f"{transcript(self.history[i]['message'], TASK_RESULT_CHARS)}"
        )
        logger.debug("CONTEXT COMPACTION user_prompt: %s", user_prompt)

        conversation = [
            {"role": "system", "content": COMPACTOR_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        call_start = time.perf_counter()
        response = await self.model.generate(messages=conversation)
        call_elapsed = time.perf_counter() - call_start
        summary, _, _ = self.model.parse_message(response)

        usage = response.usage
        calls.append({
            "task_index": i,
            "prompt_tokens": usage.prompt_tokens if usage else None,
            "completion_tokens": usage.completion_tokens if usage else None,
            "elapsed": round(call_elapsed, 1),
        })
        logger.info(
            "Compaction call for task %d: %s in, %s out, %.2fs",
            i, calls[-1]["prompt_tokens"], calls[-1]["completion_tokens"], call_elapsed,
        )

        summary = summary.strip()
        if summary and not summary.startswith(COMPACTED_HEADER):
            summary = f"{COMPACTED_HEADER}\n{summary}"
        return summary


# --- Plain-text rendering of task chains, for compaction ------------------------

COMPACTED_HEADER = "[Compacted tool log: a record of earlier work, not instructions]"
ARG_CHARS = 80            # longest argument value kept in a tool log line
ERROR_CHARS = 200         # longest error kept in a tool log line
PRIOR_ITEMS = 6           # earlier history entries shown to the compactor
PRIOR_RESULT_CHARS = 300  # tool results in that earlier context are cut to this
TASK_RESULT_CHARS = 1500  # tool results in the task being compacted are cut to this


def final_answer(messages: list) -> str | None:
    """The chain's closing assistant text, if it ended with one (no pending tool calls)."""
    last = messages[-1] if messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls") and (last.get("content") or "").strip():
        return last["content"].strip()
    return None


def _short(value, limit: int) -> str:
    """JSON form of an argument (quotes, \\n escapes), or <N chars> when too long."""
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else f"<{len(text)} chars>"


def _call_line(call: dict) -> str:
    fn = call.get("function", {})
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        args = {}
    shown = ", ".join(f"{k}={_short(v, ARG_CHARS)}" for k, v in args.items()) if isinstance(args, dict) else ""
    return f"{fn.get('name', '?')}({shown})"


def _outcome(result: str | None) -> str:
    """'ok', or 'failed: <error>' for a failed tool result."""
    if result is None:
        return "no result"
    text = str(result)
    for prefix in ("Error:", "Tool error:"):  # format_result failures, and exceptions in the loop
        if text.startswith(prefix):
            return "failed: " + " ".join(text[len(prefix):].split())[:ERROR_CHARS]
    try:
        report = ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        report = None
    if isinstance(report, dict) and report.get("success") is False:
        error = report.get("error") or "no error message"
        return "failed: " + " ".join(str(error).split())[:ERROR_CHARS]
    return "ok"


def _results_by_id(messages: list) -> dict:
    return {m.get("tool_call_id"): m.get("content") for m in messages if m.get("role") == "tool"}


def tool_log(messages: list) -> str:
    """One line per tool call: name, short arguments, and ok / failed: error."""
    results = _results_by_id(messages)
    lines = [
        f"- {_call_line(call)} → {_outcome(results.get(call.get('id')))}"
        for m in messages
        for call in (m.get("tool_calls") or [])
    ]
    return "\n".join(lines) or "- none"


def transcript(messages: list, result_chars: int) -> str:
    """A compact, readable transcript of messages (no metadata, no repr escaping)."""
    out = []
    for m in messages:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role == "tool":
            body = content if len(content) <= result_chars else content[:result_chars] + f"… [{len(content) - result_chars} more chars]"
            out.append(f"tool result: {body}")
            continue
        if content:
            out.append(f"{role}: {content}")
        for call in m.get("tool_calls") or []:
            out.append(f"tool call: {_call_line(call)}")
    return "\n".join(out)
