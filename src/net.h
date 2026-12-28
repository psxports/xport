#ifndef NET_H
#define NET_H

#include "xport.h"

#if USE_NET

    #if defined(__cplusplus)
extern "C"
{
    #endif

    typedef struct NET_PEER NET_PEER;

    typedef enum NET_CHANNEL
    {
        NET_RELIABLE,
        NET_UNRELIABLE,
        NET_CHANNEL_COUNT
    } NET_CHANNEL;

    typedef enum NET_STATE
    {
        NET_NEW,
        NET_CONNECTING,
        NET_CONNECTED,
        NET_DISCONNECTED,
        NET_FAILED,
        NET_CLOSED
    } NET_STATE;

    typedef enum NET_SIGNAL
    {
        NET_OFFER,
        NET_ANSWER
    } NET_SIGNAL;

    typedef enum NET_EVENT_KIND
    {
        NET_EVENT_STATE,
        NET_EVENT_SIGNAL,
        NET_EVENT_MESSAGE,
        NET_EVENT_ERROR
    } NET_EVENT_KIND;

    enum
    {
        NET_EMPTY = 0,
        NET_OK = 1,
        NET_ERROR_ARGUMENT = -1,
        NET_ERROR_STATE = -2,
        NET_ERROR_BACKPRESSURE = -3,
        NET_ERROR_BUFFER = -4,
        NET_ERROR_TRANSPORT = -5,
        NET_ERROR_MEMORY = -6,
        NET_ERROR_LIMIT = -7,
        NET_ERROR_UNSUPPORTED = -8,
        NET_MESSAGE_LIMIT = 16384,
        NET_SIGNAL_LIMIT = 65536,
        NET_ICE_LIMIT = 8,
        NET_LAN_MESSAGE_LIMIT = NET_SIGNAL_LIMIT + 8,
        NET_LAN_METADATA_LIMIT = 512
    };

    typedef struct NET_ICE_SERVER
    {
        const char *url;
        const char *username;
        const char *password;
    } NET_ICE_SERVER;

    typedef struct NET_CONFIG
    {
        const NET_ICE_SERVER *ice_servers;
        uint32 ice_server_count;
        uint32 message_limit;
        uint32 queue_bytes;
        uint32 send_buffer_limit;
        sint32 relay_only;
    } NET_CONFIG;

    typedef struct NET_EVENT
    {
        NET_EVENT_KIND kind;
        NET_CHANNEL channel;
        NET_STATE state;
        NET_SIGNAL signal;
        uint32 size;
        sint32 error;
    } NET_EVENT;

    typedef struct NET_STATS
    {
        uint64 sent_messages, received_messages, dropped_messages;
        uint64 sent_bytes, received_bytes;
        uint32 queued_bytes, buffered_bytes;
        NET_STATE state;
        // minus one means the selected route is not yet known
        sint32 relay;
    } NET_STATS;

    // null config selects local ICE with bounded default buffers
    NET_PEER *net_create(const NET_CONFIG *config);
    // the initiator calls connect; the other endpoint accepts an offer through signal
    sint32 net_connect(NET_PEER *peer);
    // signal payloads are complete, nul-terminated SDP including the terminating byte
    sint32 net_signal(NET_PEER *peer, NET_SIGNAL signal, const void *payload, uint32 size);
    // success means accepted by transport, not acknowledged by gameplay
    sint32 net_send(NET_PEER *peer, NET_CHANNEL channel, const void *payload, uint32 size);
    // a short buffer reports event.size and leaves the event queued
    sint32 net_poll(NET_PEER *peer, NET_EVENT *event, void *payload, uint32 capacity);
    void net_get_stats(NET_PEER *peer, NET_STATS *stats);
    // public operations and destruction belong to the game thread
    void net_destroy(NET_PEER *peer);

    typedef struct NET_DIRECTORY NET_DIRECTORY;

    typedef enum NET_DIRECTORY_OPERATION
    {
        NET_DIRECTORY_LIST,
        NET_DIRECTORY_CREATE,
        NET_DIRECTORY_JOIN,
        NET_DIRECTORY_POLL,
        NET_DIRECTORY_SIGNAL,
        NET_DIRECTORY_UPDATE,
        NET_DIRECTORY_TRANSFER,
        NET_DIRECTORY_LEAVE
    } NET_DIRECTORY_OPERATION;

    typedef struct NET_DIRECTORY_EVENT
    {
        NET_DIRECTORY_OPERATION operation;
        uint32 status, size;
        sint32 error;
    } NET_DIRECTORY_EVENT;

    // directory bodies use the documented bounded JSON protocol; game metadata stays opaque
    NET_DIRECTORY *net_directory_open(const char *url, const char *game);
    // one request at a time; list uses no body and create uses no room ID
    sint32 net_directory_request(NET_DIRECTORY *directory, NET_DIRECTORY_OPERATION operation, const char *room, const char *json);
    // size includes a trailing nul; short buffers preserve the response, HTTP errors retain their status
    sint32 net_directory_poll(NET_DIRECTORY *directory, NET_DIRECTORY_EVENT *event, void *json, uint32 capacity);
    void net_directory_close(NET_DIRECTORY *directory);

    enum
    {
        NET_ROOM_DATA_LIMIT = 256,
        NET_ROOM_MEMBER_LIMIT = 64
    };

    typedef struct NET_ROOM_OPTIONS
    {
        const char *name, *password;
        const void *data;
        uint32 data_size, maximum;
        sint32 join_in_progress, playing;
    } NET_ROOM_OPTIONS;

    typedef struct NET_ROOM_REQUEST
    {
        NET_DIRECTORY_OPERATION operation;
        const NET_ROOM_OPTIONS *options;
        const char *room, *password;
        uint32 token, to;
        NET_SIGNAL signal;
        const void *data;
        uint32 size;
    } NET_ROOM_REQUEST;

    typedef struct NET_ROOM_INFO
    {
        char id[37], name[49];
        uint32 maximum, players, revision, founder, host, epoch;
        sint32 protected_room, join_in_progress, playing, compatible;
        uint32 member_count, members[NET_ROOM_MEMBER_LIMIT], data_size;
        uint8 online[NET_ROOM_MEMBER_LIMIT], data[NET_ROOM_DATA_LIMIT];
        // public session generations aligned with members
        uint32 connections[NET_ROOM_MEMBER_LIMIT];
    } NET_ROOM_INFO;

    typedef enum NET_ROOM_EVENT_KIND
    {
        NET_ROOM_LISTING,
        NET_ROOM_UPDATED,
        NET_ROOM_SIGNAL,
        NET_ROOM_COMPLETE,
        NET_ROOM_ERROR
    } NET_ROOM_EVENT_KIND;

    typedef struct NET_ROOM_EVENT
    {
        NET_ROOM_EVENT_KIND kind;
        NET_DIRECTORY_OPERATION operation;
        uint32 status, token, from, sequence, size;
        NET_SIGNAL signal;
        sint32 error;
        char code[48];
        NET_ROOM_INFO room;
        // signal sender's session generation
        uint32 connection;
    } NET_ROOM_EVENT;

    // typed room facade shares the directory owner; do not mix raw and typed polling
    sint32 net_room_request(NET_DIRECTORY *directory, const NET_ROOM_REQUEST *request);
    sint32 net_room_poll(NET_DIRECTORY *directory, NET_ROOM_EVENT *event, void *signal, uint32 capacity);
    // retries the unchanged request after an ambiguous transport failure or HTTP overload
    sint32 net_room_retry(NET_DIRECTORY *directory);
    // borrowed ICE strings remain owned by the directory; net_create copies them
    sint32 net_room_config(NET_DIRECTORY *directory, NET_CONFIG *config);

    typedef struct NET_LAN NET_LAN;

    typedef struct NET_LAN_ADDRESS
    {
        // numeric IPv4 in host order, for example 0x7f000001
        uint32 ip, port;
    } NET_LAN_ADDRESS;

    typedef enum NET_LAN_EVENT_KIND
    {
        NET_LAN_ROOM,
        NET_LAN_CONNECTED,
        NET_LAN_MESSAGE,
        NET_LAN_DISCONNECTED
    } NET_LAN_EVENT_KIND;

    typedef struct NET_LAN_EVENT
    {
        NET_LAN_EVENT_KIND kind;
        uint32 connection, size;
        NET_LAN_ADDRESS address;
        sint32 error;
    } NET_LAN_EVENT;

    // Windows-only discovery and bounded local TCP bootstrap; game IDs separate protocols
    NET_LAN *net_lan_open(uint32 game, uint32 discovery_port, sint32 host);
    sint32 net_lan_publish(NET_LAN *lan, const void *metadata, uint32 size);
    // ip=0 broadcasts; an explicit local address permits directed discovery
    sint32 net_lan_query(NET_LAN *lan, uint32 ip);
    // returns a positive connection ID or a negative error
    sint32 net_lan_connect(NET_LAN *lan, NET_LAN_ADDRESS address);
    sint32 net_lan_send(NET_LAN *lan, uint32 connection, const void *data, uint32 size);
    void net_lan_disconnect(NET_LAN *lan, uint32 connection);
    sint32 net_lan_poll(NET_LAN *lan, NET_LAN_EVENT *event, void *data, uint32 capacity);
    void net_lan_close(NET_LAN *lan);

    #if defined(__cplusplus)
}
    #endif

#endif
#endif
