#ifndef XPORT_PLATFORM_TEXT_INPUT_H
#define XPORT_PLATFORM_TEXT_INPUT_H

// included once by the active platform backend
XPORT_TEXT_FRAME xport_text;
static XPORT_TEXT_FRAME platform_text_pending;
static uint32 platform_text_length, platform_text_serial, platform_text_block_count;
static sint32 platform_text_active;
static uint8 platform_text_down[1024], platform_text_blocked[1024];

static void platform_text_clear(void)
{
    memset(&platform_text_pending, 0, sizeof(platform_text_pending));
    memset(&xport_text, 0, sizeof(xport_text));
    xport_text.serial = ++platform_text_serial;
    platform_text_length = 0;
}

void xport_text_capture(sint32 enabled)
{
    uint32 key;
    platform_text_active = enabled != 0;
    if (enabled)
    {
        for (key = 0; key < 1024; ++key)
        {
            if (platform_text_down[key] && !platform_text_blocked[key])
            {
                platform_text_blocked[key] = 1;
                ++platform_text_block_count;
            }
        }
    }
    platform_text_changed();
    platform_text_clear();
}

static sint32 platform_text_key(uint32 key, sint32 down)
{
    sint32 blocked;
    if (key >= 1024)
        return platform_text_active;
    blocked = platform_text_active || platform_text_blocked[key];
    platform_text_down[key] = (uint8)(down != 0);
    if (down && platform_text_active && !platform_text_blocked[key])
    {
        platform_text_blocked[key] = 1;
        ++platform_text_block_count;
    }
    else if (!down && platform_text_blocked[key])
    {
        platform_text_blocked[key] = 0;
        --platform_text_block_count;
    }
    return blocked;
}

static void platform_text_character(uint32 character)
{
    if (platform_text_pending.action != 0)
        return;
    if (character == ' ' || (character >= 'A' && character <= 'Z') || (character >= 'a' && character <= 'z') || (character >= '0' && character <= '9'))
    {
        if (platform_text_length < XPORT_TEXT_LIMIT)
        {
            platform_text_pending.text[platform_text_length++] = (char)character;
            platform_text_pending.text[platform_text_length] = '\0';
        }
    }
    else if (platform_text_active)
    {
        if (character == '\b' && platform_text_pending.erase[platform_text_length] < XPORT_TEXT_LIMIT)
            ++platform_text_pending.erase[platform_text_length];
        else if (character == '\r')
            platform_text_pending.action = XPORT_TEXT_ACCEPT;
        else if (character == 27)
            platform_text_pending.action = XPORT_TEXT_CANCEL;
    }
}

static XportTextReceiver platform_text_receiver;

void xport_text_receiver(XportTextReceiver receiver)
{
    platform_text_receiver = receiver;
}

static void platform_text_publish(void)
{
    xport_text = platform_text_pending;
    xport_text.serial = ++platform_text_serial;
    if (platform_text_active && platform_text_receiver && (platform_text_length || xport_text.erase[0] || xport_text.action))
        platform_text_receiver(&xport_text);
    memset(&platform_text_pending, 0, sizeof(platform_text_pending));
    platform_text_length = 0;
}

static void platform_text_blur(void)
{
    memset(platform_text_down, 0, sizeof(platform_text_down));
    memset(platform_text_blocked, 0, sizeof(platform_text_blocked));
    platform_text_block_count = 0;
    platform_text_clear();
}

#endif
