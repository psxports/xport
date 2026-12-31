/* Check actual compiler-emitted C++ startup and destructor registration */
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>

static int initialized;

class StaticLifetime
{
public:
    StaticLifetime() { initialized = 37; }
    ~StaticLifetime()
    {
        FILE *file = fopen("xcrt-exit-order.txt", "ab");
        if (!file || fwrite("D", 1, 1, file) != 1 || fclose(file))
            ExitProcess(91);
    }
};

static StaticLifetime lifetime;

extern "C" int xcrt_cpp_initialized()
{
    return initialized;
}
