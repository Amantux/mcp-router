/* LD_PRELOAD shim for running the test database without root.
 *
 * Containers built for CI sandboxes often run as a uid that has no entry in
 * /etc/passwd (this Forge sandbox runs as uid 10000). PostgreSQL's initdb
 * refuses to start there: "could not look up effective user ID 10000".
 * /etc is read-only, so the entry cannot be added.
 *
 * Preloading this library makes the effective uid resolve to a synthetic
 * user; every other uid still goes to the real getpwuid(3). It is used only
 * by scripts/test-db.sh when it starts an embedded server, never by the
 * application, and has no effect when the uid does resolve.
 *
 * Build (any C compiler):
 *   cc -shared -fPIC -O2 -o getpwuid-shim.so getpwuid-shim.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <pwd.h>
#include <sys/types.h>
#include <unistd.h>

struct passwd *getpwuid(uid_t uid)
{
    static struct passwd *(*real)(uid_t);
    if (!real)
        real = (struct passwd *(*)(uid_t))dlsym(RTLD_NEXT, "getpwuid");

    struct passwd *pw = real ? real(uid) : 0;
    if (pw || uid != geteuid())
        return pw;

    static struct passwd synthetic;
    synthetic.pw_name = (char *)"mcprouter";
    synthetic.pw_passwd = (char *)"x";
    synthetic.pw_uid = uid;
    synthetic.pw_gid = getegid();
    synthetic.pw_gecos = (char *)"";
    synthetic.pw_dir = (char *)"/tmp";
    synthetic.pw_shell = (char *)"/bin/sh";
    return &synthetic;
}
