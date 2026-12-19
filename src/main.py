from model import Model
from loop import Agent
from MCP.MCP_manager import MCPManager
from mcp import StdioServerParameters
from logger import logger
import shutil
import sys
from pathlib import Path
import asyncio
import argparse
import os
from dotenv import load_dotenv
from db import Database

load_dotenv()

async def main(args):

    db = Database()
    db.init()

    servers = create_servers()

    async with MCPManager(servers=servers) as mcp:
  
        model = Model(args.model, base_url=os.getenv("OMLX_BASE_URL"), api_key=os.getenv("OMLX_API_KEY"), think=args.think, provider=args.provider)
        agent = Agent(model=model, max_tool_limit=10, MCPManager=mcp, database=db)

        await agent.register_mcp_tools()

        try:
            while True:
                user_input = await asyncio.to_thread(input, "You: ")

                if user_input.lower() == "exit":
                    break

                response = await agent.run(user_input=user_input)
                print(f"Assistant: {response}")
        finally:
            await model.close()

# Outlook mail through Microsoft Graph (Softeria's ms-365-mcp-server, pinned in
# mcp_servers/ms365). The server only offers these tools: reading mail and writing
# drafts. There is no send, delete or move tool, so the agent can never send mail;
# drafts wait in Outlook's Drafts folder for you to review and send.
# The model doesn't see these tools directly (their schemas cost ~18k tokens): it uses
# the compact wrappers in tools/email_tools.py, which call them.
OUTLOOK_TOOLS = [
    "list-mail-messages",          # newest mail, with $search / $filter
    "list-mail-folders",
    "list-mail-folder-messages",
    "get-mail-message",
    "read-mail-text",              # message body as plain text, capped
    "list-mail-attachments",
    "create-draft-email",
    "create-reply-draft",
    "create-reply-all-draft",
    "create-forward-draft",
]
MS365_DIR = Path(__file__).resolve().parent.parent / "mcp_servers" / "ms365"
MS365_ENTRY = MS365_DIR / "node_modules" / "@softeria" / "ms-365-mcp-server" / "dist" / "index.js"


def _node() -> str | None:
    """node's path. The macOS app starts the server without your shell profile, so nvm's
    node may not be on PATH; fall back to the newest nvm install."""
    found = shutil.which("node")
    if found:
        return found
    nvm = sorted(Path.home().glob(".nvm/versions/node/*/bin/node"))
    return str(nvm[-1]) if nvm else None


def create_servers():

    repo_path = "/Users/wonupark/Desktop/MacMiniAgent"
    
    servers = {
        "git": StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "mcp_server_git",
                "--repository",
                repo_path,
            ],
        ),
    }

    node = _node()
    if os.getenv("OUTLOOK_MCP", "1") == "0":
        logger.info("Outlook MCP disabled (OUTLOOK_MCP=0)")
    elif not (node and MS365_ENTRY.exists()):
        logger.warning("Outlook MCP skipped: run `npm install` in %s (needs Node >= 20)", MS365_DIR)
    else:
        servers["outlook"] = StdioServerParameters(
            command=node,
            args=[
                str(MS365_ENTRY),
                "--enabled-tools", "^(" + "|".join(OUTLOOK_TOOLS) + ")$",
            ],
            env={
                # Personal Microsoft account. With the default "common" authority,
                # refresh fails and you'd have to sign in again every hour.
                "MS365_MCP_TENANT_ID": "consumers",
                # Hard caps behind tools/email_tools.py's own limits.
                "MS365_MCP_MAX_TOP": "25",
                "MS365_MCP_READ_MAIL_TEXT_MAX_CHARS": "25000",
            },
        )

    return servers

if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument("--model", type=str, default="Qwen4-35B-A3B-oQ4e-mtp")
    parser.add_argument("--think", action="store_true")
    parser.add_argument("--provider", type=str, default="omlx")
    
    args = parser.parse_args()

    logger.info("Model: %s", args.model)
    logger.info("Provider: %s", args.provider)
    logger.info("Think: %s", args.think)

    asyncio.run(main(args))