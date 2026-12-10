/* Live-test target for cross-architecture debugging (32-bit ARM and AArch64).
 *
 * Freestanding -- no libc, raw Linux syscalls -- so it builds with nothing
 * more than clang and the target's binutils, then runs under qemu-user with
 * its gdbstub (`qemu-arm -g PORT`), which plays a remote board.
 */

volatile int counter = 0;
volatile int limit = 5;
int big_value = 0x12345678;

static long sys_call0(long number) {
#if defined(__aarch64__)
    register long x8 __asm__("x8") = number;
    register long x0 __asm__("x0");
    __asm__ volatile("svc #0" : "=r"(x0) : "r"(x8) : "memory");
    return x0;
#else
    register long r7 __asm__("r7") = number;
    register long r0 __asm__("r0");
    __asm__ volatile("svc #0" : "=r"(r0) : "r"(r7) : "memory");
    return r0;
#endif
}

static void sys_exit(long code) {
#if defined(__aarch64__)
    register long x0 __asm__("x0") = code;
    register long x8 __asm__("x8") = 93;
    __asm__ volatile("svc #0" : : "r"(x0), "r"(x8));
#else
    register long r0 __asm__("r0") = code;
    register long r7 __asm__("r7") = 1;
    __asm__ volatile("svc #0" : : "r"(r0), "r"(r7));
#endif
    for (;;) {
    }
}

static int add(int a, int b) {
    int sum = a + b;
    return sum;
}

/* Runs until interrupted. The getpid call gives qemu a point to notice gdb. */
static void spin(void) {
    for (;;) {
        counter++;
#if defined(__aarch64__)
        sys_call0(172);
#else
        sys_call0(20);
#endif
    }
}

int main(void) {
    int total = 0;
    for (int i = 0; i < limit; i++) {
        total = add(total, i); /* LOOP_LINE */
    }
    if (total == 10) {
        spin();
    }
    return total;
}

void _start(void) {
    sys_exit(main());
}
