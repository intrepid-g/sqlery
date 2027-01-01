#define _GNU_SOURCE
#include "keyutils.h"
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

#ifndef KEYCTL_GET_PERSISTENT
#define KEYCTL_GET_PERSISTENT 22
#endif

static long ctl(int op, unsigned long a, unsigned long b, unsigned long c, unsigned long d) {
    return syscall(SYS_keyctl, op, a, b, c, d);
}

key_serial_t add_key(const char *type, const char *description, const void *payload, size_t plen, key_serial_t ring) {
    return (key_serial_t)syscall(SYS_add_key, type, description, payload, plen, ring);
}
key_serial_t keyctl_get_keyring_ID(key_serial_t id, int create) { return (key_serial_t)ctl(KEYCTL_GET_KEYRING_ID, id, create, 0, 0); }
long keyctl_clear(key_serial_t ring) { return ctl(KEYCTL_CLEAR, ring, 0, 0, 0); }
long keyctl_link(key_serial_t id, key_serial_t ring) { return ctl(KEYCTL_LINK, id, ring, 0, 0); }
long keyctl_unlink(key_serial_t id, key_serial_t ring) { return ctl(KEYCTL_UNLINK, id, ring, 0, 0); }
long keyctl_search(key_serial_t ring, const char *type, const char *description, key_serial_t dest) {
    return ctl(KEYCTL_SEARCH, ring, (unsigned long)type, (unsigned long)description, dest);
}
long keyctl_set_timeout(key_serial_t key, unsigned timeout) { return ctl(KEYCTL_SET_TIMEOUT, key, timeout, 0, 0); }
long keyctl_get_persistent(uid_t uid, key_serial_t id) { return ctl(KEYCTL_GET_PERSISTENT, uid, id, 0, 0); }

/* The kernel answers with the size it needs; the key can grow between two calls. */
static int fetch(int op, key_serial_t id, char **out) {
    long need = ctl(op, id, 0, 0, 0);
    char *buf = NULL;
    while (need >= 0) {
        char *grown = realloc(buf, (size_t)need + 1);
        if (!grown) break;
        buf = grown;
        long got = ctl(op, id, (unsigned long)buf, (unsigned long)need, 0);
        if (got < 0) break;
        if (got <= need) {
            buf[got] = 0;
            *out = buf;
            return (int)got;
        }
        need = got;
    }
    free(buf);
    return -1;
}
int keyctl_read_alloc(key_serial_t id, void **buffer) { return fetch(KEYCTL_READ, id, (char **)buffer); }
int keyctl_describe_alloc(key_serial_t id, char **buffer) {
    int n = fetch(KEYCTL_DESCRIBE, id, buffer);
    return n > 0 ? n - 1 : n; /* the kernel counts the closing NUL, libkeyutils does not */
}
