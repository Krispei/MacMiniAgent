"""Local HTTP server for the MacMiniAgent desktop UI.

Wraps the existing Agent without changing its behaviour. One Agent (and so one
tool registry, semantic memory and MCP session) is shared; each conversation
owns its own WorkingMemory, which is swapped in for the duration of a turn.

Run from the repo root:  venv/bin/python src/server.py
"""

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import time
import uuid
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from logger import logger
from loop import Agent
from main import create_servers
from MCP.MCP_manager import MCPManager
from memory.working import WorkingMemory
from model import Model

load_dotenv()

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_FILE = REPO_ROOT / "ui" / "index.html"
CONVERSATIONS_DIR = REPO_ROOT / "src" / "memory" / "data" / "conversations"

WORKING_MEMORY_SIZE = 50  # same as Agent's default
MAX_TOOL_LIMIT = 10       # same as main.py


# --------------------------------------------------------------------------- #
# Conversations
# --------------------------------------------------------------------------- #

class Conversation:
    def __init__(self, id: str, title: str = "New chat", created_at: float | None = None):
        self.id = id
        self.title = title
        self.created_at = created_at or time.time()
        self.updated_at = self.created_at
        self.transcript: list[dict] = []  # what the UI renders
        self.memory = WorkingMemory(max_messages=WORKING_MEMORY_SIZE, model=None)

    @property
    def path(self) -> Path:
        return CONVERSATIONS_DIR / f"{self.id}.json"

    def summary(self) -> dict:
        return {"id": self.id, "title": self.title, "updated_at": self.updated_at}

    def save(self):
        CONVERSATIONS_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "transcript": self.transcript,
            "history": self.memory.history,
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    @classmethod
    def load(cls, path: Path) -> "Conversation":
        data = json.loads(path.read_text(encoding="utf-8"))
        conv = cls(data["id"], data.get("title", "New chat"), data.get("created_at"))
        conv.updated_at = data.get("updated_at", conv.created_at)
        conv.transcript = data.get("transcript", [])
        conv.memory.history = data.get("history", [])
        return conv


class State:
    agent: Agent
    model: Model
    conversations: dict[str, Conversation]
    lock: asyncio.Lock  # one turn at a time: the agent and model are shared


state = State()


def load_conversations() -> dict[str, Conversation]:
    convs = {}
    if CONVERSATIONS_DIR.exists():
        for path in CONVERSATIONS_DIR.glob("*.json"):
            try:
                conv = Conversation.load(path)
                convs[conv.id] = conv
            except Exception:
                logger.exception("Could not load conversation %s", path)
    return convs


# --------------------------------------------------------------------------- #
# Security: localhost only, per-launch token
# --------------------------------------------------------------------------- #

class LocalOnlyMiddleware:
    """Rejects requests whose Host isn't loopback (blocks DNS rebinding) and API
    calls without the bearer token (blocks other web pages calling the API)."""

    def __init__(self, app: ASGIApp, token: str, port: int):
        self.app = app
        self.token = token
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").decode()
        path = scope["path"]

        if host not in self.allowed_hosts:
            return await Response("Forbidden host", 403)(scope, receive, send)

        if path.startswith("/api/") and path != "/api/health":
            auth = headers.get(b"authorization", b"").decode()
            if not secrets.compare_digest(auth, f"Bearer {self.token}"):
                return await Response("Unauthorized", 401)(scope, receive, send)

        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

async def index(request: Request):
    return FileResponse(UI_FILE, headers={"Cache-Control": "no-store"})


async def health(request: Request):
    return JSONResponse({"ok": True})


async def info(request: Request):
    tools = [t["function"]["name"] for t in state.agent.registry.get_schema()]
    return JSONResponse({
        "model": state.model.model_name,
        "provider": state.model.provider,
        "tools": tools,
    })


async def list_conversations(request: Request):
    convs = sorted(state.conversations.values(), key=lambda c: c.updated_at, reverse=True)
    return JSONResponse([c.summary() for c in convs])


async def create_conversation(request: Request):
    conv = Conversation(uuid.uuid4().hex[:12])
    state.conversations[conv.id] = conv
    conv.save()
    return JSONResponse(conv.summary())


def get_conv(request: Request) -> Conversation | None:
    return state.conversations.get(request.path_params["conv_id"])


async def get_conversation(request: Request):
    conv = get_conv(request)
    if conv is None:
        return JSONResponse({"error": "not found"}, 404)
    return JSONResponse({**conv.summary(), "transcript": conv.transcript})


async def delete_conversation(request: Request):
    conv = state.conversations.pop(request.path_params["conv_id"], None)
    if conv is not None:
        conv.path.unlink(missing_ok=True)
    return JSONResponse({"ok": True})


async def send_message(request: Request):
    conv = get_conv(request)
    if conv is None:
        return JSONResponse({"error": "not found"}, 404)

    body = await request.json()
    text = (body.get("text") or "").strip()
    think = bool(body.get("think"))
    if not text:
        return JSONResponse({"error": "empty message"}, 400)

    if state.lock.locked():
        return JSONResponse({"error": "The agent is busy with another message."}, 409)

    queue: asyncio.Queue = asyncio.Queue()

    async def run_turn():
        async with state.lock:
            conv.transcript.append({"role": "user", "text": text, "think": think})
            if conv.title == "New chat":
                conv.title = text.splitlines()[0][:60]

            turn = {"role": "assistant", "events": []}
            conv.transcript.append(turn)

            async def on_event(event: dict):
                turn["events"].append(event)
                await queue.put(event)

            agent = state.agent
            saved_memory, saved_think = agent.workingMemory, state.model.think
            agent.workingMemory = conv.memory
            conv.memory.model = state.model
            state.model.think = think
            started = time.perf_counter()

            try:
                final = await agent.run(user_input=text, on_event=on_event)
                # The loop returns a message it never emits when it hits the tool limit.
                if not any(e["type"] == "text" and e["text"] == final for e in turn["events"]):
                    await on_event({"type": "text", "text": final})
            except asyncio.CancelledError:
                conv.memory.current_task = []  # drop the half-finished task
                turn["events"].append({"type": "stopped"})
                raise
            except Exception as e:
                logger.exception("Agent turn failed")
                conv.memory.current_task = []
                await on_event({"type": "error", "text": f"{type(e).__name__}: {e}"})
            finally:
                agent.workingMemory, state.model.think = saved_memory, saved_think
                turn["elapsed"] = round(time.perf_counter() - started, 1)
                conv.updated_at = time.time()
                conv.save()

            await queue.put({"type": "done", "elapsed": turn["elapsed"], "title": conv.title})

    task = asyncio.create_task(run_turn())

    async def stream():
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event) + "\n"
                if event["type"] == "done":
                    break
        finally:
            # Client disconnected (Stop button) or finished: make sure the turn ends.
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

def build_app(args, token: str) -> Starlette:

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with MCPManager(servers=create_servers()) as mcp:
            state.model = Model(
                args.model,
                base_url=os.environ["OMLX_BASE_URL"],
                # The OpenAI client rejects an empty key; a local omlx without auth accepts any.
                api_key=os.environ.get("OMLX_API_KEY") or "omlx-local",
                think=False,
                provider=args.provider,
            )
            state.agent = Agent(model=state.model, max_tool_limit=MAX_TOOL_LIMIT, MCPManager=mcp)
            await state.agent.register_mcp_tools()
            state.conversations = load_conversations()
            state.lock = asyncio.Lock()
            logger.info("UI server ready on port %d", args.port)
            try:
                yield
            finally:
                await state.model.close()

    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/info", info),
        Route("/api/conversations", list_conversations, methods=["GET"]),
        Route("/api/conversations", create_conversation, methods=["POST"]),
        Route("/api/conversations/{conv_id}", get_conversation, methods=["GET"]),
        Route("/api/conversations/{conv_id}", delete_conversation, methods=["DELETE"]),
        Route("/api/conversations/{conv_id}/messages", send_message, methods=["POST"]),
    ]

    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[Middleware(LocalOnlyMiddleware, token=token, port=args.port)],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=str, default="Qwen4-35B-A3B-oQ4e-mtp")
    parser.add_argument("--provider", type=str, default="omlx")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    token = os.environ.get("AGENT_UI_TOKEN") or secrets.token_urlsafe(24)
    print(f"MacMiniAgent UI: http://127.0.0.1:{args.port}/#token={token}", flush=True)

    uvicorn.run(build_app(args, token), host="127.0.0.1", port=args.port, log_level="warning")
