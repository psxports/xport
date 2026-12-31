# Optional networking

Use [online](ONLINE.md) for the complete game integration and [service operations](NETWORK_DEPLOY.md) for STUN, TURN and publishing.

`src/net.h` is the C interface. `src/net.c` owns WebRTC connections; `src/net_directory.c` owns asynchronous directory requests; `src/net_lan.c` owns native LAN discovery/bootstrap. These require `USE_NET=1`. The optional session layer handles lobby and authority bookkeeping. Only the application advances the simulation.

## Shared multiplayer sessions

Use the high-level NET_SESSION interface in `net.h` for a host-authoritative game. It runs in `net.c`, including `net_session_lan.inc` on Windows. The same session manages room operations, peer signaling, lobby, chat, input delivery, checkpoint flow control and ownership. No UI, application endpoint, project assets or game headers are required by the implementation. The lower-level APIs below remain available independently. Never poll a session's transports yourself.

### Required behavior for every game integration

1. **Connectivity.** Support LAN discovery and play without Internet access, direct WebRTC P2P with ICE and STUN, and automatic TURN relay fallback when direct connectivity fails. Verify the game's directory allowlist and temporary TURN credential issuance with two admitted players. Keep provider secrets on the service.
2. **Automatic ownership recovery.** When the host disconnects unexpectedly, promote a remaining participant and continue the same match from confirmed state. Restore the returning founder's identity, slot and progress. Transfer ownership back automatically only after synchronization. Keep `manual_handoff = 0` for this policy. In the lobby require matching revisions and readiness. During play require the applied checkpoint to match the authority tick. Reject stale generations and epochs throughout both transitions.
3. **One server browser.** Discover local and Internet rooms concurrently and show all available servers in one list without separate sections, tabs or a LAN/Internet selector. Creation, refresh, joining and reconnecting must choose discovery and transport paths automatically. Merge duplicate advertisements by stable room identity, never by display name. Maintain a single membership and authority for a room reachable over both paths. A failure or timeout on one source must leave the other usable.
4. **One action to start.** The current host gets a single **Start Game** action and never has to press **Ready** separately. Guests keep their **Ready** control. Update these controls when ownership changes and whenever players return to the lobby.
5. **Resume from the current world.** When a participant reconnects to a running game, send a fresh authoritative checkpoint as soon as the scene and slot are ready. Restore the current tick directly. Never replay the match or the inputs, events, sounds and effects missed during the disconnect, even at accelerated speed.

The endpoint example below demonstrates one discovery path. Opening a single directory or `"lan"` session alone does not implement combined discovery. Web cannot use the native UDP broadcast API. A direct WebRTC connection between nearby browsers through an Internet directory proves local connectivity only. Record offline discovery as an open platform gap until a supported discovery mechanism has been verified.

#### Acceptance checks

- Disconnect a participant for a long interval and rejoin the same match. Verify a single fresh checkpoint, the correct slot, scores and tick, no missed-event playback and the next live input. Transfer cost must depend on world size, independent of absence duration.

- With a guest unready, verify the host cannot start. Once all guests are ready and match conditions are met, one press of **Start Game** must launch the match. Repeat after an ownership change and on return to the lobby.

- Use two machines on one LAN with Internet disconnected. Create, discover, join and exchange gameplay input. Restore Internet access and check that local and remote rooms appear together, a dual-advertised room appears once and distinct same-name rooms remain separate.
- Across independent networks, verify STUN candidate gathering and direct P2P gameplay. Then block direct connectivity in a controlled test and verify automatic fallback with gameplay traffic over TURN. Record the selected ICE route on both peers. In `net_get_stats`, relay values 0, 1 and -1 mean direct, relayed and unknown respectively. A relay-only test checks TURN availability separately from automatic fallback.
- Exercise abrupt host loss and founder rejoin in the lobby and during a match on LAN and Internet. Check owner identity and epoch on all peers, continued progress, preserved scores and exactly one authority after each change. Distinguish local simulations from verified multi-machine runs and document any untested paths.

### Minimal setup

```c
static const NET_SESSION_CONFIG config = {
    "demo", "DMRM", "DMPK", "DMLN", 1, 4, 6, 0x444D4C4E, 37819, xport_frame, 0, 0
};

NET_SESSION *session = net_session_open(&config, "https://directory.example.org");
if (session)
{
    net_session_poll(session);
    const NET_SESSION_VIEW *view = net_session_view(session);
    // consume the current view on the game thread
}
```

Replace the example endpoint and allowlist the game identifier on the service. In order, the configuration contains the game ID, four-byte room, packet and LAN signatures, nonzero protocol version, stage count, choice count (1–255), LAN discovery tag and port, field clock, manual handoff flag and fast recovery flag. For games without selection use one stage and one choice, both indexed by zero. Reserve 255 for an empty choice. Pick unique project identifiers and bump the protocol for incompatible codecs or rules. The clock must advance at FIELD_RATE even when local input is paused. Use `"lan"` as the endpoint on Windows to skip the directory.

For combined discovery, poll both sources while browsing and retain the source session for each room ID. `net_session_directory_ready` reports a successful Internet list response within the last six seconds, including an empty list. A failed list or pending retry clears readiness. Use it to choose the creation path before submitting a request. Avoid opening a second room after an ambiguous CREATE response. Continue polling the selected session after admission.

1. Open once and call `net_session_poll` regularly from one thread, including during scene loading and local menus. Opening queues the first list. Read the borrowed view after polling. Copy anything needed after the next mutation. Check busy, admitted, error and room compatibility. A queued request returning NET_OK still needs polling.
2. Call `net_session_refresh` to list again. Use `net_session_defaults` then set stage, maximum (1–8), score_limit, minutes, fill_bots and join_in_progress. Limits are unsigned 16-bit values on input. The application interprets zero limits and implements scoring, timing and bot behavior. Create with `net_session_create` or join by room ID with `net_session_join`. Use a zero token for fresh admission. The owner can change lobby settings with `net_session_configure` (null password preserves it). Session room names and passwords allow 32 printable ASCII characters each.
3. Call `net_session_select` with the local choice, name (16 characters) and ready flag. Render players and chat from the view. `net_session_chat` accepts up to 32 printable ASCII characters in the lobby and after finish, with a 30-field cooldown and 16 retained lines. When the host confirms a valid selection, set the internal ready flag automatically with `net_session_select(session, choice, name, 1)`. The session checks readiness for every player, including the host. Enable **Start Game** when the game rules and `net_session_can_start` permit it, then call `net_session_start` on that single press.
4. Prepare the indicated match and seed. Call `net_session_loaded` only after loading it. During late admission, a player with slot NET_SESSION_CAPACITY has no actor. The authority checks `net_session_player_loaded`, decides whether to resume with `net_session_resume_decision` and assigns a valid slot via `net_session_assign_slot`. Keep retained scores and gameplay bindings keyed by token, separate from the current connection generation.
5. On each fixed step call `net_session_step` with the match, increasing command serial and NET_SESSION_INPUT. Store successfully submitted local input in a ring of NET_SESSION_FRAME with tick and source[local] set to that serial. The command format uses two button masks, four packed axes and input type 2–5. The neutral input uses type 2 and centered axes. The host selects accepted commands. Prediction and deterministic game simulation remain application code. The optional motion stream is a replaceable 3D transform per slot. Games can skip it entirely.
6. After simulation publish a versioned checkpoint with `net_session_state_publish` or fill the exact requested bytes in `net_session_state_capture`. Maximum size is 16 MiB. Each peer drains compressed fragments independently. Apply complete states from `net_session_state_read` before the next poll. Reject invalid world data before changing live state. Call `net_session_state_applied` only after successful restoration.
7. Publish final scores, choices, names and winner with `net_session_finish`. Use `net_session_return` to acknowledge the result and return to the lobby. To disconnect request `net_session_leave`, drain pending admission/leave while polling and release with `net_session_close`. A direct close cancels outstanding work.

### Reliable fixed-step commands

For games which must consume every input, register `net_session_command_receiver` before starting. During a prepared match call `net_session_command_send` for a connected host/guest pair with the destination token, match, nonzero tick, input word and application checksum. Retry backpressure without advancing. Delivery runs inside poll on the reliable ordered channel, with sender identity taken from the link. Copy into a bounded game-owned window and return without reentering the session. Validate expected sender, tick sequence and checksum there. Freeze simulation while a required command is absent and retire the window on connection, epoch or match change. This input path is independent of the replaceable command stream. Use the targeted checkpoint API below to resume a running game.

### Reconnecting to an active match

The game serializes a complete, versioned checkpoint at a completed simulation tick. Include the match identity, participant bindings, scores, timers, RNG, active objects and any pending gameplay state needed for the next tick. Encode references as stable IDs. Validate the entire checkpoint and rebuild local references before committing. A motion frame or a log of inputs alone is insufficient.

1. Rejoin using the saved token and room ID. Fence the old generation, discard pre-disconnect prediction and command queues, then load the scene and call `net_session_loaded`. The owner verifies the returning identity, accepts an eligible pending player with `net_session_resume_decision`, checks `net_session_player_loaded` and restores the reserved slot with `net_session_assign_slot`. Wait for the roster to show the assigned slot and its loaded bit. A participant in `net_session_waiting_room` without a slot stays in the lobby until admitted. The API does not create an actor or grant a slot implicitly.
2. With `net_session_step`, mark the world dirty on slot restoration. Publish or capture immediately after the first completed step containing that binding, without waiting for the periodic snapshot interval. Keep local command serials distinct from world ticks.
3. For reliable fixed-step games register `net_session_command_receiver` and call `net_session_command_checkpoint(session, token, match, tick, data, size)` on the owner instead. Use a nonzero completed tick and at most 16 MiB. This copies one world for the specified loaded peer and queues it on the existing reliable fragment channel. No dummy steps or input history are needed. Do not mix the two simulation paths. Hold the fixed-step simulation at that boundary during synchronization and keep polling. NET_OK means queued. NET_ERROR_BACKPRESSURE means an earlier transfer is still pending. Do not enqueue the same checkpoint every poll.
4. The returning client polls `net_session_state_read`, applies the world once, resets interpolation and input history, aligns its simulation clock and calls `net_session_state_applied` only after successful restoration. Start with the next live tick. On failure discard the invalid world and request a fresh synchronization or leave cleanly. Replay of unacknowledged local inputs is reserved for ordinary prediction corrections within the current connection.
5. The owner checks `net_session_checkpoint_ack(session, token, match)` against the sent tick. Zero means no current confirmation. Also monitor the authority epoch and owner because automatic founder handback can complete in the same poll that receives the acknowledgement. Stop waiting on disconnect, ownership change or timeout. Recheck the roster and role before resuming. Never accept an ACK from an earlier connection as proof of the new restoration.

### Finishing a fixed-step match

Keep the command receiver registered. At the final completed tick, strictly later than any recovery checkpoint, the owner calls `net_session_state_publish` or `net_session_state_capture` with the full final world, then `net_session_finish` with the same match and tick, participant tokens and standings. Check both results. A targeted checkpoint cannot substitute for the final world sent to everyone. No synthetic `net_session_step` is needed. Reserve global publication in this mode for the terminal state. Continue polling through the normal result and `net_session_return` barrier.

### Validation, replay and ownership

Packet readers check the applicable signatures, version, epoch, sender, role, sequence, match, seed, sizes and slot identities. A reconnect uses the saved room ID, password and member token. A changed connection generation retires old links and their input/loading state. Use `net_session_connection` to fence application events too. Token possession is not authentication.

Before restoring a checkpoint call `net_session_replay_plan` with the history, capacity, local slot, last submitted serial, previous ACK, incoming source[local] and final-result flag. It rejects stale or future ACKs, overwritten histories, gaps and invalid local command types. A confirmed final result skips prediction. After successful world restore, seed all commands from restored input and call `net_session_replay` with a simulation callback. It replaces only the local command each step. Keep history stable through both calls. Suppress duplicate audio, UI, network sends and persistent effects during replay. A false callback stops replay. The application must recover its world on failure. Arbitrary events, object references, side effects and world serialization require game-specific validation and restoration.

The owner is room.directory.host. The founder is stable across owner changes. On host loss the service or LAN membership elects a successor and advances the epoch. The new owner must restore its last valid backup before advancing. Check `net_session_handoff_wait` before stepping and continue polling while it holds a published checkpoint. Default automatic handback waits for the returning founder to confirm matching lobby revisions and readiness or the exact applied live tick. LAN additionally checks mesh revision.

Set manual_handoff on every peer to disable automatic handback. The owner calls `net_session_transfer(session, token)` to nominate an online member, including the original founder. Zero cancels a pending selection before dispatch. Nomination is bound to the current connection generation. The same synchronization checks apply. Observe the actual host and epoch change in the view before changing simulation authority. Automatic election after disconnect remains enabled.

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

Use `net_session_peer_stats(session, token, &stats)` on the game thread to inspect a current session link without accessing its transport. Check for NET_OK before interpreting the route or counters. A missing link returns NET_EMPTY. An offline, stale or disconnected member cannot supply a current route.

`net_get_stats` exposes traffic and queue counters. `relay` is 0 for a known direct route, 1 for a known relayed route, and -1 when unavailable. No RTT is synthesized from another quantity. Direct users supply heartbeat and authority liveness. NET_SESSION manages these for its peers.

Call public operations and destruction from the game thread. Native callbacks only update bounded transport state. Browser promises check instance identity before using Wasm pointers; destroy cancels pending work. Do not keep peer pointers after destruction.

## Directory client

`net_directory_open(base_url, game)` copies the endpoint and game identifier. HTTPS is required; loopback HTTP with an explicit port is available for tests. The client uses asynchronous WinHTTP on Windows and fetch on Web. It does not change proxy, certificate validation or system settings, follow redirects, or persist credentials. The native directory backend requires the automatic proxy support provided by Windows 8.1 or later.

`net_directory_request` starts one operation. LIST uses no room ID or body; CREATE uses a JSON body and no room ID; all other operations use a room UUID and a JSON body. Request strings are copied before return. The event operation identifies the response. HTTP status, including 4xx/5xx, remains distinct from event.error, which describes transport/size failures. Successful response size includes a trailing nul. A short buffer preserves the response. After consuming it, start the next request or close the client. A request still awaiting consumption rejects another request with NET_ERROR_STATE.

JSON bodies are limited to 70,000 bytes, responses to 2 MiB and overall request time to 30 seconds. The API returns raw bounded JSON so game-specific metadata needs no second schema or RPC layer. Escape JSON strings at the caller boundary; never interpolate unescaped SDP or passwords. The directory cannot carry gameplay packets.

`net_directory_close` cancels outstanding work. Native request callbacks hold their own lifetime reference until handle closing; browser cancellation removes the instance before aborting fetch. No wait for the remote server occurs on the game thread.

## Typed room operations

Prefer `net_room_request` and `net_room_poll` for the supplied service. They share the NET_DIRECTORY owner with the low-level HTTP interface; do not mix the two polling interfaces on one client. This low-level interface is also used internally by NET_SESSION.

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

The first release permits 1–8 active participants, 64 retained identities per room and 64 rooms per game. Admission reserves a human seat immediately, before participant selection. Game-specific readiness, AI replacement, score/time settings and map availability remain client/host rules. Updates require the current host and matching revision/epoch so simultaneous admission cannot silently race match start or capacity reduction.

Member operations carry the caller's connection generation, SIGNAL also carries to_connection, and signal messages include the sender's connection. Missing request generations mean the first connection only. These public counters fence stale work within the selected token model; they add no impersonation protection. A generation never wraps; an exhausted counter rejects another admission.

Each sender increments id from 1. Retrying its latest accepted id is idempotent; older IDs and gaps return 409. Each recipient gets its own increasing sequence. Poll repeats messages until ack acknowledges their sequence; acknowledge only after successfully delivering them to net_signal. Queues hold at most 256 KiB of SDP per room and 64 messages per recipient; full queues return 429 without consuming the send ID. A new endpoint may need to cancel/rebuild its PeerConnections after an interrupted handshake.

Members renew presence through poll at the supplied 30-second heartbeat interval. After 90 seconds without service activity they become offline; the first remaining online member becomes the directory owner and its epoch increases. Gameplay timeout/election is separate and must synchronize directory ownership before publishing host-only settings. Returning founders are not promoted automatically before world synchronization; the current owner calls transfer when ready. All-offline rooms disappear from listings and expire after ten minutes without activity. Alarms and subsequent requests perform expiry.

With NET_SESSION_CONFIG.fast_recovery, playing sessions poll every second. The host includes recovery_epoch in its poll. A prepared guest with a loaded active slot includes it after two seconds without a new applied snapshot or confirmed simulation tick. A lobby spectator cannot claim fast recovery. For every game in GAMES, the directory accepts a claim against the current epoch after four seconds of host silence. Without a previous heartbeat for that epoch, the first claim starts the grace period. A successful claim increments the epoch and marks the former host offline. LAN uses four seconds of missing host heartbeats for prepared clients with a backup or confirmed live replica.

In fixed command games, call `net_session_command_confirmed(session, match, tick)` on the guest after comparing its live simulation with the host at the same nonzero tick. Only confirm a state the guest can resume independently. Repeating the same tick does not refresh the timeout. A match, seed, host, epoch, host connection or active slot change invalidates the confirmation. The call neither publishes a snapshot nor acknowledges a checkpoint. Continue to use a full addressed snapshot for reconnecting players. Snapshot clients that already call `net_session_state_applied` do not need this call.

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

The directory defaults to Cloudflare STUN. The GAMES allowlist controls discovery, private TURN issuance and fast recovery together. Each added game shares the provider quota. Set the Worker secret `TURNIX_API_TOKEN` with Wrangler's interactive secret prompt. Never put this value in client code or Wrangler configuration. With the secret configured, private room responses for two or more online players include temporary Turnix credentials. The directory requests a one-hour lifetime, reuses credentials per member and connection for 50 minutes in memory and retries after 15 seconds on failure. Public listings and /v1/ice never expose credentials. /health reports configuration only. Quota exhaustion or provider failure leaves direct ICE available. Remove the secret to disable new issuance.

Tools/tests cover the actual C backends, native/browser interoperation, directory cancellation/backpressure/status and real deployed API operations. Their results do not prove gameplay prediction, host migration, eight-player simulation, independent-network NAT traversal or final game delivery. Those are consuming-project acceptance checks.
