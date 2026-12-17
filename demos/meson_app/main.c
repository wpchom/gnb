#include <stdio.h>

#include "mesonlib.h"

#ifndef MESONLIB_PUBLIC
#error "the recipe's public define did not reach the consumer"
#endif
#ifdef MESONLIB_PRIVATE
#error "a private define of the meson target leaked to the consumer"
#endif

int main(void) {
  printf("%s %d\n", mesonlib_greeting(), mesonlib_fast());
  return 0;
}
