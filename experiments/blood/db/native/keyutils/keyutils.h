/* The ten libkeyutils calls MIT krb5 uses for its KEYRING ticket cache, as plain system calls.
 * Written for sqlery so that the static build does not link the LGPL libkeyutils. */
#ifndef SQLERY_KEYUTILS_H
#define SQLERY_KEYUTILS_H
#include <linux/keyctl.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

typedef int32_t key_serial_t;
typedef uint32_t key_perm_t;

key_serial_t add_key(const char *type, const char *description, const void *payload, size_t plen, key_serial_t ring);
key_serial_t keyctl_get_keyring_ID(key_serial_t id, int create);
long keyctl_clear(key_serial_t ring);
long keyctl_link(key_serial_t id, key_serial_t ring);
long keyctl_unlink(key_serial_t id, key_serial_t ring);
long keyctl_search(key_serial_t ring, const char *type, const char *description, key_serial_t dest);
long keyctl_set_timeout(key_serial_t key, unsigned timeout);
long keyctl_get_persistent(uid_t uid, key_serial_t id);
int keyctl_read_alloc(key_serial_t id, void **buffer);
int keyctl_describe_alloc(key_serial_t id, char **buffer);
#endif
