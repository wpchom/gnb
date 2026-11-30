#include <stdio.h>

#include "gnlib.h"
#include "multi.h"

int main(void) {
  printf("%d %d\n", gnlib_value(), multi_a());
  return 0;
}
