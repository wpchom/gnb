/**
 * @file port_pc.c
 * Native backend: drive lv_timer_handler() from a plain thread loop.
 * Tick comes from the LVGL SDL driver itself (lv_tick_set_cb(SDL_GetTicks)).
 */
#define _DEFAULT_SOURCE /* needed for usleep() */
#include <unistd.h>

void lv_port_run(void (*cb)(void))
{
    while(1) {
        /* Periodically call the lv_task handler.
         * It could be done in a timer interrupt or an OS task too.*/
        cb();
        usleep(5 * 1000);
    }
}
