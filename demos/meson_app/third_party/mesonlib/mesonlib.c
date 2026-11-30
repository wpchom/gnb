#include "mesonlib.h"
const char *mesonlib_greeting(void) { return GREETING; }
#ifdef FAST
int mesonlib_fast(void) { return 1; }
#else
int mesonlib_fast(void) { return 0; } /* x */
#endif
