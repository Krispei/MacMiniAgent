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

from db import Database
from logger import logger
from loop import Agent
from mail import client as mail_client
from mail import oauth
from mail.accounts import KeychainError
from mail.providers import PROVIDERS
from main import create_servers
from MCP.MCP_manager import MCPManager
from memory.conversations import ConversationStore
from memory.working import WorkingMemory
from model import Model

load_dotenv()

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_FILE = REPO_ROOT / "ui" / "index.html"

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

    def summary(self) -> dict:
        return {"id": self.id, "title": self.title, "updated_at": self.updated_at}

    def save(self):
        # Sync on purpose: it's a fast local write, and awaiting a thread from the
        # turn's `finally` could be cut short by a cancelled turn (Stop button).
        state.store.save({
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "transcript": self.transcript,
            "history": self.memory.history,
        })

    @classmethod
    def from_row(cls, data: dict) -> "Conversation":
        conv = cls(data["id"], data.get("title", "New chat"), data.get("created_at"))
        conv.updated_at = data.get("updated_at", conv.created_at)
        conv.transcript = data.get("transcript", [])
        conv.memory.history = data.get("history", [])
        return conv


class State:
    agent: Agent
    model: Model
    database: Database
    store: ConversationStore
    conversations: dict[str, Conversation]
    pending_logins = oauth.PendingLogins()
    port: int = 0
    lock: asyncio.Lock  # one turn at a time: the agent and model are shared


state = State()


def load_conversations() -> dict[str, Conversation]:
    convs = {}
    for row in state.store.load_all():
        try:
            conv = Conversation.from_row(row)
            convs[conv.id] = conv
        except Exception:
            logger.exception("Could not load conversation %s", row.get("id"))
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
        state.store.delete(conv.id)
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
# Email accounts
# --------------------------------------------------------------------------- #

async def email_providers(request: Request):
    return JSONResponse({k: {"name": v["name"], "help": v["help"], "custom": k == "custom"}
                         for k, v in PROVIDERS.items() if not v.get("oauth")})


async def list_email_accounts(request: Request):
    return JSONResponse(state.agent.email_accounts.list())


async def add_email_account(request: Request):
    body = await request.json()
    store = state.agent.email_accounts
    try:
        acct = await asyncio.to_thread(
            store.add, provider=body.get("provider", ""), address=body.get("address", ""),
            password=body.get("password", ""), label=body.get("label", ""),
            imap_host=body.get("imap_host", ""), smtp_host=body.get("smtp_host", ""))
    except (ValueError, KeychainError) as e:
        return JSONResponse({"error": str(e)}, 400)
    # Verify the sign-in; keep nothing if it fails.
    try:
        await asyncio.to_thread(mail_client.test_connection, acct, body["password"])
    except Exception as e:
        await asyncio.to_thread(store.remove, acct["id"])
        return JSONResponse({"error": str(e)}, 400)
    return JSONResponse(acct)


def _oauth_redirect() -> str:
    return f"http://localhost:{state.port}/oauth/callback"


async def start_outlook_oauth(request: Request):
    body = await request.json() if await request.body() else {}
    try:
        url = state.pending_logins.start(_oauth_redirect(), (body.get("label") or "").strip())
    except oauth.OAuthError as e:
        return JSONResponse({"error": str(e)}, 400)
    return JSONResponse({"url": url})


def _result_page(ok: bool, message: str) -> Response:
    from html import escape
    title = "Outlook connected" if ok else "Sign-in failed"
    return Response(
        f"<!doctype html><meta charset=utf-8><title>{title}</title>"
        f"<body style='font:16px system-ui;max-width:420px;margin:15vh auto;text-align:center'>"
        f"<h2>{title}</h2><p>{escape(message)}</p></body>", media_type="text/html")


async def outlook_oauth_callback(request: Request):
    """Browser redirect target. No bearer token here (a browser navigation can't send one);
    the single-use `state` value is what ties it to a sign-in this app started."""
    q = request.query_params
    pending = state.pending_logins.take(q.get("state", ""))
    if pending is None:
        return _result_page(False, "This sign-in link is unknown or expired. Start again from the app.")
    if "error" in q:
        return _result_page(False, q.get("error_description", q["error"]).splitlines()[0])
    try:
        t = await asyncio.to_thread(oauth.exchange_code, q.get("code", ""), pending)
        await asyncio.to_thread(
            state.agent.email_accounts.add_oauth, address=t["address"],
            refresh_token=t["refresh_token"], label=pending["label"])
    except (oauth.OAuthError, ValueError, KeychainError) as e:
        return _result_page(False, str(e))
    except Exception as e:
        logger.exception("Outlook OAuth failed")
        return _result_page(False, f"{type(e).__name__}: {e}")
    return _result_page(True, f"{t['address']} is connected. You can close this tab and return to the app.")


async def delete_email_account(request: Request):
    await asyncio.to_thread(state.agent.email_accounts.remove, request.path_params["account_id"])
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

def build_app(args, token: str) -> Starlette:

    @contextlib.asynccontextmanager
    async def lifespan(app):
        state.port = args.port
        async with MCPManager(servers=create_servers()) as mcp:
            state.model = Model(
                args.model,
                base_url=os.environ["OMLX_BASE_URL"],
                # The OpenAI client rejects an empty key; a local omlx without auth accepts any.
                api_key=os.environ.get("OMLX_API_KEY") or "omlx-local",
                think=False,
                provider=args.provider,
            )
            state.database = Database()
            state.database.init()
            state.store = ConversationStore(state.database)
            state.agent = Agent(
                model=state.model, max_tool_limit=MAX_TOOL_LIMIT, MCPManager=mcp,
                database=state.database,
            )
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
        Route("/api/email/providers", email_providers),
        Route("/api/email/accounts", list_email_accounts, methods=["GET"]),
        Route("/api/email/accounts", add_email_account, methods=["POST"]),
        Route("/api/email/oauth/outlook", start_outlook_oauth, methods=["POST"]),
        Route("/oauth/callback", outlook_oauth_callback),
        Route("/api/email/accounts/{account_id}", delete_email_account, methods=["DELETE"]),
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
