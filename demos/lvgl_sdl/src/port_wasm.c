/**
 * @file port_web.c
 * Emscripten backend: the browser owns the main loop (no blocking allowed),
 * so cb is registered as a requestAnimationFrame callback and main() returns.
 * Tick comes from the LVGL SDL driver itself (lv_tick_set_cb(SDL_GetTicks)).
 */
#include <emscripten.h>

static void trampoline(void * arg)
{
    ((void (*)(void))arg)();
}

void lv_port_run(void (*cb)(void))
{
    emscripten_set_main_loop_arg(trampoline, (void *)cb, -1, true);
}
