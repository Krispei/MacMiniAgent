from model import Model
from loop import Agent
from MCP.MCP_manager import MCPManager
from mcp import StdioServerParameters
from logger import logger
import sys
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