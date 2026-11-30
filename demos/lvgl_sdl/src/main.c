/**
 * @file main
 * Unified application for platform validation: identical code runs natively
 * and on wasm; only the run-loop backend differs (port_host.c / port_wasm.c).
 */

/*********************
 *      INCLUDES
 *********************/
#include "lvgl/lvgl.h"
#include "demos/lv_demos.h"

/* converted by lvgl_image("assets") in BUILD.gn */
extern const lv_image_dsc_t dot_red;
extern const lv_image_dsc_t dot_blue;

/* converted by lvgl_font("fonts") in BUILD.gn */
extern const lv_font_t unscii_16;

/*********************
 *      DEFINES
 *********************/
#define HOR_RES 632
#define VER_RES 1122


/**********************
 *  STATIC PROTOTYPES
 **********************/
static void hal_init(int32_t w, int32_t h);
static void run_cb(void);

/**********************
 *   GLOBAL FUNCTIONS
 **********************/

 /**
 * Run the LVGL main loop forever.
 * @param cb  called once per iteration/frame; never returns to the caller
 *            (wasm: main() returns to the browser event pump, cb runs per frame)
 */
void lv_port_run(void (*cb)(void));

int main(void)
{
    /*Initialize LVGL*/
    lv_init();

    /*Initialize the HAL (display, input devices; tick is provided by the
     * LVGL SDL driver via lv_tick_set_cb(SDL_GetTicks))*/
    hal_init(HOR_RES, VER_RES);

    /*Load the application*/
    // lvui_launcher_entry();
    lv_demo_widgets();
    lv_obj_t *dot = lv_image_create(lv_screen_active());
    lv_image_set_src(dot, &dot_red);
    (void)dot_blue;
    lv_obj_t *label = lv_label_create(lv_screen_active());
    lv_obj_set_style_text_font(label, &unscii_16, 0);
    lv_label_set_text(label, "lvgl_font");

    /*Enter the platform main loop (never returns)*/
    lv_port_run(run_cb);

    return 0;
}

/**********************
 *   STATIC FUNCTIONS
 **********************/
static void run_cb(void)
{
    /* Periodically call the lv_task handler.
     * It could be done in a timer interrupt or an OS task too.*/
    lv_timer_handler();
}

/**
 * Initialize the Hardware Abstraction Layer (HAL) for the LVGL graphics
 * library: SDL display + mouse (with cursor image) + mousewheel + keyboard.
 * Identical on both platforms since both use the LVGL SDL driver.
 */
static void hal_init(int32_t w, int32_t h)
{
    lv_group_set_default(lv_group_create());

    lv_display_t * disp = lv_sdl_window_create(w, h);

    lv_indev_t * mouse = lv_sdl_mouse_create();
    lv_indev_set_group(mouse, lv_group_get_default());
    lv_indev_set_display(mouse, disp);
    lv_display_set_default(disp);

    LV_IMAGE_DECLARE(mouse_cursor_icon); /*Declare the image file.*/
    lv_obj_t * cursor_obj;
    cursor_obj = lv_image_create(lv_screen_active()); /*Create an image object for the cursor */
    lv_image_set_src(cursor_obj, &mouse_cursor_icon); /*Set the image source*/
    lv_indev_set_cursor(mouse, cursor_obj);           /*Connect the image object to the driver*/

    lv_indev_t * mousewheel = lv_sdl_mousewheel_create();
    lv_indev_set_group(mousewheel, lv_group_get_default());

    lv_indev_t * keyboard = lv_sdl_keyboard_create();
    lv_indev_set_group(keyboard, lv_group_get_default());
}
