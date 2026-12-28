# Optional networking

`src/net.h` is the C interface. `src/net.c` owns WebRTC connections; `src/net_directory.c` owns asynchronous directory requests; `src/net_lan.c` owns native LAN discovery/bootstrap. These require `USE_NET=1`. Game code owns rooms, player identities, topology, game messages, clocks, authority, prediction and world restoration. This API never advances a simulation.

## Build

The shared Windows template imports `platform/win/net.props`; existing consumers must import it after `Microsoft.Cpp.props`. Set the project-wide MSBuild property `USE_NET=1`. The Web Makefile takes the same variable. Undefined or zero excludes all networking sources, the native dependencies and Web bindings. Do not define USE_NET only for an individual translation unit.

The Windows dependency helper is `tools/build_net.py`. It pins source archives and hashes, builds static libdatachannel 0.25.0 with libjuice/usrsctp and MbedTLS 3.6.8, and retains upstream licenses in the extracted sources. Media, WebSocket, examples, tests and libdatachannel's server APIs are disabled. The MbedTLS DTLS-SRTP extension macro is an adapter compatibility requirement; no SRTP/media implementation is linked. Debug uses `/MDd`, Release uses `/MT`. Networking requires the standard CRT rather than XCRT; the template disables XCRT for this configuration only. Offline Release retains its existing XCRT selection. Build artifacts live under `tools/deps/net/ARCH/CONFIG`.

Web uses the browser's RTCPeerConnection and fetch APIs, without native networking libraries. The shared Makefile exports the UTF-8 helpers used by embedded JS and separates intermediates by USE_NET. Its active configuration marker forces relinking when switching between cached configurations.

## Peer connections

Create one `NET_PEER` per remote endpoint. A null NET_CONFIG uses local ICE candidates, a 16 KiB message limit, a 1 MiB receive queue and a 64 KiB send-buffer threshold. To use Internet discovery, supply explicit STUN/TURN servers. Creation copies their configuration. TURN credentials belong in trusted configuration or short-lived server responses, never in the published bundle.

The initiator calls `net_connect`. `net_poll` then emits complete gathered SDP as NET_EVENT_SIGNAL, including its terminating nul. Forward it to the other endpoint's `net_signal`. The endpoint accepts NET_OFFER and emits NET_ANSWER. Non-trickle signaling avoids requiring a candidate-specific application API. SDP has a separate 64 KiB bound. Connection state and errors use the same event queue.

Both peers negotiate two fixed channel IDs using protocol `xport.net.v1`:

| Channel | Delivery | Typical game use |
| --- | --- | --- |
| NET_RELIABLE | ordered, retransmitted | lobby, confirmed events, baseline chunks |
| NET_UNRELIABLE | unordered, no retransmission | replaceable current snapshots |

Both channels use SCTP/DTLS over ICE, normally UDP. They share connection bandwidth and congestion control. Reliable delivery is transport delivery, not gameplay confirmation. The game still needs message versions, tick/sequence numbers, authority epochs and bounded baseline scheduling. Split large world baselines into messages within NET_MESSAGE_LIMIT.

NET_ERROR_BACKPRESSURE leaves retry/drop policy to the game. Exceeding a receive queue drops replaceable messages and increments a counter; overflowing reliable/control data fails the peer explicitly. `net_poll` with an undersized buffer reports the required event.size and retains that event. A latched transport failure is reported once and closes the backend on the polling thread. Destroy the peer to release retained events.

`net_get_stats` exposes traffic and queue counters. `relay` is 0 for a known direct route, 1 for a known relayed route, and -1 when unavailable. No RTT is synthesized from another quantity. Application heartbeat and authority liveness belong to the game.

Call public operations and destruction from the game thread. Native callbacks only update bounded transport state. Browser promises check instance identity before using Wasm pointers; destroy cancels pending work. Do not keep peer pointers after destruction.

## Directory client

`net_directory_open(base_url, game)` copies the endpoint and game identifier. HTTPS is required; loopback HTTP with an explicit port is available for tests. The client uses asynchronous WinHTTP on Windows and fetch on Web. It does not change proxy, certificate validation or system settings, follow redirects, or persist credentials. The native directory backend requires the automatic proxy support provided by Windows 8.1 or later.

`net_directory_request` starts one operation. LIST uses no room ID or body; CREATE uses a JSON body and no room ID; all other operations use a room UUID and a JSON body. Request strings are copied before return. The event operation identifies the response. HTTP status, including 4xx/5xx, remains distinct from event.error, which describes transport/size failures. Successful response size includes a trailing nul. A short buffer preserves the response. After consuming it, start the next request or close the client. A request still awaiting consumption rejects another request with NET_ERROR_STATE.

JSON bodies are limited to 70,000 bytes, responses to 2 MiB and overall request time to 30 seconds. The API returns raw bounded JSON so game-specific metadata needs no second schema or RPC layer. Escape JSON strings at the caller boundary; never interpolate unescaped SDP or passwords. The directory cannot carry gameplay packets.

`net_directory_close` cancels outstanding work. Native request callbacks hold their own lifetime reference until handle closing; browser cancellation removes the instance before aborting fetch. No wait for the remote server occurs on the game thread.

## Typed room operations

Prefer `net_room_request` and `net_room_poll` for the supplied service. They share the NET_DIRECTORY owner with the low-level HTTP interface; do not mix the two polling interfaces on one client. There is no separate room manager, game context or RPC registry.

NET_ROOM_REQUEST selects the directory operation. CREATE/UPDATE receive NET_ROOM_OPTIONS; JOIN supplies the room ID, password and optional returning 32-bit token. SIGNAL supplies the target token, NET_OFFER/NET_ANSWER and complete nul-terminated SDP. TRANSFER supplies the successor token. LIST, POLL and LEAVE need no additional fields. CREATE starts in the lobby; playing applies to UPDATE. Options contain a printable name, capacity, join flag, password and up to 256 bytes of opaque game data. A null password on UPDATE preserves it; an empty password opens the room.

The facade owns the current room/member identity, directory revision/epoch, outgoing signaling ID and incoming cumulative acknowledgment. Games receive NET_ROOM_LISTING entries, NET_ROOM_UPDATED snapshots, NET_ROOM_SIGNAL messages and a final NET_ROOM_COMPLETE for each successful request. Consume the complete response before starting another request. A short signal buffer reports the required size without advancing the message acknowledgment. A successfully returned signal event is considered processed; the next POLL acknowledges it. Apply or deliberately discard that event before polling again.

NET_ROOM_ERROR preserves HTTP status and a bounded service error code separately from negative transport/format errors. After a transport failure, HTTP 429 or HTTP 5xx, `net_room_retry` resends the exact encoded request, including its original request ID. Another operation is rejected while that result remains ambiguous; close the client to abandon it. The game chooses bounded retries/backoff and the user-facing error. Permanent errors such as wrong_password or room_full permit another request without retrying the failed operation.

CREATE, JOIN, UPDATE, TRANSFER and LEAVE use a random 32-bit request_id for retry deduplication, scoped to the source address and operation/identity at the service. This value is not a new identity credential or an impersonation defense. Retrying recovers the original room/member token and does not reserve a second seat or repeat an ownership transition. A source-address change or expired room ends that deduplication scope. Unknown returning tokens are rejected rather than silently creating a new identity.

NET_ROOM_INFO is a read-only snapshot with public settings, binary game data, host/founder identity, directory epoch/revision and up to 64 retained member tokens/online flags. The aligned connections array carries each member's nonzero public connection generation. A fresh admission starts at 1; returning with the same token increments it, while retrying the same accepted JOIN preserves it. This counter identifies a session, not a secret or an authentication key. Missing generations from legacy responses/stored rooms mean 1; zero is invalid. Public list entries omit private identities. The facade encodes game data into versioned metadata `{xport:1,data:"hex"}`; compatible is false for other metadata encodings. Game protocol versions and the interpretation of those bytes remain game-owned. JSON syntax has a bounded nesting limit; service metadata is limited to 32 levels. No game needs to construct or parse JSON for these operations.

The typed facade pins its own generation when CREATE/JOIN succeeds and includes it on subsequent member operations. A delayed request from an old session receives stale_connection rather than changing the returned session. SIGNAL also includes the current target generation, rejecting stale_recipient. NET_ROOM_SIGNAL.connection identifies the sender generation; discard it if the caller has already replaced that peer. Rejoining removes queued signals from the old session and resets its control-request deduplication scope. An old JOIN retry after that admission went offline receives admission_expired. The facade never silently adopts another session's generation from a POLL/UPDATE response. Games recreate PeerConnections and reset readiness/loading/input for a changed generation; they retain token-owned score separately.

`net_room_config` supplies the ICE servers from the validated private response as NET_CONFIG. Pass it to net_create before the directory changes or closes; peer creation copies the strings. The directory supports up to eight flattened STUN/TURN URLs, each at most 511 bytes, optional usernames up to 255 bytes and credentials up to 511 bytes. Native/browser transport diagnostics remain separate from room state. There is no embedded TURN secret.

The current native/Web fixtures exercise typed room creation/list/join, passwords, all byte values in metadata, eight memberships, short signal buffers, real PeerConnection establishment via the room service, ownership transfer and lost-response retries. Live Cloudflare tests use temporary marked rooms and leave them afterward. Independent-network traversal and gameplay behavior remain separate checks.

## Service protocol v1

The deployable service is `src/platform/cloudflare/directory.mjs`, configured by `wrangler.jsonc`. It uses one SQLite Durable Object per configured game for atomic admission, revisions and mailbox ordering. GAMES is an explicit comma-separated allowlist. It stores ephemeral room metadata and signaling, never game-world state. The service exports CORS-enabled JSON with no-store caching.

| Method and path | Request | Response |
| --- | --- | --- |
| GET /health | none | service/version and TURN availability |
| GET /v1/ice | none | public STUN configuration |
| GET /v1/GAME/rooms | none | public room summaries |
| POST /v1/GAME/rooms | name, password, max_players, join_in_progress, metadata | token, private room |
| POST /v1/GAME/rooms/UUID/join | password, optional returning token | token, private room |
| POST .../poll | token, optional ack | private room and queued messages |
| POST .../signal | token, to, kind, data, id | accepted send ID |
| POST .../update | token, epoch, revision, changed fields | private room |
| POST .../transfer | token, epoch, to | private room |
| POST .../leave | token | empty object |

Create returns HTTP 201; other successful requests return 200. Errors use `{error: "code"}` with HTTP 400/403/404/409/413/415/429/503. Generic infrastructure failures use 500. Callers retry transient failures with bounded backoff.

Public room fields are id, name, protected, max_players, players, join_in_progress, playing, revision and opaque metadata. Private room fields additionally include founder/host tokens, epoch, retained member tokens/online flags/connection generations, heartbeat_ms and ice_servers. Passwords and signaling are absent from public listings. Names/passwords use printable ASCII, at most 48/64 characters; metadata is an object up to 2 KiB encoded as JSON. Empty password opens the room. The ephemeral password verifier is salted SHA-256; this is room access control, not a password account system.

The first release permits 1–8 active participants, 64 retained identities per room and 64 rooms per game. Admission reserves a human seat immediately, before car selection. Game-specific readiness, AI replacement, frag/time settings and map availability remain client/host rules. Updates require the current host and matching revision/epoch so simultaneous admission cannot silently race match start or capacity reduction.

Member operations carry the caller's connection generation, SIGNAL also carries to_connection, and signal messages include the sender's connection. Missing request generations mean the first connection only. These public counters fence stale work within the selected token model; they add no impersonation protection. A generation never wraps; an exhausted counter rejects another admission.

Each sender increments id from 1. Retrying its latest accepted id is idempotent; older IDs and gaps return 409. Each recipient gets its own increasing sequence. Poll repeats messages until ack acknowledges their sequence; acknowledge only after successfully delivering them to net_signal. Queues hold at most 256 KiB of SDP per room and 64 messages per recipient; full queues return 429 without consuming the send ID. A new endpoint may need to cancel/rebuild its PeerConnections after an interrupted handshake.

Members renew presence through poll at the supplied 30-second heartbeat interval. After 90 seconds without service activity they become offline; the first remaining online member becomes the directory owner and its epoch increases. Gameplay timeout/election is separate and must synchronize directory ownership before publishing host-only settings. Returning founders are not promoted automatically before world synchronization; the current owner calls transfer when ready. All-offline rooms disappear from listings and expire after ten minutes without activity. Alarms and subsequent requests perform expiry.

The user-selected 32-bit token is the only reconnect/member credential. Members learn each other's tokens. Consequently this protocol deliberately provides no protection against impersonation by someone who knows or guesses a token. Do not advertise authenticated player identity or anti-cheat guarantees. Room passwords do not repair that limitation.

Create, join and poll also return the caller's next_send value. Restore the sender counter from it after reconnect instead of restarting at 1. This counter orders signaling only; gameplay uses its own match/authority/tick identities.

## Windows LAN

`net_lan_open(game_tag, discovery_port, host)` creates a Windows IPv4 endpoint. Game tags and nonprivileged discovery ports are project configuration; every participant must use the same pair. A host binds the UDP discovery port and opens a separate ephemeral TCP listener. Clients bind ephemeral UDP sockets. This requires neither the Internet directory nor STUN. A conflicting local host bind returns null; do not assume multiple hosts can share one discovery port on the same machine.

`net_lan_publish` copies at most NET_LAN_METADATA_LIMIT (512) bytes of public room metadata. A null/zero payload hides the advertisement. The game supplies its stable room identifier, name and public settings; passwords never belong in discovery metadata. `net_lan_query(lan, 0)` probes the broadcast address of every active non-loopback IPv4 subnet with a broadcast-capable prefix, falling back to limited broadcast when no directed send succeeds. An explicit numeric IPv4 address permits directed discovery. The API does not change firewall, routing or interface settings.

NET_LAN_ROOM returns the sender address, its TCP bootstrap port and opaque metadata. A query nonce and game tag reject unrelated replies. One host may answer through multiple interfaces, so the consuming room list deduplicates by its advertised room identifier and expires stale entries. Addresses use host-order numeric IPv4 and port values, not sockaddr memory layout.

`net_lan_connect` returns a positive, non-reused connection ID. Both ends receive NET_LAN_CONNECTED. `net_lan_send` queues length-delimited binary messages up to NET_LAN_MESSAGE_LIMIT (65,544) bytes, sufficient for a complete SDP plus a small application header. The native implementation handles partial TCP reads/writes; the frame includes a magic/version and game tag. It accepts eight simultaneous bootstrap connections, with at most two maximum-sized outbound frames and one incoming frame per connection. Overflow returns backpressure. A short poll buffer retains the incoming event while other connections continue making progress.

The caller polls to advance sockets; there is no background simulation or thread. NET_LAN_DISCONNECTED identifies the lost connection. `net_lan_disconnect` closes one connection, while `net_lan_close` releases the endpoint. Applications own handshake deadlines and admission decisions. Bootstrap transports public negotiation/control data; apply password checks, roster reservation and chat over established WebRTC channels. TCP bootstrap is unencrypted and provides no authenticated player identity. Do not send room passwords through it or advertise it as a gameplay transport.

After offer/answer delivery, bootstrap sockets may be closed while WebRTC continues. The game may retain or reopen them for later admissions. Host migration chooses/publishes the replacement host through game-owned state. Web returns unsupported for LAN operations, with no autonomous broadcast or local bridge.

Native fixtures cover directed and subnet-broadcast discovery, a host plus seven clients, maximum binary frames, queue pressure, explicit close and actual WebRTC establishment through LAN signaling followed by closing bootstrap sockets. These are same-machine checks; cross-machine firewall/network behavior remains a consuming-project scenario.

## Deployment and limits

`python -B tools/deploy_net.py --deploy-script PATH_TO_EXISTING_DEPLOY_BAT --account ACCOUNT_ID --dry-run` uses the pinned Wrangler version, existing runtime, proxy and OAuth setup from the user's existing deploy script. Omit --dry-run to publish the dedicated Worker. It leaves the Pages site unchanged and does not create paid subscriptions. --local starts a local Wrangler development server. Never include API tokens in source, command arguments, output or game packages.

The supplied service keeps TURN disabled and publishes `stun:stun.cloudflare.com:3478`. Free service quotas still apply; overload returns errors instead of promising unlimited availability. STUN alone cannot connect every NAT/firewall combination. Enabling TURN later requires an operator-provided credential issuer and an explicitly approved billing policy; the transport already accepts TURN configuration.

Tools/tests cover the actual C backends, native/browser interoperation, directory cancellation/backpressure/status and real deployed API operations. Their results do not prove gameplay prediction, host migration, eight-player simulation, independent-network NAT traversal or final game delivery. Those are consuming-project acceptance checks.
