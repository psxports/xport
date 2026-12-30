#ifndef _CRT_RAND_S
#define _CRT_RAND_S
#endif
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

// shared session protocol
#if defined(AP_WIN)
    #define NET_SESSION_LAN_ENABLED 1
#endif
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

enum
{
    NET_SESSION_STANDINGS_SIZE = 8 + NET_SESSION_CAPACITY * 22,
    NET_SESSION_METADATA_SIZE = 32,
    NET_SESSION_PACKET_SIZE = 2048,
    NET_SESSION_HELLO = 1,
    NET_SESSION_SNAPSHOT = 2,
    NET_SESSION_CHAT_MESSAGE = 3,
    NET_SESSION_LOADED = 4,
    NET_SESSION_COMMANDS = 5,
    NET_SESSION_TICK = 6,
    NET_SESSION_WORLD_MOTION = 7,
    NET_SESSION_WORLD_STATE = 8,
    NET_SESSION_RETURNED = 9,
    NET_SESSION_APPLIED = 10,
    NET_SESSION_DRAINED = 11,
    NET_SESSION_LOBBY_ACK = 12,
    NET_SESSION_FIXED_COMMAND = 13,
    NET_SESSION_CHUNK_WINDOW = 24,
    NET_SESSION_STATE_HEADER = 68,
    NET_SESSION_STATE_CHUNK = NET_MESSAGE_LIMIT - NET_SESSION_STATE_HEADER,
    NET_SESSION_STATE_BURST = 2,
    NET_SESSION_MOTION_RECORD = 82,
    NET_SESSION_COMMAND_HISTORY = 64,
    NET_SESSION_COMMAND_REDUNDANCY = 4,
    NET_SESSION_COMMAND_EXPIRY = 12,
    NET_SESSION_IDLE = 0xFFFFFFFF
};

typedef struct NET_SESSION_STATE_BUFFER
{
    uint32 references, tick, size, source[NET_SESSION_CAPACITY];
    uint8 data[];
} NET_SESSION_STATE_BUFFER;

typedef struct NET_SESSION_LINK
{
    NET_PEER *peer;
    uint32 token, connection, received, sent_revision, loaded_match, returned_match;
    uint64 chat_field;
    uint64 heartbeat, retry_offer;
    uint32 attempts;
    sint32 offer_received;
    uint32 advertised, lobby_revision, lobby_directory, mesh_revision;
    sint32 connected, hello;
    uint8 *signal;
    uint32 signal_size;
    NET_SIGNAL signal_kind;
    NET_SESSION_STATE_BUFFER *state;
    uint32 state_offset, state_tick, applied;
    uint32 sent_chunks, drained, received_chunks, reported;
} NET_SESSION_LINK;

typedef struct NET_SESSION_COMMAND
{
    uint32 tick;
    NET_SESSION_INPUT value;
} NET_SESSION_COMMAND;

struct NET_SESSION
{
    NET_SESSION_CONFIG config;
    NET_SESSION_VIEW view;
    NET_SESSION_COMMAND_RECEIVER receive_command;
    sint32 waiting_room;
    NET_DIRECTORY *directory;
    struct NET_SESSION_LAN *lan;
    NET_SESSION_LINK links[NET_SESSION_CAPACITY];
    NET_SESSION_PLAYER local;
    NET_SESSION_SETTINGS draft;
    char name[49], password[33], joining[37];
    uint32 successor, successor_connection;
    uint32 intent, resume_token, command, chat_sequence, loaded_match;
    uint32 returned_match, ending_tokens[NET_SESSION_CAPACITY];
    uint32 listing_count;
    uint64 listed_at;
    NET_SESSION_ROOM listing[NET_SESSION_ROOMS];
    uint64 next_request, next_snapshot, chat_field, membership_deadline, host_deadline;
    sint32 host_timeout;
    sint32 request_active, retry, publish_start, publish_finish, leave_after_admission, keep_password;
    uint8 metadata[NET_SESSION_METADATA_SIZE];
    uint8 signal[NET_SIGNAL_LIMIT];

    struct
    {
        NET_SESSION_STATE_BUFFER *latest, *incoming, *backup;
        uint32 received;
        uint64 applied_at;
    } state;

    struct
    {
        uint32 match, epoch, host, seed, step, received_step;
        uint32 handoff_tick;
        uint32 confirmed_tick, confirmed_slot, confirmed_connection;
        uint64 confirmed_at;
        uint64 handoff_deadline;
        sint32 transferring, fixed_checkpoint;
        uint32 tokens[NET_SESSION_CAPACITY], idle[NET_SESSION_CAPACITY];
        NET_SESSION_COMMAND pending[NET_SESSION_CAPACITY][NET_SESSION_COMMAND_HISTORY];
        NET_SESSION_FRAME frame;
        NET_SESSION_MOTION_FRAME motion;
    } stream;
};

static sint32 net_session_text(const char *text, uint32 limit, sint32 empty)
{
    uint32 index;
    if (text == NULL)
        return 0;
    for (index = 0; index <= limit; ++index)
    {
        uint8 character = (uint8)text[index];
        if (character == 0)
            return empty || index != 0;
        if (character != ' ' && !(character >= 'A' && character <= 'Z') && !(character >= 'a' && character <= 'z') && !(character >= '0' && character <= '9'))
            return 0;
    }
    return 0;
}

static sint32 net_session_settings_valid(const NET_SESSION *session, const NET_SESSION_SETTINGS *settings)
{
    return session != NULL && settings != NULL && settings->stage < session->config.stages && settings->maximum >= 1 && settings->maximum <= NET_SESSION_CAPACITY && settings->score_limit <= 65535 && settings->minutes <= 65535 && (settings->fill_bots == 0 || settings->fill_bots == 1) && (settings->join_in_progress == 0 || settings->join_in_progress == 1);
}

void net_session_defaults(NET_SESSION_SETTINGS *settings)
{
    *settings = (NET_SESSION_SETTINGS){0, NET_SESSION_CAPACITY, 0, 0, 0, 1};
}

static void net_session_put(uint8 *data, uint32 value)
{
    data[0] = (uint8)value;
    data[1] = (uint8)(value >> 8);
    data[2] = (uint8)(value >> 16);
    data[3] = (uint8)(value >> 24);
}

static uint32 net_session_get(const uint8 *data)
{
    return data[0] | (uint32)data[1] << 8 | (uint32)data[2] << 16 | (uint32)data[3] << 24;
}

static void net_session_state_release(NET_SESSION_STATE_BUFFER *state)
{
    if (state != NULL && !--state->references)
        free(state);
}

static void net_session_state_clear(NET_SESSION *session)
{
    uint32 index;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_LINK *link = &session->links[index];
        net_session_state_release(link->state);
        link->state = NULL;
        link->sent_chunks = link->drained = link->received_chunks = link->reported = 0;
        link->state_offset = link->state_tick = link->applied = 0;
    }
    net_session_state_release(session->state.backup);
    net_session_state_release(session->state.latest);
    net_session_state_release(session->state.incoming);
    memset(&session->state, 0, sizeof(session->state));
}

static void net_session_metadata(const NET_SESSION *session, uint8 *data, const NET_SESSION_SETTINGS *settings)
{
    memcpy(data, session->config.metadata_tag, 4);
    net_session_put(data + 4, session->config.protocol);
    net_session_put(data + 8, settings->stage);
    net_session_put(data + 12, settings->maximum);
    net_session_put(data + 16, settings->score_limit);
    net_session_put(data + 20, settings->minutes);
    net_session_put(data + 24, (uint32)settings->fill_bots);
    net_session_put(data + 28, (uint32)settings->join_in_progress);
}

static sint32 net_session_read_room(const NET_SESSION *session, NET_SESSION_ROOM *room, const NET_ROOM_INFO *info)
{
    const uint8 *data = info->data;
    NET_SESSION_SETTINGS settings;
    memset(room, 0, sizeof(*room));
    room->directory = *info;
    if (!info->compatible || info->data_size != NET_SESSION_METADATA_SIZE || memcmp(data, session->config.metadata_tag, 4) || net_session_get(data + 4) != session->config.protocol)
        return 0;
    settings.stage = net_session_get(data + 8);
    settings.maximum = net_session_get(data + 12);
    settings.score_limit = net_session_get(data + 16);
    settings.minutes = net_session_get(data + 20);
    settings.fill_bots = (sint32)net_session_get(data + 24);
    settings.join_in_progress = (sint32)net_session_get(data + 28);
    if (!net_session_settings_valid(session, &settings) || settings.maximum != info->maximum || settings.join_in_progress != info->join_in_progress)
        return 0;
    room->settings = settings;
    room->compatible = 1;
    return 1;
}

uint32 net_session_connection(const NET_SESSION *session, uint32 token)
{
    const NET_ROOM_INFO *room = &session->view.room.directory;
    uint32 index;
    for (index = 0; index < room->member_count; ++index)
    {
        if (room->members[index] == token && room->online[index])
            return room->connections[index];
    }
    return 0;
}

sint32 net_session_peer_stats(const NET_SESSION *session, uint32 token, NET_STATS *stats)
{
    if (!session || !token || !stats)
        return NET_ERROR_ARGUMENT;
    *stats = (NET_STATS){0};
    stats->relay = -1;
    uint32 generation = net_session_connection(session, token);
    if (!session->view.admitted || !generation)
        return NET_ERROR_STATE;
    for (uint32 idx = 0; idx < NET_SESSION_CAPACITY; ++idx)
    {
        const NET_SESSION_LINK *link = &session->links[idx];
        if (link->token == token && link->connection == generation && link->connected && link->peer)
        {
            net_get_stats(link->peer, stats);
            return stats->state == NET_CONNECTED ? NET_OK : NET_ERROR_STATE;
        }
    }
    return NET_EMPTY;
}

static void net_session_link_close(NET_SESSION_LINK *link)
{
    net_destroy(link->peer);
    free(link->signal);
    net_session_state_release(link->state);
    memset(link, 0, sizeof(*link));
}

static void net_session_error(NET_SESSION *session, const char *message)
{
    snprintf(session->view.error, sizeof(session->view.error), "%s", message);
}

#if NET_SESSION_LAN_ENABLED
static sint32 net_session_lan_open(NET_SESSION *session);
static void net_session_lan_message(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size);
#endif

NET_SESSION *net_session_open(const NET_SESSION_CONFIG *config, const char *endpoint)
{
    NET_SESSION *session;
    if (!config || !config->clock || !config->game || !endpoint || !config->protocol || !config->stages || !config->choices || config->choices > 255)
        return NULL;
    session = calloc(1, sizeof(*session));
    if (session == NULL)
        return NULL;
    session->config = *config;
#if NET_SESSION_LAN_ENABLED
    if (endpoint != NULL && !strcmp(endpoint, "lan"))
    {
        if (!net_session_lan_open(session))
        {
            free(session);
            return NULL;
        }
    }
    else
#endif
        session->directory = net_directory_open(endpoint, config->game);
    if (session->directory == NULL && session->lan == NULL)
    {
        free(session);
        return NULL;
    }
    net_session_defaults(&session->draft);
    session->intent = NET_DIRECTORY_LIST;
    session->local.choice = 0;
    memcpy(session->local.name, "PLAYER", 7);
    return session;
}

const NET_SESSION_VIEW *net_session_view(const NET_SESSION *session)
{
    return &session->view;
}

static sint32 net_session_queue(NET_SESSION *session, uint32 operation)
{
    if (session == NULL || (session->intent != NET_SESSION_IDLE && session->intent != NET_DIRECTORY_LIST) || session->retry || session->view.busy)
        return NET_ERROR_STATE;
    session->intent = operation;
    session->view.busy = operation != NET_DIRECTORY_LIST;
    session->view.error[0] = '\0';
    return NET_OK;
}

sint32 net_session_directory_ready(const NET_SESSION *session)
{
    return session && session->directory && !session->view.admitted && !session->retry && session->listed_at && session->config.clock() + 1 - session->listed_at <= FIELD_RATE * 6;
}

sint32 net_session_refresh(NET_SESSION *session)
{
    if (session == NULL || session->view.admitted)
        return NET_ERROR_STATE;
    return net_session_queue(session, NET_DIRECTORY_LIST);
}

static sint32 net_session_options(NET_SESSION *session, uint32 operation, const char *name, const char *password, const NET_SESSION_SETTINGS *settings)
{
    sint32 result;
    if (!net_session_text(name, 32, 0) || (password == NULL ? operation != NET_DIRECTORY_UPDATE : !net_session_text(password, 32, 1)) || !net_session_settings_valid(session, settings))
        return NET_ERROR_ARGUMENT;
    if (session == NULL || (operation == NET_DIRECTORY_CREATE ? session->view.admitted : !session->view.admitted || session->view.room.directory.host != session->view.token || session->view.room.directory.playing))
        return NET_ERROR_STATE;
    result = net_session_queue(session, operation);
    if (result != NET_OK)
        return result;
    snprintf(session->name, sizeof(session->name), "%s", name);
    session->keep_password = password == NULL;
    if (password != NULL)
        snprintf(session->password, sizeof(session->password), "%s", password);
    session->draft = *settings;
    return NET_OK;
}

sint32 net_session_create(NET_SESSION *session, const char *name, const char *password, const NET_SESSION_SETTINGS *settings)
{
    return net_session_options(session, NET_DIRECTORY_CREATE, name, password, settings);
}

sint32 net_session_configure(NET_SESSION *session, const char *name, const char *password, const NET_SESSION_SETTINGS *settings)
{
    return net_session_options(session, NET_DIRECTORY_UPDATE, name, password, settings);
}

sint32 net_session_join(NET_SESSION *session, const char *room, const char *password, uint32 token)
{
    sint32 result;
    if (room == NULL || strlen(room) != 36 || !net_session_text(password, 32, 1))
        return NET_ERROR_ARGUMENT;
    if (session == NULL || session->view.admitted)
        return NET_ERROR_STATE;
    result = net_session_queue(session, NET_DIRECTORY_JOIN);
    if (result == NET_OK)
    {
        memcpy(session->joining, room, sizeof(session->joining));
        snprintf(session->password, sizeof(session->password), "%s", password);
        session->resume_token = token;
        session->local.ready = 0;
    }
    return result;
}

sint32 net_session_select(NET_SESSION *session, uint32 choice, const char *name, sint32 ready)
{
    uint32 index;
    if (session == NULL || choice >= session->config.choices || !net_session_text(name, NET_SESSION_NAME_LIMIT, 0) || (ready != 0 && ready != 1))
        return NET_ERROR_ARGUMENT;
    if (session->view.room.directory.playing)
    {
        for (index = 0; index < session->view.player_count; ++index)
        {
            const NET_SESSION_PLAYER *player = &session->view.players[index];
            if (player->token == session->view.token && player->ready)
                return NET_ERROR_STATE;
        }
    }
    session->local.choice = choice;
    session->local.ready = ready;
    memset(session->local.name, 0, sizeof(session->local.name));
    memcpy(session->local.name, name, strlen(name));
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        session->links[index].hello = 0;
    }
    return NET_OK;
}

static NET_SESSION_PLAYER *net_session_player(NET_SESSION_VIEW *view, uint32 token)
{
    uint32 index;
    for (index = 0; index < view->player_count; ++index)
    {
        if (view->players[index].token == token)
            return &view->players[index];
    }
    return NULL;
}

static void net_session_host_roster(NET_SESSION *session)
{
    NET_SESSION_VIEW *view = &session->view;
    NET_SESSION_PLAYER next[NET_SESSION_CAPACITY] = {0};
    const NET_ROOM_INFO *room = &view->room.directory;
    uint32 index, count = 0, used = 0;
    if (room->host != view->token)
        return;
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        if (player->slot < NET_SESSION_CAPACITY && net_session_connection(session, player->token))
            used |= 1u << player->slot;
    }
    for (index = 0; index < room->member_count && count < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_PLAYER *previous;
        uint32 token = room->members[index];
        if (!room->online[index])
            continue;
        previous = net_session_player(view, token);
        if (token == view->token)
        {
            next[count] = session->local;
            next[count].token = token;
            if (previous != NULL)
                next[count].slot = previous->slot;
        }
        else if (previous != NULL)
            next[count] = *previous;
        else
        {
            next[count].token = token;
            memcpy(next[count].name, "PLAYER", 7);
        }
        // freeze the starting roster when the directory commits start
        if (previous == NULL && room->playing)
            next[count].slot = NET_SESSION_CAPACITY;
        else if (previous == NULL || (previous->slot == NET_SESSION_CAPACITY && !room->playing))
        {
            uint32 slot = 0;
            while (slot < NET_SESSION_CAPACITY && (used & (1u << slot)))
            {
                ++slot;
            }
            if (slot == NET_SESSION_CAPACITY)
                break;
            next[count].resume = 0;
            next[count].slot = slot;
            used |= 1u << slot;
        }
        ++count;
    }
    if (view->player_count != count || memcmp(view->players, next, sizeof(next)))
    {
        memcpy(view->players, next, sizeof(next));
        view->player_count = count;
        ++view->revision;
    }
}

static uint32 net_session_header(NET_SESSION *session, uint8 *data, uint32 kind, uint32 sequence)
{
    memcpy(data, session->config.packet_tag, 4);
    net_session_put(data + 4, session->config.protocol);
    net_session_put(data + 8, kind);
    net_session_put(data + 12, session->view.room.directory.epoch);
    net_session_put(data + 16, sequence);
    return 20;
}

static NET_SESSION_INPUT net_session_neutral(void)
{
    return (NET_SESSION_INPUT){0, 0, 0x80808080, 2};
}

static sint32 net_session_command_valid(const NET_SESSION_INPUT *command)
{
    return command != NULL && command->type >= 2 && command->type <= 5;
}

static void net_session_stream_sync(NET_SESSION *session)
{
    const NET_SESSION_VIEW *view = &session->view;
    uint32 tokens[NET_SESSION_CAPACITY] = {0}, index, mask = 0;
    if (session->stream.match != view->match || session->stream.epoch != view->room.directory.epoch || session->stream.host != view->room.directory.host || session->stream.seed != view->seed)
    {
        NET_SESSION_STATE_BUFFER *backup = NULL;
        if (view->prepared && view->token == view->room.directory.host && session->stream.match == view->match && session->stream.seed == view->seed && session->stream.epoch != view->room.directory.epoch)
        {
            backup = session->state.backup;
            session->state.backup = NULL;
        }
        net_session_state_clear(session);
        // a promoted participant can relay an already applied final world
        if (backup != NULL && view->finished == backup->tick)
            session->state.latest = backup;
        else
            session->state.backup = backup;
        memset(&session->stream, 0, sizeof(session->stream));
        session->stream.match = view->match;
        session->stream.epoch = view->room.directory.epoch;
        session->stream.host = view->room.directory.host;
        session->stream.seed = view->seed;
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            session->stream.frame.commands[index] = net_session_neutral();
        }
    }
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        if (player->slot < NET_SESSION_CAPACITY && player->ready && (view->loaded & (1u << player->slot)))
        {
            tokens[player->slot] = player->token;
            mask |= 1u << player->slot;
        }
    }
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        if (session->stream.tokens[index] != tokens[index])
        {
            if (session->stream.tokens[index] == view->token)
                session->stream.confirmed_tick = 0;
            memset(session->stream.pending[index], 0, sizeof(session->stream.pending[index]));
            session->stream.frame.source[index] = session->stream.idle[index] = 0;
            session->stream.frame.commands[index] = net_session_neutral();
            session->stream.tokens[index] = tokens[index];
        }
    }
    session->stream.frame.mask = mask;
}

static void net_session_command_write(uint8 *data, uint32 tick, const NET_SESSION_INPUT *command)
{
    net_session_put(data, tick);
    net_session_put(data + 4, command->buttons | (uint32)command->raw_buttons << 16);
    net_session_put(data + 8, command->axes);
    data[12] = (uint8)command->type;
    data[13] = (uint8)((uint16)command->type >> 8);
}

static NET_SESSION_COMMAND net_session_command_read(const uint8 *data)
{
    uint32 buttons = net_session_get(data + 4);
    NET_SESSION_COMMAND result;
    result.tick = net_session_get(data);
    result.value = (NET_SESSION_INPUT){(uint16)buttons, (uint16)(buttons >> 16), net_session_get(data + 8), (sint16)(data[12] | (uint16)data[13] << 8)};
    return result;
}

static void net_session_command_store(NET_SESSION *session, uint32 slot, const NET_SESSION_COMMAND *command)
{
    NET_SESSION_COMMAND *entry = &session->stream.pending[slot][command->tick % NET_SESSION_COMMAND_HISTORY];
    if ((sint32)(command->tick - session->stream.frame.source[slot]) <= 0 || (entry->tick && (sint32)(command->tick - entry->tick) <= 0))
        return;
    *entry = *command;
}

static sint32 net_session_motion_valid(NET_SESSION *session, const NET_SESSION_MOTION_FRAME *frame)
{
    uint32 slot, count = 0;
    if (!frame->tick || (frame->mask & ~255u))
        return 0;
    for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
    {
        const NET_SESSION_MOTION *actor = &frame->actors[slot];
        const NET_SESSION_PLAYER *player;
        if (!(frame->mask & (1u << slot)))
            continue;
        if (++count > session->view.room.settings.maximum)
            return 0;
        if (actor->choice >= session->config.choices || !(actor->entity >> NET_SESSION_ENTITY_BITS) || (actor->entity & NET_SESSION_ENTITY_SLOTS) != slot + 1)
            return 0;
        if (!actor->token)
        {
            uint32 player_index;
            if (!session->view.room.settings.fill_bots)
                return 0;
            for (player_index = 0; player_index < session->view.player_count; ++player_index)
            {
                if (session->view.players[player_index].slot == slot)
                    return 0;
            }
            continue;
        }
        player = net_session_player(&session->view, actor->token);
        if (player == NULL || player->slot != slot || player->choice != actor->choice || !player->ready)
            return 0;
    }
    return 1;
}

static void net_session_receive_motion(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size, uint32 sequence)
{
    NET_SESSION_MOTION_FRAME frame = {0};
    uint32 slot, axis, row, column, offset = 32;
    if (link->token != session->view.room.directory.host || size != 32 + NET_SESSION_CAPACITY * NET_SESSION_MOTION_RECORD || (sint32)(sequence - session->stream.motion.tick) <= 0)
        return;
    frame.tick = sequence;
    frame.mask = net_session_get(data + 28);
    for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
    {
        NET_SESSION_MOTION *actor = &frame.actors[slot];
        frame.source[slot] = net_session_get(data + offset);
        actor->entity = net_session_get(data + offset + 4);
        actor->token = net_session_get(data + offset + 8);
        actor->choice = net_session_get(data + offset + 12);
        if ((frame.mask & (1u << slot)) && ((actor->token == session->view.token && (sint32)(frame.source[slot] - session->stream.step) > 0) || ((session->stream.motion.mask & (1u << slot)) && actor->token == session->stream.motion.actors[slot].token && (sint32)(frame.source[slot] - session->stream.motion.source[slot]) < 0)))
            return;
        for (axis = 0; axis < 3; ++axis)
        {
            actor->position[axis] = (sint32)net_session_get(data + offset + 16 + axis * 4);
            actor->center[axis] = (sint32)net_session_get(data + offset + 28 + axis * 4);
            actor->velocity[axis] = (sint32)net_session_get(data + offset + 40 + axis * 4);
            actor->spin[axis] = (sint32)net_session_get(data + offset + 52 + axis * 4);
        }
        offset += 64;
        for (row = 0; row < 3; ++row)
        {
            for (column = 0; column < 3; ++column)
            {
                actor->rotation[row][column] = (sint16)(data[offset] | (uint16)data[offset + 1] << 8);
                offset += 2;
            }
        }
    }
    if (net_session_motion_valid(session, &frame))
        session->stream.motion = frame;
}

sint32 net_session_motion_publish(NET_SESSION *session, uint32 match, const NET_SESSION_MOTION_FRAME *frame)
{
    uint8 packet[32 + NET_SESSION_CAPACITY * NET_SESSION_MOTION_RECORD];
    uint32 slot, axis, row, column, offset = 32;
    if (session == NULL || frame == NULL)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || session->view.token != session->view.room.directory.host || !session->view.prepared || !match || match != session->view.match || session->loaded_match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    if (!net_session_motion_valid(session, frame))
        return NET_ERROR_ARGUMENT;
    if (frame->tick != session->stream.step || (sint32)(frame->tick - session->stream.motion.tick) <= 0)
        return NET_ERROR_STATE;
    net_session_header(session, packet, NET_SESSION_WORLD_MOTION, frame->tick);
    net_session_put(packet + 20, match);
    net_session_put(packet + 24, session->view.seed);
    net_session_put(packet + 28, frame->mask);
    for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
    {
        const NET_SESSION_MOTION *actor = &frame->actors[slot];
        net_session_put(packet + offset, session->stream.frame.source[slot]);
        net_session_put(packet + offset + 4, actor->entity);
        net_session_put(packet + offset + 8, actor->token);
        net_session_put(packet + offset + 12, actor->choice);
        for (axis = 0; axis < 3; ++axis)
        {
            net_session_put(packet + offset + 16 + axis * 4, (uint32)actor->position[axis]);
            net_session_put(packet + offset + 28 + axis * 4, (uint32)actor->center[axis]);
            net_session_put(packet + offset + 40 + axis * 4, (uint32)actor->velocity[axis]);
            net_session_put(packet + offset + 52 + axis * 4, (uint32)actor->spin[axis]);
        }
        offset += 64;
        for (row = 0; row < 3; ++row)
        {
            for (column = 0; column < 3; ++column)
            {
                uint16 value = (uint16)actor->rotation[row][column];
                packet[offset++] = (uint8)value;
                packet[offset++] = (uint8)(value >> 8);
            }
        }
    }
    session->stream.motion = *frame;
    memcpy(session->stream.motion.source, session->stream.frame.source, sizeof(session->stream.motion.source));
    for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
    {
        NET_SESSION_LINK *link = &session->links[slot];
        if (link->connected)
            net_send(link->peer, NET_UNRELIABLE, packet, sizeof(packet));
    }
    return NET_OK;
}

sint32 net_session_motion_read(NET_SESSION *session, uint32 match, NET_SESSION_MOTION_FRAME *frame)
{
    if (session == NULL || frame == NULL)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || !session->view.room.directory.playing || !session->view.prepared || !match || match != session->view.match || session->loaded_match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    if (!session->stream.motion.tick)
        return NET_EMPTY;
    *frame = session->stream.motion;
    return NET_OK;
}

static sint32 net_session_state_store(NET_SESSION *session, uint32 match, uint32 tick, const uint8 *data, uint32 size, NET_SESSION_STATE_WRITER writer)
{
    NET_SESSION_STATE_BUFFER *state;
    if (session == NULL || (data == NULL && writer == NULL) || !size || size > NET_SESSION_STATE_LIMIT || !tick)
        return NET_ERROR_ARGUMENT;
    if (session->view.finished || !session->view.admitted || !session->view.room.directory.playing || !session->view.seed || session->view.token != session->view.room.directory.host || !session->view.prepared || !match || match != session->view.match || session->loaded_match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    // fixed commands have no per-tick step call to advance the final world
    sint32 fixed = session->receive_command && !session->stream.frame.tick;
    if (fixed ? (session->stream.transferring || tick <= session->stream.step) : (session->stream.fixed_checkpoint || tick != session->stream.step))
        return NET_ERROR_STATE;
    if (session->state.latest != NULL && (sint32)(tick - session->state.latest->tick) <= 0)
        return NET_ERROR_STATE;
    state = malloc(sizeof(*state) + size);
    if (state == NULL)
        return NET_ERROR_MEMORY;
    state->references = 1;
    state->tick = tick;
    state->size = size;
    memcpy(state->source, session->stream.frame.source, sizeof(state->source));
    if (writer == NULL)
        memcpy(state->data, data, size);
    else if (writer(state->data, size) != size)
    {
        net_session_state_release(state);
        return NET_ERROR_STATE;
    }
    if (fixed)
    {
        session->stream.step = tick;
        session->stream.fixed_checkpoint = 1;
    }
    net_session_state_release(session->state.latest);
    session->state.latest = state;
    return NET_OK;
}

sint32 net_session_state_publish(NET_SESSION *session, uint32 match, uint32 tick, const uint8 *data, uint32 size)
{
    return net_session_state_store(session, match, tick, data, size, NULL);
}

sint32 net_session_state_capture(NET_SESSION *session, uint32 match, uint32 tick, uint32 size, NET_SESSION_STATE_WRITER writer)
{
    return net_session_state_store(session, match, tick, NULL, size, writer);
}

sint32 net_session_transfer(NET_SESSION *session, uint32 token)
{
    if (!session || !session->config.manual_handoff || !session->view.admitted || session->view.token != session->view.room.directory.host || session->stream.transferring || (session->view.room.directory.playing && session->view.finished))
        return NET_ERROR_STATE;
    uint32 connection = token ? net_session_connection(session, token) : 0;
    if (token && (!connection || token == session->view.token))
        return NET_ERROR_ARGUMENT;
    session->successor = token;
    session->successor_connection = connection;
    return NET_OK;
}

static uint32 net_session_successor(const NET_SESSION *session)
{
    if (!session->config.manual_handoff)
        return session->view.room.directory.founder;
    if (session->successor && net_session_connection(session, session->successor) == session->successor_connection)
        return session->successor;
    return 0;
}

sint32 net_session_handoff_wait(NET_SESSION *session, uint64 field)
{
    const NET_SESSION_VIEW *view = &session->view;
    uint32 tick = session->stream.step;
    if (view->finished || view->token != view->room.directory.host || view->token == net_session_successor(session))
        return 0;
    if (session->stream.transferring)
        return 1;
    if (!tick || (!session->stream.fixed_checkpoint && (session->state.latest == NULL || session->state.latest->tick != tick)))
        return 0;
    for (uint32 index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        const NET_SESSION_LINK *link = &session->links[index];
        if (session->lan && link->mesh_revision != view->room.directory.revision)
            continue;
        if (link->connected && link->token == net_session_successor(session) && link->loaded_match == view->match && link->applied && tick - link->applied <= FIELD_RATE * 3)
        {
            // hold one published world while the successor confirms it
            if (session->stream.handoff_tick != tick)
            {
                session->stream.handoff_tick = tick;
                session->stream.handoff_deadline = field + FIELD_RATE * 3;
            }
            return field < session->stream.handoff_deadline;
        }
    }
    return 0;
}

void net_session_state_applied(NET_SESSION *session, uint32 tick)
{
    NET_SESSION_STATE_BUFFER *state = session->state.latest;
    if (session->view.token == session->view.room.directory.host)
    {
        if (session->state.backup != NULL && session->state.backup->tick == tick)
        {
            session->stream.step = tick;
            net_session_state_release(session->state.backup);
            session->state.backup = NULL;
        }
        return;
    }
    if (state == NULL || state->tick != tick || session->state.backup == state)
        return;
    ++state->references;
    net_session_state_release(session->state.backup);
    session->state.backup = state;
    session->state.applied_at = session->config.clock();
}

sint32 net_session_state_read(NET_SESSION *session, uint32 match, NET_SESSION_STATE *state)
{
    const NET_SESSION_STATE_BUFFER *latest;
    if (session == NULL || state == NULL)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || !session->view.room.directory.playing || !session->view.prepared || !match || match != session->view.match || session->loaded_match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    latest = session->view.token == session->view.room.directory.host && session->state.backup != NULL ? session->state.backup : session->state.latest;
    if (latest == NULL)
        return NET_EMPTY;
    state->data = latest->data;
    state->size = latest->size;
    state->tick = latest->tick;
    memcpy(state->source, latest->source, sizeof(state->source));
    return NET_OK;
}

/* independent fragments keep slow peers and recovering hosts stateless */
static uint32 net_session_pack(uint8 *out, const uint8 *data, uint32 size)
{
    uint16 table[4096] = {0};
    uint32 pos = 0, used = 0, literal = 0;
    while (pos < size)
    {
        uint32 length = 0, distance = 0;
        if (size - pos >= 4)
        {
            uint32 key = (net_session_get(data + pos) * 2654435761u) >> 20;
            uint32 previous = table[key];
            table[key] = (uint16)(pos + 1);
            if (previous)
            {
                distance = pos + 1 - previous;
                while (length < 131 && length < size - pos && data[pos + length] == data[pos + length - distance])
                {
                    ++length;
                }
            }
        }
        if (length >= 4)
        {
            if (used + 3 >= size)
                return 0;
            out[used++] = (uint8)(128 + length - 4);
            out[used++] = (uint8)distance;
            out[used++] = (uint8)(distance >> 8);
            pos += length;
            literal = 0;
        }
        else
        {
            if (used + 1 + !literal >= size)
                return 0;
            if (!literal)
                ++used;
            out[used - 1 - literal] = (uint8)literal;
            out[used++] = data[pos++];
            literal = (literal + 1) & 127;
        }
    }
    return used;
}

static sint32 net_session_unpack(uint8 *out, uint32 count, const uint8 *data, uint32 size)
{
    uint32 used = 0, pos = 0;
    while (pos < size)
    {
        uint32 code = data[pos++], length = (code & 127) + (code < 128 ? 1 : 4);
        if (length > count - used)
            return 0;
        if (code < 128)
        {
            if (length > size - pos)
                return 0;
            memcpy(out + used, data + pos, length);
            pos += length;
            used += length;
        }
        else
        {
            uint32 distance;
            if (size - pos < 2)
                return 0;
            distance = data[pos] | (uint32)data[pos + 1] << 8;
            pos += 2;
            if (!distance || distance > used)
                return 0;
            while (length--)
            {
                out[used] = out[used - distance];
                ++used;
            }
        }
    }
    return used == count;
}

static void net_session_state_message(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size)
{
    const NET_SESSION_VIEW *view = &session->view;
    NET_SESSION_STATE_BUFFER *incoming;
    uint8 decoded[NET_SESSION_STATE_CHUNK];
    const uint8 *payload;
    uint32 tick, total, offset, count, source[NET_SESSION_CAPACITY], index;
    if (size < NET_SESSION_STATE_HEADER || size > NET_MESSAGE_LIMIT || memcmp(data, session->config.packet_tag, 4) || net_session_get(data + 4) != session->config.protocol || net_session_get(data + 8) != NET_SESSION_WORLD_STATE || net_session_get(data + 12) != view->room.directory.epoch || !view->admitted || !view->room.directory.playing || !view->prepared || !view->match || session->loaded_match != view->match || net_session_get(data + 20) != view->match || net_session_get(data + 24) != view->seed || view->token == view->room.directory.host || link->token != view->room.directory.host || !link->connected || !net_session_connection(session, link->token))
        return;
    net_session_stream_sync(session);
    ++link->received_chunks;
    tick = net_session_get(data + 16);
    total = net_session_get(data + 28);
    offset = net_session_get(data + 32) & 0x7FFFFFFFu;
    if (!tick || !total || total > NET_SESSION_STATE_LIMIT || offset >= total || offset % NET_SESSION_STATE_CHUNK || (session->state.latest != NULL && (sint32)(tick - session->state.latest->tick) <= 0))
        return;
    count = total - offset;
    if (count > NET_SESSION_STATE_CHUNK)
        count = NET_SESSION_STATE_CHUNK;
    payload = data + NET_SESSION_STATE_HEADER;
    if (net_session_get(data + 32) & 0x80000000u)
    {
        if (size >= NET_SESSION_STATE_HEADER + count || !net_session_unpack(decoded, count, payload, size - NET_SESSION_STATE_HEADER))
            return;
        payload = decoded;
    }
    else if (size != NET_SESSION_STATE_HEADER + count)
        return;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        source[index] = net_session_get(data + 36 + index * 4);
        // the pinned final world can include commands from a departed host
        if (tick != view->finished && !(session->stream.frame.mask & (1u << index)) && source[index])
            return;
    }
    incoming = session->state.incoming;
    if (!offset)
    {
        if (incoming != NULL && (sint32)(tick - incoming->tick) <= 0)
            return;
        net_session_state_release(session->state.incoming);
        session->state.incoming = NULL;
        session->state.received = 0;
        incoming = malloc(sizeof(*incoming) + total);
        if (incoming == NULL)
        {
            net_session_error(session, "State allocation failed");
            return;
        }
        incoming->references = 1;
        incoming->tick = tick;
        incoming->size = total;
        memcpy(incoming->source, source, sizeof(source));
        session->state.incoming = incoming;
    }
    if (incoming == NULL || incoming->tick != tick || incoming->size != total || offset != session->state.received || memcmp(incoming->source, source, sizeof(source)))
        return;
    memcpy(incoming->data + offset, payload, count);
    session->state.received += count;
    if (session->state.received == total)
    {
        net_session_state_release(session->state.latest);
        session->state.latest = incoming;
        session->state.incoming = NULL;
        session->state.received = 0;
    }
}

static void net_session_state_pump(NET_SESSION *session, NET_SESSION_LINK *link)
{
    uint8 packet[NET_MESSAGE_LIMIT];
    uint32 burst;
    NET_SESSION_PLAYER *player = net_session_player(&session->view, link->token);
    if (!session->view.admitted || !session->view.room.directory.playing || !session->view.prepared || session->loaded_match != session->view.match || session->view.token != session->view.room.directory.host || !link->connected || player == NULL || player->slot >= NET_SESSION_CAPACITY || !(session->view.loaded & (1u << player->slot)))
        return;
    if (link->state == NULL && session->state.latest != NULL && (sint32)(session->state.latest->tick - link->state_tick) > 0)
    {
        link->state = session->state.latest;
        ++link->state->references;
        link->state_offset = 0;
    }
    for (burst = 0; burst < NET_SESSION_STATE_BURST && link->state != NULL; ++burst)
    {
        NET_SESSION_STATE_BUFFER *state = link->state;
        if (link->sent_chunks - link->drained >= NET_SESSION_CHUNK_WINDOW)
            break;
        uint32 index, count = state->size - link->state_offset;
        if (count > NET_SESSION_STATE_CHUNK)
            count = NET_SESSION_STATE_CHUNK;
        net_session_header(session, packet, NET_SESSION_WORLD_STATE, state->tick);
        net_session_put(packet + 20, session->view.match);
        net_session_put(packet + 24, session->view.seed);
        net_session_put(packet + 28, state->size);
        net_session_put(packet + 32, link->state_offset);
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            net_session_put(packet + 36 + index * 4, state->source[index]);
        }
        uint32 packed = net_session_pack(packet + NET_SESSION_STATE_HEADER, state->data + link->state_offset, count);
        if (packed)
            net_session_put(packet + 32, link->state_offset | 0x80000000u);
        else
            memcpy(packet + NET_SESSION_STATE_HEADER, state->data + link->state_offset, count);
        if (net_send(link->peer, NET_RELIABLE, packet, NET_SESSION_STATE_HEADER + (packed ? packed : count)) != NET_OK)
            break;
        ++link->sent_chunks;
        link->state_offset += count;
        if (link->state_offset == state->size)
        {
            link->state_tick = state->tick;
            net_session_state_release(state);
            link->state = NULL;
            link->state_offset = 0;
        }
    }
}

static void net_session_stream_message(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size)
{
    NET_SESSION_COMMAND commands[NET_SESSION_CAPACITY];
    NET_SESSION_PLAYER *player;
    uint32 kind, sequence, count, index;
    const NET_SESSION_VIEW *view = &session->view;
    if (size < 32 || memcmp(data, session->config.packet_tag, 4) || net_session_get(data + 4) != session->config.protocol || net_session_get(data + 12) != view->room.directory.epoch || !view->admitted || !view->room.directory.playing || view->finished || !view->prepared || !view->match || net_session_get(data + 20) != view->match || net_session_get(data + 24) != view->seed || !net_session_connection(session, link->token))
        return;
    net_session_stream_sync(session);
    kind = net_session_get(data + 8);
    sequence = net_session_get(data + 16);
    if (kind == NET_SESSION_WORLD_MOTION)
    {
        net_session_receive_motion(session, link, data, size, sequence);
        return;
    }
    if (kind == NET_SESSION_COMMANDS)
    {
        player = net_session_player(&session->view, link->token);
        count = net_session_get(data + 28);
        if (view->token != view->room.directory.host || player == NULL || player->slot >= NET_SESSION_CAPACITY || session->stream.tokens[player->slot] != link->token || count == 0 || count > NET_SESSION_COMMAND_REDUNDANCY || size != 32 + count * 14)
            return;
        for (index = 0; index < count; ++index)
        {
            commands[index] = net_session_command_read(data + 32 + index * 14);
            if (!commands[index].tick || !net_session_command_valid(&commands[index].value) || (index && commands[index].tick != commands[index - 1].tick + 1))
                return;
        }
        if (sequence != commands[count - 1].tick)
            return;
        for (index = 0; index < count; ++index)
        {
            net_session_command_store(session, player->slot, &commands[index]);
        }
    }
    else if (kind == NET_SESSION_TICK)
    {
        if (link->token != view->room.directory.host || size != 32 + NET_SESSION_CAPACITY * 14 || !sequence || (sint32)(sequence - session->stream.frame.tick) <= 0 || net_session_get(data + 28) != session->stream.frame.mask)
            return;
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            commands[index] = net_session_command_read(data + 32 + index * 14);
            if (!net_session_command_valid(&commands[index].value) || (sint32)(commands[index].tick - session->stream.frame.source[index]) < 0 || (!(session->stream.frame.mask & (1u << index)) && commands[index].tick))
                return;
        }
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            session->stream.frame.source[index] = commands[index].tick;
            session->stream.frame.commands[index] = commands[index].value;
        }
        session->stream.frame.tick = sequence;
        session->stream.received_step = session->stream.step;
    }
}

sint32 net_session_step(NET_SESSION *session, uint32 match, uint32 tick, const NET_SESSION_INPUT *command, NET_SESSION_FRAME *frame)
{
    NET_SESSION_PLAYER *local;
    NET_SESSION_COMMAND sample;
    uint8 packet[32 + NET_SESSION_CAPACITY * 14];
    uint32 slot, index, size, count;
    if (session == NULL || frame == NULL || !net_session_command_valid(command) || !tick)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || !session->view.room.directory.playing || session->view.finished || !session->view.prepared || !match || match != session->view.match || session->loaded_match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    local = net_session_player(&session->view, session->view.token);
    if (session->stream.fixed_checkpoint || local == NULL || local->slot >= NET_SESSION_CAPACITY || session->stream.tokens[local->slot] != session->view.token || tick != session->stream.step + 1)
        return NET_ERROR_STATE;
    session->stream.step = tick;
    sample = (NET_SESSION_COMMAND){tick, *command};
    net_session_command_store(session, local->slot, &sample);
    if (session->view.token == session->view.room.directory.host)
    {
        NET_SESSION_FRAME *applied = &session->stream.frame;
        for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
        {
            const NET_SESSION_COMMAND *next = NULL;
            const NET_SESSION_INPUT *previous = &applied->commands[slot];
            uint32 newest = applied->source[slot];
            for (index = 0; index < NET_SESSION_COMMAND_HISTORY; ++index)
            {
                const NET_SESSION_COMMAND *entry = &session->stream.pending[slot][index];
                if (entry->tick && (sint32)(entry->tick - newest) > 0)
                    newest = entry->tick;
            }
            // keep the redundant window in order and recover recent button edges after a stall
            for (index = 0; index < NET_SESSION_COMMAND_EXPIRY && index < newest - applied->source[slot]; ++index)
            {
                uint32 serial = newest - index;
                const NET_SESSION_COMMAND *entry = &session->stream.pending[slot][serial % NET_SESSION_COMMAND_HISTORY];
                if (entry->tick != serial)
                    continue;
                if (index < NET_SESSION_COMMAND_REDUNDANCY || entry->value.buttons != previous->buttons || entry->value.raw_buttons != previous->raw_buttons)
                    next = entry;
            }
            if (next != NULL)
            {
                applied->source[slot] = next->tick;
                applied->commands[slot] = next->value;
                session->stream.idle[slot] = 0;
            }
            else if (session->stream.idle[slot] < NET_SESSION_COMMAND_EXPIRY)
            {
                if (++session->stream.idle[slot] == NET_SESSION_COMMAND_EXPIRY)
                    applied->commands[slot] = net_session_neutral();
            }
        }
        applied->tick = tick;
        net_session_header(session, packet, NET_SESSION_TICK, tick);
        net_session_put(packet + 28, applied->mask);
        for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
        {
            net_session_command_write(packet + 32 + slot * 14, applied->source[slot], &applied->commands[slot]);
        }
        size = sizeof(packet);
    }
    else
    {
        count = tick < NET_SESSION_COMMAND_REDUNDANCY ? tick : NET_SESSION_COMMAND_REDUNDANCY;
        net_session_header(session, packet, NET_SESSION_COMMANDS, tick);
        net_session_put(packet + 28, count);
        for (index = 0; index < count; ++index)
        {
            const NET_SESSION_COMMAND *entry = &session->stream.pending[local->slot][(tick - count + index + 1) % NET_SESSION_COMMAND_HISTORY];
            net_session_command_write(packet + 32 + index * 14, entry->tick, &entry->value);
        }
        size = 32 + count * 14;
    }
    net_session_put(packet + 20, match);
    net_session_put(packet + 24, session->view.seed);
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_LINK *link = &session->links[index];
        if (link->connected && (session->view.token == session->view.room.directory.host || link->token == session->view.room.directory.host))
            net_send(link->peer, NET_UNRELIABLE, packet, size);
    }
    *frame = session->stream.frame;
    if (session->view.token != session->view.room.directory.host && tick - session->stream.received_step >= NET_SESSION_COMMAND_EXPIRY)
    {
        for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
        {
            frame->commands[slot] = net_session_neutral();
        }
    }
    return NET_OK;
}

static uint32 net_session_snapshot(NET_SESSION *session, uint8 *data)
{
    NET_SESSION_VIEW *view = &session->view;
    uint32 index, offset = net_session_header(session, data, NET_SESSION_SNAPSHOT, view->revision);
    net_session_put(data + offset, view->room.directory.revision);
    net_session_put(data + offset + 4, view->match);
    net_session_put(data + offset + 8, view->player_count);
    net_session_put(data + offset + 12, view->chat_count);
    net_session_put(data + offset + 16, view->seed);
    net_session_put(data + offset + 20, view->loaded);
    net_session_put(data + offset + 24, (uint32)view->prepared);
    net_session_put(data + offset + 28, view->finished);
    net_session_put(data + offset + 32, view->returned);
    offset += 36;
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        net_session_put(data + offset, player->token);
        net_session_put(data + offset + 4, player->choice);
        net_session_put(data + offset + 8, player->resume ? (player->resume > 0 ? 2 : 3) : (uint32)player->ready);
        memcpy(data + offset + 12, player->name, sizeof(player->name));
        net_session_put(data + offset + 29, player->slot);
        offset += 33;
    }
    for (index = 0; index < view->chat_count; ++index)
    {
        const NET_SESSION_CHAT *chat = &view->chat[index];
        net_session_put(data + offset, chat->sequence);
        net_session_put(data + offset + 4, chat->author);
        memcpy(data + offset + 8, chat->name, sizeof(chat->name));
        memcpy(data + offset + 25, chat->text, sizeof(chat->text));
        offset += 58;
    }
    if (view->finished)
    {
        const NET_SESSION_STANDINGS *result = &view->standings;
        net_session_put(data + offset, result->elapsed);
        net_session_put(data + offset + 4, result->winner);
        offset += 8;
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            data[offset] = (uint8)result->choices[index];
            net_session_put(data + offset + 1, (uint32)result->scores[index]);
            memcpy(data + offset + 5, result->names[index], sizeof(result->names[index]));
            offset += 22;
        }
    }
    return offset;
}

static void net_session_receive_snapshot(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size, uint32 sequence)
{
    NET_SESSION_PLAYER players[NET_SESSION_CAPACITY] = {0};
    NET_SESSION_CHAT chat[NET_SESSION_CHAT_LINES] = {0};
    NET_SESSION_STANDINGS result = {0};
    uint32 count, lines, index, other, occupied = 0, offset = 56;
    if (link->token != session->view.room.directory.host || size < offset || (sint32)(sequence - session->view.revision) < 0 || net_session_get(data + 20) != session->view.room.directory.revision)
        return;
    count = net_session_get(data + 28);
    lines = net_session_get(data + 32);
    if (count > NET_SESSION_CAPACITY || lines > NET_SESSION_CHAT_LINES || size != offset + count * 33 + lines * 58 + (net_session_get(data + 48) ? NET_SESSION_STANDINGS_SIZE : 0))
        return;
    for (index = 0; index < count; ++index)
    {
        NET_SESSION_PLAYER *player = &players[index];
        player->token = net_session_get(data + offset);
        player->choice = net_session_get(data + offset + 4);
        player->ready = (sint32)net_session_get(data + offset + 8);
        memcpy(player->name, data + offset + 12, sizeof(player->name));
        player->slot = net_session_get(data + offset + 29);
        if (player->slot == NET_SESSION_CAPACITY && (player->ready == 2 || player->ready == 3))
        {
            player->resume = player->ready == 2 ? 1 : -1;
            player->ready = 1;
        }
        if (!net_session_connection(session, player->token) || player->choice >= session->config.choices || player->slot > NET_SESSION_CAPACITY || (player->slot == NET_SESSION_CAPACITY && (!session->view.room.directory.playing || !net_session_get(data + 24))) || (player->ready != 0 && player->ready != 1) || !net_session_text(player->name, NET_SESSION_NAME_LIMIT, 0))
            return;
        if (player->slot < NET_SESSION_CAPACITY)
            occupied |= 1u << player->slot;
        for (other = 0; other < index; ++other)
        {
            if (players[other].token == player->token || (player->slot < NET_SESSION_CAPACITY && players[other].slot == player->slot))
                return;
        }
        offset += 33;
    }
    if (count != session->view.room.directory.players)
        return;
    if ((net_session_get(data + 40) & ~occupied) || net_session_get(data + 44) > 1 || (net_session_get(data + 24) == 0 ? net_session_get(data + 36) || net_session_get(data + 40) || net_session_get(data + 44) : net_session_get(data + 36) == 0))
        return;
    if ((net_session_get(data + 52) & ~occupied) || (!net_session_get(data + 48) && net_session_get(data + 52)) || (net_session_get(data + 48) && !net_session_get(data + 24)))
        return;
    if (session->view.match && net_session_get(data + 24) != session->view.match && (sint32)(net_session_get(data + 24) - session->view.match) <= 0)
        return;
    if (net_session_get(data + 24) == session->view.match && session->view.finished && net_session_get(data + 48) != session->view.finished)
        return;
    for (index = 0; index < lines; ++index)
    {
        chat[index].sequence = net_session_get(data + offset);
        chat[index].author = net_session_get(data + offset + 4);
        memcpy(chat[index].name, data + offset + 8, sizeof(chat[index].name));
        memcpy(chat[index].text, data + offset + 25, sizeof(chat[index].text));
        if (!chat[index].sequence || !chat[index].author || !net_session_text(chat[index].name, NET_SESSION_NAME_LIMIT, 0) || !net_session_text(chat[index].text, NET_SESSION_TEXT_LIMIT, 0) || (index && (sint32)(chat[index].sequence - chat[index - 1].sequence) <= 0))
            return;
        offset += 58;
    }
    if (net_session_get(data + 48))
    {
        result.elapsed = net_session_get(data + offset);
        result.winner = net_session_get(data + offset + 4);
        offset += 8;
        if (result.elapsed > net_session_get(data + 48) || result.winner >= NET_SESSION_CAPACITY)
            return;
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            result.choices[index] = data[offset];
            result.scores[index] = (sint32)net_session_get(data + offset + 1);
            memcpy(result.names[index], data + offset + 5, sizeof(result.names[index]));
            if ((result.choices[index] >= session->config.choices && result.choices[index] != 255) || result.names[index][NET_SESSION_NAME_LIMIT])
                return;
            for (other = 0; result.names[index][other]; ++other)
            {
                if ((uint8)result.names[index][other] < 32 || (uint8)result.names[index][other] > 126)
                    return;
            }
            offset += 22;
        }
        if (result.choices[result.winner] == 255 || (session->view.finished && session->view.match == net_session_get(data + 24) && memcmp(&result, &session->view.standings, sizeof(result))))
            return;
    }
    session->view.standings = result;
    // retain the original result participants if authority changes before lobby return
    if (net_session_get(data + 48) && (!session->view.finished || session->view.match != net_session_get(data + 24)))
    {
        memset(session->ending_tokens, 0, sizeof(session->ending_tokens));
        for (index = 0; index < count; ++index)
        {
            if (players[index].slot < NET_SESSION_CAPACITY)
                session->ending_tokens[players[index].slot] = players[index].token;
        }
    }
    memcpy(session->view.players, players, sizeof(players));
    memcpy(session->view.chat, chat, sizeof(chat));
    session->view.player_count = count;
    session->view.chat_count = lines;
    session->view.match = net_session_get(data + 24);
    session->view.seed = net_session_get(data + 36);
    session->view.loaded = net_session_get(data + 40);
    session->view.prepared = (sint32)net_session_get(data + 44);
    session->view.finished = net_session_get(data + 48);
    session->view.returned = net_session_get(data + 52);
    session->view.revision = sequence;
    session->host_deadline = session->config.clock() + FIELD_RATE * 120;
    if (!session->view.room.directory.playing && (session->config.manual_handoff || session->view.token == session->view.room.directory.founder))
    {
        link->lobby_revision = sequence;
        link->lobby_directory = session->view.room.directory.revision;
    }
    // retry if the new authority missed our return before learning the epoch
    if (session->view.finished && session->returned_match == session->view.match)
    {
        for (index = 0; index < count; ++index)
        {
            if (players[index].token == session->view.token && players[index].slot < NET_SESSION_CAPACITY && !(session->view.returned & (1u << players[index].slot)))
                link->returned_match = 0;
        }
    }
    /* a new host can reject an early load notice before learning its epoch */
    if (session->view.prepared && !session->view.finished && link->loaded_match == session->view.match)
    {
        for (index = 0; index < count; ++index)
        {
            if (players[index].token == session->view.token && players[index].slot < NET_SESSION_CAPACITY && !(session->view.loaded & (1u << players[index].slot)))
            {
                link->loaded_match = 0;
                break;
            }
        }
    }
}

static void net_session_append_chat(NET_SESSION *session, uint32 token, const char *text)
{
    NET_SESSION_VIEW *view = &session->view;
    NET_SESSION_CHAT *chat;
    NET_SESSION_PLAYER *player = net_session_player(view, token);
    if (player == NULL)
        return;
    if (view->chat_count == NET_SESSION_CHAT_LINES)
    {
        memmove(view->chat, view->chat + 1, (NET_SESSION_CHAT_LINES - 1) * sizeof(*view->chat));
        --view->chat_count;
    }
    chat = &view->chat[view->chat_count++];
    memset(chat, 0, sizeof(*chat));
    if (++session->chat_sequence == 0)
        ++session->chat_sequence;
    chat->sequence = session->chat_sequence;
    chat->author = token;
    memcpy(chat->name, player->name, sizeof(chat->name));
    memcpy(chat->text, text, strlen(text));
    ++view->revision;
}

void net_session_waiting_room(NET_SESSION *session)
{
    if (session && !session->view.admitted)
        session->waiting_room = 1;
}

sint32 net_session_end_commands(NET_SESSION *session, uint32 match)
{
    if (!session || !session->waiting_room || !session->view.admitted || session->view.token != session->view.room.directory.host || !session->view.room.directory.playing || !match || match != session->view.match || session->publish_finish)
        return NET_ERROR_STATE;
    if (net_session_queue(session, NET_DIRECTORY_UPDATE) != NET_OK)
        return NET_ERROR_STATE;
    session->draft = session->view.room.settings;
    snprintf(session->name, sizeof(session->name), "%s", session->view.room.directory.name);
    session->keep_password = 1;
    session->publish_finish = 1;
    return NET_OK;
}

void net_session_command_receiver(NET_SESSION *session, NET_SESSION_COMMAND_RECEIVER receive)
{
    if (session)
        session->receive_command = receive;
}

static sint32 net_session_command_link(const NET_SESSION *session, const NET_SESSION_LINK *link, uint32 match)
{
    const NET_SESSION_VIEW *view = &session->view;
    if (session->waiting_room)
    {
        uint32 members = 0;
        for (uint32 i = 0; i < view->player_count; ++i)
        {
            const NET_SESSION_PLAYER *p = view->players + i;
            if (p->slot < NET_SESSION_CAPACITY && (p->token == view->token || p->token == link->token))
                ++members;
        }
        if (members != 2)
            return 0;
    }
    return view->admitted && view->prepared && !view->finished && view->room.directory.playing && match && match == view->match && link->connected && link->connection && link->connection == net_session_connection(session, link->token) && (view->token == view->room.directory.host || link->token == view->room.directory.host);
}

static sint32 net_session_active_replica(NET_SESSION *session, uint32 *slot)
{
    NET_SESSION_VIEW *view = &session->view;
    NET_SESSION_PLAYER *player = net_session_player(view, view->token);
    if (!view->admitted || !view->prepared || !view->room.directory.playing || view->finished || view->token == view->room.directory.host || !view->match || session->loaded_match != view->match || !player || player->slot >= NET_SESSION_CAPACITY || !player->ready || !(view->loaded & (1u << player->slot)) || session->stream.tokens[player->slot] != view->token || session->stream.match != view->match || session->stream.epoch != view->room.directory.epoch || session->stream.host != view->room.directory.host || session->stream.seed != view->seed)
        return 0;
    *slot = player->slot;
    return 1;
}

sint32 net_session_command_confirmed(NET_SESSION *session, uint32 match, uint32 tick)
{
    uint32 slot;
    if (!session || !match || !tick)
        return NET_ERROR_ARGUMENT;
    if (!session->receive_command || session->view.match != match)
        return NET_ERROR_STATE;
    net_session_stream_sync(session);
    if (!net_session_active_replica(session, &slot))
        return NET_ERROR_STATE;
    uint32 connection = net_session_connection(session, session->view.room.directory.host);
    if (!connection || (connection == session->stream.confirmed_connection && tick < session->stream.confirmed_tick))
        return NET_ERROR_STATE;
    if (connection != session->stream.confirmed_connection || tick != session->stream.confirmed_tick)
    {
        session->stream.confirmed_connection = connection;
        session->stream.confirmed_slot = slot;
        session->stream.confirmed_tick = tick;
        session->stream.confirmed_at = session->config.clock();
    }
    return NET_OK;
}

static sint32 net_session_replica_ready(NET_SESSION *session, uint64 field, uint32 delay)
{
    uint32 slot;
    if (!net_session_active_replica(session, &slot))
        return 0;
    uint64 last = session->state.applied_at;
    if (session->stream.confirmed_tick && session->stream.confirmed_slot == slot && session->stream.confirmed_connection == net_session_connection(session, session->view.room.directory.host))
    {
        if (session->stream.confirmed_at > last)
            last = session->stream.confirmed_at;
    }
    else if (!session->state.backup)
        return 0;
    return field >= last + delay;
}

sint32 net_session_command_checkpoint(NET_SESSION *session, uint32 token, uint32 match, uint32 tick, const uint8 *data, uint32 size)
{
    if (!session || !token || !match || !tick || !data || !size || size > NET_SESSION_STATE_LIMIT)
        return NET_ERROR_ARGUMENT;
    if (!session->receive_command || session->view.token != session->view.room.directory.host || session->loaded_match != match || session->view.match != match || !session->view.seed || token == session->view.token)
        return NET_ERROR_STATE;

    net_session_stream_sync(session);
    NET_SESSION_PLAYER *player = net_session_player(&session->view, token);
    if (!player || player->slot >= NET_SESSION_CAPACITY || session->stream.tokens[player->slot] != token || session->state.latest || session->stream.transferring || tick < session->stream.step)
        return NET_ERROR_STATE;
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        NET_SESSION_LINK *link = &session->links[i];
        if (link->token != token || link->loaded_match != match || !net_session_command_link(session, link, match))
            continue;
        if (link->state || (session->stream.fixed_checkpoint && link->state_tick > link->applied))
            return NET_ERROR_BACKPRESSURE;
        if (tick <= link->applied)
            return NET_ERROR_STATE;

        // reuse the ordered world channel without publishing to unrelated peers
        NET_SESSION_STATE_BUFFER *state = malloc(sizeof(*state) + size);
        if (!state)
            return NET_ERROR_MEMORY;
        state->references = 1;
        state->tick = tick;
        state->size = size;
        memset(state->source, 0, sizeof(state->source));
        memcpy(state->data, data, size);
        link->state_tick = link->applied;
        link->state = state;
        link->state_offset = 0;
        session->stream.step = tick;
        session->stream.fixed_checkpoint = 1;
        return NET_OK;
    }
    return NET_ERROR_STATE;
}

uint32 net_session_checkpoint_ack(const NET_SESSION *session, uint32 token, uint32 match)
{
    if (!session || !token || !match || session->view.token != session->view.room.directory.host || session->stream.match != match || session->stream.epoch != session->view.room.directory.epoch || session->stream.host != session->view.token || session->stream.seed != session->view.seed)
        return 0;
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        const NET_SESSION_LINK *link = &session->links[i];
        if (link->token == token && link->loaded_match == match && net_session_command_link(session, link, match))
            return link->applied;
    }
    return 0;
}

sint32 net_session_command_send(NET_SESSION *session, uint32 token, uint32 match, uint32 tick, uint32 input, uint32 checksum)
{
    if (!session || !token || !tick)
        return NET_ERROR_ARGUMENT;
    for (uint32 idx = 0; idx < NET_SESSION_CAPACITY; ++idx)
    {
        NET_SESSION_LINK *link = &session->links[idx];
        if (link->token == token && net_session_command_link(session, link, match))
        {
            uint8 data[36];
            net_session_header(session, data, NET_SESSION_FIXED_COMMAND, tick);
            net_session_put(data + 20, match);
            net_session_put(data + 24, session->view.seed);
            net_session_put(data + 28, input);
            net_session_put(data + 32, checksum);
            return net_send(link->peer, NET_RELIABLE, data, sizeof(data));
        }
    }
    return NET_ERROR_STATE;
}

static void net_session_message(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size)
{
    uint32 kind, sequence;
    if (size < 20 || memcmp(data, session->config.packet_tag, 4) || net_session_get(data + 4) != session->config.protocol || net_session_get(data + 12) != session->view.room.directory.epoch)
        return;
    kind = net_session_get(data + 8);
    sequence = net_session_get(data + 16);
    if (kind == NET_SESSION_FIXED_COMMAND)
    {
        if (size == 36 && sequence && session->receive_command && net_session_command_link(session, link, net_session_get(data + 20)) && net_session_get(data + 24) == session->view.seed)
            session->receive_command(link->token, sequence, net_session_get(data + 28), net_session_get(data + 32));
        return;
    }
    if (kind == NET_SESSION_SNAPSHOT)
    {
        net_session_receive_snapshot(session, link, data, size, sequence);
        return;
    }
    if (session->view.room.directory.host != session->view.token || (sint32)(sequence - link->received) <= 0 || !net_session_connection(session, link->token))
        return;
    if (kind == NET_SESSION_LOBBY_ACK && size == 28 && !session->view.room.directory.playing && link->token && (session->config.manual_handoff || link->token == session->view.room.directory.founder))
    {
        link->lobby_revision = net_session_get(data + 20);
        link->lobby_directory = net_session_get(data + 24);
    }
    else if (kind == NET_SESSION_DRAINED && size == 32)
    {
        uint32 count = net_session_get(data + 28);
        if (net_session_get(data + 20) != session->view.match || net_session_get(data + 24) != session->view.seed || count - link->drained > link->sent_chunks - link->drained)
            return;
        link->drained = count;
    }
    else if (kind == NET_SESSION_APPLIED && size == 32)
    {
        uint32 tick = net_session_get(data + 28);
        if (!session->view.prepared || net_session_get(data + 20) != session->view.match || net_session_get(data + 24) != session->view.seed || !tick || tick > link->state_tick || tick <= link->applied)
            return;
        link->applied = tick;
    }
    else if (kind == NET_SESSION_LOADED && size == 28)
    {
        NET_SESSION_PLAYER *player = net_session_player(&session->view, link->token);
        if (!session->view.room.directory.playing || !session->view.match || player == NULL || !player->ready || net_session_get(data + 20) != session->view.match || net_session_get(data + 24) != session->view.seed)
            return;
        link->loaded_match = session->view.match;
    }
    else if (kind == NET_SESSION_RETURNED && size == 32)
    {
        NET_SESSION_PLAYER *player = net_session_player(&session->view, link->token);
        if (player == NULL || player->slot >= NET_SESSION_CAPACITY || !session->view.finished || net_session_get(data + 20) != session->view.match || net_session_get(data + 24) != session->view.seed || net_session_get(data + 28) != session->view.finished || session->ending_tokens[player->slot] != player->token)
            return;
        link->returned_match = session->view.match;
    }
    else if (kind == NET_SESSION_HELLO && size == 45)
    {
        NET_SESSION_PLAYER *player = net_session_player(&session->view, link->token);
        uint32 choice = net_session_get(data + 20), ready = net_session_get(data + 24);
        char name[NET_SESSION_NAME_LIMIT + 1];
        memcpy(name, data + 28, sizeof(name));
        if (player == NULL || choice >= session->config.choices || ready > 1 || !net_session_text(name, NET_SESSION_NAME_LIMIT, 0))
            return;
        if (session->view.room.directory.playing && player->ready)
        {
            link->received = sequence;
            return;
        }
        player->choice = choice;
        player->ready = (sint32)ready;
        memcpy(player->name, name, sizeof(name));
        ++session->view.revision;
    }
    else if (kind == NET_SESSION_CHAT_MESSAGE && size == 53 && (session->waiting_room || !session->view.room.directory.playing || session->view.finished))
    {
        char text[NET_SESSION_TEXT_LIMIT + 1];
        uint64 field = session->config.clock();
        memcpy(text, data + 20, sizeof(text));
        if (!net_session_text(text, NET_SESSION_TEXT_LIMIT, 0) || (link->chat_field && field - link->chat_field < 30))
            return;
        link->chat_field = field;
        net_session_append_chat(session, link->token, text);
    }
    else
        return;
    link->received = sequence;
}

sint32 net_session_chat(NET_SESSION *session, const char *text)
{
    uint8 data[53] = {0};
    uint32 index;
    sint32 result = NET_ERROR_STATE;
    if (session == NULL || !net_session_text(text, NET_SESSION_TEXT_LIMIT, 0))
        return NET_ERROR_ARGUMENT;
    uint64 field = session->config.clock();
    if (!session->view.admitted || (!session->waiting_room && session->view.room.directory.playing && !session->view.finished) || (session->chat_field && field - session->chat_field < 30))
        return NET_ERROR_STATE;
    if (session->view.token == session->view.room.directory.host)
    {
        net_session_append_chat(session, session->view.token, text);
        result = NET_OK;
    }
    else
    {
        net_session_header(session, data, NET_SESSION_CHAT_MESSAGE, ++session->command);
        memcpy(data + 20, text, strlen(text));
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            NET_SESSION_LINK *link = &session->links[index];
            if (link->connected && link->token == session->view.room.directory.host)
                result = net_send(link->peer, NET_RELIABLE, data, sizeof(data));
        }
    }
    if (result == NET_OK)
        session->chat_field = field;
    return result;
}

sint32 net_session_can_start(const NET_SESSION *session)
{
    const NET_SESSION_VIEW *view;
    uint32 index, other;
    if (session == NULL)
        return 0;
    view = &session->view;
    if (!view->admitted || !view->room.compatible || view->busy || view->room.directory.playing || view->token != view->room.directory.host || view->player_count == 0 || view->player_count != view->room.directory.players)
        return 0;
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        sint32 connected = player->token == view->token;
        if (player->slot >= NET_SESSION_CAPACITY || !player->ready || (view->finished && !(view->returned & (1u << player->slot))))
            return 0;
        for (other = 0; other < NET_SESSION_CAPACITY; ++other)
        {
            if (session->links[other].token == player->token && session->links[other].connected)
                connected = 1;
        }
        if (!connected)
            return 0;
    }
    return 1;
}

sint32 net_session_start(NET_SESSION *session)
{
    sint32 result;
    if (!net_session_can_start(session))
        return NET_ERROR_STATE;
    result = net_session_queue(session, NET_DIRECTORY_UPDATE);
    if (result == NET_OK)
    {
        session->draft = session->view.room.settings;
        snprintf(session->name, sizeof(session->name), "%s", session->view.room.directory.name);
        session->publish_start = 1;
        session->view.starting = 1;
    }
    return result;
}

sint32 net_session_loaded(NET_SESSION *session, uint32 match)
{
    NET_SESSION_PLAYER *player;
    if (session == NULL || !session->view.admitted || !session->view.room.directory.playing || !match || match != session->view.match || !session->view.seed)
        return NET_ERROR_STATE;
    player = net_session_player(&session->view, session->view.token);
    if (player == NULL || !player->ready)
        return NET_ERROR_STATE;
    session->loaded_match = match;
    return NET_OK;
}

sint32 net_session_player_loaded(const NET_SESSION *session, uint32 token)
{
    uint32 index;
    if (session == NULL || !token || !session->view.admitted || !session->view.room.directory.playing || !session->view.match || !net_session_connection(session, token))
        return 0;
    if (token == session->view.token)
        return session->loaded_match == session->view.match;
    if (session->view.token != session->view.room.directory.host)
        return 0;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        const NET_SESSION_LINK *link = &session->links[index];
        if (link->token == token && link->connected && link->loaded_match == session->view.match)
            return 1;
    }
    return 0;
}

void net_session_resume_decision(NET_SESSION *session, uint32 token, sint32 accepted)
{
    NET_SESSION_PLAYER *player = net_session_player(&session->view, token);
    if (session->view.token != session->view.room.directory.host || !session->view.prepared || player == NULL || !player->ready || player->slot != NET_SESSION_CAPACITY || player->resume)
        return;
    player->resume = accepted ? 1 : -1;
    ++session->view.revision;
}

sint32 net_session_assign_slot(NET_SESSION *session, uint32 token, uint32 slot)
{
    NET_SESSION_PLAYER *player;
    uint32 index;
    if (session == NULL || !token || slot >= NET_SESSION_CAPACITY)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || session->view.token != session->view.room.directory.host || !session->view.prepared || session->view.finished || !net_session_player_loaded(session, token))
        return NET_ERROR_STATE;
    player = net_session_player(&session->view, token);
    if (player == NULL || !player->ready || player->slot != NET_SESSION_CAPACITY || (!session->view.room.settings.join_in_progress && player->resume != 1))
        return NET_ERROR_STATE;
    for (index = 0; index < session->view.player_count; ++index)
    {
        if (session->view.players[index].slot == slot)
            return NET_ERROR_STATE;
    }
    player->resume = 0;
    player->slot = slot;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        if (session->links[index].token == token)
            session->links[index].state_tick = session->receive_command ? 0 : session->stream.step;
    }
    ++session->view.revision;
    return NET_OK;
}

sint32 net_session_finish(NET_SESSION *session, uint32 match, uint32 tick, const uint32 tokens[NET_SESSION_CAPACITY], const NET_SESSION_STANDINGS *standings)
{
    uint32 slot, other;
    NET_SESSION_PLAYER *self;
    if (session == NULL || tokens == NULL || !tick || standings == NULL || standings->elapsed > tick || standings->winner >= NET_SESSION_CAPACITY || standings->choices[standings->winner] >= session->config.choices)
        return NET_ERROR_ARGUMENT;
    if (!session->view.admitted || !session->view.prepared || !session->view.room.directory.playing || session->view.token != session->view.room.directory.host || session->view.match != match || session->state.latest == NULL || session->state.latest->tick != tick || (session->view.finished && session->view.finished != tick))
        return NET_ERROR_STATE;
    self = net_session_player(&session->view, session->view.token);
    if (self == NULL || self->slot >= NET_SESSION_CAPACITY || tokens[self->slot] != self->token)
        return NET_ERROR_STATE;
    for (slot = 0; slot < NET_SESSION_CAPACITY; ++slot)
    {
        for (other = 0; other < slot; ++other)
        {
            if (tokens[slot] && tokens[slot] == tokens[other])
                return NET_ERROR_ARGUMENT;
        }
    }
    if (!session->view.finished)
    {
        memcpy(session->ending_tokens, tokens, sizeof(session->ending_tokens));
        session->view.standings = *standings;
        session->view.finished = tick;
        session->view.returned = 0;
        ++session->view.revision;
    }
    return NET_OK;
}

sint32 net_session_return(NET_SESSION *session, uint32 match, uint32 tick)
{
    if (session == NULL || !session->view.admitted || !match || match != session->view.match || !tick || tick != session->view.finished)
        return NET_ERROR_STATE;
    session->returned_match = match;
    return NET_OK;
}

static void net_session_finish_barrier(NET_SESSION *session)
{
    NET_SESSION_VIEW *view = &session->view;
    uint32 index, link, occupied = 0, returned = 0;
    if (!view->finished || view->token != view->room.directory.host)
        return;
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        if (player->slot >= NET_SESSION_CAPACITY)
            continue;
        uint32 bit = 1u << player->slot;
        occupied |= bit;
        if (!view->room.directory.playing || session->ending_tokens[player->slot] != player->token || (player->token == view->token && session->returned_match == view->match))
            returned |= bit;
        else
        {
            for (link = 0; link < NET_SESSION_CAPACITY; ++link)
            {
                if (session->links[link].token == player->token && session->links[link].connected && session->links[link].returned_match == view->match)
                    returned |= bit;
            }
        }
    }
    if (view->returned != returned || (view->loaded & ~occupied))
    {
        view->loaded &= occupied;
        view->returned = returned;
        ++view->revision;
    }
    if (view->room.directory.playing && occupied && returned == occupied && !session->publish_finish && net_session_queue(session, NET_DIRECTORY_UPDATE) == NET_OK)
    {
        session->draft = view->room.settings;
        snprintf(session->name, sizeof(session->name), "%s", view->room.directory.name);
        session->keep_password = 1;
        session->publish_finish = 1;
    }
}

static void net_session_barrier(NET_SESSION *session)
{
    NET_SESSION_VIEW *view = &session->view;
    uint32 index, link, loaded = 0, occupied = 0;
    if (view->token != view->room.directory.host || !view->room.directory.playing || !view->match || view->finished)
        return;
    for (index = 0; index < view->player_count; ++index)
    {
        const NET_SESSION_PLAYER *player = &view->players[index];
        if (player->slot >= NET_SESSION_CAPACITY)
            continue;
        uint32 bit = 1u << player->slot;
        occupied |= bit;
        if (player->token == view->token)
        {
            if (session->loaded_match == view->match)
                loaded |= bit;
        }
        else
        {
            for (link = 0; link < NET_SESSION_CAPACITY; ++link)
            {
                if (session->links[link].token == player->token && session->links[link].connected && session->links[link].loaded_match == view->match)
                    loaded |= bit;
            }
        }
    }
    if (view->loaded != loaded)
    {
        view->loaded = loaded;
        ++view->revision;
    }
    if (!view->prepared && occupied && loaded == occupied && view->player_count == view->room.directory.players)
    {
        view->prepared = 1;
        ++view->revision;
    }
}

sint32 net_session_leave(NET_SESSION *session)
{
    if (session == NULL || (!session->view.admitted && !session->view.busy))
        return NET_ERROR_STATE;
    if (session->view.admitted)
        session->intent = NET_DIRECTORY_LEAVE;
    else if (session->intent == NET_DIRECTORY_CREATE || session->intent == NET_DIRECTORY_JOIN)
    {
        // the admission is still queued and has not reached the service
        session->intent = NET_SESSION_IDLE;
        session->view.busy = 0;
        return NET_OK;
    }
    else
        session->leave_after_admission = 1;
    session->view.busy = 1;
    return NET_OK;
}

sint32 net_session_host_connected(const NET_SESSION *session)
{
    uint32 host = session->view.room.directory.host;
    if (host == session->view.token)
        return session->view.admitted;
    for (uint32 index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        if (session->links[index].token == host)
            return session->links[index].connected;
    }
    return 0;
}

static sint32 net_session_link_start(NET_SESSION *session, NET_SESSION_LINK *link, uint32 token, uint32 connection)
{
    NET_CONFIG config = {0};
    NET_PEER *peer;
    uint32 attempts = link->attempts + 1;
    if (!session->lan && net_room_config(session->directory, &config) != NET_OK)
        return 0;
    config.message_limit = NET_MESSAGE_LIMIT;
    peer = net_create(&config);
    if (peer == NULL)
    {
        net_session_error(session, "Connection allocation failed");
        return 0;
    }
    if (link->peer != NULL)
        net_session_link_close(link);
    link->peer = peer;
    link->heartbeat = session->config.clock();
    link->token = token;
    link->connection = connection;
    link->attempts = attempts;
    if (session->view.token < token)
    {
        // only the original offerer retries an unopened direct connection
        if (!session->lan && attempts < 4)
            link->retry_offer = link->heartbeat + FIELD_RATE * 30;
        if (net_connect(peer) != NET_OK)
            net_session_error(session, "Connection initiation failed");
    }
    return 1;
}

static void net_session_links(NET_SESSION *session)
{
    NET_ROOM_INFO *room = &session->view.room.directory;
    uint32 index, other;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_LINK *link = &session->links[index];
        if (link->peer != NULL && link->connection != net_session_connection(session, link->token))
        {
            NET_SESSION_PLAYER *player = net_session_player(&session->view, link->token);
            if (player != NULL && session->view.token == room->host)
            {
                player->ready = 0;
                player->resume = 0;
                if (room->playing)
                    player->slot = NET_SESSION_CAPACITY;
                ++session->view.revision;
            }
            net_session_link_close(link);
        }
    }
    for (index = 0; index < room->member_count; ++index)
    {
        uint32 token = room->members[index];
        NET_SESSION_LINK *free_link = NULL;
        if (!room->online[index] || token == session->view.token)
            continue;
        for (other = 0; other < NET_SESSION_CAPACITY; ++other)
        {
            NET_SESSION_LINK *link = &session->links[other];
            if (link->token == token)
                break;
            if (link->peer == NULL)
                free_link = link;
        }
        if (other == NET_SESSION_CAPACITY && free_link != NULL)
            net_session_link_start(session, free_link, token, room->connections[index]);
    }
}

static void net_session_peers(NET_SESSION *session)
{
    NET_ROOM_INFO *room = &session->view.room.directory;
    uint32 index, other;
    uint64 field = session->config.clock();
    uint8 packet[NET_SESSION_PACKET_SIZE];
    net_session_links(session);
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_LINK *link = &session->links[index];
        NET_EVENT event;
        sint32 result;
        if (link->peer == NULL)
            continue;
        // keep one SDP per link until the directory accepts a copied request
        for (other = 0; other < 64 && link->signal == NULL; ++other)
        {
            result = net_poll(link->peer, &event, session->signal, sizeof(session->signal));
            if (result != NET_OK)
            {
                if (result < 0)
                    net_session_error(session, "Peer polling failed");
                break;
            }
            if (event.kind == NET_EVENT_SIGNAL)
            {
                link->signal = malloc(event.size);
                if (link->signal == NULL)
                {
                    net_session_error(session, "Signaling allocation failed");
                    break;
                }
                memcpy(link->signal, session->signal, event.size);
                link->signal_size = event.size;
                link->signal_kind = event.signal;
            }
            else if (event.kind == NET_EVENT_STATE)
            {
                link->connected = event.state == NET_CONNECTED;
                if (link->connected)
                {
                    link->heartbeat = field;
                    link->retry_offer = 0;
                    link->offer_received = 0;
                }
                if (!link->connected)
                {
                    link->hello = 0;
                    link->lobby_revision = link->lobby_directory = 0;
                    link->loaded_match = 0;
                    link->returned_match = 0;
                    net_session_state_release(link->state);
                    link->state = NULL;
                    link->state_offset = link->state_tick = link->applied = 0;
                    if (link->token == room->host)
                    {
                        net_session_state_release(session->state.incoming);
                        session->state.incoming = NULL;
                        session->state.received = 0;
                    }
                }
                if (event.state == NET_FAILED || event.state == NET_CLOSED)
                    net_session_error(session, "Peer connection lost");
            }
            else if (event.kind == NET_EVENT_MESSAGE)
            {
                if (event.channel == NET_RELIABLE)
                {
#if NET_SESSION_LAN_ENABLED
                    if (session->lan && event.size >= 8 && !memcmp(session->signal, session->config.lan_tag, 4))
                    {
                        net_session_lan_message(session, link, session->signal, event.size);
                        continue;
                    }
#endif
                    if (event.size >= 12 && net_session_get(session->signal + 8) == NET_SESSION_WORLD_STATE)
                        net_session_state_message(session, link, session->signal, event.size);
                    else
                        net_session_message(session, link, session->signal, event.size);
                }
                else if (event.channel == NET_UNRELIABLE)
                    net_session_stream_message(session, link, session->signal, event.size);
            }
            else if (event.kind == NET_EVENT_ERROR)
            {
                link->connected = 0;
                net_session_error(session, event.error == NET_ERROR_LIMIT ? "Peer receive queue full" : "Peer transport error");
            }
        }
        if (link->retry_offer && field >= link->retry_offer && !link->connected && !link->signal && !session->request_active && !session->retry && session->intent == NET_SESSION_IDLE)
        {
            link->retry_offer = field + FIELD_RATE * 30;
            net_session_link_start(session, link, link->token, link->connection);
        }
    }
    net_session_barrier(session);
    net_session_finish_barrier(session);
    net_session_stream_sync(session);
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        NET_SESSION_LINK *link = &session->links[index];
        if (!link->connected)
            continue;
        if (room->host == session->view.token)
        {
            if (link->sent_revision != session->view.revision || field >= session->next_snapshot)
            {
                uint32 size = net_session_snapshot(session, packet);
                if (net_send(link->peer, NET_RELIABLE, packet, size) == NET_OK)
                    link->sent_revision = session->view.revision;
            }
        }
        else if (link->token == room->host && !link->hello)
        {
            net_session_header(session, packet, NET_SESSION_HELLO, ++session->command);
            net_session_put(packet + 20, session->local.choice);
            net_session_put(packet + 24, (uint32)session->local.ready);
            memcpy(packet + 28, session->local.name, sizeof(session->local.name));
            if (net_send(link->peer, NET_RELIABLE, packet, 45) == NET_OK)
                link->hello = 1;
        }
        if (link->token == room->host && !room->playing && link->lobby_directory && link->hello)
        {
            net_session_header(session, packet, NET_SESSION_LOBBY_ACK, ++session->command);
            net_session_put(packet + 20, link->lobby_revision);
            net_session_put(packet + 24, link->lobby_directory);
            if (net_send(link->peer, NET_RELIABLE, packet, 28) == NET_OK)
                link->lobby_directory = 0;
        }
        net_session_state_pump(session, link);
        if (link->token == room->host && link->received_chunks != link->reported)
        {
            net_session_header(session, packet, NET_SESSION_DRAINED, ++session->command);
            net_session_put(packet + 20, session->view.match);
            net_session_put(packet + 24, session->view.seed);
            net_session_put(packet + 28, link->received_chunks);
            if (net_send(link->peer, NET_RELIABLE, packet, 32) == NET_OK)
                link->reported = link->received_chunks;
        }
        if (link->token == room->host && session->state.backup != NULL && link->applied != session->state.backup->tick)
        {
            net_session_header(session, packet, NET_SESSION_APPLIED, ++session->command);
            net_session_put(packet + 20, session->view.match);
            net_session_put(packet + 24, session->view.seed);
            net_session_put(packet + 28, session->state.backup->tick);
            if (net_send(link->peer, NET_RELIABLE, packet, 32) == NET_OK)
                link->applied = session->state.backup->tick;
        }
        if (link->token == room->host && session->loaded_match && session->loaded_match == session->view.match && link->loaded_match != session->view.match)
        {
            net_session_header(session, packet, NET_SESSION_LOADED, ++session->command);
            net_session_put(packet + 20, session->view.match);
            net_session_put(packet + 24, session->view.seed);
            if (net_send(link->peer, NET_RELIABLE, packet, 28) == NET_OK)
                link->loaded_match = session->view.match;
        }
        if (link->token == room->host && session->returned_match == session->view.match && session->view.finished && link->returned_match != session->view.match)
        {
            net_session_header(session, packet, NET_SESSION_RETURNED, ++session->command);
            net_session_put(packet + 20, session->view.match);
            net_session_put(packet + 24, session->view.seed);
            net_session_put(packet + 28, session->view.finished);
            if (net_send(link->peer, NET_RELIABLE, packet, 32) == NET_OK)
                link->returned_match = session->view.match;
        }
    }
    if (field >= session->next_snapshot)
        session->next_snapshot = field + 120;
}

static void net_session_directory_event(NET_SESSION *session, const NET_ROOM_EVENT *event)
{
    uint32 index;
    if (event->kind == NET_ROOM_LISTING)
    {
        if (session->listing_count < NET_SESSION_ROOMS)
            net_session_read_room(session, &session->listing[session->listing_count++], &event->room);
    }
    else if (event->kind == NET_ROOM_UPDATED)
    {
        uint32 old_host = session->view.room.directory.host;
        session->membership_deadline = session->config.clock() + FIELD_RATE * 60;
        session->view.token = event->token;
        session->view.admitted = 1;
        if (!net_session_read_room(session, &session->view.room, &event->room))
        {
            net_session_error(session, "Incompatible room");
            return;
        }
        if (old_host != event->room.host)
        {
            session->successor = session->successor_connection = 0;
            session->host_deadline = session->config.clock() + FIELD_RATE * 120;
            if (old_host && event->room.host != session->view.token)
                session->view.revision = 0;
            if (event->room.host == session->view.token)
            {
                session->chat_sequence = session->view.chat_count ? session->view.chat[session->view.chat_count - 1].sequence : 0;
                ++session->view.revision;
            }
            for (index = 0; index < NET_SESSION_CAPACITY; ++index)
            {
                session->links[index].hello = 0;
                session->links[index].received = 0;
                session->links[index].lobby_revision = session->links[index].lobby_directory = 0;
                session->links[index].sent_revision = 0;
                session->links[index].loaded_match = 0;
                session->links[index].returned_match = 0;
            }
        }
        net_session_host_roster(session);
    }
    else if (event->kind == NET_ROOM_SIGNAL)
    {
        net_session_links(session);
        for (index = 0; index < NET_SESSION_CAPACITY; ++index)
        {
            NET_SESSION_LINK *link = &session->links[index];
            if (link->token != event->from || link->connection != event->connection || link->peer == NULL || link->connected)
                continue;
            if (event->signal == NET_OFFER)
            {
                if (event->from >= session->view.token)
                    continue;
                // a new offer needs a fresh answerer with its own ICE credentials
                if (link->offer_received && !net_session_link_start(session, link, link->token, link->connection))
                    continue;
                link->offer_received = 1;
            }
            if (net_signal(link->peer, event->signal, session->signal, event->size) != NET_OK)
                net_session_error(session, "Invalid peer signaling");
        }
    }
    else if (event->kind == NET_ROOM_COMPLETE)
    {
        session->request_active = session->retry = 0;
        if (event->operation == NET_DIRECTORY_TRANSFER)
            session->stream.transferring = 0;
        session->view.error[0] = '\0';
        if (event->operation == NET_DIRECTORY_LIST)
        {
            memcpy(session->view.rooms, session->listing, sizeof(session->listing));
            session->view.room_count = session->listing_count;
            session->listed_at = session->config.clock() + 1;
        }
        if (event->operation == NET_DIRECTORY_UPDATE && session->publish_start)
        {
            ++session->view.match;
            if (!session->view.match)
                ++session->view.match;
            session->view.finished = session->view.returned = session->returned_match = 0;
            memset(session->ending_tokens, 0, sizeof(session->ending_tokens));
            for (index = 0; index < NET_SESSION_CAPACITY; ++index)
            {
                session->links[index].returned_match = 0;
            }
            session->view.seed = (session->view.room.directory.founder ^ session->view.match * 0x9E3779B9u) | 1u;
            session->view.loaded = 0;
            session->view.prepared = 0;
            session->loaded_match = 0;
            ++session->view.revision;
            session->publish_start = 0;
        }
        if (event->operation == NET_DIRECTORY_UPDATE && session->publish_finish)
        {
            session->publish_finish = 0;
            session->view.loaded = session->view.prepared = session->loaded_match = 0;
            ++session->view.revision;
        }
        if (event->operation == NET_DIRECTORY_LEAVE)
        {
            net_session_state_clear(session);
            memset(&session->stream, 0, sizeof(session->stream));
            for (index = 0; index < NET_SESSION_CAPACITY; ++index)
            {
                net_session_link_close(&session->links[index]);
            }
            memset(&session->view, 0, sizeof(session->view));
            if (session->host_timeout)
                net_session_error(session, session->host_timeout == 2 ? "No direct connection to host" : "Host response timed out");
            session->host_timeout = 0;
            session->loaded_match = 0;
            session->returned_match = session->publish_finish = 0;
            memset(session->ending_tokens, 0, sizeof(session->ending_tokens));
        }
        if (session->leave_after_admission && session->view.admitted)
        {
            session->intent = NET_DIRECTORY_LEAVE;
            session->leave_after_admission = 0;
        }
        session->view.busy = session->intent != NET_SESSION_IDLE && session->intent != NET_DIRECTORY_LIST;
        session->view.starting = session->view.room.directory.playing;
        session->next_request = session->config.clock() + (session->config.fast_recovery && session->view.room.directory.playing ? FIELD_RATE : 120);
    }
    else if (event->kind == NET_ROOM_ERROR)
    {
        if (event->operation == NET_DIRECTORY_LIST)
            session->listed_at = 0;
        net_session_error(session, event->code);
        if (session->view.admitted && (!strcmp(event->code, "stale_connection") || !strcmp(event->code, "member_not_found") || !strcmp(event->code, "room_not_found")))
        {
            session->view.admitted = 0;
            session->intent = NET_SESSION_IDLE;
        }
        session->request_active = 0;
        session->retry = event->status == 0 || event->status == 429 || event->status >= 500;
        if (!session->retry)
        {
            session->stream.transferring = 0;
            session->leave_after_admission = 0;
            if (event->operation == NET_DIRECTORY_SIGNAL && session->intent == NET_SESSION_IDLE)
                session->intent = NET_DIRECTORY_POLL;
            session->publish_start = session->publish_finish = 0;
            session->view.starting = 0;
            session->view.busy = session->intent != NET_SESSION_IDLE && session->intent != NET_DIRECTORY_LIST;
        }
        session->next_request = session->config.clock() + 120;
    }
}

static sint32 net_session_successor_synced(const NET_SESSION *session, const NET_SESSION_LINK *link)
{
    const NET_SESSION_VIEW *view = &session->view;
    const NET_ROOM_INFO *room = &view->room.directory;
    if (!view->admitted || view->token != room->host || !link->connected || !link->token || link->token != net_session_successor(session) || view->busy)
        return 0;
    if (room->playing)
        return view->prepared && !view->finished && link->applied && session->stream.step == link->applied && link->loaded_match == view->match;
    // a lobby has no world checkpoint, so wait for both revisions and choice selection
    if (!link->lobby_directory || link->lobby_directory != room->revision || link->lobby_revision != view->revision)
        return 0;
    for (uint32 i = 0; i < view->player_count; ++i)
    {
        if (view->players[i].token == link->token)
            return view->players[i].ready;
    }
    return 0;
}

#if NET_SESSION_LAN_ENABLED
    #include "net_session_lan.inc"
#endif

void net_session_poll(NET_SESSION *session)
{
    NET_ROOM_EVENT event;
    NET_ROOM_REQUEST request = {0};
    NET_ROOM_OPTIONS options = {0};
    NET_SESSION_LINK *signaling = NULL;
    uint32 index, operation;
    sint32 result;
    if (session == NULL)
        return;
    uint64 field = session->config.clock();
#if NET_SESSION_LAN_ENABLED
    if (session->lan)
    {
        net_session_lan_poll(session, field);
        return;
    }
#endif
    if (session->view.admitted && field >= session->membership_deadline)
    {
        session->view.admitted = 0;
        session->view.busy = 0;
        net_session_error(session, "Directory timeout");
        return;
    }
    for (index = 0; index < 128; ++index)
    {
        result = net_room_poll(session->directory, &event, session->signal, sizeof(session->signal));
        if (result != NET_OK)
            break;
        net_session_directory_event(session, &event);
    }
    if (session->view.admitted && session->view.room.compatible)
    {
        net_session_host_roster(session);
        net_session_peers(session);
    }
    if (session->request_active)
        return;
    if (session->retry)
    {
        if (field >= session->next_request && net_room_retry(session->directory) == NET_OK)
            session->request_active = 1;
        return;
    }
    // allow the directory to elect a successor before giving up on a silent peer
    if (session->view.admitted && !session->view.busy && session->view.token != session->view.room.directory.host && field >= session->host_deadline)
    {
        session->host_timeout = net_session_host_connected(session) ? 1 : 2;
        net_session_leave(session);
    }
    operation = session->intent;
    if (operation == NET_SESSION_IDLE)
    {
        if (session->view.admitted)
        {
            for (index = 0; index < NET_SESSION_CAPACITY; ++index)
            {
                NET_SESSION_LINK *link = &session->links[index];
                if (link->signal != NULL)
                {
                    operation = NET_DIRECTORY_SIGNAL;
                    request.to = link->token;
                    request.signal = link->signal_kind;
                    request.data = link->signal;
                    request.size = link->signal_size;
                    signaling = link;
                    break;
                }
            }
        }
        if (operation == NET_SESSION_IDLE && session->view.admitted && session->view.token == session->view.room.directory.host)
        {
            for (index = 0; index < NET_SESSION_CAPACITY; ++index)
            {
                NET_SESSION_LINK *link = &session->links[index];
                if (net_session_successor_synced(session, link))
                {
                    request.to = link->token;
                    operation = NET_DIRECTORY_TRANSFER;
                    break;
                }
            }
        }
        if (operation == NET_SESSION_IDLE)
        {
            if (field < session->next_request)
                return;
            operation = session->view.admitted ? NET_DIRECTORY_POLL : NET_DIRECTORY_LIST;
        }
    }
    if (operation == NET_DIRECTORY_UPDATE && session->publish_start)
    {
        session->view.busy = 0;
        result = net_session_can_start(session);
        session->view.busy = 1;
        if (!result)
        {
            session->intent = NET_SESSION_IDLE;
            session->publish_start = session->view.starting = session->view.busy = 0;
            net_session_error(session, "A player is still preparing");
            return;
        }
    }
    request.operation = (NET_DIRECTORY_OPERATION)operation;
    if (operation == NET_DIRECTORY_CREATE || operation == NET_DIRECTORY_UPDATE)
    {
        net_session_metadata(session, session->metadata, &session->draft);
        options.name = session->name;
        options.password = session->publish_start || session->keep_password ? NULL : session->password;
        options.data = session->metadata;
        options.data_size = sizeof(session->metadata);
        options.maximum = session->draft.maximum;
        options.join_in_progress = session->draft.join_in_progress;
        options.playing = session->publish_start;
        request.options = &options;
    }
    else if (operation == NET_DIRECTORY_JOIN)
    {
        request.room = session->joining;
        request.password = session->password;
        request.token = session->resume_token;
    }
    // only a peer with a confirmed world can take over a silent host
    if (operation == NET_DIRECTORY_POLL && session->config.fast_recovery && session->view.room.directory.playing && session->view.prepared && !session->view.finished && (session->view.token == session->view.room.directory.host || net_session_replica_ready(session, field, FIELD_RATE * 2)))
        request.recovery_epoch = session->view.room.directory.epoch;
    result = net_room_request(session->directory, &request);
    if (result == NET_OK)
    {
        session->request_active = 1;
        if (operation == NET_DIRECTORY_TRANSFER)
            session->stream.transferring = 1;
        if (signaling != NULL)
        {
            free(signaling->signal);
            signaling->signal = NULL;
            signaling->signal_size = 0;
        }
        if (session->intent == operation)
            session->intent = NET_SESSION_IDLE;
        if (operation == NET_DIRECTORY_LIST)
        {
            session->listing_count = 0;
            memset(session->listing, 0, sizeof(session->listing));
        }
    }
    else
    {
        session->intent = NET_SESSION_IDLE;
        session->view.busy = session->publish_start = session->publish_finish = session->view.starting = 0;
        net_session_error(session, "Directory request rejected");
        session->next_request = field + 120;
    }
}

void net_session_close(NET_SESSION *session)
{
    uint32 index;
    if (session == NULL)
        return;
    for (index = 0; index < NET_SESSION_CAPACITY; ++index)
    {
        net_session_link_close(&session->links[index]);
    }
    net_session_state_clear(session);
#if NET_SESSION_LAN_ENABLED
    if (session->lan)
        net_session_lan_close(session);
#endif
    if (session->directory != NULL)
        net_directory_close(session->directory);
    free(session);
}

sint32 net_session_replay_plan(NET_SESSION_REPLAY *plan, const NET_SESSION_FRAME *history, uint32 capacity, uint32 slot, uint32 current, uint32 previous, uint32 acknowledged, sint32 final)
{
    uint32 count = current - acknowledged;
    if (!plan || !history || !capacity || slot >= NET_SESSION_CAPACITY || (sint32)(acknowledged - previous) < 0 || (sint32)count < 0)
        return 0;
    if (final)
        count = 0;
    if (count >= capacity)
        return 0;
    for (uint32 i = 1; i <= count; ++i)
    {
        uint32 serial = acknowledged + i;
        const NET_SESSION_FRAME *frame = &history[serial % capacity];
        const NET_SESSION_INPUT *command = &frame->commands[slot];
        if (frame->tick != serial || frame->source[slot] != serial || command->type < 2 || command->type > 5)
            return 0;
    }
    *plan = (NET_SESSION_REPLAY){history, capacity, slot, acknowledged, count};
    return 1;
}

sint32 net_session_replay(const NET_SESSION_REPLAY *plan, NET_SESSION_INPUT commands[NET_SESSION_CAPACITY], NET_SESSION_SIMULATE simulate)
{
    if (!plan || !commands || !simulate || !plan->history || plan->slot >= NET_SESSION_CAPACITY || plan->count >= plan->capacity)
        return 0;
    for (uint32 i = 1; i <= plan->count; ++i)
    {
        uint32 serial = plan->acknowledged + i;
        commands[plan->slot] = plan->history[serial % plan->capacity].commands[plan->slot];
        if (!simulate(commands))
            return 0;
    }
    return 1;
}

#endif
