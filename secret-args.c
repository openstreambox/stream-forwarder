// Keeps secrets out of the process list. Loaded with LD_PRELOAD into ffmpeg and belacoder, it replaces every
// @@SECRET_NAME@@ in their arguments with the environment variable SECRET_NAME before their main() starts. The
// arguments that the kernel shows in /proc/<pid>/cmdline, and so in ps, keep the placeholder. The environment of a
// process can only be read by processes of the same user and by root.
//
// A placeholder without its variable ends the program, so that a placeholder is never sent as a passphrase.
//
// SPDX-License-Identifier: GPL-3.0-or-later
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PREFIX "@@SECRET_"

static char *fill(const char *arg) {
  // First the length, then the copy.
  size_t size = 1;
  for (int copy = 0; copy < 2; copy++) {
    char *out = copy ? malloc(size) : NULL, *end = out;
    if (copy && out == NULL) {
      fputs("secret-args: out of memory\n", stderr);
      exit(EXIT_FAILURE);
    }
    const char *p = arg;
    while (*p) {
      const char *start = strstr(p, PREFIX);
      const char *stop = start ? strstr(start + 2, "@@") : NULL;
      if (stop == NULL) {
        size_t n = strlen(p);
        if (copy) end = (char *)memcpy(end, p, n) + n;
        else size += n;
        break;
      }
      char name[128];
      size_t length = stop - (start + 2);
      if (length >= sizeof(name)) {
        fputs("secret-args: name of a placeholder too long\n", stderr);
        exit(EXIT_FAILURE);
      }
      memcpy(name, start + 2, length);
      name[length] = '\0';
      const char *value = getenv(name);
      if (value == NULL) {
        fprintf(stderr, "secret-args: %s is not set\n", name);
        exit(EXIT_FAILURE);
      }
      size_t before = start - p, n = strlen(value);
      if (copy) {
        end = (char *)memcpy(end, p, before) + before;
        end = (char *)memcpy(end, value, n) + n;
      } else {
        size += before + n;
      }
      p = stop + 2;
    }
    if (copy) {
      *end = '\0';
      return out;
    }
  }
  return NULL;
}

// glibc passes the arguments of main() to the constructors of a preloaded library as well.
__attribute__((constructor)) static void secret_args(int argc, char **argv, char **envp) {
  (void)envp;
  for (int i = 1; i < argc; i++)
    if (strstr(argv[i], PREFIX)) argv[i] = fill(argv[i]);
}
