#include <windows.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <setjmp.h>
// This backend uses the Windows critical-section API
#define XPORT_NO_PSYQ_CRITICAL_SECTION
#include "psx_spu.h"
#include "xport.h"
#include "vid.h"

int xport_hd = 1;

#ifndef SHORT_NAME
    #error SHORT_NAME must be defined by the consuming project
#endif

static sint32 save_path(char path[MAX_PATH], const char *suffix)
{
    DWORD length = GetEnvironmentVariableA("APPDATA", path, MAX_PATH);
    if (!length || length >= MAX_PATH || length + sizeof("\\xport\\" SHORT_NAME ".sav.tmp") > MAX_PATH)
        return 0;
    strcat(path, "\\xport");
    CreateDirectoryA(path, NULL);
    strcat(path, "\\" SHORT_NAME ".sav");
    strcat(path, suffix);
    return 1;
}

sint32 xport_save(const void *data, sint32 size)
{
    char path[MAX_PATH], temporary[MAX_PATH];
    HANDLE file;
    DWORD written;
    sint32 success;
    if (!data || size <= 0 || !save_path(path, "") || !save_path(temporary, ".tmp"))
        return -1;
    file = CreateFileA(temporary, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return -1;
    success = WriteFile(file, data, (DWORD)size, &written, NULL) && written == (DWORD)size;
    if (!CloseHandle(file))
        success = 0;
    if (success && MoveFileExA(temporary, path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
        return 1;
    DeleteFileA(temporary);
    return -1;
}

sint32 xport_load(void *data, sint32 capacity)
{
    char path[MAX_PATH];
    HANDLE file;
    LARGE_INTEGER size;
    DWORD read;
    sint32 result = -1;
    if (!data || capacity <= 0 || !save_path(path, ""))
        return -1;
    file = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return 0;
    if (GetFileSizeEx(file, &size) && size.QuadPart > 0 && size.QuadPart <= capacity && ReadFile(file, data, (DWORD)size.QuadPart, &read, NULL) && read == (DWORD)size.QuadPart)
        result = (sint32)read;
    CloseHandle(file);
    return result;
}

#include "xport_trace.h"
void psx_root_counter_poll(void);

enum
{
    XPORT_AUDIO_BUFFER_COUNT = 2,
    XPORT_AUDIO_BUFFER_FRAMES = (SPU_SAMPLE_RATE / 30) * 2
};

typedef struct XINPUT_GAMEPAD
{
    WORD wButtons;
    BYTE bLeftTrigger;
    BYTE bRightTrigger;
    SHORT sThumbLX;
    SHORT sThumbLY;
    SHORT sThumbRX;
    SHORT sThumbRY;
} XINPUT_GAMEPAD;

typedef struct XINPUT_STATE
{
    DWORD dwPacketNumber;
    XINPUT_GAMEPAD Gamepad;
} XINPUT_STATE;

typedef DWORD(WINAPI *XInputGetStateProc)(DWORD dwUserIndex, XINPUT_STATE *pState);

typedef struct
{
    WORD low, high;
} XINPUT_VIBRATION;

typedef DWORD(WINAPI *XInputSetStateProc)(DWORD index, XINPUT_VIBRATION *vibration);

#define XUSER_MAX_COUNT 4
#define XINPUT_GAMEPAD_DPAD_UP 0x0001
#define XINPUT_GAMEPAD_DPAD_DOWN 0x0002
#define XINPUT_GAMEPAD_DPAD_LEFT 0x0004
#define XINPUT_GAMEPAD_DPAD_RIGHT 0x0008
#define XINPUT_GAMEPAD_START 0x0010
#define XINPUT_GAMEPAD_BACK 0x0020
#define XINPUT_GAMEPAD_LEFT_THUMB 0x0040
#define XINPUT_GAMEPAD_RIGHT_THUMB 0x0080
#define XINPUT_GAMEPAD_LEFT_SHOULDER 0x0100
#define XINPUT_GAMEPAD_RIGHT_SHOULDER 0x0200
#define XINPUT_GAMEPAD_A 0x1000
#define XINPUT_GAMEPAD_B 0x2000
#define XINPUT_GAMEPAD_X 0x4000
#define XINPUT_GAMEPAD_Y 0x8000
#define XINPUT_GAMEPAD_TRIGGER_THRESHOLD 30
#define XINPUT_STICK_DPAD_THRESHOLD 13107

static HWND platform_window;
static sint32 platform_window_width = WND_WIDTH;
static sint32 platform_window_height = WND_HEIGHT;
static sint32 platform_headless;
static sint32 platform_quit;
static jmp_buf platform_game_exit;
static sint32 platform_game_exit_active;
static void (*platform_cleanup)(void);
static XportQuitHandoff platform_quit_handoff;
static uint32 platform_pad_buttons[2];
static uint32 platform_gamepad_buttons[2];
// Zero selects keyboard, one selects gamepad
static uint8 platform_input_type[2];
static uint8 platform_hd_pressed[2];
/* Four PS1 axes, analog availability and physical D-pad bits */
static uint8 platform_pad_analog[2][6];
static sint32 platform_pad_override;
static uint32 platform_override_buttons;
static LARGE_INTEGER platform_timer_frequency;
static LARGE_INTEGER platform_timer_start;
static sint32 platform_timer_initialized;
static RUN_MODE platform_run_mode;
static sint32 platform_exit_code;
static HMODULE platform_xinput_module;
static XInputGetStateProc _XInputGetState;
static XInputSetStateProc _XInputSetState;
static XINPUT_VIBRATION platform_rumble[4];
static uint8 platform_rumble_valid[4];
#ifndef XPORT_XINPUT_RETRY_MS
    #define XPORT_XINPUT_RETRY_MS 0
#endif
#if XPORT_XINPUT_RETRY_MS > 0
static uint64 platform_xinput_retry[XUSER_MAX_COUNT];
#endif

static void xport_timer_init(void)
{
    if (platform_timer_initialized)
        return;
    QueryPerformanceFrequency(&platform_timer_frequency);
    QueryPerformanceCounter(&platform_timer_start);
    timeBeginPeriod(1);
    platform_timer_initialized = 1;
}

uint64 xport_timer_get(void)
{
    LARGE_INTEGER now;
    uint64 ticks;
    uint64 frequency;
    xport_timer_init();
    QueryPerformanceCounter(&now);
    ticks = (uint64)(now.QuadPart - platform_timer_start.QuadPart);
    frequency = (uint64)platform_timer_frequency.QuadPart;
    return ticks / frequency * 1000000u + ticks % frequency * 1000000u / frequency;
}

void xport_timer_wait_frame(uint64 target_field)
{
    while (xport_frame() < target_field)
        Sleep(1);
}

sint32 xport_render_wait_until(uint64 limit)
{
    // SwapBuffers already waits for VSync
    return xport_timer_get() < limit;
}

void xport_present_complete(void)
{
    // SwapBuffers owns native presentation pacing
}

static uint32 key_to_pad(sint32 controller, WPARAM key, LPARAM flags)
{
    if (controller == 1)
    {
        // Distinguish keypad navigation with Num Lock off from the arrow cluster
        if (!(flags & (1L << 24)))
        {
            switch (key)
            {
                case VK_HOME:
                    key = VK_NUMPAD7;
                    break;
                case VK_UP:
                    key = VK_NUMPAD8;
                    break;
                case VK_PRIOR:
                    key = VK_NUMPAD9;
                    break;
                case VK_LEFT:
                    key = VK_NUMPAD4;
                    break;
                case VK_CLEAR:
                    key = VK_NUMPAD5;
                    break;
                case VK_RIGHT:
                    key = VK_NUMPAD6;
                    break;
                case VK_END:
                    key = VK_NUMPAD1;
                    break;
                case VK_DOWN:
                    key = VK_NUMPAD2;
                    break;
                case VK_NEXT:
                    key = VK_NUMPAD3;
                    break;
            }
        }
        switch (key)
        {
            case VK_UP:
                return PADLup;
            case VK_DOWN:
                return PADLdown;
            case VK_LEFT:
                return PADLleft;
            case VK_RIGHT:
                return PADLright;
            case VK_NUMPAD5:
                return PADRup;
            case VK_NUMPAD1:
                return PADRleft;
            case VK_NUMPAD2:
                return PADRdown;
            case VK_NUMPAD3:
                return PADRright;
            case VK_NUMPAD7:
                return PADL2;
            case VK_NUMPAD4:
                return PADL1;
            case VK_NUMPAD9:
                return PADR2;
            case VK_NUMPAD6:
                return PADR1;
            case VK_ADD:
                return PADselect;
            case VK_RETURN:
                return flags & (1L << 24) ? PADstart : 0;
            default:
                return 0;
        }
    }
    if (controller != 0)
        return 0;
    switch (key)
    {
        case 'W':
            return PADLup;
        case 'S':
            return PADLdown;
        case 'A':
            return PADLleft;
        case 'D':
            return PADLright;
        case 'I':
            return PADRup;
        case 'K':
            return PADRdown;
        case 'J':
            return PADRleft;
        case 'L':
            return PADRright;
        case 'Q':
            return PADL1;
        case 'E':
            return PADR1;
        case '1':
            return PADL2;
        case '3':
            return PADR2;
        case VK_RETURN:
            return flags & (1L << 24) ? 0 : PADstart;
        case VK_BACK:
            return PADselect;
        default:
            return 0;
    }
}

static sint32 xinput_load(const char *name)
{
    HMODULE module = LoadLibraryA(name);
    XInputGetStateProc get_state;
    if (module == NULL)
        return 0;
    get_state = (XInputGetStateProc)GetProcAddress(module, "XInputGetState");
    if (get_state == NULL)
    {
        FreeLibrary(module);
        return 0;
    }
    platform_xinput_module = module;
    _XInputGetState = get_state;
    _XInputSetState = (XInputSetStateProc)GetProcAddress(module, "XInputSetState");
    return 1;
}

static uint32 xinput_to_pad(const XINPUT_GAMEPAD *gamepad)
{
    uint32 buttons = 0;
    if (gamepad->wButtons & XINPUT_GAMEPAD_DPAD_UP)
        buttons |= PADLup;
    if (gamepad->wButtons & XINPUT_GAMEPAD_DPAD_DOWN)
        buttons |= PADLdown;
    if (gamepad->wButtons & XINPUT_GAMEPAD_DPAD_LEFT)
        buttons |= PADLleft;
    if (gamepad->wButtons & XINPUT_GAMEPAD_DPAD_RIGHT)
        buttons |= PADLright;
    if (gamepad->wButtons & XINPUT_GAMEPAD_START)
        buttons |= PADstart;
    if (gamepad->wButtons & XINPUT_GAMEPAD_BACK)
        buttons |= PADselect;
    if (gamepad->wButtons & XINPUT_GAMEPAD_LEFT_THUMB)
        buttons |= PADi;
    if (gamepad->wButtons & XINPUT_GAMEPAD_RIGHT_THUMB)
        buttons |= PADj;
    if (gamepad->wButtons & XINPUT_GAMEPAD_LEFT_SHOULDER)
        buttons |= PADL1;
    if (gamepad->wButtons & XINPUT_GAMEPAD_RIGHT_SHOULDER)
        buttons |= PADR1;
    if (gamepad->wButtons & XINPUT_GAMEPAD_A)
        buttons |= PADRdown;
    if (gamepad->wButtons & XINPUT_GAMEPAD_B)
        buttons |= PADRright;
    if (gamepad->wButtons & XINPUT_GAMEPAD_X)
        buttons |= PADRleft;
    if (gamepad->wButtons & XINPUT_GAMEPAD_Y)
        buttons |= PADRup;
    if (gamepad->bLeftTrigger > XINPUT_GAMEPAD_TRIGGER_THRESHOLD)
        buttons |= PADL2;
    if (gamepad->bRightTrigger > XINPUT_GAMEPAD_TRIGGER_THRESHOLD)
        buttons |= PADR2;
#if XPORT_PAD_HACK
    if (gamepad->sThumbLX < -XINPUT_STICK_DPAD_THRESHOLD)
        buttons |= PADLleft;
    if (gamepad->sThumbLX > XINPUT_STICK_DPAD_THRESHOLD)
        buttons |= PADLright;
    if (gamepad->sThumbLY < -XINPUT_STICK_DPAD_THRESHOLD)
        buttons |= PADLdown;
    if (gamepad->sThumbLY > XINPUT_STICK_DPAD_THRESHOLD)
        buttons |= PADLup;
#endif
    return buttons;
}

static uint8 xinput_axis(SHORT value, sint32 invert)
{
    sint32 scaled = invert ? 32768 - (sint32)value : 32768 + (sint32)value;
    return (uint8)(scaled > 65535 ? 255 : scaled >> 8);
}

static DWORD xinput_query(DWORD index, XINPUT_STATE *state)
{
#if XPORT_XINPUT_RETRY_MS > 0
    // avoid repeated device discovery while catching up missed fields
    if (platform_xinput_retry[index] && xport_timer_get() < platform_xinput_retry[index])
        return ERROR_DEVICE_NOT_CONNECTED;
    DWORD status = _XInputGetState(index, state);
    platform_xinput_retry[index] = status == ERROR_DEVICE_NOT_CONNECTED ? xport_timer_get() + XPORT_XINPUT_RETRY_MS * 1000ull : 0;
    return status;
#else
    return _XInputGetState(index, state);
#endif
}

static uint32 xinput_read(sint32 player, uint8 axes[6])
{
    DWORD controller;
    XINPUT_STATE state;
    memset(axes, 128, 4);
    axes[4] = 0;
    axes[5] = 0;
    if (_XInputGetState == NULL)
        return 0;
    for (controller = 0; controller < XUSER_MAX_COUNT; ++controller)
    {
        memset(&state, 0, sizeof(state));
        if (xinput_query(controller, &state) == ERROR_SUCCESS)
        {
            if (player-- != 0)
                continue;
            axes[0] = xinput_axis(state.Gamepad.sThumbRX, 0);
            axes[1] = xinput_axis(state.Gamepad.sThumbRY, 1);
            axes[2] = xinput_axis(state.Gamepad.sThumbLX, 0);
            axes[3] = xinput_axis(state.Gamepad.sThumbLY, 1);
            axes[4] = 1;
            axes[5] = (uint8)(state.Gamepad.wButtons & 15u);
            return xinput_to_pad(&state.Gamepad);
        }
    }
    return 0;
}

static void xinput_stop_rumble(void)
{
    if (_XInputSetState)
    {
        XINPUT_VIBRATION vibration = {0, 0};
        for (DWORD idx = 0; idx < XUSER_MAX_COUNT; ++idx)
            _XInputSetState(idx, &vibration);
    }
    memset(platform_rumble_valid, 0, sizeof(platform_rumble_valid));
}

sint32 xport_input_rumble_supported(sint32 controller)
{
    if (controller < 0 || controller >= 2 || !_XInputGetState || !_XInputSetState || (controller == 0 && platform_pad_override))
        return 0;
    XINPUT_STATE state;
    for (DWORD idx = 0; idx < XUSER_MAX_COUNT; ++idx)
        if (xinput_query(idx, &state) == ERROR_SUCCESS && controller-- == 0)
            return 1;
    return 0;
}

void xport_input_rumble(sint32 controller, uint16 low, uint16 high)
{
    if (controller < 0 || controller >= 2 || !_XInputGetState || !_XInputSetState)
        return;
    if (!platform_input_type[controller] || (platform_window && GetForegroundWindow() != platform_window) || (controller == 0 && platform_pad_override))
        low = high = 0;
    XINPUT_STATE state;
    XINPUT_VIBRATION vibration = {low, high};
    for (DWORD idx = 0; idx < XUSER_MAX_COUNT; ++idx)
        if (xinput_query(idx, &state) != ERROR_SUCCESS)
            platform_rumble_valid[idx] = 0;
        else if (controller-- == 0)
        {
            if (!platform_rumble_valid[idx] || platform_rumble[idx].low != low || platform_rumble[idx].high != high)
            {
                platform_rumble_valid[idx] = _XInputSetState(idx, &vibration) == ERROR_SUCCESS;
                platform_rumble[idx] = vibration;
            }
            return;
        }
}

static void switch_window_mode(void)
{
    static WINDOWPLACEMENT windowed_placement;
    static DWORD windowed_style;
    DWORD style;
    if (platform_window == NULL)
        return;
    style = (DWORD)GetWindowLongA(platform_window, GWL_STYLE);
    if (style & WS_OVERLAPPEDWINDOW)
    {
        MONITORINFO monitor;
        windowed_placement.length = sizeof(windowed_placement);
        monitor.cbSize = sizeof(monitor);
        if (GetWindowPlacement(platform_window, &windowed_placement) && GetMonitorInfoA(MonitorFromWindow(platform_window, MONITOR_DEFAULTTOPRIMARY), &monitor))
        {
            const RECT *rectangle = &monitor.rcMonitor;
            windowed_style = style;
            SetWindowLongA(platform_window, GWL_STYLE, (LONG)((style & ~WS_OVERLAPPEDWINDOW) | WS_POPUP));
            SetWindowPos(platform_window, HWND_TOP, rectangle->left, rectangle->top, rectangle->right - rectangle->left, rectangle->bottom - rectangle->top, SWP_FRAMECHANGED | SWP_NOOWNERZORDER);
        }
    }
    else if (windowed_placement.length == sizeof(windowed_placement))
    {
        SetWindowLongA(platform_window, GWL_STYLE, (LONG)windowed_style);
        SetWindowPlacement(platform_window, &windowed_placement);
        SetWindowPos(platform_window, NULL, 0, 0, 0, 0, SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOOWNERZORDER);
    }
}

static XportFunctionKeyHandler function_key_handler;

void xport_set_function_key_handler(XportFunctionKeyHandler handler)
{
    function_key_handler = handler;
}

static void platform_text_changed(void)
{
    memset(platform_pad_buttons, 0, sizeof(platform_pad_buttons));
}

#include "../text_input.h"

static XportDesktopInput desktop;
static uint8 desktop_pressed[256];
static uint8 desktop_capture, desktop_enabled, desktop_saved;
static POINT desktop_origin;

static BOOL desktop_receives_input(void)
{
    BOOL active = FALSE;
    DWORD size;
    return GetUserObjectInformationA(GetThreadDesktop(GetCurrentThreadId()), UOI_IO, &active, sizeof(active), &size) && active;
}

static void desktop_cursor_at(HWND window, POINT client)
{
    RECT rect;
    BOOL inside = GetClientRect(window, &rect) && PtInRect(&rect, client);
    SetCursor(desktop_capture && inside ? NULL : LoadCursor(NULL, IDC_ARROW));
}

static void desktop_reset_mouse(void)
{
    desktop.dx = desktop.dy = desktop.wheel = 0;
    desktop.x = desktop.y = -1;
    memset(desktop_pressed, 0, sizeof(desktop_pressed));
    desktop.keys[1] = desktop.keys[2] = 0;
}

static void desktop_release_mouse(void)
{
    if (!desktop_capture)
        return;
    /* clear ownership before ReleaseCapture sends WM_CAPTURECHANGED */
    desktop_capture = 0;
    RAWINPUTDEVICE mouse = {1, 2, RIDEV_REMOVE, NULL};
    RegisterRawInputDevices(&mouse, 1, sizeof(mouse));
    if (GetCapture() == platform_window)
        ReleaseCapture();
    if (desktop_saved && desktop_receives_input())
        SetCursorPos(desktop_origin.x, desktop_origin.y);
    desktop_saved = 0;
    SetCursor(LoadCursor(NULL, IDC_ARROW));
    desktop_reset_mouse();
}

static void desktop_center_mouse(void)
{
    RECT rect;
    /* a hidden test desktop must never move the user's cursor */
    if (!desktop_capture || GetCapture() != platform_window || GetForegroundWindow() != platform_window || !desktop_receives_input() || !GetClientRect(platform_window, &rect) || !rect.right || !rect.bottom)
        return;
    POINT center = {rect.right / 2, rect.bottom / 2}, cursor;
    if (!ClientToScreen(platform_window, &center) || !GetCursorPos(&cursor))
        return;
    if (!desktop_saved)
    {
        desktop_origin = cursor;
        desktop_saved = 1;
    }
    if (cursor.x != center.x || cursor.y != center.y)
        SetCursorPos(center.x, center.y);
    if (GetCursorPos(&cursor) && ScreenToClient(platform_window, &cursor))
        desktop_cursor_at(platform_window, cursor);
}

void xport_pointer_mode(sint32 capture)
{
    desktop_enabled = 1;
    if (!capture || platform_pad_override || !platform_window || GetFocus() != platform_window || IsIconic(platform_window))
    {
        desktop_release_mouse();
        return;
    }
    if (desktop_capture)
    {
        desktop_center_mouse();
        return;
    }
    if (GetCapture())
        return;
    RAWINPUTDEVICE mouse = {1, 2, 0, platform_window};
    if (!RegisterRawInputDevices(&mouse, 1, sizeof(mouse)))
        return;
    SetCapture(platform_window);
    if (GetCapture() != platform_window)
    {
        mouse.dwFlags = RIDEV_REMOVE;
        mouse.hwndTarget = NULL;
        RegisterRawInputDevices(&mouse, 1, sizeof(mouse));
        return;
    }
    desktop_capture = 1;
    desktop_reset_mouse();
    desktop_center_mouse();
}

void xport_mouse_pending(sint32 *dx, sint32 *dy, sint32 *aim)
{
    /* preview raw motion without consuming the next simulation sample */
    uint32 active = desktop_capture && GetFocus() == platform_window;
    *dx = active ? desktop.dx : 0;
    *dy = active ? desktop.dy : 0;
    *aim = active && desktop.keys[VK_RBUTTON];
}

sint32 xport_desktop_input(XportDesktopInput *out)
{
    RECT rect;
    if (platform_pad_override || !platform_window)
        return 0;
    if (GetFocus() != platform_window)
    {
        memset(out, 0, sizeof(*out));
        memset(out->axes, 128, sizeof(out->axes));
        return 1;
    }
    *out = desktop;
    out->wheel = desktop.wheel / WHEEL_DELTA;
    desktop.wheel %= WHEEL_DELTA;
    for (uint32 i = 0; i < 256; ++i)
    {
        out->keys[i] |= desktop_pressed[i];
    }
    memset(desktop_pressed, 0, sizeof(desktop_pressed));
    desktop.dx = desktop.dy = 0;
    if (GetClientRect(platform_window, &rect) && out->x >= 0 && out->y >= 0 && out->x < rect.right && out->y < rect.bottom)
    {
        out->width = rect.right;
        out->height = rect.bottom;
    }
    return 1;
}

static LRESULT CALLBACK window_proc(HWND window, UINT message, WPARAM wparam, LPARAM lparam)
{
    uint32 button;
    if ((message == WM_SYSKEYDOWN || message == WM_KEYDOWN) && wparam == VK_F4 && ((lparam & (1L << 29)) || GetKeyState(VK_MENU) < 0))
        return SendMessage(window, WM_CLOSE, 0, 0);
    if ((message == WM_KEYDOWN || message == WM_SYSKEYDOWN) && wparam == VK_RETURN && GetKeyState(VK_MENU) < 0)
    {
        switch_window_mode();
        return 0;
    }
    switch (message)
    {
#if XPORT_XINPUT_RETRY_MS > 0
        case WM_DEVICECHANGE:
            memset(platform_xinput_retry, 0, sizeof(platform_xinput_retry));
            return DefWindowProc(window, message, wparam, lparam);
#endif
        case WM_CLOSE:
            desktop_release_mouse();
            platform_quit = 1;
            PostQuitMessage(0);
            return 0;
        case WM_DESTROY:
            if (desktop_capture)
                xport_pointer_mode(0);
            platform_quit = 1;
            platform_window = NULL;
            PostQuitMessage(0);
            return 0;
        case WM_SIZE:
            platform_window_width = LOWORD(lparam);
            platform_window_height = HIWORD(lparam);
            return 0;
        case WM_INPUT:
            if (desktop_capture)
            {
                RAWINPUT raw;
                UINT size = sizeof(raw);
                if (GetRawInputData((HRAWINPUT)lparam, RID_INPUT, &raw, &size, sizeof(raw.header)) != (UINT)-1 && raw.header.dwType == RIM_TYPEMOUSE && !(raw.data.mouse.usFlags & MOUSE_MOVE_ABSOLUTE))
                {
                    desktop.dx += raw.data.mouse.lLastX;
                    desktop.dy += raw.data.mouse.lLastY;
                }
            }
            return DefWindowProc(window, message, wparam, lparam);
        case WM_MOUSEWHEEL:
            if (desktop_capture)
            {
                desktop.wheel += GET_WHEEL_DELTA_WPARAM(wparam);
                return 0;
            }
            return DefWindowProc(window, message, wparam, lparam);
        case WM_MOUSEMOVE:
            if (desktop_capture)
            {
                POINT point = {(sint16)LOWORD(lparam), (sint16)HIWORD(lparam)};
                desktop_cursor_at(window, point);
            }
            else if (desktop_enabled)
            {
                desktop.x = (sint16)LOWORD(lparam);
                desktop.y = (sint16)HIWORD(lparam);
            }
            return DefWindowProc(window, message, wparam, lparam);
        case WM_LBUTTONDOWN:
        case WM_RBUTTONDOWN:
        case WM_LBUTTONUP:
        case WM_RBUTTONUP:
            if (desktop_enabled)
            {
                uint32 key = message == WM_LBUTTONDOWN || message == WM_LBUTTONUP ? VK_LBUTTON : VK_RBUTTON;
                desktop.x = (sint16)LOWORD(lparam);
                desktop.y = (sint16)HIWORD(lparam);
                desktop.keys[key] = message == WM_LBUTTONDOWN || message == WM_RBUTTONDOWN;
                desktop_pressed[key] |= desktop.keys[key];
            }
            return DefWindowProc(window, message, wparam, lparam);
        case WM_SETCURSOR:
            if (desktop_enabled)
            {
                if (LOWORD(lparam) != HTCLIENT)
                    return DefWindowProc(window, message, wparam, lparam);
                SetCursor(desktop_capture ? NULL : LoadCursor(NULL, IDC_ARROW));
                return TRUE;
            }
            if (!((DWORD)GetWindowLongA(window, GWL_STYLE) & WS_OVERLAPPEDWINDOW))
            {
                SetCursor(NULL);
                return TRUE;
            }
            return DefWindowProc(window, message, wparam, lparam);
        case WM_CAPTURECHANGED:
        case WM_CANCELMODE:
            desktop_release_mouse();
            return DefWindowProc(window, message, wparam, lparam);
        case WM_KILLFOCUS:
            if (desktop_capture)
                xport_pointer_mode(0);
            memset(&desktop, 0, sizeof(desktop));
            desktop.x = desktop.y = -1;
            memset(desktop.axes, 128, sizeof(desktop.axes));
            memset(desktop_pressed, 0, sizeof(desktop_pressed));
            xinput_stop_rumble();
            memset(platform_pad_buttons, 0, sizeof(platform_pad_buttons));
            platform_text_blur();
            return 0;
        case WM_SYSCOMMAND:
            if ((wparam & 0xfff0) == SC_KEYMENU)
                return 0;
            return DefWindowProc(window, message, wparam, lparam);
        case WM_SYSKEYDOWN:
            if (wparam == VK_MENU)
                return 0;
            return DefWindowProc(window, message, wparam, lparam);
        case WM_SYSKEYUP:
            if (wparam == VK_RETURN || wparam == VK_MENU)
                return 0;
            return DefWindowProc(window, message, wparam, lparam);
        case WM_KEYDOWN:
        case WM_KEYUP:
            if (desktop_enabled && wparam < 256)
            {
                desktop.keys[wparam] = message == WM_KEYDOWN;
                if (!(lparam & (1L << 30)))
                    desktop_pressed[wparam] |= desktop.keys[wparam];
                if (wparam == VK_ESCAPE)
                    wparam = VK_RETURN;
            }
            if (platform_text_key((uint32)wparam + ((lparam & (1L << 24)) ? 256u : 0u), message == WM_KEYDOWN))
                return 0;
            if (message == WM_KEYDOWN && !(lparam & (1L << 30)) && wparam >= VK_F1 && wparam <= VK_F12 && function_key_handler != NULL && function_key_handler((uint32)(wparam - VK_F1 + 1)))
                return 0;
            if (wparam == VK_TAB)
            {
                if (message == WM_KEYDOWN && !(lparam & (1L << 30)))
                    xport_hd = !xport_hd;
                return 0;
            }
            for (sint32 controller = 0; controller < 2; ++controller)
            {
                button = key_to_pad(controller, wparam, lparam);
                if (message == WM_KEYDOWN)
                {
                    if (button && !(platform_pad_buttons[controller] & button))
                    {
                        platform_input_type[controller] = 0;
                        xport_input_rumble(controller, 0, 0);
                    }
                    platform_pad_buttons[controller] |= button;
                }
                else
                    platform_pad_buttons[controller] &= ~button;
            }
            return 0;
        case WM_CHAR:
            platform_text_character((uint32)wparam);
            if (platform_text_active || platform_text_block_count || wparam == ' ' || (wparam >= '0' && wparam <= '9') || (wparam >= 'A' && wparam <= 'Z') || (wparam >= 'a' && wparam <= 'z'))
                return 0;
            return DefWindowProc(window, message, wparam, lparam);
        default:
            return DefWindowProc(window, message, wparam, lparam);
    }
}

sint32 xport_input_init(void)
{
#if XPORT_XINPUT_RETRY_MS > 0
    memset(platform_xinput_retry, 0, sizeof(platform_xinput_retry));
#endif
    memset(platform_pad_buttons, 0, sizeof(platform_pad_buttons));
    memset(platform_gamepad_buttons, 0, sizeof(platform_gamepad_buttons));
    memset(platform_input_type, 0, sizeof(platform_input_type));
    memset(platform_hd_pressed, 0, sizeof(platform_hd_pressed));
    memset(platform_pad_analog, 128, sizeof(platform_pad_analog));
    platform_pad_analog[0][4] = platform_pad_analog[1][4] = 0;
    platform_pad_analog[0][5] = platform_pad_analog[1][5] = 0;
    platform_pad_override = 0;
    desktop.x = desktop.y = -1;
    memset(desktop.axes, 128, sizeof(desktop.axes));
    platform_override_buttons = 0;
    if (_XInputGetState == NULL)
        if (!xinput_load("xinput1_3.dll"))
            xinput_load("xinput9_1_0.dll");
    return 1;
}

sint32 xport_poll(void)
{
    MSG message;
    platform_text_clear();
    while (PeekMessage(&message, NULL, 0, 0, PM_REMOVE))
    {
        TranslateMessage(&message);
        DispatchMessage(&message);
    }
    platform_text_publish();
    /* Return to native cleanup after the window message has unwound */
    if (platform_quit && platform_game_exit_active && platform_quit_handoff)
        platform_quit_handoff();
    if (platform_quit && platform_game_exit_active)
        longjmp(platform_game_exit, 1);
    psx_root_counter_poll();
    return !platform_quit;
}

uint32 xport_input_read(sint32 controller)
{
    if (controller < 0 || controller >= 2)
        return 0;
    if (controller == 0 && platform_pad_override)
        return platform_override_buttons;
    uint32 buttons = xinput_read(controller, platform_pad_analog[controller]);
    desktop.buttons[controller] = buttons;
    memcpy(desktop.axes[controller], platform_pad_analog[controller], 4);
    if (buttons & ~platform_gamepad_buttons[controller])
        platform_input_type[controller] = 1;
    platform_gamepad_buttons[controller] = buttons;
#if XPORT_PAD_HACK
    uint8 *axes = platform_pad_analog[controller];
    uint32 directions = platform_pad_buttons[controller];
    if (axes[5] & 1u)
        directions |= PADLup;
    if (axes[5] & 2u)
        directions |= PADLdown;
    if (axes[5] & 4u)
        directions |= PADLleft;
    if (axes[5] & 8u)
        directions |= PADLright;
    if (directions & (PADLleft | PADLright))
        axes[2] = (directions & PADLleft) ? ((directions & PADLright) ? 128 : 0) : 255;
    if (directions & (PADLup | PADLdown))
        axes[3] = (directions & PADLup) ? ((directions & PADLdown) ? 128 : 0) : 255;
#endif
    uint8 pressed = (buttons & PADi) != 0;
    if (pressed && !platform_hd_pressed[controller])
        xport_hd = !xport_hd;
    platform_hd_pressed[controller] = pressed;
    return platform_pad_buttons[controller] | (buttons & ~PADi);
}

sint32 xport_input_analog(sint32 controller, uint8 axes[4])
{
    memset(axes, 128, 4);
    if (controller < 0 || controller >= 2 || (controller == 0 && platform_pad_override))
        return 0;
    memcpy(axes, platform_pad_analog[controller], 4);
    return platform_pad_analog[controller][4];
}

void xport_input_override(sint32 enabled, uint32 buttons)
{
    platform_pad_override = enabled != 0;
    platform_override_buttons = buttons;
}

sint32 xport_window_init(void)
{
    WNDCLASSEX window_class;
    RECT rectangle;
    HINSTANCE instance;
    sint32 height;
    sint32 width;
    sint32 x;
    sint32 y;
    if (platform_window != NULL || platform_headless)
        return 1;
    instance = GetModuleHandle(NULL);
    memset(&window_class, 0, sizeof(window_class));
    window_class.cbSize = sizeof(window_class);
    window_class.style = CS_HREDRAW | CS_VREDRAW | CS_OWNDC;
    window_class.lpfnWndProc = window_proc;
    window_class.hInstance = instance;
    window_class.hCursor = LoadCursor(NULL, IDC_ARROW);
    window_class.hbrBackground = (HBRUSH)(COLOR_WINDOWTEXT + 1);
    window_class.lpszClassName = "XportWindow";
    window_class.hIcon = LoadIcon(instance, "MAINICON");
    if (window_class.hIcon == NULL)
        window_class.hIcon = LoadIcon(NULL, IDI_APPLICATION);
    window_class.hIconSm = window_class.hIcon;
    if (!RegisterClassEx(&window_class))
        return 0;
    rectangle.left = 0;
    rectangle.top = 0;
    rectangle.right = platform_window_width;
    rectangle.bottom = platform_window_height;
    AdjustWindowRect(&rectangle, WS_OVERLAPPEDWINDOW, 0);
    width = rectangle.right - rectangle.left;
    height = rectangle.bottom - rectangle.top;
    x = (GetSystemMetrics(SM_CXSCREEN) - width) / 2;
    y = (GetSystemMetrics(SM_CYSCREEN) - height) / 2;
    platform_window = CreateWindow(window_class.lpszClassName, WND_TITLE, WS_OVERLAPPEDWINDOW, x, y, width, height, NULL, NULL, instance, NULL);
    if (platform_window == NULL)
        return 0;
    if (!vid_init(platform_window))
    {
        xport_message_error("VID", "OpenGL 3.3 initialization failed");
        DestroyWindow(platform_window);
        return 0;
    }
    ShowWindow(platform_window, SW_SHOW);
    return 1;
}

sint32 xport_present(const uint32 *pixels, sint32 bitmap_width, sint32 bitmap_height, sint32 source_x, sint32 source_y, sint32 source_width, sint32 source_height, const char *title)
{
    VID_RECT src = {source_x, source_y, source_width, source_height};
    xport_poll();
    if (platform_headless)
        return 1;
    if (platform_window == NULL || platform_quit)
        return 0;
    if (title != NULL)
        SetWindowText(platform_window, title);
    return vid_blit(pixels, bitmap_width, bitmap_height, src);
}

sint32 xport_is_headless(void)
{
    return platform_headless;
}

void xport_set_headless(sint32 headless)
{
    platform_headless = headless != 0;
}

RUN_MODE xport_run_mode(void)
{
    return platform_run_mode;
}

void xport_set_exit_code(sint32 code)
{
    platform_exit_code = code;
}

sint32 xport_isquit(void)
{
    return platform_quit;
}

/* Types. */
typedef struct WAVEOUT_state
{
    HWAVEOUT device;
    WAVEHDR headers[XPORT_AUDIO_BUFFER_COUNT];
    sint16 samples[XPORT_AUDIO_BUFFER_COUNT][XPORT_AUDIO_BUFFER_FRAMES * 2];
    HANDLE semaphore;
    HANDLE thread;
    volatile LONG running;
    uint8 prepared[XPORT_AUDIO_BUFFER_COUNT];
} WAVEOUT_state;

/* Variables. */
static WAVEOUT_state output;
static sint32 null_active;
static uint64 null_frames;
static CRITICAL_SECTION audio_lock;
static sint32 audio_lock_initialized;
#if XPORT_AUDIO_VBLANK_QUEUE
enum
{
    AUDIO_PCM_CAPACITY = XPORT_AUDIO_BUFFER_COUNT * XPORT_AUDIO_BUFFER_FRAMES
};

static sint16 audio_pcm[AUDIO_PCM_CAPACITY * 2];
static uint64 audio_pcm_read, audio_pcm_write;
volatile uint32 g_xport_audio_queue_peak;
volatile uint64 g_xport_audio_dropped_frames;

static sint32 audio_pcm_take(sint16 *samples, uint32 count)
{
    uint32 index;
    xport_audio_lock();
    if (audio_pcm_write - audio_pcm_read < count)
    {
        xport_audio_unlock();
        return 0;
    }
    for (index = 0; index < count; ++index)
    {
        uint32 slot = (audio_pcm_read + index) % AUDIO_PCM_CAPACITY;
        samples[index * 2] = audio_pcm[slot * 2];
        samples[index * 2 + 1] = audio_pcm[slot * 2 + 1];
    }
    audio_pcm_read += count;
    xport_audio_unlock();
    return 1;
}

static void audio_pcm_put(const sint16 *samples, uint32 count)
{
    uint32 index, queued;
    if (count > AUDIO_PCM_CAPACITY)
        abort();
    xport_audio_lock();
    queued = audio_pcm_write - audio_pcm_read;
    if (queued > AUDIO_PCM_CAPACITY)
        abort();
    if (count > AUDIO_PCM_CAPACITY - queued)
    {
        uint32 stale = count - (AUDIO_PCM_CAPACITY - queued);
        // Retain recent output without making VBlank wait for the sound device
        audio_pcm_read += stale;
        g_xport_audio_dropped_frames += stale;
        queued -= stale;
    }
    for (index = 0; index < count; ++index)
    {
        uint32 slot = (audio_pcm_write + index) % AUDIO_PCM_CAPACITY;
        audio_pcm[slot * 2] = samples[index * 2];
        audio_pcm[slot * 2 + 1] = samples[index * 2 + 1];
    }
    audio_pcm_write += count;
    if (queued + count > g_xport_audio_queue_peak)
        g_xport_audio_queue_peak = queued + count;
    xport_audio_unlock();
    /* A pending semaphore wake already covers newly queued PCM */
    ReleaseSemaphore(output.semaphore, 1, NULL);
}
#endif

volatile uint32 g_xport_audio_submitted_buffers;

volatile uint32 g_xport_audio_nonzero_buffers;

volatile uint32 g_xport_audio_peak;

volatile uint32 g_xport_audio_backend_active;

/* Host output only: keep SPU processing and evidence counters active while muted */
volatile uint32 g_xport_audio_output_muted = 0;

/* Functions. */
volatile uint32 g_xport_audio_callback_overruns;

static void CALLBACK wave_callback(HWAVEOUT device, UINT message, DWORD_PTR instance, DWORD_PTR parameter1, DWORD_PTR parameter2)
{
    WAVEOUT_state *state = (WAVEOUT_state *)instance;
    if (message == WOM_DONE && state != 0 && state->semaphore != 0 && InterlockedCompareExchange(&state->running, 1, 1) != 0)
        if (!ReleaseSemaphore(state->semaphore, 1, 0))
            InterlockedIncrement((volatile LONG *)&g_xport_audio_callback_overruns);
}

static DWORD WINAPI wave_thread(void *argument)
{
    WAVEOUT_state *state = (WAVEOUT_state *)argument;
    while (InterlockedCompareExchange(&state->running, 1, 1) != 0)
    {
        sint32 index;
        WaitForSingleObject(state->semaphore, INFINITE);
        if (InterlockedCompareExchange(&state->running, 1, 1) == 0)
            break;
        for (index = 0; index < XPORT_AUDIO_BUFFER_COUNT; ++index)
        {
            WAVEHDR *header = state->headers + index;
            if (state->prepared[index] && !(header->dwFlags & WHDR_DONE))
                continue;
            if (state->prepared[index])
            {
                if (waveOutUnprepareHeader(state->device, header, sizeof(*header)) != MMSYSERR_NOERROR)
                    continue;
                state->prepared[index] = 0;
            }
#if XPORT_AUDIO_VBLANK_QUEUE
            if (!audio_pcm_take(state->samples[index], XPORT_AUDIO_BUFFER_FRAMES))
                continue;
#else
            spu_render(state->samples[index], XPORT_AUDIO_BUFFER_FRAMES);
#endif
            {
                sint32 sample_index;
                uint32 peak = 0;
                for (sample_index = 0; sample_index < XPORT_AUDIO_BUFFER_FRAMES * 2; ++sample_index)
                {
                    sint32 value = state->samples[index][sample_index];
                    uint32 magnitude = (uint32)(value < 0 ? -value : value);
                    if (magnitude > peak)
                        peak = magnitude;
                }
                if (peak != 0)
                    ++g_xport_audio_nonzero_buffers;
                if (peak > g_xport_audio_peak)
                    g_xport_audio_peak = peak;
            }
            if (g_xport_audio_output_muted)
                memset(state->samples[index], 0, sizeof(state->samples[index]));
            header->dwFlags = 0;
            header->dwLoops = 0;
            if (waveOutPrepareHeader(state->device, header, sizeof(*header)) != MMSYSERR_NOERROR)
                continue;
            state->prepared[index] = 1;
            if (waveOutWrite(state->device, header, sizeof(*header)) != MMSYSERR_NOERROR)
            {
                waveOutUnprepareHeader(state->device, header, sizeof(*header));
                state->prepared[index] = 0;
            }
            else
                ++g_xport_audio_submitted_buffers;
        }
    }
    return 0;
}

void xport_audio_lock(void)
{
    if (audio_lock_initialized)
        EnterCriticalSection(&audio_lock);
}

void xport_audio_unlock(void)
{
    if (audio_lock_initialized)
        LeaveCriticalSection(&audio_lock);
}

void xport_audio_shutdown(void)
{
    sint32 index;
    HANDLE thread;
    if (null_active)
    {
#ifndef NDEBUG
        printf("headless_audio backend=null frames=%llu submitted=0 nonzero=%u peak=%u\n", (unsigned long long)null_frames, (unsigned)g_xport_audio_nonzero_buffers, (unsigned)g_xport_audio_peak);
#endif
        null_active = 0;
        InterlockedExchange(&output.running, 0);
        return;
    }
    if (output.device == 0 && output.semaphore == 0)
        return;
    InterlockedExchange(&output.running, 0);
    g_xport_audio_backend_active = 0;
    if (output.device != 0)
        waveOutReset(output.device);
    if (output.semaphore != 0)
        ReleaseSemaphore(output.semaphore, 1, 0);
    thread = output.thread;
    if (thread != 0)
    {
        WaitForSingleObject(thread, INFINITE);
        CloseHandle(thread);
        output.thread = 0;
    }
    if (output.device != 0)
    {
        for (index = 0; index < XPORT_AUDIO_BUFFER_COUNT; ++index)
        {
            if (!output.prepared[index])
                continue;
            waveOutUnprepareHeader(output.device, output.headers + index, sizeof(WAVEHDR));
            output.prepared[index] = 0;
        }
        waveOutClose(output.device);
        output.device = 0;
    }
    if (output.semaphore != 0)
    {
        CloseHandle(output.semaphore);
        output.semaphore = 0;
    }
}

sint32 xport_audio_init(void)
{
    WAVEFORMATEX format;
    MMRESULT result;
    sint32 index;
    sint32 use_null;
#ifdef _DEBUG
    const char *audible = getenv("XPORT_AUDIO_OUTPUT");
    const char *backend = getenv("XPORT_AUDIO_BACKEND");
#endif
    if (InterlockedCompareExchange(&output.running, 1, 1) != 0)
        return 1;
#ifdef _DEBUG
    g_xport_audio_output_muted = audible != 0 && strcmp(audible, "0") == 0;
#else
    {
        char audible[2];
        DWORD length = GetEnvironmentVariableA("XPORT_AUDIO_OUTPUT", audible, sizeof(audible));
        g_xport_audio_output_muted = length == 1 && audible[0] == '0';
    }
#endif
    memset(&output, 0, sizeof(output));
#if XPORT_AUDIO_VBLANK_QUEUE
    audio_pcm_read = audio_pcm_write = 0;
    g_xport_audio_queue_peak = 0;
    g_xport_audio_dropped_frames = 0;
#endif
    g_xport_audio_submitted_buffers = 0;
    g_xport_audio_nonzero_buffers = 0;
    g_xport_audio_peak = 0;
    g_xport_audio_callback_overruns = 0;
    use_null = xport_is_headless();
#if defined(_DEBUG)
    if (backend != NULL && strcmp(backend, "null") == 0)
        use_null = 1;
    else if (backend != NULL && strcmp(backend, "waveout") == 0)
        use_null = 0;
#endif
    if (use_null)
    {
        null_active = 1;
        null_frames = 0;
        g_xport_audio_backend_active = 0;
        InterlockedExchange(&output.running, 1);
#ifndef NDEBUG
        printf("headless_audio backend=null\n");
#endif
        return 1;
    }
    memset(&format, 0, sizeof(format));
    format.wFormatTag = WAVE_FORMAT_PCM;
    format.nChannels = 2;
    format.nSamplesPerSec = SPU_SAMPLE_RATE;
    format.wBitsPerSample = 16;
    format.nBlockAlign = (WORD)(format.nChannels * sizeof(sint16));
    format.nAvgBytesPerSec = format.nSamplesPerSec * format.nBlockAlign;
    format.cbSize = 0;
    output.semaphore = CreateSemaphore(0, 0, XPORT_AUDIO_BUFFER_COUNT, 0);
    if (output.semaphore == 0)
    {
        return 0;
    }
    result = waveOutOpen(&output.device, WAVE_MAPPER, &format, (DWORD_PTR)wave_callback, (DWORD_PTR)&output, CALLBACK_FUNCTION);
    if (result != MMSYSERR_NOERROR)
    {
        CloseHandle(output.semaphore);
        memset(&output, 0, sizeof(output));
        return 0;
    }
    InterlockedExchange(&output.running, 1);
    g_xport_audio_backend_active = 1;
    output.thread = CreateThread(0, 0, wave_thread, &output, 0, 0);
    if (output.thread == 0)
    {
        xport_audio_shutdown();
        return 0;
    }
    for (index = 0; index < XPORT_AUDIO_BUFFER_COUNT; ++index)
    {
        WAVEHDR *header = output.headers + index;
        memset(header, 0, sizeof(*header));
        memset(output.samples[index], 0, sizeof(output.samples[index]));
        header->lpData = (LPSTR)output.samples[index];
        header->dwBufferLength = sizeof(output.samples[index]);
        if (waveOutPrepareHeader(output.device, header, sizeof(*header)) != MMSYSERR_NOERROR)
            break;
        output.prepared[index] = 1;
        if (waveOutWrite(output.device, header, sizeof(*header)) != MMSYSERR_NOERROR)
            break;
    }
    if (index != XPORT_AUDIO_BUFFER_COUNT)
    {
        xport_audio_shutdown();
        return 0;
    }
    return 1;
}

sint32 xport_audio_is_running(void)
{
    return InterlockedCompareExchange(&output.running, 1, 1) != 0;
}

/* Render guest time before the next VBlank IRQ can change SPU registers */
void xport_audio_vblank(uint32 before, uint32 rate)
{
    sint16 *samples;
    uint32 remaining, count;
    if ((!null_active && (!XPORT_AUDIO_VBLANK_QUEUE || !xport_audio_is_running())) || !rate)
    {
        spu_dispatch_pending_irq();
        return;
    }
    // Keep the field buffer off the probe-free Release stack
    samples = malloc(2048 * sizeof(*samples));
    if (!samples)
        abort();
    remaining = (rate == FIELD_RATE ? xport_field_sample_count(before, SPU_SAMPLE_RATE) : (uint32)(((uint64)(before + 1u) * SPU_SAMPLE_RATE) / rate - ((uint64)before * SPU_SAMPLE_RATE) / rate));
    while (remaining)
    {
        uint32 peak = 0;
        uint32 sample_index;
        count = remaining > 1024 ? 1024 : remaining;
        spu_render_vblank(samples, count);
#if XPORT_AUDIO_VBLANK_QUEUE
        if (!null_active)
        {
            audio_pcm_put(samples, count);
            remaining -= count;
            continue;
        }
#endif
        for (sample_index = 0; sample_index < count * 2; ++sample_index)
        {
            sint32 value = samples[sample_index];
            uint32 magnitude = (uint32)(value < 0 ? -value : value);
            if (magnitude > peak)
                peak = magnitude;
        }
        if (peak != 0)
            ++g_xport_audio_nonzero_buffers;
        if (peak > g_xport_audio_peak)
            g_xport_audio_peak = peak;
        null_frames += count;
        remaining -= count;
    }
    free(samples);
    spu_dispatch_pending_irq();
}

#if defined(_DEBUG)
static FILE *collect_log;
static uint32 collect_hashes[1024];
static size_t collect_count;
static CRITICAL_SECTION collect_lock;

static sint32 collect_requested(const char *command_line)
{
    while (*command_line)
    {
        char argument[9];
        size_t length = 0;
        sint32 quoted = 0;
        while (*command_line == ' ' || *command_line == '\t')
            ++command_line;
        while (*command_line && (quoted || (*command_line != ' ' && *command_line != '\t')))
        {
            if (*command_line == '"')
                quoted = !quoted;
            else
            {
                if (length < sizeof(argument))
                    argument[length] = *command_line;
                ++length;
            }
            ++command_line;
        }
        if (length == sizeof(argument) && !memcmp(argument, "--collect", sizeof(argument)))
            return 1;
    }
    return 0;
}

static sint32 collect_begin(void)
{
    collect_log = fopen("../src/platform/web/collect.log", "w");
    if (!collect_log)
        return 0;
    collect_count = 0;
    InitializeCriticalSection(&collect_lock);
    return 1;
}

static void collect_end(void)
{
    if (collect_log)
    {
        fclose(collect_log);
        collect_log = NULL;
        DeleteCriticalSection(&collect_lock);
    }
}
#endif

FILE *xport_fopen(const char *path, const char *mode)
{
    FILE *file = fopen(path, mode);
#if defined(_DEBUG)
    if (file && collect_log && mode[0] == 'r' && !strchr(mode, '+'))
    {
        const char *resource = NULL;
        const char *cursor;
        for (cursor = path; *cursor; ++cursor)
            if ((cursor == path || cursor[-1] == '/' || cursor[-1] == '\\') && (!_strnicmp(cursor, "DATA/", 5) || !_strnicmp(cursor, "DATA\\", 5) || !_strnicmp(cursor, "MUSIC/", 6) || !_strnicmp(cursor, "MUSIC\\", 6)))
            {
                resource = cursor;
                break;
            }
        if (resource)
        {
            char buffer[MAX_PATH + 1];
            size_t length = 0;
            size_t index;
            uint32 hash = 2166136261u;
            for (; *resource && *resource != ';' && length < MAX_PATH; ++resource)
            {
                unsigned char value = (unsigned char)(*resource == '\\' ? '/' : *resource);
                buffer[length++] = (char)value;
                if (value >= 'A' && value <= 'Z')
                    value += 'a' - 'A';
                hash = (hash ^ value) * 16777619u;
            }
            if (*resource && *resource != ';')
                return file;
            EnterCriticalSection(&collect_lock);
            for (index = 0; index < collect_count; ++index)
                if (collect_hashes[index] == hash)
                    break;
            if (index == collect_count && collect_count < sizeof(collect_hashes) / sizeof(collect_hashes[0]))
            {
                buffer[length++] = '\n';
                if (fwrite(buffer, 1, length, collect_log) == length)
                {
                    collect_hashes[collect_count++] = hash;
                    fflush(collect_log);
                }
            }
            LeaveCriticalSection(&collect_lock);
        }
    }
#endif
    return file;
}

sint32 xport_file_size(const char *path, size_t *size)
{
    FILE *file;
    long length;
    if (size != NULL)
        *size = 0;
    if (path == NULL || size == NULL)
        return 0;
    file = xport_fopen(path, "rb");
    if (file == NULL)
        return 0;
    if (fseek(file, 0, SEEK_END) != 0 || (length = ftell(file)) < 0)
    {
        fclose(file);
        return 0;
    }
    fclose(file);
    *size = (size_t)length;
    return 1;
}

sint32 xport_file_read(const char *path, void *data, size_t capacity, size_t *size)
{
    FILE *file;
    size_t read_size;
    if (size != NULL)
        *size = 0;
    if (path == NULL || data == NULL)
        return 0;
    file = xport_fopen(path, "rb");
    if (file == NULL)
        return 0;
    read_size = fread(data, 1, capacity, file);
    if (size != NULL)
        *size = read_size;
#ifndef NDEBUG
    if (ferror(file))
    {
        fclose(file);
        return 0;
    }
#endif
    fclose(file);
    return 1;
}

sint32 xport_memory_readable(const void *address, size_t size)
{
    uintptr_t begin = (uintptr_t)address;
    return begin >= 0x00010000u && size && size <= UINTPTR_MAX - begin;
}

void xport_message_error(const char *title, const char *message)
{
    MessageBoxA(platform_window, message, title, MB_OK | MB_ICONERROR);
}

XportQuitHandoff xport_set_quit_handoff(XportQuitHandoff handoff)
{
    XportQuitHandoff previous = platform_quit_handoff;
    platform_quit_handoff = handoff;
    return previous;
}

void xport_set_cleanup(void (*cleanup)(void))
{
    platform_cleanup = cleanup;
}

XportCleanup xport_get_cleanup(void)
{
    return platform_cleanup;
}

void xport_shutdown(void)
{
    xinput_stop_rumble();
    void (*cleanup)(void) = platform_cleanup;
    platform_cleanup = NULL;
    if (cleanup)
        cleanup();
    xport_audio_shutdown();
    vid_free();
    _XInputGetState = NULL;
    _XInputSetState = NULL;
    if (platform_xinput_module != NULL)
    {
        FreeLibrary(platform_xinput_module);
        platform_xinput_module = NULL;
    }
    if (platform_window != NULL)
    {
        DestroyWindow(platform_window);
        platform_window = NULL;
    }
    if (platform_timer_initialized)
    {
        timeEndPeriod(1);
        platform_timer_initialized = 0;
    }
    if (audio_lock_initialized)
    {
        DeleteCriticalSection(&audio_lock);
        audio_lock_initialized = 0;
    }
}

int WINAPI WinMain(HINSTANCE instance, HINSTANCE previous_instance, LPSTR command_line, int show_command)
{
    int result;
    xport_memory_init(DRAM, sizeof(DRAM), (uint8 *)SCRATCHPAD, sizeof(SCRATCHPAD), NULL, 0u);
#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    xport_memory_bind_mmio(0x1F801C00, 0x200, spu_mmio_read, spu_mmio_write, NULL);
#endif
#if defined(_DEBUG)
    if (collect_requested(command_line) && !collect_begin())
    {
        MessageBoxA(NULL, "../src/platform/web/collect.log", "Cannot open collect.log", MB_OK | MB_ICONERROR);
        return 1;
    }
#endif
    platform_run_mode = RUN_MODE_GAME;
    InitializeCriticalSection(&audio_lock);
    audio_lock_initialized = 1;
    xport_timer_init();
    xport_input_init();
    platform_exit_code = 0;
    platform_game_exit_active = 1;
    if (setjmp(platform_game_exit) == 0)
        xport_main();
    platform_game_exit_active = 0;
    result = platform_exit_code;
    xport_shutdown();
#if defined(_DEBUG)
    collect_end();
#endif
    return result;
}
