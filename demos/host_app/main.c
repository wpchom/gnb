#include <stdio.h>

#include "mylib.h"
#include "mylib_version.h"

int main(void) {
  printf("%d %d %s\n", mylib_a(), mylib_b(), MYLIB_VERSION);
  return 0;
}
