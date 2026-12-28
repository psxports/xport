#ifndef NET_JSON_H
#define NET_JSON_H

// private bounded JSON views for the room protocol; metadata is never executed
typedef struct NET_JSON
{
    const char *begin, *end;
} NET_JSON;

static const char *json_space(const char *cursor, const char *end)
{
    while (cursor < end && (*cursor == ' ' || *cursor == '\t' || *cursor == '\r' || *cursor == '\n'))
    {
        ++cursor;
    }
    return cursor;
}

static sint32 json_hex(char value)
{
    if (value >= '0' && value <= '9')
        return value - '0';
    if (value >= 'a' && value <= 'f')
        return value - 'a' + 10;
    if (value >= 'A' && value <= 'F')
        return value - 'A' + 10;
    return -1;
}

static const char *json_value(const char *cursor, const char *end, uint32 depth, NET_JSON *value)
{
    char kind;
    cursor = json_space(cursor, end);
    if (cursor == end || depth >= 64)
        return NULL;
    value->begin = cursor;
    kind = *cursor++;
    if (kind == '"')
    {
        while (cursor < end)
        {
            uint8 character = (uint8)*cursor++;
            if (character == '"')
            {
                value->end = cursor;
                return cursor;
            }
            if (character < 32)
                return NULL;
            if (character == '\\')
            {
                uint32 index;
                if (cursor == end)
                    return NULL;
                character = (uint8)*cursor++;
                if (character == 'u')
                {
                    for (index = 0; index < 4; ++index)
                    {
                        if (cursor == end || json_hex(*cursor++) < 0)
                            return NULL;
                    }
                }
                else if (character == 0 || strchr("\"\\/bfnrt", character) == NULL)
                    return NULL;
            }
        }
        return NULL;
    }
    if (kind == '{' || kind == '[')
    {
        char close = kind == '{' ? '}' : ']';
        cursor = json_space(cursor, end);
        if (cursor < end && *cursor == close)
        {
            value->end = cursor + 1;
            return cursor + 1;
        }
        for (;;)
        {
            NET_JSON child;
            if (kind == '{')
            {
                if (cursor == end || *cursor != '"')
                    return NULL;
                cursor = json_value(cursor, end, depth + 1, &child);
                if (cursor == NULL)
                    return NULL;
                cursor = json_space(cursor, end);
                if (cursor == end || *cursor++ != ':')
                    return NULL;
            }
            cursor = json_value(cursor, end, depth + 1, &child);
            if (cursor == NULL)
                return NULL;
            cursor = json_space(cursor, end);
            if (cursor == end)
                return NULL;
            if (*cursor++ == close)
            {
                value->end = cursor;
                return cursor;
            }
            if (cursor[-1] != ',')
                return NULL;
            cursor = json_space(cursor, end);
        }
    }
    if (kind == 't' || kind == 'f' || kind == 'n')
    {
        const char *literal = kind == 't' ? "true" : kind == 'f' ? "false" : "null";
        uint32 size = (uint32)strlen(literal);
        --cursor;
        if ((uintptr)(end - cursor) < size || memcmp(cursor, literal, size) != 0)
            return NULL;
        value->end = cursor + size;
        return value->end;
    }
    --cursor;
    if (*cursor == '-')
        ++cursor;
    if (cursor == end || *cursor < '0' || *cursor > '9')
        return NULL;
    if (*cursor++ != '0')
    {
        while (cursor < end && *cursor >= '0' && *cursor <= '9')
        {
            ++cursor;
        }
    }
    if (cursor < end && *cursor == '.')
    {
        ++cursor;
        if (cursor == end || *cursor < '0' || *cursor > '9')
            return NULL;
        while (cursor < end && *cursor >= '0' && *cursor <= '9')
        {
            ++cursor;
        }
    }
    if (cursor < end && (*cursor == 'e' || *cursor == 'E'))
    {
        ++cursor;
        if (cursor < end && (*cursor == '+' || *cursor == '-'))
            ++cursor;
        if (cursor == end || *cursor < '0' || *cursor > '9')
            return NULL;
        while (cursor < end && *cursor >= '0' && *cursor <= '9')
        {
            ++cursor;
        }
    }
    value->end = cursor;
    return cursor;
}

static sint32 json_find(NET_JSON object, const char *name, NET_JSON *value)
{
    const char *cursor = object.begin + 1;
    NET_JSON key;
    uint32 length = (uint32)strlen(name);
    sint32 found = 0;
    if (*object.begin != '{')
        return 0;
    cursor = json_space(cursor, object.end);
    while (cursor < object.end - 1)
    {
        cursor = json_value(cursor, object.end, 0, &key);
        if (cursor == NULL || *key.begin != '"')
            return 0;
        cursor = json_space(cursor, object.end);
        if (cursor == object.end || *cursor++ != ':')
            return 0;
        NET_JSON child;
        cursor = json_value(cursor, object.end, 0, &child);
        if (cursor == NULL)
            return 0;
        if ((uintptr)(key.end - key.begin) == length + 2 && memcmp(key.begin + 1, name, length) == 0)
        {
            if (found)
                return 0;
            found = 1;
            *value = child;
        }
        cursor = json_space(cursor, object.end);
        if (cursor >= object.end - 1)
            break;
        if (*cursor++ != ',')
            return 0;
        cursor = json_space(cursor, object.end);
    }
    return found;
}

static sint32 json_uint(NET_JSON object, const char *name, uint32 *output)
{
    NET_JSON value;
    uint32 number = 0;
    const char *cursor;
    if (!json_find(object, name, &value) || value.begin == value.end)
        return 0;
    for (cursor = value.begin; cursor < value.end; ++cursor)
    {
        uint32 digit = (uint32)(*cursor - '0');
        if (digit > 9 || number > (0xffffffffu - digit) / 10)
            return 0;
        number = number * 10 + digit;
    }
    *output = number;
    return 1;
}

static sint32 json_bool(NET_JSON object, const char *name, sint32 *output)
{
    NET_JSON value;
    if (!json_find(object, name, &value))
        return 0;
    if (value.end - value.begin == 4 && memcmp(value.begin, "true", 4) == 0)
        *output = 1;
    else if (value.end - value.begin == 5 && memcmp(value.begin, "false", 5) == 0)
        *output = 0;
    else
        return 0;
    return 1;
}

static sint32 json_string(NET_JSON value, void *output, uint32 capacity, uint32 *size)
{
    const char *cursor = value.begin + 1;
    uint8 *bytes = output;
    uint32 used = 0;
    if (value.end - value.begin < 2 || *value.begin != '"')
        return NET_ERROR_ARGUMENT;
    while (cursor < value.end - 1)
    {
        uint32 character = (uint8)*cursor++;
        uint8 encoded[4];
        uint32 count = 1, index;
        if (character == '\\')
        {
            character = (uint8)*cursor++;
            if (character == 'u')
            {
                character = 0;
                for (index = 0; index < 4; ++index)
                {
                    character = (character << 4) | json_hex(*cursor++);
                }
                if (character >= 0xd800 && character <= 0xdbff)
                {
                    uint32 low = 0;
                    if (value.end - 1 - cursor < 6 || cursor[0] != '\\' || cursor[1] != 'u')
                        return NET_ERROR_ARGUMENT;
                    cursor += 2;
                    for (index = 0; index < 4; ++index)
                    {
                        low = (low << 4) | json_hex(*cursor++);
                    }
                    if (low < 0xdc00 || low > 0xdfff)
                        return NET_ERROR_ARGUMENT;
                    character = 0x10000 + ((character - 0xd800) << 10) + low - 0xdc00;
                }
                else if (character >= 0xdc00 && character <= 0xdfff)
                    return NET_ERROR_ARGUMENT;
                if (character == 0)
                    return NET_ERROR_ARGUMENT;
                if (character >= 0x10000)
                {
                    encoded[0] = 0xf0 | (uint8)(character >> 18);
                    encoded[1] = 0x80 | (uint8)((character >> 12) & 63);
                    encoded[2] = 0x80 | (uint8)((character >> 6) & 63);
                    encoded[3] = 0x80 | (uint8)(character & 63);
                    count = 4;
                }
                else if (character >= 0x800)
                {
                    encoded[0] = 0xe0 | (uint8)(character >> 12);
                    encoded[1] = 0x80 | (uint8)((character >> 6) & 63);
                    encoded[2] = 0x80 | (uint8)(character & 63);
                    count = 3;
                }
                else if (character >= 0x80)
                {
                    encoded[0] = 0xc0 | (uint8)(character >> 6);
                    encoded[1] = 0x80 | (uint8)(character & 63);
                    count = 2;
                }
                else
                    encoded[0] = (uint8)character;
            }
            else
            {
                static const char escapes[] = "\"\\/bfnrt";
                const char *escape = strchr(escapes, (char)character);
                static const uint8 decoded[] = {'"', '\\', '/', '\b', '\f', '\n', '\r', '\t'};
                if (character == 0 || escape == NULL)
                    return NET_ERROR_ARGUMENT;
                encoded[0] = decoded[escape - escapes];
            }
        }
        else
            encoded[0] = (uint8)character;
        for (index = 0; index < count; ++index)
        {
            if (bytes != NULL && used + 1 < capacity)
                bytes[used] = encoded[index];
            ++used;
        }
    }
    *size = used + 1;
    if (capacity < used + 1)
        return NET_ERROR_BUFFER;
    bytes[used] = 0;
    return NET_OK;
}

static sint32 json_text(NET_JSON object, const char *name, char *output, uint32 capacity)
{
    NET_JSON value;
    uint32 size;
    return json_find(object, name, &value) && json_string(value, output, capacity, &size) == NET_OK;
}

#endif
