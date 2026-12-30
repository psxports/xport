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
        uint32 recovery_epoch;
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

    typedef struct NET_SESSION_INPUT
    {
        // held buttons; the simulation derives edges and combo history
        uint16 buttons, raw_buttons;
        uint32 axes;
        sint16 type;
    } NET_SESSION_INPUT;

    typedef struct NET_SESSION_CONFIG
    {
        const char *game;
        char metadata_tag[4], packet_tag[4], lan_tag[4];
        uint32 protocol, stages, choices, lan_game;
        uint16 lan_port;
        uint64 (*clock)(void);
        sint32 manual_handoff;
        sint32 fast_recovery;
    } NET_SESSION_CONFIG;

    enum
    {
        NET_SESSION_CAPACITY = 8,
        NET_SESSION_ENTITY_BITS = 13,
        NET_SESSION_ENTITY_SLOTS = (1 << NET_SESSION_ENTITY_BITS) - 1,
        NET_SESSION_ROOMS = 64,
        NET_SESSION_NAME_LIMIT = 16,
        NET_SESSION_TEXT_LIMIT = 32,
        NET_SESSION_CHAT_LINES = 16,
        NET_SESSION_STATE_LIMIT = 16 * 1024 * 1024
    };

    typedef struct NET_SESSION_SETTINGS
    {
        uint32 stage, maximum, score_limit, minutes;
        sint32 fill_bots, join_in_progress;
    } NET_SESSION_SETTINGS;

    typedef struct NET_SESSION_PLAYER
    {
        // slot8 means scene preparation without an assigned simulation actor
        uint32 token, choice, slot;
        sint32 ready;
        char name[NET_SESSION_NAME_LIMIT + 1];
        sint32 resume;
    } NET_SESSION_PLAYER;

    typedef struct NET_SESSION_CHAT
    {
        uint32 sequence, author;
        char name[NET_SESSION_NAME_LIMIT + 1];
        char text[NET_SESSION_TEXT_LIMIT + 1];
    } NET_SESSION_CHAT;

    typedef struct NET_SESSION_ROOM
    {
        NET_ROOM_INFO directory;
        NET_SESSION_SETTINGS settings;
        sint32 compatible;
    } NET_SESSION_ROOM;

    typedef struct NET_SESSION_STANDINGS
    {
        uint32 elapsed, winner, choices[NET_SESSION_CAPACITY];
        sint32 scores[NET_SESSION_CAPACITY];
        char names[NET_SESSION_CAPACITY][NET_SESSION_NAME_LIMIT + 1];
    } NET_SESSION_STANDINGS;

    typedef struct NET_SESSION_VIEW
    {
        NET_SESSION_ROOM rooms[NET_SESSION_ROOMS], room;
        NET_SESSION_PLAYER players[NET_SESSION_CAPACITY];
        NET_SESSION_CHAT chat[NET_SESSION_CHAT_LINES];
        uint32 room_count, player_count, chat_count;
        uint32 token, revision, match, seed, loaded;
        uint32 finished, returned;
        NET_SESSION_STANDINGS standings;
        sint32 prepared;
        sint32 busy, admitted, starting;
        char error[64];
    } NET_SESSION_VIEW;

    typedef struct NET_SESSION NET_SESSION;

    typedef struct NET_SESSION_FRAME
    {
        uint32 tick, mask;
        uint32 source[NET_SESSION_CAPACITY];
        NET_SESSION_INPUT commands[NET_SESSION_CAPACITY];
    } NET_SESSION_FRAME;

    // the motion component is not a complete world checkpoint
    typedef struct NET_SESSION_MOTION
    {
        uint32 entity, token, choice;
        sint32 position[3], center[3], velocity[3], spin[3];
        sint16 rotation[3][3];
    } NET_SESSION_MOTION;

    typedef struct NET_SESSION_MOTION_FRAME
    {
        uint32 tick, mask;
        uint32 source[NET_SESSION_CAPACITY];
        NET_SESSION_MOTION actors[NET_SESSION_CAPACITY];
    } NET_SESSION_MOTION_FRAME;

    typedef struct NET_SESSION_STATE
    {
        const uint8 *data;
        uint32 size, tick, source[NET_SESSION_CAPACITY];
    } NET_SESSION_STATE;

    void net_session_defaults(NET_SESSION_SETTINGS *settings);
    NET_SESSION *net_session_open(const NET_SESSION_CONFIG *config, const char *endpoint);
    const NET_SESSION_VIEW *net_session_view(const NET_SESSION *session);
    uint32 net_session_connection(const NET_SESSION *session, uint32 token);
    sint32 net_session_peer_stats(const NET_SESSION *session, uint32 token, NET_STATS *stats);
    sint32 net_session_host_connected(const NET_SESSION *session);
    // requests are queued behind the current directory transaction
    // recent successful Internet listing, including an empty directory
    sint32 net_session_directory_ready(const NET_SESSION *session);
    sint32 net_session_refresh(NET_SESSION *session);
    sint32 net_session_create(NET_SESSION *session, const char *name, const char *password, const NET_SESSION_SETTINGS *settings);
    sint32 net_session_join(NET_SESSION *session, const char *room, const char *password, uint32 token);
    // null password preserves the current room password
    sint32 net_session_configure(NET_SESSION *session, const char *name, const char *password, const NET_SESSION_SETTINGS *settings);
    sint32 net_session_select(NET_SESSION *session, uint32 choice, const char *name, sint32 ready);
    sint32 net_session_chat(NET_SESSION *session, const char *text);
    sint32 net_session_can_start(const NET_SESSION *session);
    sint32 net_session_start(NET_SESSION *session);
    // acknowledge the actual scene load for this match, independently of choice Ready
    sint32 net_session_loaded(NET_SESSION *session, uint32 match);
    // the gameplay authority assigns a slot after actual scene preparation
    sint32 net_session_player_loaded(const NET_SESSION *session, uint32 token);
    void net_session_resume_decision(NET_SESSION *session, uint32 token, sint32 accepted);
    sint32 net_session_assign_slot(NET_SESSION *session, uint32 token, uint32 slot);
    sint32 net_session_finish(NET_SESSION *session, uint32 match, uint32 tick, const uint32 tokens[NET_SESSION_CAPACITY], const NET_SESSION_STANDINGS *standings);
    sint32 net_session_return(NET_SESSION *session, uint32 match, uint32 tick);
    // sample once per fixed tick; clients predict local input outside this owner
    // reliable application commands for fixed-step games, delivered during poll
    typedef void (*NET_SESSION_COMMAND_RECEIVER)(uint32 token, uint32 tick, uint32 input, uint32 checksum);
    // opt in to a fixed roster with lobby-only admission during play
    void net_session_waiting_room(NET_SESSION *session);
    sint32 net_session_end_commands(NET_SESSION *session, uint32 match);
    void net_session_command_receiver(NET_SESSION *session, NET_SESSION_COMMAND_RECEIVER receive);
    // attest a live command replica after comparing it with the host at this tick
    sint32 net_session_command_confirmed(NET_SESSION *session, uint32 match, uint32 tick);
    // queue a complete fixed-step world for one loaded participant
    sint32 net_session_command_checkpoint(NET_SESSION *session, uint32 token, uint32 match, uint32 tick, const uint8 *data, uint32 size);
    // latest applied world tick for the current peer generation, zero while unknown
    uint32 net_session_checkpoint_ack(const NET_SESSION *session, uint32 token, uint32 match);
    sint32 net_session_command_send(NET_SESSION *session, uint32 token, uint32 match, uint32 tick, uint32 input, uint32 checksum);
    sint32 net_session_step(NET_SESSION *session, uint32 match, uint32 tick, const NET_SESSION_INPUT *command, NET_SESSION_FRAME *frame);
    // publish only after completing the authority simulation step
    sint32 net_session_motion_publish(NET_SESSION *session, uint32 match, const NET_SESSION_MOTION_FRAME *frame);
    sint32 net_session_motion_read(NET_SESSION *session, uint32 match, NET_SESSION_MOTION_FRAME *frame);
    typedef uint32 (*NET_SESSION_STATE_WRITER)(uint8 *data, uint32 size);
    // the writer must fill the exact size without polling or retaining the pointer
    sint32 net_session_state_capture(NET_SESSION *session, uint32 match, uint32 tick, uint32 size, NET_SESSION_STATE_WRITER writer);
    // slow links finish their previous frame independently
    sint32 net_session_state_publish(NET_SESSION *session, uint32 match, uint32 tick, const uint8 *data, uint32 size);
    // queue transfer to a synchronized member, zero cancels a pending selection
    sint32 net_session_transfer(NET_SESSION *session, uint32 token);
    sint32 net_session_handoff_wait(NET_SESSION *session, uint64 field);
    void net_session_state_applied(NET_SESSION *session, uint32 tick);
    // borrowed data survives until the next poll, publish or close
    sint32 net_session_state_read(NET_SESSION *session, uint32 match, NET_SESSION_STATE *state);
    // an in-flight create/join is drained and left before cancellation completes
    sint32 net_session_leave(NET_SESSION *session);
    void net_session_poll(NET_SESSION *session);
    // close cancels outstanding work; normally finish net_session_leave first
    void net_session_close(NET_SESSION *session);

    typedef struct NET_SESSION_REPLAY
    {
        const NET_SESSION_FRAME *history;
        uint32 capacity, slot, acknowledged, count;
    } NET_SESSION_REPLAY;

    typedef sint32 (*NET_SESSION_SIMULATE)(const NET_SESSION_INPUT commands[NET_SESSION_CAPACITY]);
    // validate the complete input range before replacing the predicted world
    sint32 net_session_replay_plan(NET_SESSION_REPLAY *plan, const NET_SESSION_FRAME *history, uint32 capacity, uint32 slot, uint32 current, uint32 previous, uint32 acknowledged, sint32 final);
    sint32 net_session_replay(const NET_SESSION_REPLAY *plan, NET_SESSION_INPUT commands[NET_SESSION_CAPACITY], NET_SESSION_SIMULATE simulate);

    #if defined(__cplusplus)
}
    #endif

#endif
#endif
