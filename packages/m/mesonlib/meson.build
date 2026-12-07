project('mesonlib', 'c')
greeting = get_option('greeting')
fast = get_option('fast')
mesonlib = static_library('mesonlib', 'mesonlib.c',
  include_directories: include_directories('include'),
  c_args: ['-DGREETING="' + greeting + '"', '-DMESONLIB_PRIVATE=1'] + (fast ? ['-DFAST=1'] : []))
