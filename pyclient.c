#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define PROTO_VERSION 1
#define MAX_PAYLOAD (16U * 1024U * 1024U)
#define RETRY_INTERVAL_MS 20
#define HARD_GRACE_MS 2000
#define ABORT_WAIT_MS 500

enum {
    EXIT_OK = 0,
    EXIT_TRANSPORT = 1,
    EXIT_EVAL = 2,
    EXIT_TIMEOUT = 124,
    EXIT_ABORT = 130
};

typedef struct {
    const char *socket_path;
    const char *file_path;
    const char *expr;
    const char *cwd;
    double timeout_sec;
    double connect_timeout_sec;
    int ping;
    int script_argc;
    char **script_argv;
} Options;

static volatile sig_atomic_t g_interrupted = 0;

static void on_sigint(int signo) {
    (void)signo;
    g_interrupted = 1;
}

static int64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void sleep_ms(int ms) {
    struct timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    nanosleep(&ts, NULL);
}

static void print_usage(FILE *out) {
    fprintf(
        out,
        "Usage: pyclient [options] [--file PATH | expression] [-- args...]\n"
        "  --connect PATH           Unix socket path\n"
        "  --connect-timeout SEC    Connect retry timeout (default: 5)\n"
        "  --timeout SECONDS        Request wall timeout (default: 30; 0=none)\n"
        "  --file PATH              Execute a Python script file\n"
        "  --cwd PATH               Working directory (default: current)\n"
        "  --ping                   Check daemon health and preloaded modules\n"
        "  --                       End options; remaining args -> sys.argv\n"
    );
}

static int parse_nonneg_double(const char *s, double *out) {
    char *end = NULL;
    errno = 0;
    double val = strtod(s, &end);
    if (errno != 0 || end == s || *end != '\0' || val < 0.0) {
        return -1;
    }
    *out = val;
    return 0;
}

static const char *resolve_default_socket(char *buf, size_t size) {
    const char *env_sock = getenv("ZTEX_PY_SOCKET");
    if (env_sock && env_sock[0] != '\0') {
        return env_sock;
    }
    const char *xdg = getenv("XDG_RUNTIME_DIR");
    if (xdg && xdg[0] != '\0') {
        int n = snprintf(buf, size, "%s/ztex-py.sock", xdg);
        if (n > 0 && (size_t)n < size) {
            return buf;
        }
    }
    return "/tmp/ztex-py.sock";
}

static int parse_args(int argc, char **argv, Options *opt) {
    memset(opt, 0, sizeof(*opt));
    opt->timeout_sec = 30.0;
    opt->connect_timeout_sec = 5.0;

    int i = 1;
    while (i < argc) {
        const char *arg = argv[i];
        if (strcmp(arg, "--") == 0) {
            i++;
            break;
        }
        if (strcmp(arg, "-h") == 0 || strcmp(arg, "--help") == 0) {
            print_usage(stdout);
            exit(EXIT_OK);
        }
        if (strcmp(arg, "--ping") == 0) {
            opt->ping = 1;
            i++;
            continue;
        }
        if (strcmp(arg, "--connect") == 0 && i + 1 < argc) {
            opt->socket_path = argv[i + 1];
            i += 2;
            continue;
        }
        if (strcmp(arg, "--file") == 0 && i + 1 < argc) {
            opt->file_path = argv[i + 1];
            i += 2;
            continue;
        }
        if (strcmp(arg, "--cwd") == 0 && i + 1 < argc) {
            opt->cwd = argv[i + 1];
            i += 2;
            continue;
        }
        if (strcmp(arg, "--timeout") == 0 && i + 1 < argc) {
            if (parse_nonneg_double(argv[i + 1], &opt->timeout_sec) != 0) {
                fprintf(stderr, "pyclient: invalid --timeout value\n");
                return -1;
            }
            i += 2;
            continue;
        }
        if (strcmp(arg, "--connect-timeout") == 0 && i + 1 < argc) {
            double ct = 0.0;
            if (parse_nonneg_double(argv[i + 1], &ct) != 0 || ct <= 0.0) {
                fprintf(stderr, "pyclient: invalid --connect-timeout value\n");
                return -1;
            }
            opt->connect_timeout_sec = ct;
            i += 2;
            continue;
        }
        if (arg[0] == '-') {
            fprintf(stderr, "pyclient: unknown option: %s\n", arg);
            return -1;
        }
        if (!opt->file_path && !opt->expr) {
            opt->expr = arg;
            i++;
            if (i < argc && strcmp(argv[i], "--") == 0) {
                i++;
            }
            break;
        }
        break;
    }
    if (!opt->ping && !opt->file_path && !opt->expr && i < argc) {
        opt->expr = argv[i++];
    }
    if (i < argc) {
        opt->script_argc = argc - i;
        opt->script_argv = &argv[i];
    }
    if (!opt->ping && !opt->file_path && !opt->expr) {
        print_usage(stderr);
        return -1;
    }
    if (opt->file_path && opt->expr) {
        fprintf(stderr, "pyclient: specify either --file or expression\n");
        return -1;
    }
    return 0;
}

static int connect_unix_socket(const char *path, double timeout_sec) {
    struct sockaddr_un addr;
    if (strlen(path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "pyclient: socket path too long: %s\n", path);
        return -1;
    }
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strcpy(addr.sun_path, path);

    int64_t deadline = now_ms() + (int64_t)(timeout_sec * 1000.0);
    int last_err = 0;
    for (;;) {
        if (g_interrupted) {
            errno = EINTR;
            return -1;
        }
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0) {
            fprintf(stderr, "pyclient: socket() failed: %s\n", strerror(errno));
            return -1;
        }
        if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
            return fd;
        }
        last_err = errno;
        close(fd);
        if (last_err != ENOENT && last_err != ECONNREFUSED &&
            last_err != EAGAIN) {
            break;
        }
        int64_t rem = deadline - now_ms();
        if (rem <= 0) {
            break;
        }
        sleep_ms(rem < RETRY_INTERVAL_MS ? (int)rem : RETRY_INTERVAL_MS);
    }
    fprintf(
        stderr, "pyclient: connect(%s) failed: %s\n", path, strerror(last_err)
    );
    return -1;
}

static int write_all(int fd, const uint8_t *buf, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = write(fd, buf + sent, len - sent);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static int send_frame(int fd, uint8_t type, const uint8_t *data, uint32_t len) {
    uint8_t hdr[5];
    hdr[0] = type;
    hdr[1] = (uint8_t)((len >> 24) & 0xffU);
    hdr[2] = (uint8_t)((len >> 16) & 0xffU);
    hdr[3] = (uint8_t)((len >> 8) & 0xffU);
    hdr[4] = (uint8_t)(len & 0xffU);
    if (write_all(fd, hdr, sizeof(hdr)) != 0) {
        return -1;
    }
    if (len > 0 && write_all(fd, data, len) != 0) {
        return -1;
    }
    return 0;
}

static int send_exec_request(int fd, const Options *opt, const char *cwd) {
    const char *src = opt->file_path ? opt->file_path : opt->expr;
    size_t total = 6 + strlen(cwd) + 1 + strlen(src) + 1;
    for (int i = 0; i < opt->script_argc; i++) {
        total += strlen(opt->script_argv[i]) + 1;
    }
    if (total > MAX_PAYLOAD) {
        fprintf(stderr, "pyclient: request payload exceeds limit\n");
        return -1;
    }
    uint8_t *buf = malloc(total);
    if (!buf) {
        fprintf(stderr, "pyclient: out of memory\n");
        return -1;
    }
    uint32_t tms = (opt->timeout_sec > 0.0)
        ? (uint32_t)(opt->timeout_sec * 1000.0)
        : 0U;
    buf[0] = PROTO_VERSION;
    buf[1] = (uint8_t)((tms >> 24) & 0xffU);
    buf[2] = (uint8_t)((tms >> 16) & 0xffU);
    buf[3] = (uint8_t)((tms >> 8) & 0xffU);
    buf[4] = (uint8_t)(tms & 0xffU);
    buf[5] = opt->file_path ? (uint8_t)'F' : (uint8_t)'E';

    size_t off = 6;
    size_t n = strlen(cwd) + 1;
    memcpy(buf + off, cwd, n);
    off += n;
    n = strlen(src) + 1;
    memcpy(buf + off, src, n);
    off += n;
    for (int i = 0; i < opt->script_argc; i++) {
        n = strlen(opt->script_argv[i]) + 1;
        memcpy(buf + off, opt->script_argv[i], n);
        off += n;
    }
    int rc = send_frame(fd, (uint8_t)'R', buf, (uint32_t)total);
    free(buf);
    return rc;
}

static int read_exact_timed(
    int fd, uint8_t *buf, size_t len, int64_t hard_deadline, int *abort_sent
) {
    size_t got = 0;
    while (got < len) {
        if (g_interrupted && !(*abort_sent)) {
            send_frame(fd, (uint8_t)'A', NULL, 0);
            *abort_sent = 1;
            int64_t abort_limit = now_ms() + ABORT_WAIT_MS;
            if (hard_deadline == 0 || abort_limit < hard_deadline) {
                hard_deadline = abort_limit;
            }
        }
        int poll_ms = -1;
        if (hard_deadline > 0) {
            int64_t rem = hard_deadline - now_ms();
            if (rem <= 0) {
                return -2;
            }
            poll_ms = rem > INT_MAX ? INT_MAX : (int)rem;
        }
        struct pollfd pfd = { .fd = fd, .events = POLLIN, .revents = 0 };
        int pr = poll(&pfd, 1, poll_ms);
        if (pr < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (pr == 0) {
            return -2;
        }
        ssize_t n = read(fd, buf + got, len - got);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        got += (size_t)n;
    }
    return 0;
}

static int receive_response(int fd, double timeout_sec) {
    int64_t hard_deadline = 0;
    if (timeout_sec > 0.0) {
        hard_deadline =
            now_ms() + (int64_t)(timeout_sec * 1000.0) + HARD_GRACE_MS;
    }
    int abort_sent = 0;
    for (;;) {
        uint8_t hdr[5];
        int r = read_exact_timed(fd, hdr, sizeof(hdr), hard_deadline, &abort_sent);
        if (r == -2) {
            if (g_interrupted) {
                return EXIT_ABORT;
            }
            fprintf(stderr, "pyclient: request timed out\n");
            return EXIT_TIMEOUT;
        }
        if (r != 0) {
            if (g_interrupted) {
                return EXIT_ABORT;
            }
            fprintf(stderr, "pyclient: connection closed unexpectedly\n");
            return EXIT_TRANSPORT;
        }
        uint8_t ftype = hdr[0];
        uint32_t flen = ((uint32_t)hdr[1] << 24) | ((uint32_t)hdr[2] << 16)
            | ((uint32_t)hdr[3] << 8) | (uint32_t)hdr[4];
        if (flen > MAX_PAYLOAD) {
            fprintf(stderr, "pyclient: oversized response frame\n");
            return EXIT_TRANSPORT;
        }
        uint8_t *payload = flen > 0 ? malloc(flen) : NULL;
        if (flen > 0 && !payload) {
            fprintf(stderr, "pyclient: out of memory\n");
            return EXIT_TRANSPORT;
        }
        if (flen > 0) {
            int pr = read_exact_timed(
                fd, payload, flen, hard_deadline, &abort_sent
            );
            if (pr != 0) {
                free(payload);
                return g_interrupted
                    ? EXIT_ABORT
                    : (pr == -2 ? EXIT_TIMEOUT : EXIT_TRANSPORT);
            }
        }
        if (ftype == 'O') {
            if (flen > 0) {
                write_all(STDOUT_FILENO, payload, flen);
            }
            free(payload);
            continue;
        }
        if (ftype == 'E') {
            if (flen > 0) {
                write_all(STDERR_FILENO, payload, flen);
            }
            free(payload);
            continue;
        }
        if (ftype == 'X') {
            int code = (flen >= 1) ? (int)payload[0] : EXIT_TRANSPORT;
            free(payload);
            return g_interrupted ? EXIT_ABORT : code;
        }
        free(payload);
        fprintf(stderr, "pyclient: unknown frame type 0x%02x\n", ftype);
        return EXIT_TRANSPORT;
    }
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_sigint;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);

    Options opt;
    if (parse_args(argc, argv, &opt) != 0) {
        return EXIT_TRANSPORT;
    }

    char default_sock[PATH_MAX];
    const char *sock_path = opt.socket_path
        ? opt.socket_path
        : resolve_default_socket(default_sock, sizeof(default_sock));

    char cwd_buf[PATH_MAX];
    const char *cwd = opt.cwd;
    if (!cwd) {
        if (!getcwd(cwd_buf, sizeof(cwd_buf))) {
            fprintf(stderr, "pyclient: getcwd() failed: %s\n", strerror(errno));
            return EXIT_TRANSPORT;
        }
        cwd = cwd_buf;
    }

    int fd = connect_unix_socket(sock_path, opt.connect_timeout_sec);
    if (fd < 0) {
        return g_interrupted ? EXIT_ABORT : EXIT_TRANSPORT;
    }

    int rc;
    if (opt.ping) {
        rc = send_frame(fd, (uint8_t)'P', NULL, 0);
    } else {
        rc = send_exec_request(fd, &opt, cwd);
    }
    if (rc != 0) {
        fprintf(stderr, "pyclient: failed to send request\n");
        close(fd);
        return g_interrupted ? EXIT_ABORT : EXIT_TRANSPORT;
    }

    int exit_code = receive_response(fd, opt.ping ? opt.connect_timeout_sec : opt.timeout_sec);
    close(fd);
    return exit_code;
}
