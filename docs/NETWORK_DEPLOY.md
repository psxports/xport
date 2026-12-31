# Multiplayer service operations

Use [the online workflow](ONLINE.md) and [service protocol](LIBRARY_NETWORK.md#service-protocol-v1). Run the following from the consuming project with the shared `X` launcher defined in [AGENTS.md](../AGENTS.md). Direct invocation is `python -B [XPORT_ROOT]/tools/deploy_net.py` with the same options. The helper targets the dedicated Cloudflare Worker in `src/platform/cloudflare`. It never uploads the game site.

## Local configuration

```text
X deploy_net --configure
X deploy_net --configure --add-game example
X deploy_net --configure --stun stun:stun.cloudflare.com:3478
```

The first command reports the local Worker name, GAMES, public STUN URL and secret name. It does not check live credentials. Replace example with the unique lowercase ID passed in NET_SESSION_CONFIG. Repeat --add-game for more IDs. IDs contain 1 to 32 lowercase letters, digits, underscores or hyphens. Check for collisions with other projects. Adding an existing ID is idempotent. Inspect the diff before deployment.

The helper edits the JSON subset of wrangler.jsonc and the single public STUN constant in directory.mjs. Use a DNS hostname or IPv4 address with an explicit port. Changing STUN affects all games. Leave it unchanged when adding a game. GAMES controls the directory, temporary TURN issuance and fast recovery together. Each game has its own Durable Object. Keep bindings, migrations and all existing IDs intact. Never fork a second allowlist in client code.

## Authentication and relay

Use the existing Windows Pages deploy.bat as the source of the pinned Wrangler version, runtime and proxy. The helper uses npx.cmd or the bundled pnpm/Node runtime. Use the existing authenticated Wrangler session. If needed, authenticate through the approved interactive account flow. Substitute actual paths and the intended Cloudflare account ID below. The account ID is optional for an unambiguous account. Never supply an API token as the ID.

Use the existing Turnix project and Worker binding when present. For first setup or authorized rotation, create a provider API token in the intended project and enter it only at Wrangler's masked terminal prompt:

```text
X deploy_net --deploy-script PATH_TO_DEPLOY_BAT --account ACCOUNT_ID --turnix-secret
```

This writes TURNIX_API_TOKEN to the live Worker and can create a deployment immediately. Use an interactive terminal. Do not pipe the token, store it in source, command arguments, screenshots, context or logs, or ask for it in chat. Respect provider quota, payment and external publication permissions. Revoke an old token only after validating the replacement and confirming authority. The helper supports Turnix temporary credentials. A different TURN provider requires a reviewed server adapter and validation of its response and URLs.

## Validate and deploy

```text
X deploy_net --deploy-script PATH_TO_DEPLOY_BAT --local --port 8791
X deploy_net --deploy-script PATH_TO_DEPLOY_BAT --account ACCOUNT_ID --dry-run
X deploy_net --deploy-script PATH_TO_DEPLOY_BAT --account ACCOUNT_ID
```

These are separate operations. Local mode serves http://127.0.0.1:8791 until stopped. Use a test endpoint override and isolated profiles. Production secrets are not assumed locally. Dry run checks bundling only. **The final command publishes immediately.** Before running it, compare current production games, bindings and version with the candidate. Keep one deployment owner across concurrent integrations. Preserve existing secrets, record the previous deployment IDs and check authorization for the entire affected scope. The helper stores Wrangler output under `_build/net-service`. Keep logs private.

1. Check the Worker origin from Wrangler. For the shared service it is https://xport-net.xproger.workers.dev. GET /health should report turn enabled when the secret is configured. GET /v1/ice is intentionally public STUN only. GET /v1/GAME/rooms must return 200. A 404 usually means a wrong ID, path or deployed allowlist.
2. With two admitted test members in a password-protected room, confirm temporary TURN URLs and credentials in both private responses. Never log the credentials. Confirm public listings omit them. Check failures fall back to direct ICE. Confirm actual relay via net_session_peer_stats and traffic. See [acceptance checks](LIBRARY_NETWORK.md#acceptance-checks).
3. During play stop the test host. Verify one successor, advancing ticks and a new epoch. Rejoin, synchronize and check handback. Leave both test memberships and verify the room disappears. Never disrupt real players.
4. Publish client changes separately using the project's [Web delivery](WEB.md). The shared Pages deploy.bat publishes the entire site, including other games. Check all pending files and authorization, wait for writers to finish, then use the existing release procedure. A service-only change with compatible clients needs no Pages upload. Compare deployed HTML, JS and WASM hashes with the final local package. Allow for CDN propagation and compare the immutable deployment URL.
5. On regression, stop further rollout. Compare the previous working Worker and Pages versions, migration compatibility and current writers. Restore only affected deployments within authorization and repeat the failed checks. Keep deployment IDs and sanitized results in project context.
