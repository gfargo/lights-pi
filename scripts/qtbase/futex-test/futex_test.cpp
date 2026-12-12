// Does a timed Qt wait sleep for its timeout? (QTBUG-110429, lights-pi #419)
//
// On trixie armhf, stock Qt 5.15 passes a 64-bit struct timespec to the
// 32-bit futex syscall. The kernel reads it as {low word of tv_sec, high word
// of tv_sec}, so the timeout is cut to whole seconds: a 40 ms
// QSemaphore::tryAcquire or QMutex::tryLock returns false at once, a 1500 ms
// one after 1 s. A caller that loops on a timed wait, as QLC+'s universe
// threads did, then spins a CPU core. With scripts/qtbase/patches/
// qfutex-time64.diff Qt calls futex_time64 and every wait lasts its timeout.
//
// Checks, and exits 1 if any fails:
//   - single timed waits of 40, 500 and 1500 ms last at least that long;
//   - a woken wait returns true, early;
//   - QMutex::tryLock(40 ms) on a held mutex lasts at least 40 ms.
// Measures the QLC+ universe-thread loop (tryAcquire(1, timeout) again and
// again for a fixed time): CPU use and futex calls a second. futex counts come
// from wrapping libc's syscall(), which Qt uses for futexes, because strace
// can't attach under QEMU. On real hardware, compare with
//   strace -f -c -e trace=futex,futex_time64 ./futex_test
//
//   g++ -O2 -fPIC -rdynamic futex_test.cpp -o futex_test \
//       $(pkg-config --cflags --libs Qt5Core) -ldl -lpthread
//   ./futex_test [loop_ms=2000] [loop_timeout_ms=40]
#include <QtCore/QElapsedTimer>
#include <QtCore/QMutex>
#include <QtCore/QSemaphore>
#include <QtCore/QThread>
#include <QtCore/QtGlobal>

#include <atomic>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <dlfcn.h>
#include <sys/resource.h>
#include <sys/syscall.h>

static std::atomic<long> g_futex{0};
static std::atomic<long> g_futex64{0};

// Interposes libc's syscall() for libQt5Core (needs -rdynamic). Forwards
// every call unchanged.
extern "C" long syscall(long number, ...)
{
    va_list ap;
    va_start(ap, number);
    long a[6];
    for (long &x : a)
        x = va_arg(ap, long);
    va_end(ap);
    if (number == SYS_futex)
        ++g_futex;
#ifdef SYS_futex_time64
    else if (number == SYS_futex_time64)
        ++g_futex64;
#endif
    using Fn = long (*)(long, ...);
    static Fn real = reinterpret_cast<Fn>(dlsym(RTLD_NEXT, "syscall"));
    return real(number, a[0], a[1], a[2], a[3], a[4], a[5]);
}

static double cpuMs()
{
    rusage r{};
    getrusage(RUSAGE_SELF, &r);
    return (r.ru_utime.tv_sec + r.ru_stime.tv_sec) * 1000.0
        + (r.ru_utime.tv_usec + r.ru_stime.tv_usec) / 1000.0;
}

struct Sample {
    qint64 wallMs;
    double cpuMs;
    long futex, futex64;
};

template <typename F> static Sample measure(F &&f)
{
    const long f0 = g_futex, f64 = g_futex64;
    const double c0 = cpuMs();
    QElapsedTimer t;
    t.start();
    f();
    return { t.elapsed(), cpuMs() - c0, g_futex - f0, g_futex64 - f64 };
}

static void report(const char *name, const Sample &s)
{
    const double secs = s.wallMs / 1000.0;
    std::printf("%-38s wall %6lld ms  cpu %6.0f ms (%5.1f%%)  futex %8ld (%7.0f/s)  futex_time64 %5ld\n",
                name, static_cast<long long>(s.wallMs), s.cpuMs,
                s.wallMs ? 100.0 * s.cpuMs / s.wallMs : 0.0,
                s.futex, secs > 0 ? s.futex / secs : 0.0, s.futex64);
}

int main(int argc, char **argv)
{
    const int loopMs = argc > 1 ? std::atoi(argv[1]) : 2000;
    const int loopTimeoutMs = argc > 2 ? std::atoi(argv[2]) : 40;
    int failures = 0;
    auto check = [&](bool ok, const char *what, qint64 wallMs) {
        if (!ok) {
            std::printf("  FAIL: %s (%lld ms)\n", what, static_cast<long long>(wallMs));
            ++failures;
        }
    };

    std::printf("Qt %s, sizeof(time_t)=%zu, sizeof(long)=%zu\n",
                qVersion(), sizeof(time_t), sizeof(long));

    // 1. Single timed waits that time out: each must last its timeout.
    for (int ms : { 40, 500, 1500 }) {
        QSemaphore sem(0);
        bool got = true;
        Sample s = measure([&] { got = sem.tryAcquire(1, ms); });
        char name[64];
        std::snprintf(name, sizeof name, "QSemaphore::tryAcquire(1, %d)", ms);
        report(name, s);
        check(!got, "acquired a semaphore nobody released", s.wallMs);
        check(s.wallMs >= ms - 2, "returned before its timeout", s.wallMs);
    }

    // 2. A timed wait that is woken: must return true, early.
    {
        QSemaphore sem(0);
        bool woken = false;
        QThread *waker = QThread::create([&] { QThread::msleep(300); sem.release(1); });
        Sample s = measure([&] {
            waker->start();
            woken = sem.tryAcquire(1, 2000);
        });
        waker->wait();
        delete waker;
        report("tryAcquire(1, 2000), woken @300", s);
        check(woken && s.wallMs >= 250 && s.wallMs < 1500, "not woken by release", s.wallMs);
    }

    // 3. QMutex::tryLock with a timeout on a mutex another thread holds.
    {
        QMutex mutex;
        mutex.lock();
        bool locked = true;
        qint64 waited = 0;
        QThread *contender = QThread::create([&] {
            QElapsedTimer t;
            t.start();
            locked = mutex.tryLock(40);
            waited = t.elapsed();
            if (locked)
                mutex.unlock();
        });
        Sample s = measure([&] {
            contender->start();
            contender->wait();
        });
        delete contender;
        mutex.unlock();
        report("QMutex::tryLock(40), held", s);
        check(!locked, "locked a mutex another thread holds", waited);
        check(waited >= 38, "returned before its timeout", waited);
    }

    // 4. The QLC+ universe-thread loop: what an idle universe costs.
    {
        QSemaphore sem(0);
        long calls = 0;
        Sample s = measure([&] {
            QElapsedTimer t;
            t.start();
            while (t.elapsed() < loopMs) {
                sem.tryAcquire(1, loopTimeoutMs);
                ++calls;
            }
        });
        char name[64];
        std::snprintf(name, sizeof name, "loop tryAcquire(1, %d) %d ms", loopTimeoutMs, loopMs);
        report(name, s);
        std::printf("  %ld waits (%.0f/s; %d/s expected if each sleeps)\n", calls,
                    calls * 1000.0 / s.wallMs, loopTimeoutMs ? 1000 / loopTimeoutMs : 0);
    }

    std::printf("%s\n", failures ? "RESULT: FAIL (timed waits return early: QTBUG-110429)"
                                  : "RESULT: ok");
    return failures ? 1 : 0;
}
