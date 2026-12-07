int gnlib_value(void) {
#ifdef FEATURE_ON
  return 2;
#else
  return 1;
#endif
}
