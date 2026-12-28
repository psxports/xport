#include "net.h"

#if USE_NET && defined(AP_WIN)

    #define WIN32_LEAN_AND_MEAN
    #include <winsock2.h>
    #include <ws2tcpip.h>
    #include <windows.h>
    #include <iphlpapi.h>
    #include <string.h>
    #include <limits.h>

enum
{
    LAN_FREE,
    LAN_CONNECTING,
    LAN_ACCEPTED,
    LAN_ACTIVE,
    LAN_CLOSED,
    LAN_CONNECTIONS = 8,
    LAN_METADATA = NET_LAN_METADATA_LIMIT,
    LAN_HEADER = 12,
    LAN_QUEUE = 2 * (LAN_HEADER + NET_LAN_MESSAGE_LIMIT)
};

typedef struct LAN_PACKET
{
    struct LAN_PACKET *next;
    uint32 size, offset;
    uint8 data[];
} LAN_PACKET;

typedef struct LAN_CONNECTION
{
    SOCKET socket;
    uint32 id, state, queued, received, expected;
    NET_LAN_ADDRESS address;
    uint8 header[LAN_HEADER], *data;
    LAN_PACKET *first, *last;
    sint32 error;
} LAN_CONNECTION;

struct NET_LAN
{
    SOCKET discovery, listener;
    uint32 game, port, stream_port, nonce, next_id, metadata_size;
    sint32 published;
    uint8 metadata[LAN_METADATA];
    LAN_CONNECTION connections[LAN_CONNECTIONS];
    NET_LAN_EVENT room;
    uint8 room_data[LAN_METADATA];
    sint32 room_pending;
};

static void lan_write(uint8 *data, uint32 value)
{
    value = htonl(value);
    memcpy(data, &value, sizeof(value));
}

static uint32 lan_read(const uint8 *data)
{
    uint32 value;
    memcpy(&value, data, sizeof(value));
    return ntohl(value);
}

static SOCKET lan_socket(sint32 type)
{
    SOCKET socket_value = socket(AF_INET, type, 0);
    u_long nonblocking = 1;
    if (socket_value != INVALID_SOCKET && ioctlsocket(socket_value, FIONBIO, &nonblocking) != 0)
    {
        closesocket(socket_value);
        return INVALID_SOCKET;
    }
    return socket_value;
}

static void lan_reset(LAN_CONNECTION *connection)
{
    LAN_PACKET *packet;
    if (connection->socket != INVALID_SOCKET)
        closesocket(connection->socket);
    while ((packet = connection->first) != NULL)
    {
        connection->first = packet->next;
        free(packet);
    }
    free(connection->data);
    memset(connection, 0, sizeof(*connection));
    connection->socket = INVALID_SOCKET;
}

static void lan_disconnect(LAN_CONNECTION *connection, sint32 error)
{
    connection->state = LAN_CLOSED;
    connection->error = error;
    if (connection->socket != INVALID_SOCKET)
    {
        closesocket(connection->socket);
        connection->socket = INVALID_SOCKET;
    }
}

static LAN_CONNECTION *lan_slot(NET_LAN *lan, SOCKET socket_value, struct sockaddr_in *address, uint32 state)
{
    uint32 index;
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        LAN_CONNECTION *connection = &lan->connections[index];
        if (connection->state == LAN_FREE)
        {
            // never reuse an ID while stale caller references might survive
            if (lan->next_id == 0 || lan->next_id > INT_MAX)
                return NULL;
            connection->socket = socket_value;
            connection->id = lan->next_id++;
            connection->state = state;
            connection->address.ip = ntohl(address->sin_addr.s_addr);
            connection->address.port = ntohs(address->sin_port);
            return connection;
        }
    }
    return NULL;
}

NET_LAN *net_lan_open(uint32 game, uint32 discovery_port, sint32 host)
{
    WSADATA data;
    NET_LAN *lan;
    struct sockaddr_in address = {0};
    sint32 length = sizeof(address);
    uint32 index;
    BOOL broadcast = TRUE;
    if (game == 0 || discovery_port == 0 || discovery_port > 65535 || WSAStartup(MAKEWORD(2, 2), &data) != 0)
        return NULL;
    lan = calloc(1, sizeof(*lan));
    if (lan == NULL)
    {
        WSACleanup();
        return NULL;
    }
    lan->discovery = lan->listener = INVALID_SOCKET;
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        lan->connections[index].socket = INVALID_SOCKET;
    }
    lan->game = game;
    lan->port = discovery_port;
    lan->next_id = 1;
    lan->nonce = (uint32)GetTickCount64();
    lan->discovery = lan_socket(SOCK_DGRAM);
    address.sin_family = AF_INET;
    address.sin_port = host ? htons((uint16)discovery_port) : 0;
    if (lan->discovery == INVALID_SOCKET || setsockopt(lan->discovery, SOL_SOCKET, SO_BROADCAST, (char *)&broadcast, sizeof(broadcast)) != 0 || bind(lan->discovery, (struct sockaddr *)&address, sizeof(address)) != 0)
    {
        net_lan_close(lan);
        return NULL;
    }
    if (host)
    {
        lan->listener = lan_socket(SOCK_STREAM);
        address.sin_port = 0;
        if (lan->listener == INVALID_SOCKET || bind(lan->listener, (struct sockaddr *)&address, sizeof(address)) != 0 || listen(lan->listener, LAN_CONNECTIONS) != 0 || getsockname(lan->listener, (struct sockaddr *)&address, &length) != 0)
        {
            net_lan_close(lan);
            return NULL;
        }
        lan->stream_port = ntohs(address.sin_port);
    }
    return lan;
}

sint32 net_lan_publish(NET_LAN *lan, const void *metadata, uint32 size)
{
    if (lan == NULL || lan->listener == INVALID_SOCKET || size > LAN_METADATA || (metadata == NULL && size != 0))
        return NET_ERROR_ARGUMENT;
    lan->published = metadata != NULL;
    lan->metadata_size = size;
    if (size != 0)
        memcpy(lan->metadata, metadata, size);
    return NET_OK;
}

static sint32 lan_broadcast(NET_LAN *lan, const uint8 *query, struct sockaddr_in *address)
{
    IP_ADAPTER_ADDRESSES *adapters, *adapter;
    ULONG size = 0;
    ULONG flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER;
    sint32 sent = 0;
    if (GetAdaptersAddresses(AF_INET, flags, NULL, NULL, &size) != ERROR_BUFFER_OVERFLOW || size > 1048576)
        return 0;
    adapters = malloc(size);
    if (adapters == NULL)
        return 0;
    if (GetAdaptersAddresses(AF_INET, flags, NULL, adapters, &size) == NO_ERROR)
    {
        for (adapter = adapters; adapter != NULL; adapter = adapter->Next)
        {
            IP_ADAPTER_UNICAST_ADDRESS *unicast;
            if (adapter->OperStatus != IfOperStatusUp || adapter->IfType == IF_TYPE_SOFTWARE_LOOPBACK)
                continue;
            for (unicast = adapter->FirstUnicastAddress; unicast != NULL; unicast = unicast->Next)
            {
                struct sockaddr_in *local = (struct sockaddr_in *)unicast->Address.lpSockaddr;
                uint32 mask, broadcast;
                if (local == NULL || local->sin_family != AF_INET || unicast->OnLinkPrefixLength == 0 || unicast->OnLinkPrefixLength > 30)
                    continue;
                mask = 0xffffffffu << (32 - unicast->OnLinkPrefixLength);
                broadcast = ntohl(local->sin_addr.s_addr) | ~mask;
                address->sin_addr.s_addr = htonl(broadcast);
                if (sendto(lan->discovery, (const char *)query, 20, 0, (struct sockaddr *)address, sizeof(*address)) == 20)
                    sent = 1;
            }
        }
    }
    free(adapters);
    return sent;
}

sint32 net_lan_query(NET_LAN *lan, uint32 ip)
{
    uint8 query[20] = {'X', 'P', 'L', '1'};
    struct sockaddr_in address = {0};
    if (lan == NULL || lan->listener != INVALID_SOCKET)
        return NET_ERROR_ARGUMENT;
    address.sin_family = AF_INET;
    address.sin_port = htons((uint16)lan->port);
    address.sin_addr.s_addr = htonl(ip == 0 ? INADDR_BROADCAST : ip);
    lan_write(query + 4, lan->game);
    lan_write(query + 8, 1);
    lan_write(query + 12, ++lan->nonce);
    if (ip == 0 && lan_broadcast(lan, query, &address))
        return NET_OK;
    address.sin_addr.s_addr = htonl(ip == 0 ? INADDR_BROADCAST : ip);
    return sendto(lan->discovery, (char *)query, sizeof(query), 0, (struct sockaddr *)&address, sizeof(address)) == sizeof(query) ? NET_OK : NET_ERROR_TRANSPORT;
}

sint32 net_lan_connect(NET_LAN *lan, NET_LAN_ADDRESS address)
{
    struct sockaddr_in remote = {0};
    SOCKET socket_value;
    LAN_CONNECTION *connection;
    sint32 result;
    if (lan == NULL || address.ip == 0 || address.port == 0 || address.port > 65535)
        return NET_ERROR_ARGUMENT;
    remote.sin_family = AF_INET;
    remote.sin_addr.s_addr = htonl(address.ip);
    remote.sin_port = htons((uint16)address.port);
    socket_value = lan_socket(SOCK_STREAM);
    if (socket_value == INVALID_SOCKET)
        return NET_ERROR_TRANSPORT;
    result = connect(socket_value, (struct sockaddr *)&remote, sizeof(remote));
    if (result != 0 && WSAGetLastError() != WSAEWOULDBLOCK)
    {
        closesocket(socket_value);
        return NET_ERROR_TRANSPORT;
    }
    connection = lan_slot(lan, socket_value, &remote, result == 0 ? LAN_ACCEPTED : LAN_CONNECTING);
    if (connection == NULL)
    {
        closesocket(socket_value);
        return NET_ERROR_LIMIT;
    }
    return (sint32)connection->id;
}

sint32 net_lan_send(NET_LAN *lan, uint32 id, const void *data, uint32 size)
{
    uint32 index;
    if (lan == NULL || (data == NULL && size != 0))
        return NET_ERROR_ARGUMENT;
    if (size > NET_LAN_MESSAGE_LIMIT)
        return NET_ERROR_LIMIT;
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        LAN_CONNECTION *connection = &lan->connections[index];
        if (connection->id == id && connection->state == LAN_ACTIVE)
        {
            LAN_PACKET *packet;
            if (size + LAN_HEADER > LAN_QUEUE - connection->queued)
                return NET_ERROR_BACKPRESSURE;
            packet = malloc(sizeof(*packet) + LAN_HEADER + size);
            if (packet == NULL)
                return NET_ERROR_MEMORY;
            packet->next = NULL;
            packet->offset = 0;
            packet->size = LAN_HEADER + size;
            memcpy(packet->data, "XPS1", 4);
            lan_write(packet->data + 4, lan->game);
            lan_write(packet->data + 8, size);
            if (size != 0)
                memcpy(packet->data + LAN_HEADER, data, size);
            if (connection->last != NULL)
                connection->last->next = packet;
            else
                connection->first = packet;
            connection->last = packet;
            connection->queued += packet->size;
            return NET_OK;
        }
    }
    return NET_ERROR_STATE;
}

static void lan_discovery(NET_LAN *lan)
{
    uint32 count;
    for (count = 0; count < 16 && !lan->room_pending; ++count)
    {
        uint8 packet[20 + LAN_METADATA];
        struct sockaddr_in address;
        sint32 length = sizeof(address);
        sint32 size = recvfrom(lan->discovery, (char *)packet, sizeof(packet), 0, (struct sockaddr *)&address, &length);
        if (size < 0)
            break;
        if (size < 20 || memcmp(packet, "XPL1", 4) != 0 || lan_read(packet + 4) != lan->game)
            continue;
        if (lan_read(packet + 8) == 1 && size == 20 && lan->published)
        {
            lan_write(packet + 8, 2);
            lan_write(packet + 16, lan->stream_port);
            memcpy(packet + 20, lan->metadata, lan->metadata_size);
            sendto(lan->discovery, (char *)packet, 20 + lan->metadata_size, 0, (struct sockaddr *)&address, sizeof(address));
        }
        else if (lan->listener == INVALID_SOCKET && lan_read(packet + 8) == 2 && lan_read(packet + 12) == lan->nonce && lan_read(packet + 16) > 0 && lan_read(packet + 16) <= 65535)
        {
            memset(&lan->room, 0, sizeof(lan->room));
            lan->room.kind = NET_LAN_ROOM;
            lan->room.address.ip = ntohl(address.sin_addr.s_addr);
            lan->room.address.port = lan_read(packet + 16);
            lan->room.size = size - 20;
            memcpy(lan->room_data, packet + 20, lan->room.size);
            lan->room_pending = 1;
        }
    }
}

static void lan_progress(NET_LAN *lan, LAN_CONNECTION *connection)
{
    uint32 budget;
    if (connection->state == LAN_CONNECTING)
    {
        fd_set writable, failed;
        struct timeval timeout = {0};
        FD_ZERO(&writable);
        FD_ZERO(&failed);
        FD_SET(connection->socket, &writable);
        FD_SET(connection->socket, &failed);
        if (select(0, NULL, &writable, &failed, &timeout) > 0)
        {
            sint32 error = 0, length = sizeof(error);
            if (getsockopt(connection->socket, SOL_SOCKET, SO_ERROR, (char *)&error, &length) != 0 || error != 0 || FD_ISSET(connection->socket, &failed))
                lan_disconnect(connection, NET_ERROR_TRANSPORT);
            else
                connection->state = LAN_ACCEPTED;
        }
    }
    if (connection->state != LAN_ACTIVE)
        return;
    for (budget = 0; budget < 4 && connection->first != NULL; ++budget)
    {
        LAN_PACKET *packet = connection->first;
        sint32 sent = send(connection->socket, (char *)packet->data + packet->offset, packet->size - packet->offset, 0);
        if (sent < 0)
        {
            if (WSAGetLastError() != WSAEWOULDBLOCK)
                lan_disconnect(connection, NET_ERROR_TRANSPORT);
            break;
        }
        if (sent == 0)
            break;
        packet->offset += sent;
        if (packet->offset == packet->size)
        {
            connection->first = packet->next;
            if (connection->first == NULL)
                connection->last = NULL;
            connection->queued -= packet->size;
            free(packet);
        }
    }
    if (connection->state != LAN_ACTIVE || (connection->received >= LAN_HEADER && connection->received == LAN_HEADER + connection->expected))
        return;
    for (budget = 0; budget < 2; ++budget)
    {
        sint32 received;
        if (connection->received < LAN_HEADER)
        {
            received = recv(connection->socket, (char *)connection->header + connection->received, LAN_HEADER - connection->received, 0);
            if (received > 0)
            {
                connection->received += received;
                if (connection->received == LAN_HEADER)
                {
                    connection->expected = lan_read(connection->header + 8);
                    if (memcmp(connection->header, "XPS1", 4) != 0 || lan_read(connection->header + 4) != lan->game || connection->expected > NET_LAN_MESSAGE_LIMIT)
                    {
                        lan_disconnect(connection, NET_ERROR_ARGUMENT);
                        return;
                    }
                    if (connection->expected != 0)
                    {
                        connection->data = malloc(connection->expected);
                        if (connection->data == NULL)
                        {
                            lan_disconnect(connection, NET_ERROR_MEMORY);
                            return;
                        }
                    }
                }
            }
        }
        else
        {
            if (connection->expected == 0)
                return;
            received = recv(connection->socket, (char *)connection->data + connection->received - LAN_HEADER, LAN_HEADER + connection->expected - connection->received, 0);
            if (received > 0)
                connection->received += received;
        }
        if (received <= 0)
        {
            if (received == 0 || WSAGetLastError() != WSAEWOULDBLOCK)
                lan_disconnect(connection, received == 0 ? 0 : NET_ERROR_TRANSPORT);
            return;
        }
        if (connection->received >= LAN_HEADER && connection->received == LAN_HEADER + connection->expected)
            return;
    }
}

sint32 net_lan_poll(NET_LAN *lan, NET_LAN_EVENT *event, void *data, uint32 capacity)
{
    uint32 index;
    if (lan == NULL || event == NULL || (data == NULL && capacity != 0))
        return NET_ERROR_ARGUMENT;
    lan_discovery(lan);
    if (lan->listener != INVALID_SOCKET)
    {
        struct sockaddr_in address;
        sint32 length = sizeof(address);
        SOCKET accepted = accept(lan->listener, (struct sockaddr *)&address, &length);
        if (accepted != INVALID_SOCKET)
        {
            u_long nonblocking = 1;
            if (ioctlsocket(accepted, FIONBIO, &nonblocking) != 0 || lan_slot(lan, accepted, &address, LAN_ACCEPTED) == NULL)
                closesocket(accepted);
        }
    }
    // service every connection even when the caller must grow a receive buffer
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        lan_progress(lan, &lan->connections[index]);
    }
    if (lan->room_pending)
    {
        *event = lan->room;
        if (capacity < event->size)
            return NET_ERROR_BUFFER;
        if (event->size != 0)
            memcpy(data, lan->room_data, event->size);
        lan->room_pending = 0;
        return NET_OK;
    }
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        LAN_CONNECTION *connection = &lan->connections[index];
        if (connection->state == LAN_ACCEPTED || connection->state == LAN_CLOSED || (connection->state == LAN_ACTIVE && connection->received >= LAN_HEADER && connection->received == LAN_HEADER + connection->expected))
        {
            memset(event, 0, sizeof(*event));
            event->connection = connection->id;
            event->address = connection->address;
            event->error = connection->error;
            if (connection->state == LAN_ACCEPTED)
            {
                event->kind = NET_LAN_CONNECTED;
                connection->state = LAN_ACTIVE;
            }
            else if (connection->state == LAN_CLOSED)
            {
                event->kind = NET_LAN_DISCONNECTED;
                lan_reset(connection);
            }
            else
            {
                event->kind = NET_LAN_MESSAGE;
                event->size = connection->expected;
                if (capacity < event->size)
                    return NET_ERROR_BUFFER;
                if (event->size != 0)
                    memcpy(data, connection->data, event->size);
                free(connection->data);
                connection->data = NULL;
                connection->received = connection->expected = 0;
            }
            return NET_OK;
        }
    }
    return NET_EMPTY;
}

void net_lan_disconnect(NET_LAN *lan, uint32 id)
{
    uint32 index;
    if (lan == NULL)
        return;
    for (index = 0; index < LAN_CONNECTIONS; ++index)
    {
        if (lan->connections[index].id == id && lan->connections[index].state != LAN_FREE)
            lan_disconnect(&lan->connections[index], 0);
    }
}

void net_lan_close(NET_LAN *lan)
{
    uint32 index;
    if (lan != NULL)
    {
        for (index = 0; index < LAN_CONNECTIONS; ++index)
        {
            lan_reset(&lan->connections[index]);
        }
        if (lan->listener != INVALID_SOCKET)
            closesocket(lan->listener);
        if (lan->discovery != INVALID_SOCKET)
            closesocket(lan->discovery);
        free(lan);
        WSACleanup();
    }
}

#elif USE_NET

NET_LAN *net_lan_open(uint32 game, uint32 port, sint32 host)
{
    (void)game;
    (void)port;
    (void)host;
    return NULL;
}

sint32 net_lan_publish(NET_LAN *lan, const void *data, uint32 size)
{
    (void)lan;
    (void)data;
    (void)size;
    return NET_ERROR_UNSUPPORTED;
}

sint32 net_lan_query(NET_LAN *lan, uint32 ip)
{
    (void)lan;
    (void)ip;
    return NET_ERROR_UNSUPPORTED;
}

sint32 net_lan_connect(NET_LAN *lan, NET_LAN_ADDRESS address)
{
    (void)lan;
    (void)address;
    return NET_ERROR_UNSUPPORTED;
}

sint32 net_lan_send(NET_LAN *lan, uint32 id, const void *data, uint32 size)
{
    (void)lan;
    (void)id;
    (void)data;
    (void)size;
    return NET_ERROR_UNSUPPORTED;
}

sint32 net_lan_poll(NET_LAN *lan, NET_LAN_EVENT *event, void *data, uint32 size)
{
    (void)lan;
    (void)event;
    (void)data;
    (void)size;
    return NET_ERROR_UNSUPPORTED;
}

void net_lan_close(NET_LAN *lan)
{
    (void)lan;
}

void net_lan_disconnect(NET_LAN *lan, uint32 id)
{
    (void)lan;
    (void)id;
}

#endif
