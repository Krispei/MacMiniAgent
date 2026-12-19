#!/bin/sh
# Signs the agent's Outlook connection in to your Microsoft account (device code:
# open the link it prints and enter the code). Tokens are cached encrypted on this
# Mac and shared with the agent. Restart the agent afterwards.
#   ./login.sh            sign in
#   ./login.sh --verify   check the sign-in still works
#   ./login.sh --logout   sign out and clear the cached tokens
cd "$(dirname "$0")" || exit 1
export MS365_MCP_TENANT_ID=consumers   # personal Microsoft account (outlook.com / hotmail)
SERVER=node_modules/@softeria/ms-365-mcp-server/dist/index.js
case "$1" in
  --verify) exec node "$SERVER" --verify-login ;;
  --logout) exec node "$SERVER" --logout ;;
  *)        exec node "$SERVER" --login ;;
esac
