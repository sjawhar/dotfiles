# Webhook in "Sign in with Home Assistant" mode

An ha-mcp webhook whose HA-MCP Server option `webhook_auth` is `ha_auth` ("Sign in with Home Assistant") answers 401 unless the call carries an HA access token as `Authorization: Bearer`. A long-lived access token works: the SF instance's is `HA_TOKEN_BUSH`, Salt Lake's is `HA_TOKEN`.

A 401 or 403 from the SF Green counts toward its ban of oryx's address (five refused requests): stop calling it, and follow [sf-green-lockout.md](sf-green-lockout.md) before any further call.

Both callers send the token when the variable named next to the URL holds it, and send no Authorization header when that variable is unset or empty. `secrets` exports each key under its own name and cannot rename it, so the `bash -c` of each command below maps the token key to the name the caller reads.

- `ha-mcp-call.sh` reads `HA_MCP_TOKEN` and puts it in curl's `--config`, like the URL. A refusal prints `curl: (22) The requested URL returned error: 401` and exits non-zero. Salt Lake call in auth mode:
  `secrets HA_MCP_URL HA_TOKEN -- bash -c 'export HA_MCP_TOKEN="$HA_TOKEN"; exec ~/.dotfiles/plugins/sjawhar/skills/home-assistant/ha-mcp-call.sh "$@"' _ <tool> '<json>'`
- `~/.dotfiles/scripts/mcp-remote-from-env <URL_NAME>` reads the variable named like `<URL_NAME>` with its `URL` part replaced by `TOKEN` (`HA_MCP_URL` → `HA_MCP_TOKEN`, `HA_MCP_URL_BUSH` → `HA_MCP_TOKEN_BUSH`). It unsets that variable, hands mcp-remote `--header "Authorization: Bearer <token>"` in its own process, and redacts the token from stderr. Salt Lake launch in auth mode:
  `secrets HA_MCP_URL HA_TOKEN -- bash -c 'export HA_MCP_TOKEN="$HA_TOKEN"; unset HA_TOKEN; exec npx -y -p mcp-remote@0.14.3 mcp-remote-from-env HA_MCP_URL --allow-http'`
