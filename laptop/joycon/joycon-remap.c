#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <signal.h>
#include <sys/ioctl.h>
#include <sys/select.h>
#include <linux/input.h>
#include <linux/uinput.h>

#define MAX_FF 64

static const char *inpath;
static int in_fd = -1, ui_fd = -1;

static struct ff_effect ff_eff[MAX_FF];
static char ff_used[MAX_FF];
static int  ff_map[MAX_FF];

static const int out_keys[] = {
    BTN_SOUTH, BTN_EAST, BTN_C, BTN_NORTH,
    BTN_TL, BTN_TR, BTN_TL2, BTN_TR2,
    BTN_SELECT, BTN_START, BTN_THUMBL, BTN_THUMBR,
    BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT,
    BTN_TRIGGER_HAPPY1, BTN_TRIGGER_HAPPY2,
    BTN_TRIGGER_HAPPY3, BTN_TRIGGER_HAPPY4,
    BTN_TRIGGER_HAPPY5, BTN_TRIGGER_HAPPY6,
};
static const int out_abs[] = { ABS_X, ABS_Y, ABS_RX, ABS_RY };

static int remap_key(int code) {
    switch (code) {
        case BTN_WEST: return BTN_C;
        case BTN_Z:    return BTN_TRIGGER_HAPPY5;
        case BTN_MODE: return BTN_TRIGGER_HAPPY6;
        default:       return code;
    }
}

static void cleanup(int sig) {
    (void)sig;
    if (in_fd >= 0) ioctl(in_fd, EVIOCGRAB, 0);
    if (ui_fd >= 0) { ioctl(ui_fd, UI_DEV_DESTROY); close(ui_fd); }
    _exit(0);
}

static void ff_copy(int v) {
    struct ff_effect eff = ff_eff[v];
    eff.id = ff_map[v];
    ff_map[v] = ioctl(in_fd, EVIOCSFF, &eff) < 0 ? -1 : eff.id;
}

static int connect_input(void) {
    int fd = open(inpath, O_RDWR);
    if (fd < 0) return 0;
    if (ioctl(fd, EVIOCGRAB, 1) < 0) { close(fd); return 0; }
    in_fd = fd;
    for (int v = 0; v < MAX_FF; v++)
        if (ff_used[v]) ff_copy(v);
    return 1;
}

static void drop_input(void) {
    close(in_fd);
    in_fd = -1;
    for (int v = 0; v < MAX_FF; v++) ff_map[v] = -1;
}

int main(int argc, char **argv) {
    inpath = argc > 1 ? argv[1] : "/dev/input/joycon-combined";
    for (int v = 0; v < MAX_FF; v++) ff_map[v] = -1;

    ui_fd = open("/dev/uinput", O_RDWR);
    if (ui_fd < 0) { perror("open /dev/uinput"); return 1; }

    ioctl(ui_fd, UI_SET_EVBIT, EV_KEY);
    for (size_t i = 0; i < sizeof(out_keys)/sizeof(*out_keys); i++)
        ioctl(ui_fd, UI_SET_KEYBIT, out_keys[i]);
    ioctl(ui_fd, UI_SET_EVBIT, EV_ABS);
    for (size_t i = 0; i < sizeof(out_abs)/sizeof(*out_abs); i++)
        ioctl(ui_fd, UI_SET_ABSBIT, out_abs[i]);
    ioctl(ui_fd, UI_SET_EVBIT, EV_FF);
    ioctl(ui_fd, UI_SET_FFBIT, FF_RUMBLE);
    ioctl(ui_fd, UI_SET_FFBIT, FF_PERIODIC);
    ioctl(ui_fd, UI_SET_FFBIT, FF_SINE);
    ioctl(ui_fd, UI_SET_FFBIT, FF_SQUARE);
    ioctl(ui_fd, UI_SET_FFBIT, FF_TRIANGLE);
    ioctl(ui_fd, UI_SET_FFBIT, FF_GAIN);

    for (size_t i = 0; i < sizeof(out_abs)/sizeof(*out_abs); i++) {
        struct uinput_abs_setup a; memset(&a, 0, sizeof(a));
        a.code = out_abs[i];
        a.absinfo.minimum = -32767;
        a.absinfo.maximum = 32767;
        a.absinfo.fuzz = 250;
        a.absinfo.flat = 500;
        ioctl(ui_fd, UI_ABS_SETUP, &a);
    }

    struct uinput_setup setup; memset(&setup, 0, sizeof(setup));
    setup.id.bustype = BUS_VIRTUAL;
    setup.id.vendor  = 0x057e;
    setup.id.product = 0x2008;
    setup.id.version = 0;
    setup.ff_effects_max = MAX_FF;
    strncpy(setup.name, "Joy-Cons Luna Virtual", sizeof(setup.name) - 1);
    if (ioctl(ui_fd, UI_DEV_SETUP, &setup) < 0) { perror("UI_DEV_SETUP"); return 1; }
    if (ioctl(ui_fd, UI_DEV_CREATE) < 0)        { perror("UI_DEV_CREATE"); return 1; }

    signal(SIGINT, cleanup);
    signal(SIGTERM, cleanup);

    struct input_event ev;
    fprintf(stderr, "waiting for %s\n", inpath);

    for (;;) {
        if (in_fd < 0 && connect_input())
            fprintf(stderr, "grabbed %s\n", inpath);

        fd_set fds; FD_ZERO(&fds); FD_SET(ui_fd, &fds);
        if (in_fd >= 0) FD_SET(in_fd, &fds);
        int maxfd = (in_fd > ui_fd ? in_fd : ui_fd) + 1;
        struct timeval retry = { .tv_sec = 0, .tv_usec = 500000 };
        if (select(maxfd, &fds, NULL, NULL, in_fd < 0 ? &retry : NULL) < 0) {
            if (errno == EINTR) continue;
            perror("select"); break;
        }

        if (in_fd >= 0 && FD_ISSET(in_fd, &fds)) {
            ssize_t n = read(in_fd, &ev, sizeof(ev));
            if (n != (ssize_t)sizeof(ev)) {
                fprintf(stderr, "%s went away; waiting for it to come back\n", inpath);
                drop_input();
            } else {
                if (ev.type == EV_KEY) ev.code = remap_key(ev.code);
                if (ev.type == EV_KEY || ev.type == EV_ABS || ev.type == EV_SYN)
                    if (write(ui_fd, &ev, sizeof(ev)) < 0) { }
            }
        }

        if (FD_ISSET(ui_fd, &fds)) {
            ssize_t n = read(ui_fd, &ev, sizeof(ev));
            if (n != (ssize_t)sizeof(ev)) continue;

            if (ev.type == EV_UINPUT && ev.code == UI_FF_UPLOAD) {
                struct uinput_ff_upload up; memset(&up, 0, sizeof(up));
                up.request_id = ev.value;
                ioctl(ui_fd, UI_BEGIN_FF_UPLOAD, &up);
                int v = up.effect.id;
                ff_eff[v] = up.effect;
                ff_used[v] = 1;
                if (in_fd >= 0) ff_copy(v);
                up.retval = 0;
                ioctl(ui_fd, UI_END_FF_UPLOAD, &up);
            } else if (ev.type == EV_UINPUT && ev.code == UI_FF_ERASE) {
                struct uinput_ff_erase er; memset(&er, 0, sizeof(er));
                er.request_id = ev.value;
                ioctl(ui_fd, UI_BEGIN_FF_ERASE, &er);
                int v = er.effect_id;
                if (in_fd >= 0 && ff_map[v] >= 0) ioctl(in_fd, EVIOCRMFF, ff_map[v]);
                ff_used[v] = 0;
                ff_map[v] = -1;
                er.retval = 0;
                ioctl(ui_fd, UI_END_FF_ERASE, &er);
            } else if (ev.type == EV_FF && in_fd >= 0) {
                int target = ev.code < MAX_FF ? ff_map[ev.code] : ev.code;
                if (target >= 0) {
                    struct input_event play = ev;
                    play.code = target;
                    if (write(in_fd, &play, sizeof(play)) < 0) { }
                }
            }
        }
    }

    cleanup(0);
    return 0;
}
