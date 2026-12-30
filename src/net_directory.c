#include <stdio.h>
#include <string.h>

#include "net.h"

#if USE_NET

    #if defined(AP_WIN)
        #define WIN32_LEAN_AND_MEAN
        #include <windows.h>
        #include <winhttp.h>
        #include <bcrypt.h>
    #elif defined(AP_WEB)
        #include <emscripten.h>
    #endif

enum
{
    NET_DIRECTORY_RESPONSE_LIMIT = 2097152,
    NET_DIRECTORY_REQUEST_LIMIT = 70000
};

typedef struct NET_DIRECTORY_JOB
{
    NET_DIRECTORY_EVENT event;
    char *body, *response;
    char room[37];
    uint32 used;
    sint32 done, consumed, closing;
    #if defined(AP_WIN)
    CRITICAL_SECTION mutex;
    volatile LONG references;
    HINTERNET session, connection, request;
    uint64 started;
    char chunk[8192];
    #endif
} NET_DIRECTORY_JOB;

typedef struct NET_ROOM_ICE
{
    char url[512], username[256], password[512];
} NET_ROOM_ICE;

struct NET_DIRECTORY
{
    char url[1024], game[33];
    NET_DIRECTORY_JOB *job;
    NET_ROOM_INFO room;
    uint32 token, connection, next_send, ack;
    sint32 typed, phase, retryable;
    const char *cursor, *end;
    NET_ROOM_ICE ice_data[NET_ICE_LIMIT];
    NET_ICE_SERVER ice_servers[NET_ICE_LIMIT];
    uint32 ice_count;
};

    #include "net_json.h"

static void directory_lock(NET_DIRECTORY_JOB *job)
{
    #if defined(AP_WIN)
    EnterCriticalSection(&job->mutex);
    #else
    (void)job;
    #endif
}

static void directory_unlock(NET_DIRECTORY_JOB *job)
{
    #if defined(AP_WIN)
    LeaveCriticalSection(&job->mutex);
    #else
    (void)job;
    #endif
}

static void directory_release(NET_DIRECTORY_JOB *job)
{
    #if defined(AP_WIN)
    if (InterlockedDecrement(&job->references) != 0)
        return;
    DeleteCriticalSection(&job->mutex);
    #endif
    free(job->body);
    free(job->response);
    free(job);
}

static void directory_finish(NET_DIRECTORY_JOB *job, sint32 error)
{
    job->event.error = error;
    job->event.size = job->used + 1;
    job->done = 1;
}

static sint32 directory_append(NET_DIRECTORY_JOB *job, const void *data, uint32 size)
{
    char *response;
    if (size > NET_DIRECTORY_RESPONSE_LIMIT - job->used)
    {
        directory_finish(job, NET_ERROR_LIMIT);
        return NET_ERROR_LIMIT;
    }
    response = realloc(job->response, job->used + size + 1);
    if (response == NULL)
    {
        directory_finish(job, NET_ERROR_MEMORY);
        return NET_ERROR_MEMORY;
    }
    job->response = response;
    if (size != 0)
        memcpy(response + job->used, data, size);
    job->used += size;
    response[job->used] = '\0';
    return NET_OK;
}

    #if defined(AP_WIN)

static sint32 directory_random(uint32 *value)
{
    do
    {
        if (BCryptGenRandom(NULL, (PUCHAR)value, sizeof(*value), BCRYPT_USE_SYSTEM_PREFERRED_RNG) < 0)
            return NET_ERROR_TRANSPORT;
    } while (*value == 0);
    return NET_OK;
}

static void directory_check(NET_DIRECTORY_JOB *job, BOOL result)
{
    if (!result && GetLastError() != ERROR_IO_PENDING)
        directory_finish(job, NET_ERROR_TRANSPORT);
}

static void CALLBACK directory_status(HINTERNET request, DWORD_PTR context, DWORD status, void *information, DWORD size)
{
    NET_DIRECTORY_JOB *job = (NET_DIRECTORY_JOB *)context;
    if (job == NULL)
        return;
    if (status == WINHTTP_CALLBACK_STATUS_HANDLE_CLOSING)
    {
        directory_release(job);
        return;
    }
    directory_lock(job);
    if (!job->closing && !job->done)
    {
        if (status == WINHTTP_CALLBACK_STATUS_SENDREQUEST_COMPLETE)
            directory_check(job, WinHttpReceiveResponse(request, NULL));
        else if (status == WINHTTP_CALLBACK_STATUS_HEADERS_AVAILABLE)
        {
            DWORD code = 0, bytes = sizeof(code);
            if (!WinHttpQueryHeaders(request, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, NULL, &code, &bytes, NULL))
                directory_finish(job, NET_ERROR_TRANSPORT);
            else
            {
                job->event.status = code;
                directory_check(job, WinHttpReadData(request, job->chunk, sizeof(job->chunk), NULL));
            }
        }
        else if (status == WINHTTP_CALLBACK_STATUS_READ_COMPLETE)
        {
            if (size == 0)
            {
                if (directory_append(job, NULL, 0) == NET_OK)
                    directory_finish(job, 0);
            }
            else if (directory_append(job, information, size) == NET_OK)
                directory_check(job, WinHttpReadData(request, job->chunk, sizeof(job->chunk), NULL));
        }
        else if (status == WINHTTP_CALLBACK_STATUS_REQUEST_ERROR)
            directory_finish(job, NET_ERROR_TRANSPORT);
    }
    directory_unlock(job);
}

static sint32 directory_start(NET_DIRECTORY_JOB *job, const char *url)
{
    WCHAR address[1400], host[256];
    URL_COMPONENTS parts;
    const WCHAR *method = job->event.operation == NET_DIRECTORY_LIST ? L"GET" : L"POST";
    DWORD_PTR context = (DWORD_PTR)job;
    DWORD flags;
    memset(&parts, 0, sizeof(parts));
    parts.dwStructSize = sizeof(parts);
    parts.dwHostNameLength = parts.dwUrlPathLength = parts.dwExtraInfoLength = (DWORD)-1;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, url, -1, address, sizeof(address) / sizeof(*address)) || !WinHttpCrackUrl(address, 0, 0, &parts) || parts.dwHostNameLength >= sizeof(host) / sizeof(*host))
        return NET_ERROR_ARGUMENT;
    memcpy(host, parts.lpszHostName, parts.dwHostNameLength * sizeof(*host));
    host[parts.dwHostNameLength] = L'\0';
    job->session = WinHttpOpen(L"xport-net/1", WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY, NULL, NULL, WINHTTP_FLAG_ASYNC);
    if (job->session == NULL || !WinHttpSetTimeouts(job->session, 5000, 8000, 8000, 8000))
        return NET_ERROR_TRANSPORT;
    job->connection = WinHttpConnect(job->session, host, parts.nPort, 0);
    if (job->connection == NULL)
        return NET_ERROR_TRANSPORT;
    flags = parts.nScheme == INTERNET_SCHEME_HTTPS ? WINHTTP_FLAG_SECURE : 0;
    job->request = WinHttpOpenRequest(job->connection, method, parts.lpszUrlPath, NULL, NULL, WINHTTP_DEFAULT_ACCEPT_TYPES, flags);
    if (job->request == NULL)
        return NET_ERROR_TRANSPORT;
    // keep tokens and room passwords at the configured origin
    flags = WINHTTP_OPTION_REDIRECT_POLICY_NEVER;
    if (!WinHttpSetOption(job->request, WINHTTP_OPTION_REDIRECT_POLICY, &flags, sizeof(flags)) || !WinHttpSetOption(job->request, WINHTTP_OPTION_CONTEXT_VALUE, &context, sizeof(context)))
        return NET_ERROR_TRANSPORT;
    InterlockedIncrement(&job->references);
    if (WinHttpSetStatusCallback(job->request, directory_status, WINHTTP_CALLBACK_FLAG_ALL_COMPLETIONS | WINHTTP_CALLBACK_FLAG_HANDLES, 0) == WINHTTP_INVALID_STATUS_CALLBACK)
    {
        InterlockedDecrement(&job->references);
        return NET_ERROR_TRANSPORT;
    }
    directory_lock(job);
    job->started = GetTickCount64();
    directory_check(job, WinHttpSendRequest(job->request, L"Content-Type: application/json\r\n", (DWORD)-1, job->body, job->body == NULL ? 0 : (DWORD)strlen(job->body), job->body == NULL ? 0 : (DWORD)strlen(job->body), context));
    directory_unlock(job);
    return NET_OK;
}

static void directory_stop(NET_DIRECTORY_JOB *job)
{
    directory_lock(job);
    job->closing = 1;
    directory_unlock(job);
    if (job->request != NULL)
        WinHttpCloseHandle(job->request);
    if (job->connection != NULL)
        WinHttpCloseHandle(job->connection);
    if (job->session != NULL)
        WinHttpCloseHandle(job->session);
    directory_release(job);
}

    #elif defined(AP_WEB)

EMSCRIPTEN_KEEPALIVE void net_directory_web_result(NET_DIRECTORY_JOB *job, uint32 status, const char *data, uint32 size, sint32 error)
{
    job->event.status = status;
    if (error == 0)
        error = directory_append(job, data, size) == NET_OK ? 0 : job->event.error;
    directory_finish(job, error);
}

// clang-format off
EM_JS(void, directory_web_start, (NET_DIRECTORY_JOB *job, const char *address, const char *body), {
    const map = Module.xportDirectories || (Module.xportDirectories = new Map());
    const controller = new AbortController();
    const entry = {controller};
    const url = UTF8ToString(address);
    const options = {method: body ? 'POST' : 'GET', redirect: 'error', credentials: 'omit', cache: 'no-store', signal: controller.signal};
    if (body) {
        options.headers = {'Content-Type': 'application/json'};
        options.body = UTF8ToString(body);
    }
    map.set(job, entry);
    entry.timer = setTimeout(() => controller.abort(), 30000);
    (async () => {
        let reader;
        try {
            const response = await fetch(url, options);
            reader = response.body.getReader();
            const chunks = [];
            let size = 0;
            for (;;) {
                const chunk = await reader.read();
                if (map.get(job) !== entry) return;
                if (chunk.done) break;
                size += chunk.value.length;
                if (size > 2097152) {
                    _net_directory_web_result(job, response.status, 0, 0, -7);
                    return;
                }
                chunks.push(chunk.value);
            }
            if (map.get(job) !== entry) return;
            const pointer = _malloc(size + 1);
            if (!pointer) {
                _net_directory_web_result(job, response.status, 0, 0, -6);
                return;
            }
            let offset = 0;
            for (const chunk of chunks) {
                HEAPU8.set(chunk, pointer + offset);
                offset += chunk.length;
            }
            _net_directory_web_result(job, response.status, pointer, size, 0);
            _free(pointer);
        } catch (error) {
            if (map.get(job) === entry) _net_directory_web_result(job, 0, 0, 0, -5);
        } finally {
            clearTimeout(entry.timer);
            if (reader) {
                try { await reader.cancel(); } catch (_) {}
            }
        }
    })();
});

EM_JS(void, directory_web_stop, (NET_DIRECTORY_JOB *job), {
    const map = Module.xportDirectories;
    const entry = map && map.get(job);
    if (entry) {
        map.delete(job);
        clearTimeout(entry.timer);
        entry.controller.abort();
    }
});

EM_JS(sint32, directory_random, (uint32 *value), {
    try {
        const bytes = new Uint32Array(1);
        do { crypto.getRandomValues(bytes); } while (!bytes[0]);
        HEAPU32[value >> 2] = bytes[0];
        return 1;
    } catch (_) { return -5; }
});
// clang-format on

static sint32 directory_start(NET_DIRECTORY_JOB *job, const char *url)
{
    directory_web_start(job, url, job->body);
    return NET_OK;
}

static void directory_stop(NET_DIRECTORY_JOB *job)
{
    directory_web_stop(job);
    directory_release(job);
}

    #endif

NET_DIRECTORY *net_directory_open(const char *url, const char *game)
{
    NET_DIRECTORY *directory;
    uint32 length, i;
    if (url == NULL || game == NULL || strlen(url) >= 1024 || strlen(game) == 0 || strlen(game) > 32)
        return NULL;
    // plain HTTP is reserved for the local test service
    if (strncmp(url, "https://", 8) != 0 && strncmp(url, "http://127.0.0.1:", 17) != 0)
        return NULL;
    for (i = 0; url[i] != '\0'; ++i)
    {
        if ((uint8)url[i] <= 32 || (uint8)url[i] >= 127 || strchr("@?#\\", url[i]) != NULL)
            return NULL;
    }
    for (i = 0; game[i] != '\0'; ++i)
    {
        if (!((game[i] >= 'a' && game[i] <= 'z') || (game[i] >= '0' && game[i] <= '9') || game[i] == '-' || game[i] == '_'))
            return NULL;
    }
    directory = calloc(1, sizeof(*directory));
    if (directory == NULL)
        return NULL;
    strcpy(directory->url, url);
    strcpy(directory->game, game);
    length = (uint32)strlen(url);
    while (length > 0 && directory->url[length - 1] == '/')
    {
        directory->url[--length] = '\0';
    }
    return directory;
}

sint32 net_directory_request(NET_DIRECTORY *directory, NET_DIRECTORY_OPERATION operation, const char *room, const char *json)
{
    static const char *actions[] = {"", "", "join", "poll", "signal", "update", "transfer", "leave"};
    NET_DIRECTORY_JOB *job;
    NET_DIRECTORY_JOB *previous;
    char url[1400];
    sint32 result;
    uint32 i;
    if (directory == NULL || operation < NET_DIRECTORY_LIST || operation > NET_DIRECTORY_LEAVE || (operation == NET_DIRECTORY_LIST ? json != NULL : json == NULL) || (json != NULL && strlen(json) > NET_DIRECTORY_REQUEST_LIMIT))
        return NET_ERROR_ARGUMENT;
    if (operation >= NET_DIRECTORY_JOIN)
    {
        if (room == NULL || strlen(room) != 36)
            return NET_ERROR_ARGUMENT;
        for (i = 0; i < 36; ++i)
        {
            if (!((room[i] >= '0' && room[i] <= '9') || (room[i] >= 'a' && room[i] <= 'f') || room[i] == '-'))
                return NET_ERROR_ARGUMENT;
        }
    }
    else if (room != NULL)
        return NET_ERROR_ARGUMENT;
    previous = directory->job;
    if (previous != NULL && !previous->consumed)
        return NET_ERROR_STATE;
    snprintf(url, sizeof(url), "%s/v1/%s/rooms%s%s%s%s", directory->url, directory->game, room == NULL ? "" : "/", room == NULL ? "" : room, room == NULL ? "" : "/", actions[operation]);
    job = calloc(1, sizeof(*job));
    if (job == NULL)
        return NET_ERROR_MEMORY;
    job->event.operation = operation;
    if (room != NULL)
        strcpy(job->room, room);
    #if defined(AP_WIN)
    InitializeCriticalSection(&job->mutex);
    job->references = 1;
    #endif
    if (json != NULL)
    {
        job->body = malloc(strlen(json) + 1);
        if (job->body == NULL)
        {
            directory_release(job);
            return NET_ERROR_MEMORY;
        }
        strcpy(job->body, json);
    }
    result = directory_start(job, url);
    if (result != NET_OK)
    {
        directory_stop(job);
        return result;
    }
    directory->job = job;
    if (previous != NULL)
        directory_stop(previous);
    directory->typed = directory->phase = directory->retryable = 0;
    directory->cursor = directory->end = NULL;
    return NET_OK;
}

sint32 net_directory_poll(NET_DIRECTORY *directory, NET_DIRECTORY_EVENT *event, void *json, uint32 capacity)
{
    NET_DIRECTORY_JOB *job;
    sint32 result = NET_EMPTY;
    if (directory == NULL || event == NULL || (json == NULL && capacity != 0))
        return NET_ERROR_ARGUMENT;
    job = directory->job;
    if (job == NULL)
        return NET_EMPTY;
    directory_lock(job);
    #if defined(AP_WIN)
    if (!job->done && GetTickCount64() - job->started >= 30000)
        directory_finish(job, NET_ERROR_TRANSPORT);
    #endif
    if (job->done && !job->consumed)
    {
        *event = job->event;
        if (job->event.error != 0)
        {
            job->consumed = 1;
            result = NET_OK;
        }
        else if (capacity < event->size)
            result = NET_ERROR_BUFFER;
        else
        {
            memcpy(json, job->response, event->size);
            job->consumed = 1;
            result = NET_OK;
        }
    }
    directory_unlock(job);
    return result;
}

typedef struct ROOM_WRITER
{
    char *data;
    uint32 used;
    sint32 error;
} ROOM_WRITER;

static void room_write(ROOM_WRITER *writer, const char *data, uint32 size)
{
    if (writer->error != 0)
        return;
    if (size > NET_DIRECTORY_REQUEST_LIMIT - writer->used)
    {
        writer->error = NET_ERROR_LIMIT;
        return;
    }
    memcpy(writer->data + writer->used, data, size);
    writer->used += size;
    writer->data[writer->used] = '\0';
}

static void room_literal(ROOM_WRITER *writer, const char *text)
{
    room_write(writer, text, (uint32)strlen(text));
}

static void room_number(ROOM_WRITER *writer, uint32 value)
{
    char digits[16];
    snprintf(digits, sizeof(digits), "%u", value);
    room_literal(writer, digits);
}

static void room_quote(ROOM_WRITER *writer, const void *data, uint32 size)
{
    static const char hex[] = "0123456789abcdef";
    const uint8 *bytes = data;
    uint32 index;
    room_literal(writer, "\"");
    for (index = 0; index < size; ++index)
    {
        uint8 character = bytes[index];
        if (character == '"' || character == '\\')
        {
            room_literal(writer, "\\");
            room_write(writer, (const char *)&bytes[index], 1);
        }
        else if (character == '\r')
            room_literal(writer, "\\r");
        else if (character == '\n')
            room_literal(writer, "\\n");
        else if (character == '\t')
            room_literal(writer, "\\t");
        else if (character < 32)
        {
            char escape[] = {'\\', 'u', '0', '0', hex[character >> 4], hex[character & 15]};
            room_write(writer, escape, sizeof(escape));
        }
        else
            room_write(writer, (const char *)&bytes[index], 1);
    }
    room_literal(writer, "\"");
}

static sint32 room_ascii(const char *text, uint32 limit, sint32 empty)
{
    uint32 index;
    if (text == NULL || (!empty && text[0] == '\0'))
        return 0;
    for (index = 0; index <= limit; ++index)
    {
        if (text[index] == '\0')
            return 1;
        if ((uint8)text[index] < 32 || (uint8)text[index] > 126)
            return 0;
    }
    return 0;
}

static void room_options(ROOM_WRITER *writer, const NET_ROOM_OPTIONS *options, sint32 create)
{
    static const char hex[] = "0123456789abcdef";
    const uint8 *bytes = options->data;
    uint32 index;
    room_literal(writer, ",\"name\":");
    room_quote(writer, options->name, (uint32)strlen(options->name));
    if (options->password != NULL || create)
    {
        const char *password = options->password == NULL ? "" : options->password;
        room_literal(writer, ",\"password\":");
        room_quote(writer, password, (uint32)strlen(password));
    }
    room_literal(writer, ",\"max_players\":");
    room_number(writer, options->maximum);
    room_literal(writer, options->join_in_progress ? ",\"join_in_progress\":true" : ",\"join_in_progress\":false");
    if (!create)
        room_literal(writer, options->playing ? ",\"playing\":true" : ",\"playing\":false");
    room_literal(writer, ",\"metadata\":{\"xport\":1,\"data\":\"");
    for (index = 0; index < options->data_size; ++index)
    {
        char pair[] = {hex[bytes[index] >> 4], hex[bytes[index] & 15]};
        room_write(writer, pair, sizeof(pair));
    }
    room_literal(writer, "\"}");
}

sint32 net_room_request(NET_DIRECTORY *directory, const NET_ROOM_REQUEST *request)
{
    NET_DIRECTORY_OPERATION operation;
    const char *room, *password;
    ROOM_WRITER writer = {0};
    uint32 request_id, index;
    sint32 result;
    if (directory == NULL || request == NULL || request->operation < NET_DIRECTORY_LIST || request->operation > NET_DIRECTORY_LEAVE)
        return NET_ERROR_ARGUMENT;
    if (directory->retryable || (directory->job != NULL && !directory->job->consumed))
        return NET_ERROR_STATE;
    operation = request->operation;
    room = directory->room.id;
    if (operation == NET_DIRECTORY_LIST || operation == NET_DIRECTORY_CREATE)
        room = NULL;
    else if (operation == NET_DIRECTORY_JOIN)
        room = request->room;
    if (operation >= NET_DIRECTORY_JOIN && (room == NULL || strlen(room) != 36))
        return NET_ERROR_ARGUMENT;
    if ((operation == NET_DIRECTORY_CREATE && directory->token != 0) || (operation == NET_DIRECTORY_JOIN && directory->token != 0 && (request->token != directory->token || strcmp(room, directory->room.id) != 0)) || (operation >= NET_DIRECTORY_POLL && directory->token == 0))
        return NET_ERROR_STATE;
    if (operation == NET_DIRECTORY_CREATE || operation == NET_DIRECTORY_UPDATE)
    {
        const NET_ROOM_OPTIONS *options = request->options;
        if (options == NULL || !room_ascii(options->name, 48, 0) || (options->password != NULL && !room_ascii(options->password, 64, 1)) || options->maximum == 0 || options->maximum > 8 || options->data_size > NET_ROOM_DATA_LIMIT || (options->data == NULL && options->data_size != 0) || options->join_in_progress < 0 || options->join_in_progress > 1 || options->playing < 0 || options->playing > 1)
            return NET_ERROR_ARGUMENT;
    }
    password = request->password == NULL ? "" : request->password;
    if (operation == NET_DIRECTORY_JOIN && !room_ascii(password, 64, 1))
        return NET_ERROR_ARGUMENT;
    if (operation == NET_DIRECTORY_SIGNAL && (request->signal < NET_OFFER || request->signal > NET_ANSWER || request->data == NULL || request->size == 0 || request->size > NET_SIGNAL_LIMIT || ((const uint8 *)request->data)[request->size - 1] != 0 || memchr(request->data, 0, request->size - 1) != NULL || request->to == 0 || directory->next_send == 0 || directory->next_send == 0xffffffffu))
        return NET_ERROR_ARGUMENT;
    if (operation == NET_DIRECTORY_TRANSFER && request->to == 0)
        return NET_ERROR_ARGUMENT;
    if (operation == NET_DIRECTORY_LIST)
    {
        result = net_directory_request(directory, operation, NULL, NULL);
        if (result == NET_OK)
            directory->typed = 1;
        return result;
    }
    writer.data = malloc(NET_DIRECTORY_REQUEST_LIMIT + 1);
    if (writer.data == NULL)
        return NET_ERROR_MEMORY;
    room_literal(&writer, "{");
    if (operation == NET_DIRECTORY_CREATE || operation == NET_DIRECTORY_JOIN || operation >= NET_DIRECTORY_UPDATE)
    {
        result = directory_random(&request_id);
        if (result != NET_OK)
        {
            free(writer.data);
            return result;
        }
        room_literal(&writer, "\"request_id\":");
        room_number(&writer, request_id);
        if (operation == NET_DIRECTORY_CREATE)
            room_options(&writer, request->options, 1);
        else
            room_literal(&writer, ",");
    }
    if (operation == NET_DIRECTORY_JOIN)
    {
        room_literal(&writer, "\"password\":");
        room_quote(&writer, password, (uint32)strlen(password));
        if (request->token != 0)
        {
            room_literal(&writer, ",\"token\":");
            room_number(&writer, request->token);
        }
    }
    else if (operation != NET_DIRECTORY_CREATE)
    {
        room_literal(&writer, "\"token\":");
        room_number(&writer, directory->token);
        room_literal(&writer, ",\"connection\":");
        room_number(&writer, directory->connection);
        if (operation == NET_DIRECTORY_POLL)
        {
            room_literal(&writer, ",\"ack\":");
            room_number(&writer, directory->ack);
            if (request->recovery_epoch)
            {
                room_literal(&writer, ",\"recovery_epoch\":");
                room_number(&writer, request->recovery_epoch);
            }
        }
        else if (operation == NET_DIRECTORY_SIGNAL)
        {
            room_literal(&writer, ",\"to\":");
            room_number(&writer, request->to);
            for (index = 0; index < directory->room.member_count; ++index)
            {
                if (directory->room.members[index] == request->to)
                    break;
            }
            room_literal(&writer, ",\"to_connection\":");
            room_number(&writer, index < directory->room.member_count ? directory->room.connections[index] : 1);
            room_literal(&writer, ",\"id\":");
            room_number(&writer, directory->next_send);
            room_literal(&writer, request->signal == NET_OFFER ? ",\"kind\":\"offer\",\"data\":" : ",\"kind\":\"answer\",\"data\":");
            room_quote(&writer, request->data, request->size - 1);
        }
        else if (operation == NET_DIRECTORY_UPDATE || operation == NET_DIRECTORY_TRANSFER)
        {
            room_literal(&writer, ",\"epoch\":");
            room_number(&writer, directory->room.epoch);
            if (operation == NET_DIRECTORY_UPDATE)
            {
                room_literal(&writer, ",\"revision\":");
                room_number(&writer, directory->room.revision);
                room_options(&writer, request->options, 0);
            }
            else
            {
                room_literal(&writer, ",\"to\":");
                room_number(&writer, request->to);
            }
        }
    }
    room_literal(&writer, "}");
    result = writer.error ? writer.error : net_directory_request(directory, operation, room, writer.data);
    free(writer.data);
    if (result == NET_OK)
        directory->typed = 1;
    return result;
}

static sint32 room_array(const char **cursor, const char *end, NET_JSON *value)
{
    const char *next = json_space(*cursor, end);
    if (next == end)
        return NET_EMPTY;
    next = json_value(next, end, 0, value);
    if (next == NULL)
        return NET_ERROR_ARGUMENT;
    next = json_space(next, end);
    if (next < end && *next++ != ',')
        return NET_ERROR_ARGUMENT;
    *cursor = next;
    return NET_OK;
}

static sint32 room_info(NET_JSON value, NET_ROOM_INFO *room, sint32 private_room)
{
    NET_JSON metadata, members, member, field;
    char encoded[NET_ROOM_DATA_LIMIT * 2 + 1];
    const char *cursor, *end;
    uint32 index, codec, active = 0;
    sint32 founder_found = 0, host_found = 0;
    sint32 result;
    memset(room, 0, sizeof(*room));
    if (!json_text(value, "id", room->id, sizeof(room->id)) || strlen(room->id) != 36 || !json_text(value, "name", room->name, sizeof(room->name)) || !room_ascii(room->name, 48, 0) || !json_uint(value, "max_players", &room->maximum) || room->maximum == 0 || room->maximum > 8 || !json_uint(value, "players", &room->players) || room->players > room->maximum || !json_uint(value, "revision", &room->revision) || !json_bool(value, "protected", &room->protected_room) || !json_bool(value, "join_in_progress", &room->join_in_progress) || !json_bool(value, "playing", &room->playing))
        return 0;
    for (index = 0; index < 36; ++index)
    {
        if (index == 8 || index == 13 || index == 18 || index == 23)
        {
            if (room->id[index] != '-')
                return 0;
        }
        else if (json_hex(room->id[index]) < 0)
            return 0;
    }
    if (json_find(value, "metadata", &metadata) && json_uint(metadata, "xport", &codec) && codec == 1 && json_text(metadata, "data", encoded, sizeof(encoded)))
    {
        uint32 size = (uint32)strlen(encoded);
        room->compatible = !(size & 1);
        for (index = 0; room->compatible && index < size; index += 2)
        {
            sint32 high = json_hex(encoded[index]), low = json_hex(encoded[index + 1]);
            if (high < 0 || low < 0)
                room->compatible = 0;
            else
                room->data[index / 2] = (uint8)((high << 4) | low);
        }
        if (room->compatible)
            room->data_size = size / 2;
    }
    if (!private_room)
        return 1;
    if (!json_uint(value, "founder", &room->founder) || room->founder == 0 || !json_uint(value, "host", &room->host) || !json_uint(value, "epoch", &room->epoch) || !json_find(value, "members", &members) || *members.begin != '[')
        return 0;
    cursor = members.begin + 1;
    end = members.end - 1;
    while ((result = room_array(&cursor, end, &member)) == NET_OK)
    {
        sint32 online;
        if (room->member_count >= NET_ROOM_MEMBER_LIMIT || !json_uint(member, "token", &room->members[room->member_count]) || room->members[room->member_count] == 0 || !json_bool(member, "online", &online))
            return 0;
        room->connections[room->member_count] = 1;
        if (json_find(member, "connection", &field) && (!json_uint(member, "connection", &room->connections[room->member_count]) || !room->connections[room->member_count]))
            return 0;
        for (index = 0; index < room->member_count; ++index)
        {
            if (room->members[index] == room->members[room->member_count])
                return 0;
        }
        room->online[room->member_count++] = (uint8)online;
        if (online)
            ++active;
        if (room->members[room->member_count - 1] == room->founder)
            founder_found = 1;
        if (online && room->members[room->member_count - 1] == room->host)
            host_found = 1;
    }
    return result == NET_EMPTY && founder_found && active == room->players && (room->host == 0 ? active == 0 : host_found);
}

static sint32 room_ice(NET_DIRECTORY *directory, NET_JSON room)
{
    NET_JSON servers, server, urls, url, field;
    NET_ROOM_ICE *parsed;
    const char *cursor, *end;
    uint32 count = 0, index;
    sint32 result;
    if (!json_find(room, "ice_servers", &servers) || *servers.begin != '[')
        return NET_ERROR_ARGUMENT;
    parsed = calloc(NET_ICE_LIMIT, sizeof(*parsed));
    if (parsed == NULL)
        return NET_ERROR_MEMORY;
    cursor = servers.begin + 1;
    end = servers.end - 1;
    while ((result = room_array(&cursor, end, &server)) == NET_OK)
    {
        const char *next, *last;
        char username[256] = {0}, password[512] = {0};
        if (!json_find(server, "urls", &urls) || (*urls.begin != '[' && *urls.begin != '"') || (json_find(server, "username", &field) && !json_text(server, "username", username, sizeof(username))) || (json_find(server, "credential", &field) && !json_text(server, "credential", password, sizeof(password))))
        {
            result = NET_ERROR_ARGUMENT;
            break;
        }
        next = *urls.begin == '[' ? urls.begin + 1 : urls.begin;
        last = *urls.begin == '[' ? urls.end - 1 : urls.end;
        while ((result = room_array(&next, last, &url)) == NET_OK)
        {
            uint32 size;
            if (count == NET_ICE_LIMIT || json_string(url, parsed[count].url, sizeof(parsed[count].url), &size) != NET_OK || (strncmp(parsed[count].url, "stun:", 5) != 0 && strncmp(parsed[count].url, "stuns:", 6) != 0 && strncmp(parsed[count].url, "turn:", 5) != 0 && strncmp(parsed[count].url, "turns:", 6) != 0))
            {
                result = NET_ERROR_ARGUMENT;
                break;
            }
            strcpy(parsed[count].username, username);
            strcpy(parsed[count].password, password);
            ++count;
        }
        if (result != NET_EMPTY)
            break;
    }
    if (result != NET_EMPTY)
    {
        free(parsed);
        return NET_ERROR_ARGUMENT;
    }
    memcpy(directory->ice_data, parsed, NET_ICE_LIMIT * sizeof(*parsed));
    free(parsed);
    directory->ice_count = count;
    for (index = 0; index < count; ++index)
    {
        directory->ice_servers[index].url = directory->ice_data[index].url;
        directory->ice_servers[index].username = directory->ice_data[index].username[0] ? directory->ice_data[index].username : NULL;
        directory->ice_servers[index].password = directory->ice_data[index].password[0] ? directory->ice_data[index].password : NULL;
    }
    return NET_OK;
}

static sint32 room_error(NET_DIRECTORY *directory, NET_ROOM_EVENT *event, sint32 error, const char *code, sint32 retryable)
{
    event->kind = NET_ROOM_ERROR;
    event->error = error;
    snprintf(event->code, sizeof(event->code), "%s", code);
    directory->retryable = retryable;
    directory->job->consumed = 1;
    return NET_OK;
}

static sint32 room_begin(NET_DIRECTORY *directory, NET_ROOM_EVENT *event)
{
    NET_DIRECTORY_JOB *job = directory->job;
    NET_JSON root, value;
    uint32 token = directory->token, connection = directory->connection, next_send = directory->next_send, ack = directory->ack, index;
    const char *end = job->response + job->used;
    const char *next = json_value(job->response, end, 0, &root);
    if (event->status < 200 || event->status >= 300)
    {
        char code[48];
        if (next == NULL || json_space(next, end) != end || *root.begin != '{' || !json_text(root, "error", code, sizeof(code)))
            strcpy(code, "http_error");
        return room_error(directory, event, 0, code, event->status == 429 || event->status >= 500);
    }
    if (next == NULL || json_space(next, end) != end || *root.begin != '{')
        return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_response", 0);
    if (event->operation == NET_DIRECTORY_LIST)
    {
        if (!json_find(root, "rooms", &value) || *value.begin != '[')
            return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_rooms", 0);
        directory->cursor = value.begin + 1;
        directory->end = value.end - 1;
        directory->phase = 1;
        return NET_EMPTY;
    }
    if (event->operation == NET_DIRECTORY_SIGNAL)
    {
        uint32 accepted;
        if (!json_uint(root, "accepted", &accepted) || accepted != directory->next_send || accepted == 0xffffffffu)
            return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_ack", 0);
        directory->next_send = accepted + 1;
        directory->phase = 3;
        return NET_EMPTY;
    }
    if (event->operation == NET_DIRECTORY_LEAVE)
    {
        directory->token = directory->connection = directory->next_send = directory->ack = 0;
        directory->ice_count = 0;
        memset(&directory->room, 0, sizeof(directory->room));
        directory->phase = 3;
        return NET_EMPTY;
    }
    if (!json_find(root, "room", &value) || !room_info(value, &event->room, 1))
        return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_room", 0);
    if (event->operation == NET_DIRECTORY_CREATE || event->operation == NET_DIRECTORY_JOIN || event->operation == NET_DIRECTORY_POLL)
    {
        if (!json_uint(root, "next_send", &next_send) || next_send == 0 || (event->operation != NET_DIRECTORY_POLL && (!json_uint(root, "token", &token) || token == 0)))
            return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_identity", 0);
        if (event->operation != NET_DIRECTORY_POLL)
            ack = 0;
    }
    for (index = 0; index < event->room.member_count; ++index)
    {
        if (event->room.members[index] == token)
            break;
    }
    if (index == event->room.member_count)
        return room_error(directory, event, NET_ERROR_ARGUMENT, "missing_identity", 0);
    if (event->operation == NET_DIRECTORY_CREATE || event->operation == NET_DIRECTORY_JOIN)
        connection = event->room.connections[index];
    else if (event->room.connections[index] != connection)
        return room_error(directory, event, NET_ERROR_STATE, "stale_connection", 0);
    directory->phase = 3;
    if (event->operation == NET_DIRECTORY_POLL)
    {
        if (!json_find(root, "messages", &value) || *value.begin != '[')
            return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_messages", 0);
        directory->cursor = value.begin + 1;
        directory->end = value.end - 1;
        directory->phase = 2;
    }
    if (!json_find(root, "room", &value))
        return room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_room", 0);
    {
        sint32 result = room_ice(directory, value);
        if (result != NET_OK)
            return room_error(directory, event, result, "invalid_ice", 0);
    }
    directory->room = event->room;
    directory->token = token;
    directory->connection = connection;
    directory->next_send = next_send;
    directory->ack = ack;
    event->token = directory->token;
    event->kind = NET_ROOM_UPDATED;
    return NET_OK;
}

sint32 net_room_poll(NET_DIRECTORY *directory, NET_ROOM_EVENT *event, void *signal, uint32 capacity)
{
    NET_DIRECTORY_JOB *job;
    NET_JSON value, data, field;
    sint32 result = NET_EMPTY;
    const char *cursor;
    if (directory == NULL || event == NULL || (signal == NULL && capacity != 0))
        return NET_ERROR_ARGUMENT;
    job = directory->job;
    if (job == NULL || !directory->typed)
        return NET_EMPTY;
    directory_lock(job);
    #if defined(AP_WIN)
    if (!job->done && GetTickCount64() - job->started >= 30000)
        directory_finish(job, NET_ERROR_TRANSPORT);
    #endif
    if (!job->done || job->consumed)
    {
        directory_unlock(job);
        return NET_EMPTY;
    }
    memset(event, 0, sizeof(*event));
    event->operation = job->event.operation;
    event->status = job->event.status;
    event->token = directory->token;
    if (job->event.error != 0)
        result = room_error(directory, event, job->event.error, "transport_error", job->event.error == NET_ERROR_TRANSPORT);
    else if (directory->phase == 0)
        result = room_begin(directory, event);
    if (result != NET_EMPTY || job->consumed)
    {
        directory_unlock(job);
        return result;
    }
    cursor = directory->cursor;
    if (directory->phase == 1 || directory->phase == 2)
    {
        result = room_array(&cursor, directory->end, &value);
        if (result < 0)
            result = room_error(directory, event, result, "invalid_array", 0);
        else if (result == NET_EMPTY)
            directory->phase = 3;
        else if (directory->phase == 1)
        {
            if (!room_info(value, &event->room, 0))
                result = room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_room", 0);
            else
            {
                event->kind = NET_ROOM_LISTING;
                directory->cursor = cursor;
            }
        }
        else
        {
            char kind[8];
            event->kind = NET_ROOM_SIGNAL;
            event->connection = 1;
            if (!json_uint(value, "from", &event->from) || event->from == 0 || !json_uint(value, "sequence", &event->sequence) || event->sequence <= directory->ack || (json_find(value, "connection", &field) && (!json_uint(value, "connection", &event->connection) || !event->connection)) || !json_text(value, "kind", kind, sizeof(kind)) || (strcmp(kind, "offer") != 0 && strcmp(kind, "answer") != 0) || !json_find(value, "data", &data))
                result = room_error(directory, event, NET_ERROR_ARGUMENT, "invalid_signal", 0);
            else
            {
                event->signal = strcmp(kind, "offer") == 0 ? NET_OFFER : NET_ANSWER;
                result = json_string(data, signal, capacity, &event->size);
                if (event->size > NET_SIGNAL_LIMIT)
                    result = room_error(directory, event, NET_ERROR_LIMIT, "signal_too_large", 0);
                else if (result == NET_ERROR_ARGUMENT)
                    result = room_error(directory, event, result, "invalid_signal", 0);
                else if (result == NET_OK)
                {
                    directory->ack = event->sequence;
                    directory->cursor = cursor;
                }
            }
        }
    }
    if (directory->phase == 3 && result == NET_EMPTY)
    {
        event->kind = NET_ROOM_COMPLETE;
        event->token = directory->token;
        directory->job->consumed = 1;
        result = NET_OK;
    }
    directory_unlock(job);
    return result;
}

sint32 net_room_config(NET_DIRECTORY *directory, NET_CONFIG *config)
{
    if (directory == NULL || config == NULL)
        return NET_ERROR_ARGUMENT;
    if (directory->token == 0)
        return NET_ERROR_STATE;
    memset(config, 0, sizeof(*config));
    config->ice_servers = directory->ice_count ? directory->ice_servers : NULL;
    config->ice_server_count = directory->ice_count;
    return NET_OK;
}

sint32 net_room_retry(NET_DIRECTORY *directory)
{
    NET_DIRECTORY_JOB *job;
    sint32 result;
    if (directory == NULL || !directory->typed || !directory->retryable || directory->job == NULL || !directory->job->consumed)
        return NET_ERROR_STATE;
    job = directory->job;
    result = net_directory_request(directory, job->event.operation, job->room[0] ? job->room : NULL, job->body);
    if (result == NET_OK)
        directory->typed = 1;
    return result;
}

void net_directory_close(NET_DIRECTORY *directory)
{
    if (directory != NULL)
    {
        if (directory->job != NULL)
            directory_stop(directory->job);
        free(directory);
    }
}

#endif
