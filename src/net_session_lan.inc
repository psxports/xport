#ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <bcrypt.h>

enum
{
    LAN_LIST = 1,
    LAN_ADMIT,
    LAN_MEMBERS,
    LAN_SDP,
    LAN_PULSE,
    LAN_EXIT,
    LAN_PUBLIC_SIZE = 146,
    LAN_VERIFIER_SIZE = 32,
    LAN_PRIVATE_SIZE = 158 + LAN_VERIFIER_SIZE
};

typedef struct NET_SESSION_HANDSHAKE
{
    NET_PEER *peer;
    uint64 started;
    uint32 connection;
    sint32 sent;
} NET_SESSION_HANDSHAKE;

typedef struct NET_SESSION_LAN
{
    const NET_SESSION_CONFIG *config;
    NET_LAN *socket;
    NET_SESSION_HANDSHAKE pending[NET_SESSION_CAPACITY];
    NET_LAN_ADDRESS addresses[NET_SESSION_ROOMS];
    uint64 pulse, joining, retry;
    uint8 data[NET_LAN_MESSAGE_LIMIT];
    uint8 verifier[LAN_VERIFIER_SIZE];
    sint32 hosting;
} NET_SESSION_LAN;

static sint32 net_session_lan_open(NET_SESSION *session)
{
    NET_SESSION_LAN *lan = calloc(1, sizeof(*lan));
    if (lan == NULL)
        return 0;
    lan->config = &session->config;
    lan->socket = net_lan_open(lan->config->lan_game, lan->config->lan_port, 0);
    if (lan->socket == NULL)
    {
        free(lan);
        return 0;
    }
    session->lan = lan;
    return 1;
}

static void net_session_lan_reset(NET_SESSION_LAN *lan, sint32 hosting)
{
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        net_destroy(lan->pending[i].peer);
    }
    memset(lan->pending, 0, sizeof(lan->pending));
    net_lan_close(lan->socket);
    lan->socket = net_lan_open(lan->config->lan_game, lan->config->lan_port, hosting);
    lan->hosting = hosting;
    lan->joining = 0;
    lan->retry = lan->config->clock() + FIELD_RATE;
}

static void net_session_lan_close(NET_SESSION *session)
{
    NET_SESSION_LAN *lan = session->lan;
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        net_destroy(lan->pending[i].peer);
    }
    net_lan_close(lan->socket);
    free(lan);
}

static void net_session_lan_complete(NET_SESSION *session, NET_DIRECTORY_OPERATION operation, const char *error)
{
    NET_ROOM_EVENT event = {0};
    event.kind = error ? NET_ROOM_ERROR : NET_ROOM_COMPLETE;
    event.operation = operation;
    event.status = error ? 409 : 200;
    if (error)
        snprintf(event.code, sizeof(event.code), "%s", error);
    if (operation == NET_DIRECTORY_CREATE || operation == NET_DIRECTORY_UPDATE || operation == NET_DIRECTORY_JOIN)
        SecureZeroMemory(session->password, sizeof(session->password));
    net_session_directory_event(session, &event);
}

static sint32 net_session_lan_verifier(const char *room, const char *password, uint8 *verifier)
{
    BCRYPT_ALG_HANDLE algorithm = NULL;
    if (BCryptOpenAlgorithmProvider(&algorithm, BCRYPT_SHA256_ALGORITHM, NULL, BCRYPT_ALG_HANDLE_HMAC_FLAG) < 0)
        return 0;
    NTSTATUS status = BCryptDeriveKeyPBKDF2(algorithm, (PUCHAR)password, (ULONG)strlen(password), (PUCHAR)room, 36, 100000, verifier, LAN_VERIFIER_SIZE, 0);
    BCryptCloseAlgorithmProvider(algorithm, 0);
    return status >= 0;
}

static sint32 net_session_lan_password(const NET_SESSION *session, const char *password)
{
    uint8 verifier[LAN_VERIFIER_SIZE];
    const NET_ROOM_INFO *room = &session->view.room.directory;
    if (!room->protected_room)
        return !password[0];
    if (!password[0] || !net_session_lan_verifier(room->id, password, verifier))
        return 0;
    uint32 difference = 0;
    for (uint32 i = 0; i < LAN_VERIFIER_SIZE; ++i)
    {
        difference |= verifier[i] ^ session->lan->verifier[i];
    }
    SecureZeroMemory(verifier, sizeof(verifier));
    return difference == 0;
}

static uint32 net_session_lan_encode(const NET_SESSION_LAN *lan, uint8 *data, const NET_ROOM_INFO *room, uint32 token)
{
    memcpy(data, lan->config->lan_tag, 4);
    net_session_put(data + 4, token ? LAN_MEMBERS : LAN_LIST);
    net_session_put(data + 8, token);
    memcpy(data + 12, room->id, 37);
    memcpy(data + 49, room->name, 49);
    memcpy(data + 98, room->data, NET_SESSION_METADATA_SIZE);
    net_session_put(data + 130, room->protected_room | room->playing * 2);
    net_session_put(data + 134, room->players);
    net_session_put(data + 138, room->revision);
    net_session_put(data + 142, room->epoch);
    if (!token)
        return LAN_PUBLIC_SIZE;
    net_session_put(data + 146, room->founder);
    net_session_put(data + 150, room->host);
    net_session_put(data + 154, room->member_count);
    // only admitted peers receive the verifier over the private channel
    memcpy(data + 158, lan->verifier, LAN_VERIFIER_SIZE);
    for (uint32 i = 0; i < room->member_count; ++i)
    {
        uint8 *member = data + LAN_PRIVATE_SIZE + i * 9;
        net_session_put(member, room->members[i]);
        net_session_put(member + 4, room->connections[i]);
        member[8] = room->online[i];
    }
    return LAN_PRIVATE_SIZE + room->member_count * 9;
}

static sint32 net_session_lan_decode(const NET_SESSION *session, NET_SESSION_ROOM *result, const uint8 *data, uint32 size, uint32 token)
{
    NET_ROOM_INFO room = {0};
    uint32 active = 0, mask = 0;
    if (size < LAN_PUBLIC_SIZE || memcmp(data, session->config.lan_tag, 4) || net_session_get(data + 4) != (token ? LAN_MEMBERS : LAN_LIST) || net_session_get(data + 8) != token)
        return 0;
    memcpy(room.id, data + 12, 37);
    memcpy(room.name, data + 49, 49);
    if (room.id[36] || strlen(room.id) != 36 || room.name[48] || !net_session_text(room.name, 32, 0))
        return 0;
    memcpy(room.data, data + 98, NET_SESSION_METADATA_SIZE);
    room.compatible = 1;
    room.data_size = NET_SESSION_METADATA_SIZE;
    room.maximum = net_session_get(room.data + 12);
    room.join_in_progress = net_session_get(room.data + 28);
    room.protected_room = net_session_get(data + 130) & 1;
    room.playing = net_session_get(data + 130) >> 1;
    room.players = net_session_get(data + 134);
    room.revision = net_session_get(data + 138);
    room.epoch = net_session_get(data + 142);
    if (!room.players || room.players > room.maximum || net_session_get(data + 130) > 3 || !room.epoch || !room.revision)
        return 0;
    if (!token)
        return size == LAN_PUBLIC_SIZE && net_session_read_room(session, result, &room);
    if (size < LAN_PRIVATE_SIZE)
        return 0;
    room.founder = net_session_get(data + 146);
    room.host = net_session_get(data + 150);
    room.member_count = net_session_get(data + 154);
    if (room.member_count > NET_ROOM_MEMBER_LIMIT || size != LAN_PRIVATE_SIZE + room.member_count * 9)
        return 0;
    for (uint32 i = 0; i < room.member_count; ++i)
    {
        const uint8 *member = data + LAN_PRIVATE_SIZE + i * 9;
        room.members[i] = net_session_get(member);
        room.connections[i] = net_session_get(member + 4);
        room.online[i] = member[8];
        if (!room.members[i] || !room.connections[i] || room.online[i] > 1)
            return 0;
        for (uint32 j = 0; j < i; ++j)
        {
            if (room.members[i] == room.members[j])
                return 0;
        }
        active += room.online[i];
        if (room.online[i] && room.members[i] == token)
            mask |= 1;
        if (room.online[i] && room.members[i] == room.host)
            mask |= 2;
    }
    return active == room.players && mask == 3 && room.founder == room.members[0] && net_session_read_room(session, result, &room);
}

static NET_SESSION_LINK *net_session_lan_link(NET_SESSION *session, uint32 token)
{
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        if (session->links[i].token == token)
            return &session->links[i];
    }
    return NULL;
}

static uint32 net_session_lan_token(const NET_ROOM_INFO *room)
{
    for (uint32 attempt = 0; attempt < 16; ++attempt)
    {
        uint32 token, i;
        if (rand_s(&token))
            return 0;
        for (i = 0; i < room->member_count && token != room->members[i]; ++i)
        {
        }
        if (token && i == room->member_count)
            return token;
    }
    return 0;
}

static void net_session_lan_update(NET_SESSION *session, const NET_ROOM_INFO *room, uint32 token)
{
    NET_ROOM_EVENT event = {0};
    event.kind = NET_ROOM_UPDATED;
    event.token = token;
    event.room = *room;
    net_session_directory_event(session, &event);
}

static void net_session_lan_change(NET_SESSION *session, uint32 operation)
{
    NET_ROOM_INFO room = session->view.room.directory;
    NET_SESSION_LAN *lan = session->lan;
    if (operation == NET_DIRECTORY_CREATE)
    {
        uint32 a, b, c, d;
        net_session_lan_reset(lan, 1);
        if (!lan->socket || rand_s(&a) || rand_s(&b) || rand_s(&c) || rand_s(&d) || !(room.host = net_session_lan_token(&room)))
        {
            net_session_lan_reset(lan, 0);
            net_session_lan_complete(session, operation, "LAN unavailable");
            return;
        }
        snprintf(room.id, sizeof(room.id), "%08x-%04x-4%03x-8%03x-%04x%08x", a, b >> 16, b & 4095, c & 4095, c >> 16, d);
        room.founder = room.members[0] = room.host;
        room.member_count = room.connections[0] = room.online[0] = room.players = room.epoch = 1;
    }
    else
    {
        session->view.busy = 0;
        if (room.host != session->view.token || room.players > session->draft.maximum || (session->publish_start && !net_session_can_start(session)))
        {
            net_session_lan_complete(session, operation, "Room changed");
            return;
        }
    }
    ++room.revision;
    room.compatible = 1;
    room.data_size = NET_SESSION_METADATA_SIZE;
    net_session_metadata(session, room.data, &session->draft);
    room.maximum = session->draft.maximum;
    room.playing = session->publish_start;
    room.join_in_progress = session->draft.join_in_progress;
    if (!session->publish_start && !session->keep_password)
    {
        uint8 verifier[LAN_VERIFIER_SIZE] = {0};
        room.protected_room = session->password[0] != 0;
        if (room.protected_room && !net_session_lan_verifier(room.id, session->password, verifier))
        {
            if (operation == NET_DIRECTORY_CREATE)
                net_session_lan_reset(lan, 0);
            net_session_lan_complete(session, operation, "LAN password unavailable");
            return;
        }
        memcpy(lan->verifier, verifier, sizeof(verifier));
    }
    snprintf(room.name, sizeof(room.name), "%s", session->name);
    net_session_lan_update(session, &room, room.host);
    net_session_lan_complete(session, operation, NULL);
}

static void net_session_lan_attach(NET_SESSION *session, NET_SESSION_HANDSHAKE *pending, const NET_ROOM_INFO *room, uint32 local, uint32 remote)
{
    NET_SESSION_LINK *link = net_session_lan_link(session, 0);
    if (link == NULL)
        return;
    net_session_lan_update(session, room, local);
    link->peer = pending->peer;
    link->token = remote;
    link->connection = net_session_connection(session, remote);
    link->connected = 1;
    link->heartbeat = session->config.clock();
    pending->peer = NULL;
    if (!session->lan->hosting)
    {
        session->lan->joining = 0;
        net_session_lan_complete(session, NET_DIRECTORY_JOIN, NULL);
    }
}

static void net_session_lan_admit(NET_SESSION *session, NET_SESSION_HANDSHAKE *pending, uint8 *data, uint32 size)
{
    NET_ROOM_INFO room = session->view.room.directory;
    uint32 token, i, reason = 0;
    if (size != 82 || memcmp(data, session->config.lan_tag, 4) || net_session_get(data + 4) != LAN_ADMIT || memcmp(data + 12, room.id, 37) || data[81])
        return;
    token = net_session_get(data + 8);
    for (i = 0; i < room.member_count && room.members[i] != token; ++i)
    {
    }
    if (!net_session_lan_password(session, (char *)data + 49))
        reason = 1;
    else if (room.players >= room.maximum || !net_session_lan_link(session, 0))
        reason = 2;
    else if (i == room.member_count)
    {
        if (token)
            reason = 4;
        else if (room.playing && !room.join_in_progress)
            reason = 5;
        else if (i == NET_ROOM_MEMBER_LIMIT)
            reason = 6;
        else if (!(token = net_session_lan_token(&room)))
            reason = 3;
        else
            room.members[room.member_count++] = token;
    }
    else if (room.online[i])
        reason = 7;
    else if (room.connections[i] == 0xFFFFFFFFu)
        reason = 3;
    if (reason)
    {
        net_session_put(data + 8, reason);
        net_send(pending->peer, NET_RELIABLE, data, 12);
        return;
    }
    ++room.connections[i];
    room.online[i] = 1;
    ++room.players;
    ++room.revision;
    size = net_session_lan_encode(session->lan, data, &room, token);
    if (net_send(pending->peer, NET_RELIABLE, data, size) == NET_OK)
        net_session_lan_attach(session, pending, &room, room.host, token);
}

static void net_session_lan_message(NET_SESSION *session, NET_SESSION_LINK *link, const uint8 *data, uint32 size)
{
    NET_SESSION_VIEW *view = &session->view;
    NET_ROOM_INFO *room = &view->room.directory;
    uint32 kind = net_session_get(data + 4);
    if (kind == LAN_MEMBERS && link->token == room->host)
    {
        NET_SESSION_ROOM next;
        if (net_session_lan_decode(session, &next, data, size, view->token) && !strcmp(room->id, next.directory.id) && next.directory.revision > room->revision && next.directory.epoch >= room->epoch)
        {
            memcpy(session->lan->verifier, data + 158, LAN_VERIFIER_SIZE);
            net_session_lan_update(session, &next.directory, view->token);
        }
        return;
    }
    if (size < 12 || net_session_get(data + 8) != room->epoch)
        return;
    if (kind == LAN_PULSE && size == 16)
    {
        link->heartbeat = session->config.clock();
        link->mesh_revision = net_session_get(data + 12);
    }
    if (kind == LAN_EXIT)
        link->heartbeat = ~(uint64)0;
    if (kind == LAN_SDP && size > 32 && size <= NET_MESSAGE_LIMIT)
    {
        uint32 from = net_session_get(data + 12), to = net_session_get(data + 16);
        NET_SESSION_LINK *peer;
        if (net_session_connection(session, from) != net_session_get(data + 20) || net_session_connection(session, to) != net_session_get(data + 24) || net_session_get(data + 28) > NET_ANSWER)
            return;
        if (view->token == room->host && from == link->token)
        {
            peer = net_session_lan_link(session, to);
            if (peer && peer->connected)
                net_send(peer->peer, NET_RELIABLE, data, size);
        }
        else if (link->token == room->host && to == view->token)
        {
            net_session_links(session);
            peer = net_session_lan_link(session, from);
            if (peer && peer->peer)
                net_signal(peer->peer, net_session_get(data + 28), data + 32, size - 32);
        }
    }
}

static void net_session_lan_bootstrap(NET_SESSION *session, uint64 field)
{
    NET_SESSION_LAN *lan = session->lan;
    uint8 *data = lan->data;
    NET_LAN_EVENT event;
    for (uint32 n = 0; n < 64 && net_lan_poll(lan->socket, &event, data, NET_LAN_MESSAGE_LIMIT) == NET_OK; ++n)
    {
        if (event.kind == NET_LAN_ROOM)
        {
            NET_SESSION_ROOM room;
            uint32 i;
            if (session->view.admitted || lan->joining || !net_session_lan_decode(session, &room, data, event.size, 0))
                continue;
            for (i = 0; i < session->view.room_count && strcmp(session->view.rooms[i].directory.id, room.directory.id); ++i)
            {
            }
            if (i < NET_SESSION_ROOMS)
            {
                if (i == session->view.room_count)
                    ++session->view.room_count;
                session->view.rooms[i] = room;
                lan->addresses[i] = event.address;
            }
            continue;
        }
        for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
        {
            NET_SESSION_HANDSHAKE *p = &lan->pending[i];
            if (event.kind == NET_LAN_CONNECTED && !p->peer)
            {
                NET_CONFIG config = {0};
                config.message_limit = NET_MESSAGE_LIMIT;
                p->peer = net_create(&config);
                p->started = field;
                p->connection = event.connection;
                if (!p->peer || (!lan->hosting && net_connect(p->peer) != NET_OK))
                    net_lan_disconnect(lan->socket, event.connection);
                break;
            }
            if (!p->peer || p->connection != event.connection)
                continue;
            if (event.kind == NET_LAN_MESSAGE && event.size > 4 && net_session_get(data) == (lan->hosting ? NET_OFFER : NET_ANSWER))
                net_signal(p->peer, net_session_get(data), data + 4, event.size - 4);
            break;
        }
    }
    for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
    {
        NET_SESSION_HANDSHAKE *p = &lan->pending[i];
        NET_EVENT e;
        if (!p->peer)
            continue;
        for (uint32 n = 0; p->peer && n < 16 && net_poll(p->peer, &e, data + 4, NET_SIGNAL_LIMIT) == NET_OK; ++n)
        {
            if (e.kind == NET_EVENT_SIGNAL)
            {
                net_session_put(data, e.signal);
                net_lan_send(lan->socket, p->connection, data, e.size + 4);
            }
            else if (!lan->hosting && e.kind == NET_EVENT_STATE && e.state == NET_CONNECTED && !p->sent)
            {
                memcpy(data, session->config.lan_tag, 4);
                net_session_put(data + 4, LAN_ADMIT);
                net_session_put(data + 8, session->resume_token);
                memcpy(data + 12, session->joining, 37);
                memset(data + 49, 0, 33);
                memcpy(data + 49, session->password, strlen(session->password));
                p->sent = net_send(p->peer, NET_RELIABLE, data, 82) == NET_OK;
            }
            else if (e.kind == NET_EVENT_MESSAGE && e.channel == NET_RELIABLE && e.size >= 12 && !memcmp(data + 4, session->config.lan_tag, 4))
            {
                uint32 token = net_session_get(data + 12);
                NET_SESSION_ROOM next;
                if (lan->hosting)
                    net_session_lan_admit(session, p, data + 4, e.size);
                else if (net_session_get(data + 8) == LAN_ADMIT)
                {
                    static const char *const errors[] = {
                        "join_denied", "wrong_password", "room_full", "join_denied",
                        "member_not_found", "match_in_progress", "identity_limit", "already_connected",
                    };
                    net_session_lan_complete(session, NET_DIRECTORY_JOIN, errors[token < sizeof(errors) / sizeof(*errors) ? token : 0]);
                    net_session_lan_reset(lan, 0);
                    return;
                }
                else if (token && net_session_lan_decode(session, &next, data + 4, e.size, token) && !strcmp(next.directory.id, session->joining) && next.directory.host != token)
                {
                    memcpy(lan->verifier, data + 4 + 158, LAN_VERIFIER_SIZE);
                    net_session_lan_attach(session, p, &next.directory, token, next.directory.host);
                }
            }
        }
        if (!p->peer || field - p->started > FIELD_RATE * 20)
        {
            net_lan_disconnect(lan->socket, p->connection);
            net_destroy(p->peer);
            memset(p, 0, sizeof(*p));
        }
    }
}

static void net_session_lan_poll(NET_SESSION *session, uint64 field)
{
    NET_SESSION_LAN *lan = session->lan;
    NET_SESSION_VIEW *view = &session->view;
    NET_ROOM_INFO *room = &view->room.directory;
    uint8 *data = lan->data;
    uint32 operation = session->intent;
    session->intent = NET_SESSION_IDLE;
    if (operation == NET_DIRECTORY_LIST)
    {
        view->room_count = 0;
        net_lan_query(lan->socket, 0);
    }
    if (operation == NET_DIRECTORY_CREATE || operation == NET_DIRECTORY_UPDATE)
        net_session_lan_change(session, operation);
    if (operation == NET_DIRECTORY_JOIN)
    {
        for (uint32 i = 0; i < view->room_count; ++i)
        {
            if (!strcmp(session->joining, view->rooms[i].directory.id) && net_lan_connect(lan->socket, lan->addresses[i]) > 0)
            {
                lan->joining = field + FIELD_RATE * 20;
                break;
            }
        }
        if (!lan->joining)
            net_session_lan_complete(session, operation, "LAN connection failed");
    }
    if (operation == NET_DIRECTORY_LEAVE || session->leave_after_admission)
    {
        memcpy(data, session->config.lan_tag, 4);
        net_session_put(data + 4, LAN_EXIT);
        net_session_put(data + 8, room->epoch);
        for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
        {
            if (session->links[i].connected)
                net_send(session->links[i].peer, NET_RELIABLE, data, 12);
        }
        session->leave_after_admission = 0;
        net_session_lan_complete(session, NET_DIRECTORY_LEAVE, NULL);
        net_session_lan_reset(lan, 0);
        session->intent = NET_DIRECTORY_LIST;
        return;
    }
    if (lan->joining && field >= lan->joining)
    {
        net_session_lan_complete(session, NET_DIRECTORY_JOIN, "LAN timeout");
        net_session_lan_reset(lan, 0);
    }
    if (!lan->socket && field >= lan->retry)
        net_session_lan_reset(lan, lan->hosting);
    if (lan->socket)
        net_session_lan_bootstrap(session, field);
    if (!view->admitted)
        return;
    net_session_host_roster(session);
    net_session_peers(session);
    NET_ROOM_INFO next = *room;
    NET_SESSION_LINK *host = net_session_lan_link(session, room->host);
    uint32 mesh_revision = 0;
    if ((session->config.manual_handoff || view->token == room->founder) && view->token != room->host && field >= lan->pulse)
    {
        // the successor must finish relaying offers before it gives up hosting
        mesh_revision = room->revision;
        for (uint32 i = 0; i < room->member_count; ++i)
        {
            if (!room->online[i] || room->members[i] == view->token)
                continue;
            NET_SESSION_LINK *peer = net_session_lan_link(session, room->members[i]);
            if (!peer || !peer->connected || peer->connection != room->connections[i])
            {
                mesh_revision = 0;
                break;
            }
        }
    }
    for (uint32 i = 0; i < room->member_count; ++i)
    {
        uint32 token = room->members[i];
        NET_SESSION_LINK *link = net_session_lan_link(session, token);
        if (!room->online[i] || token == view->token || !link)
            continue;
        uint32 timeout = token == room->host && (session->config.fast_recovery ? net_session_replica_ready(session, field, 0) : session->waiting_room && view->prepared) ? 4 : 15;
        if ((link->heartbeat == ~(uint64)0 || field > link->heartbeat + FIELD_RATE * timeout) && (view->token == room->host || token == room->host))
        {
            next.online[i] = 0;
            --next.players;
            ++next.revision;
            if (token == room->host)
                next.host = 0;
            continue;
        }
        if (link->connected && field >= lan->pulse)
        {
            memcpy(data, session->config.lan_tag, 4);
            net_session_put(data + 4, LAN_PULSE);
            net_session_put(data + 8, room->epoch);
            net_session_put(data + 12, mesh_revision);
            net_send(link->peer, NET_RELIABLE, data, 16);
        }
        if (view->token == room->host && link->connected && link->advertised != room->revision)
        {
            uint32 size = net_session_lan_encode(lan, data, room, token);
            if (net_send(link->peer, NET_RELIABLE, data, size) == NET_OK)
                link->advertised = room->revision;
        }
        if (link->signal && host && host->connected && link->signal_size <= NET_MESSAGE_LIMIT - 32)
        {
            memcpy(data, session->config.lan_tag, 4);
            net_session_put(data + 4, LAN_SDP);
            net_session_put(data + 8, room->epoch);
            net_session_put(data + 12, view->token);
            net_session_put(data + 16, token);
            net_session_put(data + 20, net_session_connection(session, view->token));
            net_session_put(data + 24, link->connection);
            net_session_put(data + 28, link->signal_kind);
            memcpy(data + 32, link->signal, link->signal_size);
            if (net_send(host->peer, NET_RELIABLE, data, 32 + link->signal_size) == NET_OK)
            {
                free(link->signal);
                link->signal = NULL;
            }
        }
        if (link->mesh_revision == room->revision && net_session_successor_synced(session, link))
            next.host = token;
    }
    if (field >= lan->pulse)
        lan->pulse = field + FIELD_RATE;
    if (!next.host)
    {
        for (uint32 i = 0; i < next.member_count; ++i)
        {
            if (next.online[i])
            {
                next.host = next.members[i];
                break;
            }
        }
    }
    if (next.host != room->host)
    {
        ++next.epoch;
        ++next.revision;
        if (room->host == view->token)
        {
            for (uint32 i = 0; i < NET_SESSION_CAPACITY; ++i)
            {
                NET_SESSION_LINK *link = &session->links[i];
                if (link->connected)
                {
                    uint32 size = net_session_lan_encode(lan, data, &next, link->token);
                    net_send(link->peer, NET_RELIABLE, data, size);
                }
            }
        }
    }
    if (next.revision != room->revision)
        net_session_lan_update(session, &next, view->token);
    if (lan->hosting != (room->host == view->token))
        net_session_lan_reset(lan, room->host == view->token);
    if (lan->hosting && lan->socket)
    {
        uint32 size = net_session_lan_encode(lan, data, room, 0);
        net_lan_publish(lan->socket, data, size);
    }
}
