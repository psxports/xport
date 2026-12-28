#include <limits.h>
#include <string.h>

#include "net.h"

#if USE_NET

    #if defined(AP_WIN)
        #define WIN32_LEAN_AND_MEAN
        #include <windows.h>
        #include <rtc/rtc.h>
    #elif defined(AP_WEB)
        #include <emscripten.h>
    #else
        #error Networking requires Windows or Web
    #endif

typedef struct NET_QUEUED_EVENT
{
    struct NET_QUEUED_EVENT *next;
    NET_EVENT event;
    uint8 payload[];
} NET_QUEUED_EVENT;

struct NET_PEER
{
    NET_CONFIG config;
    NET_STATS stats;
    NET_QUEUED_EVENT *first, *last;
    uint32 opened;
    sint32 role, signal_sent, closing, fatal, error_reported;
    #if defined(AP_WIN)
    CRITICAL_SECTION mutex;
    sint32 connection, channels[NET_CHANNEL_COUNT];
    #endif
};

static void net_lock(NET_PEER *peer)
{
    #if defined(AP_WIN)
    EnterCriticalSection(&peer->mutex);
    #else
    (void)peer;
    #endif
}

static void net_unlock(NET_PEER *peer)
{
    #if defined(AP_WIN)
    LeaveCriticalSection(&peer->mutex);
    #else
    (void)peer;
    #endif
}

static void net_fail(NET_PEER *peer, sint32 error)
{
    net_lock(peer);
    if (!peer->closing && !peer->fatal)
    {
        peer->fatal = error;
        peer->stats.state = NET_FAILED;
    }
    net_unlock(peer);
}

static void net_enqueue(NET_PEER *peer, const NET_EVENT *event, const void *payload)
{
    NET_QUEUED_EVENT *queued;
    uint32 bytes = (uint32)sizeof(*queued) + event->size;
    net_lock(peer);
    if (peer->closing || peer->fatal)
    {
        net_unlock(peer);
        return;
    }
    if (bytes > peer->config.queue_bytes - peer->stats.queued_bytes)
    {
        if (event->kind == NET_EVENT_MESSAGE && event->channel == NET_UNRELIABLE)
            ++peer->stats.dropped_messages;
        else
        {
            peer->fatal = NET_ERROR_LIMIT;
            peer->stats.state = NET_FAILED;
        }
        net_unlock(peer);
        return;
    }
    queued = malloc(bytes);
    if (queued == NULL)
    {
        peer->fatal = NET_ERROR_MEMORY;
        peer->stats.state = NET_FAILED;
        net_unlock(peer);
        return;
    }
    queued->next = NULL;
    queued->event = *event;
    if (event->size != 0)
        memcpy(queued->payload, payload, event->size);
    if (peer->last != NULL)
        peer->last->next = queued;
    else
        peer->first = queued;
    peer->last = queued;
    peer->stats.queued_bytes += bytes;
    net_unlock(peer);
}

static void net_change_state(NET_PEER *peer, NET_STATE state)
{
    NET_EVENT event = {0};
    net_lock(peer);
    if (!peer->closing && !peer->fatal && peer->stats.state != state)
    {
        peer->stats.state = state;
        event.kind = NET_EVENT_STATE;
        event.state = state;
        net_enqueue(peer, &event, NULL);
    }
    net_unlock(peer);
}

static void net_channel_open(NET_PEER *peer, uint32 channel)
{
    net_lock(peer);
    peer->opened |= 1u << channel;
    if (peer->opened == (1u << NET_CHANNEL_COUNT) - 1)
        net_change_state(peer, NET_CONNECTED);
    net_unlock(peer);
}

static void net_receive(NET_PEER *peer, uint32 channel, const void *payload, uint32 size)
{
    NET_EVENT event = {0};
    if (channel >= NET_CHANNEL_COUNT || size > peer->config.message_limit)
    {
        net_fail(peer, NET_ERROR_LIMIT);
        return;
    }
    net_lock(peer);
    ++peer->stats.received_messages;
    peer->stats.received_bytes += size;
    event.kind = NET_EVENT_MESSAGE;
    event.channel = (NET_CHANNEL)channel;
    event.size = size;
    net_enqueue(peer, &event, payload);
    net_unlock(peer);
}

static void net_local_signal(NET_PEER *peer, const char *description, uint32 size)
{
    NET_EVENT event = {0};
    if (size == 0 || size > NET_SIGNAL_LIMIT || description[size - 1] != 0)
    {
        net_fail(peer, NET_ERROR_LIMIT);
        return;
    }
    net_lock(peer);
    if (!peer->signal_sent)
    {
        peer->signal_sent = 1;
        event.kind = NET_EVENT_SIGNAL;
        event.signal = peer->role == 1 ? NET_OFFER : NET_ANSWER;
        event.size = size;
        net_enqueue(peer, &event, description);
    }
    net_unlock(peer);
}

    #if defined(AP_WIN)

static uint32 net_native_peers;

static void RTC_API net_native_open(int channel, void *context)
{
    NET_PEER *peer = context;
    if (channel == peer->channels[NET_RELIABLE])
        net_channel_open(peer, NET_RELIABLE);
    else if (channel == peer->channels[NET_UNRELIABLE])
        net_channel_open(peer, NET_UNRELIABLE);
}

static void RTC_API net_native_closed(int channel, void *context)
{
    (void)channel;
    net_change_state(context, NET_DISCONNECTED);
}

static void RTC_API net_native_error(int channel, const char *message, void *context)
{
    (void)channel;
    (void)message;
    net_fail(context, NET_ERROR_TRANSPORT);
}

static void RTC_API net_native_message(int channel, const char *payload, int size, void *context)
{
    NET_PEER *peer = context;
    if (size < 0)
        net_fail(peer, NET_ERROR_ARGUMENT);
    else
        net_receive(peer, channel == peer->channels[NET_RELIABLE] ? NET_RELIABLE : NET_UNRELIABLE, payload, (uint32)size);
}

static void RTC_API net_native_state(int connection, rtcState state, void *context)
{
    NET_PEER *peer = context;
    (void)connection;
    if (state == RTC_FAILED)
        net_fail(peer, NET_ERROR_TRANSPORT);
    else if (state == RTC_DISCONNECTED || state == RTC_CLOSED)
        net_change_state(peer, state == RTC_CLOSED ? NET_CLOSED : NET_DISCONNECTED);
    else if (state == RTC_CONNECTED)
    {
        net_lock(peer);
        if (peer->opened == (1u << NET_CHANNEL_COUNT) - 1)
            net_change_state(peer, NET_CONNECTED);
        net_unlock(peer);
    }
}

static void RTC_API net_native_gathered(int connection, rtcGatheringState state, void *context)
{
    NET_PEER *peer = context;
    char *description;
    sint32 size;
    if (state != RTC_GATHERING_COMPLETE)
        return;
    size = rtcGetLocalDescription(connection, NULL, 0);
    if (size <= 0 || size > NET_SIGNAL_LIMIT)
    {
        net_fail(peer, NET_ERROR_LIMIT);
        return;
    }
    description = malloc((uint32)size);
    if (description == NULL)
    {
        net_fail(peer, NET_ERROR_MEMORY);
        return;
    }
    if (rtcGetLocalDescription(connection, description, size) > 0)
        net_local_signal(peer, description, (uint32)size);
    else
        net_fail(peer, NET_ERROR_TRANSPORT);
    free(description);
}

static char *net_encode_ice(const NET_ICE_SERVER *server)
{
    static const char digits[] = "0123456789ABCDEF";
    const char *host = strchr(server->url, ':') + 1;
    const char *credentials[2] = {server->username, server->password};
    uint32 size = (uint32)strlen(server->url) + 1, index, length;
    char *uri, *out;
    if (server->username == NULL)
    {
        uri = malloc(size);
        if (uri != NULL)
            memcpy(uri, server->url, size);
        return uri;
    }
    size += 3 * ((uint32)strlen(server->username) + (uint32)strlen(server->password)) + 2;
    uri = malloc(size);
    if (uri == NULL)
        return NULL;
    length = (uint32)(host - server->url);
    memcpy(uri, server->url, length);
    out = uri + length;
    for (index = 0; index < 2; ++index)
    {
        const uint8 *text = (const uint8 *)credentials[index];
        while (*text != 0)
        {
            uint32 character = *text++;
            if ((character >= 'a' && character <= 'z') || (character >= 'A' && character <= 'Z') || (character >= '0' && character <= '9') || character == '-' || character == '_' || character == '.' || character == '~')
                *out++ = (char)character;
            else
            {
                *out++ = '%';
                *out++ = digits[character >> 4];
                *out++ = digits[character & 15];
            }
        }
        *out++ = index == 0 ? ':' : '@';
    }
    strcpy(out, host);
    return uri;
}

static sint32 net_backend_create(NET_PEER *peer)
{
    rtcConfiguration configuration = {0};
    rtcDataChannelInit channel = {0};
    char *urls[NET_ICE_LIMIT] = {0};
    uint32 index;
    sint32 result = NET_ERROR_TRANSPORT;
    peer->connection = -1;
    for (index = 0; index < NET_CHANNEL_COUNT; ++index)
    {
        peer->channels[index] = -1;
    }
    for (index = 0; index < peer->config.ice_server_count; ++index)
    {
        urls[index] = net_encode_ice(&peer->config.ice_servers[index]);
        if (urls[index] == NULL)
            goto cleanup;
    }
    configuration.iceServers = (const char **)urls;
    configuration.iceServersCount = (sint32)peer->config.ice_server_count;
    configuration.iceTransportPolicy = peer->config.relay_only ? RTC_TRANSPORT_POLICY_RELAY : RTC_TRANSPORT_POLICY_ALL;
    configuration.disableAutoNegotiation = true;
    configuration.maxMessageSize = (sint32)peer->config.message_limit;
    if (net_native_peers == 0)
        rtcInitLogger(RTC_LOG_NONE, NULL);
    peer->connection = rtcCreatePeerConnection(&configuration);
    if (peer->connection < 0)
        goto cleanup;
    ++net_native_peers;
    rtcSetUserPointer(peer->connection, peer);
    if (rtcSetStateChangeCallback(peer->connection, net_native_state) < 0 || rtcSetGatheringStateChangeCallback(peer->connection, net_native_gathered) < 0)
        goto cleanup;
    channel.negotiated = true;
    channel.manualStream = true;
    channel.protocol = "xport.net.v1";
    for (index = 0; index < NET_CHANNEL_COUNT; ++index)
    {
        sint32 identifier;
        channel.stream = (uint16)index;
        channel.reliability.unordered = index == NET_UNRELIABLE;
        channel.reliability.unreliable = index == NET_UNRELIABLE;
        identifier = rtcCreateDataChannelEx(peer->connection, index == NET_RELIABLE ? "reliable" : "realtime", &channel);
        if (identifier < 0)
            goto cleanup;
        peer->channels[index] = identifier;
        if (rtcSetOpenCallback(identifier, net_native_open) < 0 || rtcSetClosedCallback(identifier, net_native_closed) < 0 || rtcSetErrorCallback(identifier, net_native_error) < 0 || rtcSetMessageCallback(identifier, net_native_message) < 0)
            goto cleanup;
    }
    result = NET_OK;
cleanup:
    for (index = 0; index < NET_ICE_LIMIT; ++index)
    {
        free(urls[index]);
    }
    return result;
}

static void net_backend_destroy(NET_PEER *peer)
{
    uint32 index;
    for (index = 0; index < NET_CHANNEL_COUNT; ++index)
    {
        if (peer->channels[index] >= 0)
            rtcDeleteDataChannel(peer->channels[index]);
    }
    if (peer->connection >= 0)
    {
        rtcDeletePeerConnection(peer->connection);
        if (--net_native_peers == 0)
            rtcCleanup();
    }
}

static sint32 net_backend_connect(NET_PEER *peer)
{
    return rtcSetLocalDescription(peer->connection, "offer") < 0 ? NET_ERROR_TRANSPORT : NET_OK;
}

static void net_backend_close(NET_PEER *peer)
{
    rtcClosePeerConnection(peer->connection);
}

static sint32 net_backend_signal(NET_PEER *peer, NET_SIGNAL signal, const char *payload)
{
    if (rtcSetRemoteDescription(peer->connection, payload, signal == NET_OFFER ? "offer" : "answer") < 0 || (signal == NET_OFFER && rtcSetLocalDescription(peer->connection, "answer") < 0))
        return NET_ERROR_TRANSPORT;
    return NET_OK;
}

static uint32 net_backend_buffered(NET_PEER *peer, NET_CHANNEL channel)
{
    sint32 buffered = rtcGetBufferedAmount(peer->channels[channel]);
    return buffered >= 0 ? (uint32)buffered : UINT_MAX;
}

static sint32 net_backend_send(NET_PEER *peer, NET_CHANNEL channel, const void *payload, uint32 size)
{
    static const char empty;
    return rtcSendMessage(peer->channels[channel], size != 0 ? payload : &empty, (sint32)size) < 0 ? NET_ERROR_TRANSPORT : NET_OK;
}

    #elif defined(AP_WEB)

EMSCRIPTEN_KEEPALIVE void net_web_state(NET_PEER *peer, sint32 state)
{
    if (state == NET_FAILED)
        net_fail(peer, NET_ERROR_TRANSPORT);
    else
        net_change_state(peer, (NET_STATE)state);
}

EMSCRIPTEN_KEEPALIVE void net_web_open(NET_PEER *peer, uint32 channel)
{
    net_channel_open(peer, channel);
}

EMSCRIPTEN_KEEPALIVE void net_web_message(NET_PEER *peer, uint32 channel, const void *payload, uint32 size)
{
    net_receive(peer, channel, payload, size);
}

EMSCRIPTEN_KEEPALIVE void net_web_description(NET_PEER *peer, const char *payload, uint32 size)
{
    net_local_signal(peer, payload, size);
}

EMSCRIPTEN_KEEPALIVE void net_web_route(NET_PEER *peer, sint32 relay)
{
    peer->stats.relay = relay;
}

// clang-format off
EM_JS(sint32, net_web_create, (NET_PEER * peer, const NET_ICE_SERVER *servers, uint32 count, sint32 relay, uint32 limit), {
    const sessions = Module['xportNet'] || (Module['xportNet'] = new Map());
    try
    {
        const iceServers = [];
        for (let index = 0; index < count; ++index)
        {
            const item = (servers >> 2) + index * 3;
            const entry = {urls : UTF8ToString(HEAPU32[item])};
            if (HEAPU32[item + 1])
            {
                entry.username = UTF8ToString(HEAPU32[item + 1]);
                entry.credential = UTF8ToString(HEAPU32[item + 2]);
            }
            iceServers.push(entry);
        }
        const pc = new RTCPeerConnection({iceServers, iceTransportPolicy : relay ? 'relay' : 'all'});
        const session = {pc, channels : [], descriptionSent : false};
        sessions.set(peer, session);
        const live = () => sessions.get(peer) === session;
        const fail = () =>
        {
            if (live())
                Module['_net_web_state'](peer, 4);
        };
        session.fail = fail;
        pc.onconnectionstatechange = () =>
        {
            if (!live())
                return;
            if (pc.connectionState === 'failed')
                fail();
            else if (pc.connectionState === 'disconnected')
                Module['_net_web_state'](peer, 3);
            else if (pc.connectionState === 'closed')
                Module['_net_web_state'](peer, 5);
            else if (pc.connectionState === 'connected') {
                if (session.channels.every(channel => channel.readyState === 'open')) Module['_net_web_state'](peer, 2);
                pc.getStats().then(report => {
                    if (!live()) return;
                    let pair;
                    for (const entry of report.values()) {
                        if (entry.type === 'transport' && entry.selectedCandidatePairId) pair = report.get(entry.selectedCandidatePairId);
                    }
                    if (!pair) return;
                    const local = report.get(pair.localCandidateId), remote = report.get(pair.remoteCandidateId);
                    if (local && remote) Module['_net_web_route'](peer, local.candidateType === 'relay' || remote.candidateType === 'relay' ? 1 : 0);
                }).catch(() => {});
            }
        };
        session.describe = () =>
        {
            if (!live() || session.descriptionSent || pc.iceGatheringState !== 'complete' || !pc.localDescription)
                return;
            const text = pc.localDescription.sdp;
            const size = lengthBytesUTF8(text) + 1;
            if (size > 65536)
            {
                fail();
                return;
            }
            const pointer = Module['_malloc'](size);
            if (!pointer)
            {
                fail();
                return;
            }
            try
            {
                stringToUTF8(text, pointer, size);
                session.descriptionSent = true;
                Module['_net_web_description'](peer, pointer, size);
            }
            finally
            {
                Module['_free'](pointer);
            }
        };
        pc.onicegatheringstatechange = session.describe;
        for (let index = 0; index < 2; ++index)
        {
            const options = {negotiated : true, id : index, protocol : 'xport.net.v1', ordered : index === 0};
            if (index === 1)
                options.maxRetransmits = 0;
            const channel = pc.createDataChannel(index === 0 ? 'reliable' : 'realtime', options);
            channel.binaryType = 'arraybuffer';
            channel.onopen = () =>
            {
                if (live())
                    Module['_net_web_open'](peer, index);
            };
            channel.onclose = () =>
            {
                if (live())
                    Module['_net_web_state'](peer, 3);
            };
            channel.onerror = fail;
            channel.onmessage = event =>
            {
                if (!live())
                    return;
                if (!(event.data instanceof ArrayBuffer) || event.data.byteLength > limit)
                {
                    fail();
                    return;
                }
                const bytes = new Uint8Array(event.data);
                const pointer = Module['_malloc'](bytes.length || 1);
                if (!pointer)
                {
                    fail();
                    return;
                }
                try
                {
                    HEAPU8.set(bytes, pointer);
                    Module['_net_web_message'](peer, index, pointer, bytes.length);
                }
                finally
                {
                    Module['_free'](pointer);
                }
            };
            session.channels.push(channel);
        }
        return 1;
    }
    catch (error)
    {
        const session = sessions.get(peer);
        sessions.delete(peer);
        if (session)
            session.pc.close();
        return -5;
    }
});

EM_JS(void, net_web_destroy, (NET_PEER * peer), {
    const sessions = Module['xportNet'];
    const session = sessions && sessions.get(peer);
    if (!session)
        return;
    sessions.delete(peer);
    for (const channel of session.channels)
        channel.close();
    session.pc.close();
});

EM_JS(void, net_web_close, (NET_PEER *peer), {
    const session = Module['xportNet'].get(peer);
    for (const channel of session.channels) channel.close();
    session.pc.close();
});

EM_JS(sint32, net_web_connect, (NET_PEER * peer), {
    const session = Module['xportNet'].get(peer);
    session.pc.createOffer()
        .then(description =>
                            {
                                if (Module['xportNet'].get(peer) === session)
                                    return session.pc.setLocalDescription(description);
                            })
        .then(session.describe)
        .catch(session.fail);
    return 1;
});

EM_JS(sint32, net_web_signal, (NET_PEER * peer, sint32 signal, const char *payload), {
    const session = Module['xportNet'].get(peer);
    session.pc.setRemoteDescription({type : signal === 0 ? 'offer' : 'answer', sdp : UTF8ToString(payload)})
        .then(async() =>
                        {
                            if (Module['xportNet'].get(peer) !== session || signal !== 0)
                                return;
                            const description = await session.pc.createAnswer();
                            if (Module['xportNet'].get(peer) === session)
                                await session.pc.setLocalDescription(description);
                        })
        .then(session.describe)
        .catch(session.fail);
    return 1;
});

EM_JS(uint32, net_web_buffered, (NET_PEER * peer, sint32 channel), {
    const session = Module['xportNet'].get(peer);
    return session.channels[channel].bufferedAmount;
});

EM_JS(sint32, net_web_send, (NET_PEER * peer, sint32 channel, const void *payload, uint32 size), {
    const session = Module['xportNet'].get(peer);
    try
    {
        session.channels[channel].send(HEAPU8.slice(payload, payload + size));
        return 1;
    }
    catch (error)
    {
        session.fail();
        return -5;
    }
});

// clang-format on

static sint32 net_backend_create(NET_PEER *peer)
{
    return net_web_create(peer, peer->config.ice_servers, peer->config.ice_server_count, peer->config.relay_only, peer->config.message_limit);
}

static void net_backend_destroy(NET_PEER *peer)
{
    net_web_destroy(peer);
}

static void net_backend_close(NET_PEER *peer)
{
    net_web_close(peer);
}

static sint32 net_backend_connect(NET_PEER *peer)
{
    return net_web_connect(peer);
}

static sint32 net_backend_signal(NET_PEER *peer, NET_SIGNAL signal, const char *payload)
{
    return net_web_signal(peer, signal, payload);
}

static uint32 net_backend_buffered(NET_PEER *peer, NET_CHANNEL channel)
{
    return net_web_buffered(peer, channel);
}

static sint32 net_backend_send(NET_PEER *peer, NET_CHANNEL channel, const void *payload, uint32 size)
{
    return net_web_send(peer, channel, payload, size);
}

    #endif

NET_PEER *net_create(const NET_CONFIG *config)
{
    NET_CONFIG selected = {0};
    NET_PEER *peer;
    uint32 index;
    if (config != NULL)
        selected = *config;
    if (selected.message_limit == 0)
        selected.message_limit = NET_MESSAGE_LIMIT;
    if (selected.queue_bytes == 0)
        selected.queue_bytes = 1024 * 1024;
    if (selected.send_buffer_limit == 0)
        selected.send_buffer_limit = 64 * 1024;
    if (selected.ice_server_count > NET_ICE_LIMIT || (selected.ice_server_count != 0 && selected.ice_servers == NULL) || selected.message_limit > NET_MESSAGE_LIMIT || selected.queue_bytes < NET_SIGNAL_LIMIT + sizeof(NET_QUEUED_EVENT) || selected.queue_bytes > 16 * 1024 * 1024 || selected.send_buffer_limit < selected.message_limit || selected.send_buffer_limit > INT_MAX || (selected.relay_only != 0 && selected.relay_only != 1))
        return NULL;
    for (index = 0; index < selected.ice_server_count; ++index)
    {
        const NET_ICE_SERVER *server = &selected.ice_servers[index];
        if (server->url == NULL || strlen(server->url) > 2048 || (strncmp(server->url, "stun:", 5) != 0 && strncmp(server->url, "turn:", 5) != 0 && strncmp(server->url, "turns:", 6) != 0) || (server->username == NULL) != (server->password == NULL) || (server->username != NULL && (strlen(server->username) > 256 || strlen(server->password) > 256)))
            return NULL;
    }
    peer = calloc(1, sizeof(*peer));
    if (peer == NULL)
        return NULL;
    peer->config = selected;
    peer->stats.relay = -1;
    #if defined(AP_WIN)
    InitializeCriticalSection(&peer->mutex);
    #endif
    if (net_backend_create(peer) != NET_OK)
    {
        net_destroy(peer);
        return NULL;
    }
    // backend configuration is copied before returning
    peer->config.ice_servers = NULL;
    peer->config.ice_server_count = 0;
    return peer;
}

sint32 net_connect(NET_PEER *peer)
{
    sint32 result;
    if (peer == NULL)
        return NET_ERROR_ARGUMENT;
    net_lock(peer);
    if (peer->role != 0 || peer->fatal)
    {
        net_unlock(peer);
        return NET_ERROR_STATE;
    }
    peer->role = 1;
    net_change_state(peer, NET_CONNECTING);
    net_unlock(peer);
    result = net_backend_connect(peer);
    if (result < 0)
        net_fail(peer, result);
    return result;
}

sint32 net_signal(NET_PEER *peer, NET_SIGNAL signal, const void *payload, uint32 size)
{
    sint32 result;
    if (peer == NULL || payload == NULL || size < 2 || size > NET_SIGNAL_LIMIT || (signal != NET_OFFER && signal != NET_ANSWER) || ((const char *)payload)[size - 1] != 0 || memchr(payload, 0, size - 1) != NULL)
        return NET_ERROR_ARGUMENT;
    net_lock(peer);
    if (peer->fatal || (signal == NET_OFFER ? peer->role != 0 : peer->role != 1))
    {
        net_unlock(peer);
        return NET_ERROR_STATE;
    }
    peer->role = signal == NET_OFFER ? 2 : 3;
    net_change_state(peer, NET_CONNECTING);
    net_unlock(peer);
    result = net_backend_signal(peer, signal, payload);
    if (result < 0)
        net_fail(peer, result);
    return result;
}

sint32 net_send(NET_PEER *peer, NET_CHANNEL channel, const void *payload, uint32 size)
{
    sint32 result;
    uint32 buffered;
    if (peer == NULL || (channel != NET_RELIABLE && channel != NET_UNRELIABLE) || (size != 0 && payload == NULL))
        return NET_ERROR_ARGUMENT;
    if (size > peer->config.message_limit)
        return NET_ERROR_LIMIT;
    net_lock(peer);
    result = peer->stats.state == NET_CONNECTED && !peer->fatal ? NET_OK : NET_ERROR_STATE;
    net_unlock(peer);
    if (result < 0)
        return result;
    buffered = net_backend_buffered(peer, channel);
    if (buffered > peer->config.send_buffer_limit || size > peer->config.send_buffer_limit - buffered)
        return NET_ERROR_BACKPRESSURE;
    result = net_backend_send(peer, channel, payload, size);
    if (result == NET_OK)
    {
        net_lock(peer);
        ++peer->stats.sent_messages;
        peer->stats.sent_bytes += size;
        net_unlock(peer);
    }
    else
        net_fail(peer, result);
    return result;
}

sint32 net_poll(NET_PEER *peer, NET_EVENT *event, void *payload, uint32 capacity)
{
    NET_QUEUED_EVENT *queued;
    if (peer == NULL || event == NULL || (capacity != 0 && payload == NULL))
        return NET_ERROR_ARGUMENT;
    memset(event, 0, sizeof(*event));
    net_lock(peer);
    if (peer->fatal)
    {
        if (peer->error_reported)
        {
            net_unlock(peer);
            return NET_EMPTY;
        }
        peer->error_reported = 1;
        event->kind = NET_EVENT_ERROR;
        event->state = NET_FAILED;
        event->error = peer->fatal;
        net_unlock(peer);
        // close from the polling thread, never from a transport callback
        net_backend_close(peer);
        return NET_OK;
    }
    queued = peer->first;
    if (queued == NULL)
    {
        net_unlock(peer);
        return NET_EMPTY;
    }
    *event = queued->event;
    if (event->size > capacity)
    {
        net_unlock(peer);
        return NET_ERROR_BUFFER;
    }
    if (event->size != 0)
        memcpy(payload, queued->payload, event->size);
    peer->first = queued->next;
    if (peer->first == NULL)
        peer->last = NULL;
    peer->stats.queued_bytes -= (uint32)sizeof(*queued) + event->size;
    free(queued);
    net_unlock(peer);
    return NET_OK;
}

void net_get_stats(NET_PEER *peer, NET_STATS *stats)
{
    uint32 index;
    if (peer == NULL || stats == NULL)
        return;
    net_lock(peer);
    *stats = peer->stats;
    net_unlock(peer);
    #if defined(AP_WIN)
    if (stats->state == NET_CONNECTED)
    {
        char local[2048], remote[2048];
        if (rtcGetSelectedCandidatePair(peer->connection, local, sizeof(local), remote, sizeof(remote)) >= 0)
            stats->relay = strstr(local, " typ relay") != NULL || strstr(remote, " typ relay") != NULL;
    }
    #endif
    for (index = 0; index < NET_CHANNEL_COUNT; ++index)
    {
        uint32 buffered = net_backend_buffered(peer, (NET_CHANNEL)index);
        if (buffered == UINT_MAX || buffered > UINT_MAX - stats->buffered_bytes)
        {
            stats->buffered_bytes = UINT_MAX;
            return;
        }
        stats->buffered_bytes += buffered;
    }
}

void net_destroy(NET_PEER *peer)
{
    NET_QUEUED_EVENT *queued;
    if (peer == NULL)
        return;
    net_lock(peer);
    peer->closing = 1;
    net_unlock(peer);
    net_backend_destroy(peer);
    while ((queued = peer->first) != NULL)
    {
        peer->first = queued->next;
        free(queued);
    }
    #if defined(AP_WIN)
    DeleteCriticalSection(&peer->mutex);
    #endif
    free(peer);
}

#endif
