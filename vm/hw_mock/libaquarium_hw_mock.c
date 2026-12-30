/*
 * SPDX-License-Identifier: MIT
 * Copyright (c) 2026 Uwe Martin
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

/*
 * Stage 2 Virtual Raspberry Pi 4B Hardware Interposer (LD_PRELOAD).
 *
 * Allows the unmodified production ARM64 `aquarium_control` binary (running
 * with `use_simulator = false`) to talk to controllable virtual hardware
 * managed by `aquarium_hw_mockd.py`:
 *
 *   1. /dev/gpiomem  -> redirected to /run/aquarium-hw-mock/gpiomem.bin
 *                       (4 KiB MAP_SHARED BCM2711 register page where
 *                       aquarium_hw_mockd updates GPLEV0 bit 20).
 *   2. /dev/i2c-1    -> virtual Atlas Scientific OEM I2C bus backed by
 *                       /run/aquarium-hw-mock/i2c_state.bin (pH 0x63,
 *                       EC 0x64, RTD Temp 0x66).
 *   3. PTY DTR ioctl -> allows serialport::write_data_terminal_ready(false)
 *                       (TIOCMBIC/TIOCMBIS/TIOCMGET/TIOCMSET) to succeed
 *                       on the virtual Controllino PTY (/dev/ttyACM0).
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <termios.h>
#include <unistd.h>

#define MOCK_GPIOMEM_PATH   "/run/aquarium-hw-mock/gpiomem.bin"
#define MOCK_I2C_STATE_PATH "/run/aquarium-hw-mock/i2c_state.bin"
#define MOCK_I2C_MAGIC      0x41514932u /* "AQI2" */

/* Linux i2c-dev ioctl numbers (matches rppal::i2c::ioctl) */
#define MOCK_I2C_RETRIES     0x0701UL
#define MOCK_I2C_TIMEOUT     0x0702UL
#define MOCK_I2C_SLAVE_FORCE 0x0703UL
#define MOCK_I2C_TENBIT      0x0704UL
#define MOCK_I2C_FUNCS       0x0705UL
#define MOCK_I2C_SLAVE       0x0706UL
#define MOCK_I2C_PEC         0x0708UL

#define MOCK_I2C_FUNC_I2C    0x00000001UL

/* Atlas Scientific OEM constants (matches atlas_scientific_oem.rs) */
#define ADDR_PH              99   /* 0x63 */
#define ADDR_CONDUCTIVITY    100  /* 0x64 */
#define ADDR_TEMPERATURE     102  /* 0x66 */

#define REG_DEVICE_TYPE      0x00
#define REG_WAKEUP           0x06
#define REG_DATA_TEMP        0x0E
#define REG_DATA_PH          0x16
#define REG_DATA_EC          0x18

#define DEVTYPE_PH           0x01
#define DEVTYPE_EC           0x04
#define DEVTYPE_TEMP         0x05

#define FAULT_BIT_PH         (1u << 0)
#define FAULT_BIT_EC         (1u << 1)
#define FAULT_BIT_TEMP       (1u << 2)

#define MAX_MOCK_FDS         32

/* Shared binary layout written atomically by aquarium_hw_mockd.py (little-endian) */
struct __attribute__((packed)) HwI2cState {
    uint32_t magic;
    uint32_t version;
    int32_t  temp_milli_c;   /* °C * 1000 (signed 32-bit) */
    uint32_t ph_milli;       /* pH * 1000 (unsigned 32-bit) */
    uint32_t ec_centi;       /* uS/cm * 100 (unsigned 32-bit) */
    uint32_t fault_mask;     /* bit 0=pH, bit 1=EC, bit 2=Temp */
    uint32_t reserved[10];
};

struct I2cFdSlot {
    int in_use;
    int fd;
    uint16_t slave_addr;
    uint8_t last_reg;
};

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static struct I2cFdSlot g_i2c_fds[MAX_MOCK_FDS];
static volatile struct HwI2cState *g_i2c_state = NULL;

static int (*real_open)(const char *, int, ...) = NULL;
static int (*real_open64)(const char *, int, ...) = NULL;
static int (*real_openat)(int, const char *, int, ...) = NULL;
static int (*real_openat64)(int, const char *, int, ...) = NULL;
static int (*real_ioctl)(int, unsigned long, ...) = NULL;
static ssize_t (*real_read)(int, void *, size_t) = NULL;
static ssize_t (*real_write)(int, const void *, size_t) = NULL;
static int (*real_close)(int) = NULL;

static void resolve_syms(void) {
    if (!real_open)     real_open     = dlsym(RTLD_NEXT, "open");
    if (!real_open64)   real_open64   = dlsym(RTLD_NEXT, "open64");
    if (!real_openat)   real_openat   = dlsym(RTLD_NEXT, "openat");
    if (!real_openat64) real_openat64 = dlsym(RTLD_NEXT, "openat64");
    if (!real_ioctl)    real_ioctl    = dlsym(RTLD_NEXT, "ioctl");
    if (!real_read)     real_read     = dlsym(RTLD_NEXT, "read");
    if (!real_write)    real_write    = dlsym(RTLD_NEXT, "write");
    if (!real_close)    real_close    = dlsym(RTLD_NEXT, "close");
}

static void ensure_i2c_state_mapped_locked(void) {
    if (g_i2c_state != NULL) {
        return;
    }
    int sfd = real_open(MOCK_I2C_STATE_PATH, O_RDONLY);
    if (sfd < 0) {
        return;
    }
    void *p = mmap(NULL, sizeof(struct HwI2cState), PROT_READ, MAP_SHARED, sfd, 0);
    real_close(sfd);
    if (p != MAP_FAILED) {
        g_i2c_state = (volatile struct HwI2cState *)p;
    }
}

static struct I2cFdSlot *find_i2c_slot_locked(int fd) {
    for (int i = 0; i < MAX_MOCK_FDS; i++) {
        if (g_i2c_fds[i].in_use && g_i2c_fds[i].fd == fd) {
            return &g_i2c_fds[i];
        }
    }
    return NULL;
}

static int register_i2c_fd(int fd) {
    pthread_mutex_lock(&g_lock);
    ensure_i2c_state_mapped_locked();
    for (int i = 0; i < MAX_MOCK_FDS; i++) {
        if (!g_i2c_fds[i].in_use) {
            g_i2c_fds[i].in_use = 1;
            g_i2c_fds[i].fd = fd;
            g_i2c_fds[i].slave_addr = 0;
            g_i2c_fds[i].last_reg = 0;
            pthread_mutex_unlock(&g_lock);
            return 0;
        }
    }
    pthread_mutex_unlock(&g_lock);
    return -1;
}

static int is_mock_i2c_path(const char *path) {
    return path != NULL && (strcmp(path, "/dev/i2c-1") == 0 || strcmp(path, "/dev/i2c-3") == 0);
}

static int is_mock_gpiomem_path(const char *path) {
    return path != NULL && (strcmp(path, "/dev/gpiomem") == 0 || strcmp(path, "/dev/gpiomem0") == 0);
}

static int open_mock_i2c(void) {
    int fd = real_open("/dev/null", O_RDWR | O_CLOEXEC);
    if (fd >= 0) {
        if (register_i2c_fd(fd) != 0) {
            real_close(fd);
            errno = EMFILE;
            return -1;
        }
    }
    return fd;
}

static int open_mock_gpiomem(int flags) {
    /* Strip O_SYNC so tmpfs MAP_SHARED mmap works cleanly */
    int clean_flags = (flags & ~O_SYNC) | O_RDWR;
    return real_open(MOCK_GPIOMEM_PATH, clean_flags);
}

int open(const char *pathname, int flags, ...) {
    resolve_syms();
    mode_t mode = 0;
    int has_mode = (flags & (O_CREAT | O_TMPFILE)) != 0;
    if (has_mode) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }

    if (is_mock_i2c_path(pathname)) {
        return open_mock_i2c();
    }
    if (is_mock_gpiomem_path(pathname)) {
        return open_mock_gpiomem(flags);
    }

    if (has_mode) {
        return real_open(pathname, flags, mode);
    }
    return real_open(pathname, flags);
}

int open64(const char *pathname, int flags, ...) {
    resolve_syms();
    mode_t mode = 0;
    int has_mode = (flags & (O_CREAT | O_TMPFILE)) != 0;
    if (has_mode) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }

    if (is_mock_i2c_path(pathname)) {
        return open_mock_i2c();
    }
    if (is_mock_gpiomem_path(pathname)) {
        return open_mock_gpiomem(flags);
    }

    if (has_mode) {
        return real_open64(pathname, flags, mode);
    }
    return real_open64(pathname, flags);
}

int openat(int dirfd, const char *pathname, int flags, ...) {
    resolve_syms();
    mode_t mode = 0;
    int has_mode = (flags & (O_CREAT | O_TMPFILE)) != 0;
    if (has_mode) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }

    if (is_mock_i2c_path(pathname)) {
        return open_mock_i2c();
    }
    if (is_mock_gpiomem_path(pathname)) {
        return open_mock_gpiomem(flags);
    }

    if (has_mode) {
        return real_openat(dirfd, pathname, flags, mode);
    }
    return real_openat(dirfd, pathname, flags);
}

int openat64(int dirfd, const char *pathname, int flags, ...) {
    resolve_syms();
    mode_t mode = 0;
    int has_mode = (flags & (O_CREAT | O_TMPFILE)) != 0;
    if (has_mode) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }

    if (is_mock_i2c_path(pathname)) {
        return open_mock_i2c();
    }
    if (is_mock_gpiomem_path(pathname)) {
        return open_mock_gpiomem(flags);
    }

    if (has_mode) {
        return real_openat64(dirfd, pathname, flags, mode);
    }
    return real_openat64(dirfd, pathname, flags);
}

int ioctl(int fd, unsigned long request, ...) {
    resolve_syms();
    va_list ap;
    va_start(ap, request);
    void *arg = va_arg(ap, void *);
    va_end(ap);

    pthread_mutex_lock(&g_lock);
    struct I2cFdSlot *slot = find_i2c_slot_locked(fd);
    if (slot != NULL) {
        switch (request) {
            case MOCK_I2C_FUNCS:
                if (arg != NULL) {
                    *(unsigned long *)arg = MOCK_I2C_FUNC_I2C;
                }
                pthread_mutex_unlock(&g_lock);
                return 0;
            case MOCK_I2C_SLAVE:
            case MOCK_I2C_SLAVE_FORCE:
                slot->slave_addr = (uint16_t)(uintptr_t)arg;
                pthread_mutex_unlock(&g_lock);
                return 0;
            case MOCK_I2C_TIMEOUT:
            case MOCK_I2C_RETRIES:
            case MOCK_I2C_TENBIT:
            case MOCK_I2C_PEC:
                pthread_mutex_unlock(&g_lock);
                return 0;
            default:
                pthread_mutex_unlock(&g_lock);
                errno = ENOTTY;
                return -1;
        }
    }
    pthread_mutex_unlock(&g_lock);

    int rc = real_ioctl(fd, request, arg);
    if (rc < 0 && (errno == ENOTTY || errno == EINVAL)) {
        /* Allow DTR/RTS modem control ioctls to succeed on Controllino PTY */
        if ((request == TIOCMGET || request == TIOCMSET ||
             request == TIOCMBIC || request == TIOCMBIS) && isatty(fd)) {
            if (request == TIOCMGET && arg != NULL) {
                *(int *)arg = 0;
            }
            errno = 0;
            return 0;
        }
    }
    return rc;
}

ssize_t write(int fd, const void *buf, size_t count) {
    resolve_syms();

    pthread_mutex_lock(&g_lock);
    struct I2cFdSlot *slot = find_i2c_slot_locked(fd);
    if (slot != NULL) {
        if (count >= 1 && buf != NULL) {
            const uint8_t *bytes = (const uint8_t *)buf;
            slot->last_reg = bytes[0];
        }
        pthread_mutex_unlock(&g_lock);
        return (ssize_t)count;
    }
    pthread_mutex_unlock(&g_lock);

    return real_write(fd, buf, count);
}

static void put_be32(uint8_t *dst, uint32_t v) {
    dst[0] = (uint8_t)((v >> 24) & 0xFFu);
    dst[1] = (uint8_t)((v >> 16) & 0xFFu);
    dst[2] = (uint8_t)((v >> 8) & 0xFFu);
    dst[3] = (uint8_t)(v & 0xFFu);
}

ssize_t read(int fd, void *buf, size_t count) {
    resolve_syms();

    pthread_mutex_lock(&g_lock);
    struct I2cFdSlot *slot = find_i2c_slot_locked(fd);
    if (slot != NULL) {
        uint16_t addr = slot->slave_addr;
        uint8_t reg = slot->last_reg;
        ensure_i2c_state_mapped_locked();

        int32_t temp_milli_c = 25000;
        uint32_t ph_milli = 8150;
        uint32_t ec_centi = 5300000;
        uint32_t fault_mask = 0;

        if (g_i2c_state != NULL && g_i2c_state->magic == MOCK_I2C_MAGIC) {
            temp_milli_c = g_i2c_state->temp_milli_c;
            ph_milli = g_i2c_state->ph_milli;
            ec_centi = g_i2c_state->ec_centi;
            fault_mask = g_i2c_state->fault_mask;
        }
        pthread_mutex_unlock(&g_lock);

        if ((addr == ADDR_PH && (fault_mask & FAULT_BIT_PH)) ||
            (addr == ADDR_CONDUCTIVITY && (fault_mask & FAULT_BIT_EC)) ||
            (addr == ADDR_TEMPERATURE && (fault_mask & FAULT_BIT_TEMP))) {
            errno = EIO;
            return -1;
        }

        uint8_t *out = (uint8_t *)buf;
        memset(out, 0, count);

        if (reg == REG_DEVICE_TYPE && count >= 2) {
            if (addr == ADDR_PH) {
                out[0] = DEVTYPE_PH;
                out[1] = 0x01;
            } else if (addr == ADDR_CONDUCTIVITY) {
                out[0] = DEVTYPE_EC;
                out[1] = 0x01;
            } else if (addr == ADDR_TEMPERATURE) {
                out[0] = DEVTYPE_TEMP;
                out[1] = 0x01;
            } else {
                errno = ENXIO;
                return -1;
            }
            return (ssize_t)count;
        }

        if (addr == ADDR_TEMPERATURE && reg == REG_DATA_TEMP && count >= 4) {
            put_be32(out, (uint32_t)temp_milli_c);
            return (ssize_t)count;
        }
        if (addr == ADDR_PH && reg == REG_DATA_PH && count >= 4) {
            put_be32(out, ph_milli);
            return (ssize_t)count;
        }
        if (addr == ADDR_CONDUCTIVITY && reg == REG_DATA_EC && count >= 4) {
            put_be32(out, ec_centi);
            return (ssize_t)count;
        }

        return (ssize_t)count;
    }
    pthread_mutex_unlock(&g_lock);

    return real_read(fd, buf, count);
}

int close(int fd) {
    resolve_syms();

    pthread_mutex_lock(&g_lock);
    struct I2cFdSlot *slot = find_i2c_slot_locked(fd);
    if (slot != NULL) {
        slot->in_use = 0;
        slot->fd = -1;
    }
    pthread_mutex_unlock(&g_lock);

    return real_close(fd);
}
