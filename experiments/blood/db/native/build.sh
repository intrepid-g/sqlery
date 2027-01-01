#!/bin/bash
# Build libpq (with OpenSSL, Kerberos and LDAP), SQLite and libSQL as static archives.
# Usage: build.sh WORK_DIR PREFIX. Sources are pinned by SHA-256 in sources.txt.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$1
prefix=$2
jobs=${JOBS:-4}
export CC=${CC:-clang}
export CFLAGS="-O2 -fPIC -fstack-protector-strong -D_FORTIFY_SOURCE=2"
# clang's address tables do not survive strip and objcopy; lld warns about every one of them.
if $CC --version | grep -q clang; then CFLAGS="$CFLAGS -fno-addrsig"; fi
mkdir -p "$work" "$prefix/lib" "$prefix/include"
cd "$work"

while read -r sum url; do
    file=$(basename "$url")
    [ -f "$file" ] || curl -fsSL -o "$file" "$url"
    echo "$sum  $file" | sha256sum -c - || { echo "wrong checksum: $file" >&2; exit 1; }
    case "$file" in
        *.zip) python3 -m zipfile -e "$file" . ;;
        *) tar xf "$file" ;;
    esac
done < "$here/sources.txt"

# OpenSSL. /etc/ssl is where Debian, Ubuntu, Alpine and (as a link) Fedora and RHEL keep the CAs.
(cd openssl-3.5.10 && ./Configure "linux-$(uname -m)" --prefix="$prefix" --libdir=lib --openssldir=/etc/ssl \
    no-shared no-apps no-docs no-tests && make -s -j"$jobs" && make -s install_dev) > openssl.log 2>&1

# Kerberos, with the KEYRING ticket cache but without the LGPL libkeyutils.
$CC $CFLAGS -c "$here/keyutils/keyutils.c" -o keyutils.o
ar rcs "$prefix/lib/libkeyutils.a" keyutils.o
cp "$here/keyutils/keyutils.h" "$prefix/include/"
export CPPFLAGS="-I$prefix/include" LDFLAGS="-L$prefix/lib"
(cd krb5-1.22.5/src && ./configure --prefix="$prefix" --sysconfdir=/etc --localstatedir=/var \
    --enable-static --disable-shared --disable-rpath --with-crypto-impl=builtin --without-system-verto \
    --without-libedit --without-readline --with-keyutils --disable-nls \
    && for d in util include lib; do make -s -j"$jobs" -C $d; done \
    && make -s install-mkdirs && for d in util include lib; do make -s -C $d install; done) > krb5.log 2>&1

(cd openldap-2.6.16 && ./configure --prefix="$prefix" --sysconfdir=/etc --disable-shared --enable-static \
    --disable-slapd --without-cyrus-sasl --with-tls=openssl LIBS="-ldl -lpthread" \
    && make -s depend && for d in liblutil liblber libldap; do make -s -j"$jobs" -C libraries/$d; done \
    && make -s -C libraries/liblber install && make -s -C libraries/libldap install \
    && make -s -C include install) > openldap.log 2>&1

# libpq, with the three changes psycopg-binary makes, so that a DSN means the same to both:
# gssencmode defaults to disable, sockets are in /var/run/postgresql, and the system service file
# is in /etc/postgresql-common.
(cd postgresql-18.7 \
    && sed -i 's|#define DefaultGSSMode "prefer"|#define DefaultGSSMode "disable"|' src/interfaces/libpq/fe-connect.c \
    && sed -i 's|#define DEFAULT_PGSOCKET_DIR .*|#define DEFAULT_PGSOCKET_DIR "/var/run/postgresql"|' src/include/pg_config_manual.h \
    && test "$(grep -c 'DefaultGSSMode "disable"' src/interfaces/libpq/fe-connect.c)" = 2 \
    && LIBS="-lkrb5 -lk5crypto -lcom_err -lkrb5support -lkeyutils -lldap -llber -lssl -lcrypto -lresolv -ldl -lpthread" \
       ./configure --prefix="$prefix" --sysconfdir=/etc/postgresql-common --with-gssapi --with-openssl --with-ldap \
       --without-readline --without-icu --without-zlib \
    && make -s -j"$jobs" -C src/backend generated-headers \
    && make -s -j"$jobs" -C src/common && make -s -j"$jobs" -C src/port \
    && make -s -j"$jobs" -C src/interfaces/libpq libpq.a \
    && cp src/interfaces/libpq/libpq.a src/common/libpgcommon_shlib.a src/port/libpgport_shlib.a "$prefix/lib/" \
    && cp src/interfaces/libpq/libpq-fe.h src/include/postgres_ext.h "$prefix/include/") > libpq.log 2>&1

# One archive for the whole libpq stack: the order of the libraries is settled here, once.
stack="pq pgcommon_shlib pgport_shlib gssapi_krb5 krb5 k5crypto com_err krb5support keyutils ldap lber ssl crypto"
{ echo "CREATE $prefix/lib/libsqlery_pq.a"
  for lib in $stack; do echo "ADDLIB $prefix/lib/lib$lib.a"; done
  echo SAVE; echo END; } | ar -M

# SQLite, in the build distributions ship: every extension a user's schema may call on.
sqlite_flags="-DSQLITE_THREADSAFE=1 -DHAVE_USLEEP=1 -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_DBSTAT_VTAB
    -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE
    -DSQLITE_ENABLE_GEOPOLY -DSQLITE_ENABLE_MATH_FUNCTIONS -DSQLITE_ENABLE_STAT4 -DSQLITE_SOUNDEX
    -DSQLITE_OMIT_LOAD_EXTENSION"
$CC $CFLAGS $sqlite_flags -c sqlite-amalgamation-3550000/sqlite3.c -o sqlite3.o
ar rcs "$prefix/lib/libsqlery_sqlite3.a" sqlite3.o

# libSQL: the source and the options of the Python module `libsql` 0.1.11 (libsql-ffi 0.9.22). Its
# functions have SQLite's names, so they get the prefix `libsql_` to live beside the real SQLite.
libsql_flags="-std=gnu11 -DSQLITE_THREADSAFE=1 -DHAVE_USLEEP=1 -DSQLITE_DQS=0 -DSQLITE_DEFAULT_FOREIGN_KEYS=1
    -DSQLITE_DEFAULT_RECURSIVE_TRIGGERS -DSQLITE_TEMP_STORE=2 -DSQLITE_MAX_ATTACHED=10
    -DSQLITE_DIRECT_OVERFLOW_READ -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_DBPAGE_VTAB -DSQLITE_ENABLE_DBSTAT_VTAB
    -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_GEOPOLY
    -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_STMTVTAB -DSQLITE_SOUNDEX -DSQLITE_USE_URI -DSQLITE_OMIT_LOAD_EXTENSION"
$CC $CFLAGS $libsql_flags -c libsql-ffi-0.9.22/bundled/src/sqlite3.c -o libsql.o 2> libsql.log
nm -g --defined-only libsql.o | awk '{print $3, ($3 ~ /^libsql_/ ? "" : "libsql_") $3}' | awk '$1 != $2' > libsql.syms
objcopy --redefine-syms=libsql.syms libsql.o libsql_named.o
ar rcs "$prefix/lib/libsqlery_libsql.a" libsql_named.o
for lib in pq sqlite3 libsql; do strip --strip-debug "$prefix/lib/libsqlery_$lib.a"; done
ls -l "$prefix"/lib/libsqlery_*.a
