/* eve_audio.c - the whole native audio library: miniaudio plus ring buffers.
 *
 * Every public symbol is the frozen ABI in docs/CONTRACT.md. The device callback never blocks; it
 * only moves frames between miniaudio and a per-stream ring buffer, which is what lets
 * ea_read()/ea_write() block like a file handle while ea_flush() drops queued playback without
 * touching the backend.
 */
#ifndef EA_BUILD_DLL
    #define EA_BUILD_DLL
#endif
#include "eve_audio.h"

#ifndef MINIAUDIO_IMPLEMENTATION
    #define MINIAUDIO_IMPLEMENTATION
#endif
#include "vendor/miniaudio.h"

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
    /* miniaudio loads the audio COM APIs dynamically, but linking these keeps things working if it
       ever calls them directly, and costs nothing when it does not. */
    #pragma comment(lib, "ole32")
    #pragma comment(lib, "runtimeobject")
    #pragma comment(lib, "uuid")
    #pragma comment(lib, "oleaut32")
    #include <windows.h>
#else
    #include <pthread.h>
    #include <time.h>
    #include <unistd.h>
#endif

#define EA_MAX_STREAMS     32
#define EA_ERR_CAP         1024
#define EA_ID_HEX_CAP      (2 * sizeof(ma_device_id) + 2)
#define EA_GATE_TIMEOUT_MS 25
/* A device that stops delivering without saying so must not hang the caller forever. */
#define EA_STALL_MS 10000

#define EA_CV_NOT_EMPTY 0
#define EA_CV_NOT_FULL  1

/* ------------------------------------------------------------------ thread local error text */

#if defined(_MSC_VER)
    #define EA_TLS __declspec(thread)
#else
    #define EA_TLS _Thread_local
#endif

static EA_TLS char g_error[EA_ERR_CAP];
static EA_TLS char g_backend_log[EA_ERR_CAP];   /* last error-level message from miniaudio */

static void ea_set_error(const char* fmt, ...)
{
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(g_error, sizeof(g_error), fmt, ap);
    va_end(ap);
}

/* miniaudio logs from its device thread as well, so this is a hint buffer only: ea_fail() folds it
   into the error text of the call that failed, on the thread that made the call. */
static void ea_log_callback(void* pUserData, ma_uint32 level, const char* pMessage)
{
    (void)pUserData;
    if (level <= MA_LOG_LEVEL_ERROR && pMessage != NULL) {
        snprintf(g_backend_log, sizeof(g_backend_log), "%s", pMessage);
    }
}

static ma_result ea_fail(const char* where, ma_result result)
{
    if (g_backend_log[0] != '\0') {
        ea_set_error("%s: %s (%s)", where, ma_result_description(result), g_backend_log);
        g_backend_log[0] = '\0';
    } else {
        ea_set_error("%s: %s", where, ma_result_description(result));
    }
    return result;
}

/* ------------------------------------------------------------------ locks and condition vars */

typedef struct ea_gate {
#if defined(_WIN32)
    SRWLOCK            lock;
    CONDITION_VARIABLE not_empty;
    CONDITION_VARIABLE not_full;
#else
    pthread_mutex_t    lock;
    pthread_cond_t     not_empty;
    pthread_cond_t     not_full;
#endif
} ea_gate;

static void gate_init(ea_gate* g)
{
#if defined(_WIN32)
    InitializeSRWLock(&g->lock);
    InitializeConditionVariable(&g->not_empty);
    InitializeConditionVariable(&g->not_full);
#else
    pthread_mutex_init(&g->lock, NULL);
    pthread_cond_init(&g->not_empty, NULL);
    pthread_cond_init(&g->not_full, NULL);
#endif
}

static void gate_free(ea_gate* g)
{
#if !defined(_WIN32)
    pthread_cond_destroy(&g->not_empty);
    pthread_cond_destroy(&g->not_full);
    pthread_mutex_destroy(&g->lock);
#else
    (void)g;    /* SRWLOCK and CONDITION_VARIABLE need no release. */
#endif
}

static void gate_lock(ea_gate* g)
{
#if defined(_WIN32)
    AcquireSRWLockExclusive(&g->lock);
#else
    pthread_mutex_lock(&g->lock);
#endif
}

static void gate_unlock(ea_gate* g)
{
#if defined(_WIN32)
    ReleaseSRWLockExclusive(&g->lock);
#else
    pthread_mutex_unlock(&g->lock);
#endif
}

/* Called with the gate locked. The timeout is only a safety net against a missed wake-up. */
static void gate_wait(ea_gate* g, int which)
{
#if defined(_WIN32)
    CONDITION_VARIABLE* cv = (which == EA_CV_NOT_EMPTY) ? &g->not_empty : &g->not_full;

    SleepConditionVariableSRW(cv, &g->lock, EA_GATE_TIMEOUT_MS, 0);
#else
    pthread_cond_t* cv = (which == EA_CV_NOT_EMPTY) ? &g->not_empty : &g->not_full;
    struct timespec ts;

    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_nsec += (long)EA_GATE_TIMEOUT_MS * 1000000L;
    ts.tv_sec  += ts.tv_nsec / 1000000000L;
    ts.tv_nsec %= 1000000000L;
    pthread_cond_timedwait(cv, &g->lock, &ts);
#endif
}

static void gate_wake(ea_gate* g, int which)
{
#if defined(_WIN32)
    if (which == EA_CV_NOT_EMPTY) { WakeAllConditionVariable(&g->not_empty); }
    else                          { WakeAllConditionVariable(&g->not_full); }
#else
    if (which == EA_CV_NOT_EMPTY) { pthread_cond_broadcast(&g->not_empty); }
    else                          { pthread_cond_broadcast(&g->not_full); }
#endif
}

/* Monotonic milliseconds, for the stall guard in ea_read()/ea_write(). */
static unsigned long long ea_now_ms(void)
{
#if defined(_WIN32)
    return (unsigned long long)GetTickCount64();
#else
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000ull + (unsigned long long)(ts.tv_nsec / 1000000L);
#endif
}

/* ------------------------------------------------------------------ frame ring buffer */

/* Guarded by its own gate. Positions are counted in frames and wrap at cap_frames. */
typedef struct ea_ring {
    unsigned char* data;
    ma_uint32      cap_frames;
    ma_uint32      frame_bytes;
    ma_uint32      rpos;
    ma_uint32      wpos;
    ma_uint32      fill;
    ma_uint32      dropped;     /* capture: frames lost because nothing was reading */
    ea_gate        gate;
} ea_ring;

static ma_result ring_init(ea_ring* r, ma_uint32 cap_frames, ma_uint32 frame_bytes)
{
    r->data = (unsigned char*)malloc((size_t)cap_frames * frame_bytes);
    if (r->data == NULL) {
        return MA_OUT_OF_MEMORY;
    }
    r->cap_frames  = cap_frames;
    r->frame_bytes = frame_bytes;
    r->rpos = r->wpos = r->fill = r->dropped = 0;
    gate_init(&r->gate);
    return MA_SUCCESS;
}

static void ring_free(ea_ring* r)
{
    free(r->data);
    r->data = NULL;
    gate_free(&r->gate);
}

static ma_uint32 ring_room_locked(ea_ring* r) { return r->cap_frames - r->fill; }

/* Locked. Copies what fits, returns the frame count written. */
static ma_uint32 ring_push_locked(ea_ring* r, const unsigned char* src, ma_uint32 frames)
{
    ma_uint32 room  = ring_room_locked(r);
    ma_uint32 n     = (frames < room) ? frames : room;
    ma_uint32 first = r->cap_frames - r->wpos;

    if (n == 0) {
        return 0;
    }
    if (first > n) {
        first = n;
    }
    MA_COPY_MEMORY(r->data + (size_t)r->wpos * r->frame_bytes, src, (size_t)first * r->frame_bytes);
    if (n > first) {
        MA_COPY_MEMORY(r->data, src + (size_t)first * r->frame_bytes,
                       (size_t)(n - first) * r->frame_bytes);
    }
    r->wpos  = (r->wpos + n) % r->cap_frames;
    r->fill += n;
    return n;
}

/* Locked. Copies what is there, returns the frame count read. */
static ma_uint32 ring_pull_locked(ea_ring* r, unsigned char* dst, ma_uint32 frames)
{
    ma_uint32 n     = (frames < r->fill) ? frames : r->fill;
    ma_uint32 first = r->cap_frames - r->rpos;

    if (n == 0) {
        return 0;
    }
    if (first > n) {
        first = n;
    }
    MA_COPY_MEMORY(dst, r->data + (size_t)r->rpos * r->frame_bytes, (size_t)first * r->frame_bytes);
    if (n > first) {
        MA_COPY_MEMORY(dst + (size_t)first * r->frame_bytes, r->data,
                       (size_t)(n - first) * r->frame_bytes);
    }
    r->rpos   = (r->rpos + n) % r->cap_frames;
    r->fill  -= n;
    return n;
}

/* Locked. Drops everything queued; used by ea_flush() for barge-in. */
static void ring_clear_locked(ea_ring* r)
{
    r->rpos = r->wpos = r->fill = 0;
}

/* ------------------------------------------------------------------ streams and context */

typedef struct ea_stream {
    int          kind;                 /* one ea_kind value */
    ma_device    device;
    ma_device_id id;                   /* keeps pDeviceID alive for the life of the device */
    ma_uint32    rate;
    ma_uint32    channels;
    ma_format    format;
    ma_uint32    frame_bytes;
    volatile ma_uint32 running;        /* the device is started and may fire the callback */
    volatile ma_uint32 flush_gen;      /* bumped by ea_flush; a blocked writer watches this */
    ea_ring      in;                   /* capture / loopback / duplex: device -> ea_read */
    ea_ring      out;                  /* playback / duplex: ea_write -> device */
} ea_stream;

static ea_stream* g_streams[EA_MAX_STREAMS];

#if defined(_WIN32)
    static SRWLOCK g_table_lock = SRWLOCK_INIT;
    #define TABLE_LOCK_TYPE SRWLOCK
    static void table_lock(void)   { AcquireSRWLockExclusive(&g_table_lock); }
    static void table_unlock(void) { ReleaseSRWLockExclusive(&g_table_lock); }
#else
    static pthread_mutex_t g_table_lock = PTHREAD_MUTEX_INITIALIZER;
    static void table_lock(void)   { pthread_mutex_lock(&g_table_lock); }
    static void table_unlock(void) { pthread_mutex_unlock(&g_table_lock); }
#endif
#undef TABLE_LOCK_TYPE

typedef struct ea_context {
    int        up;
    ma_context context;
    ma_log     log;
} ea_context;

static ea_context g_ctx;

/* The context has to outlive every device, so it is made once here and passed to ma_device_init()
   instead of letting miniaudio create one per device. */
static ma_result context_ensure(int32_t backend_mask, const char* where)
{
    ma_context_config config;
    ma_backend backends[4];
    ma_uint32 count = 0;
    ma_result result;

    if (g_ctx.up) {
        return MA_SUCCESS;
    }
    if (backend_mask != 0) {
        if (backend_mask & EA_BACKEND_WASAPI) { backends[count++] = ma_backend_wasapi; }
        if (backend_mask & EA_BACKEND_DSOUND) { backends[count++] = ma_backend_dsound; }
        if (backend_mask & EA_BACKEND_WINMM)  { backends[count++] = ma_backend_winmm; }
        if (backend_mask & EA_BACKEND_NULL)   { backends[count++] = ma_backend_null; }
        if (count == 0) {
            ea_set_error("%s: backend_mask %d names no known backend", where, backend_mask);
            return MA_INVALID_ARGS;
        }
    }

    result = ma_log_init(NULL, &g_ctx.log);
    if (result != MA_SUCCESS) {
        return ea_fail(where, result);
    }
    ma_log_register_callback(&g_ctx.log, ma_log_callback_init(ea_log_callback, NULL));

    config = ma_context_config_init();
    config.pLog = &g_ctx.log;

    result = ma_context_init((count == 0) ? NULL : backends, count, &config, &g_ctx.context);
    if (result != MA_SUCCESS) {
        ma_log_uninit(&g_ctx.log);
        return ea_fail(where, result);
    }

    g_ctx.up = 1;
    g_backend_log[0] = '\0';
    return MA_SUCCESS;
}

#define CONTEXT_OR_FAIL(where)                                                    \
    do {                                                                          \
        if (!g_ctx.up) {                                                          \
            ea_set_error("%s: no context; call ea_context_init() first", (where)); \
            return MA_INVALID_OPERATION;                                          \
        }                                                                         \
    } while (0)

/* ------------------------------------------------------------------ small helpers */

static int ea_ascii_ieq(const char* a, const char* b)
{
    while (*a != '\0' && *b != '\0') {
        int ca = (unsigned char)*a, cb = (unsigned char)*b;
        if (ca >= 'A' && ca <= 'Z') ca += 32;
        if (cb >= 'A' && cb <= 'Z') cb += 32;
        if (ca != cb) return 0;
        a++;
        b++;
    }
    return *a == '\0' && *b == '\0';
}

static int ea_ascii_contains(const char* haystack, const char* needle)
{
    const char* h;
    const char* n;

    if (needle[0] == '\0') {
        return 1;
    }
    for (; *haystack != '\0'; haystack++) {
        for (h = haystack, n = needle; *h != '\0' && *n != '\0'; h++, n++) {
            int ch = (unsigned char)*h, cn = (unsigned char)*n;
            if (ch >= 'A' && ch <= 'Z') ch += 32;
            if (cn >= 'A' && cn <= 'Z') cn += 32;
            if (ch != cn) break;
        }
        if (*n == '\0') return 1;
    }
    return 0;
}

static void copy_text(char* dst, int32_t cap, const char* src)
{
    int32_t i;

    if (dst == NULL || cap <= 0) {
        return;
    }
    for (i = 0; i + 1 < cap && src[i] != '\0'; i++) {
        dst[i] = src[i];
    }
    dst[i] = '\0';
}

static const char* kind_label(int32_t kind)
{
    if (kind == EA_PLAYBACK) return "playback";
    if (kind == EA_LOOPBACK) return "loopback";
    if (kind == EA_DUPLEX)   return "duplex";
    return "capture";
}

/* A device ID is a union of per-backend bytes. A hex string over the bytes actually in use is
   printable, stable for a context, and all ea_stream_open() needs is to recognise its own output. */
static size_t id_bytes_used(const ma_device_id* id)
{
    const unsigned char* b = (const unsigned char*)id;
    size_t n = sizeof(ma_device_id);

    while (n > 0 && b[n - 1] == 0) {
        n--;
    }
    return n;
}

static void id_to_text(const ma_device_id* id, char* out, size_t out_cap)
{
    static const char digits[] = "0123456789abcdef";
    const unsigned char* b = (const unsigned char*)id;
    size_t n = id_bytes_used(id);
    size_t i;

    if (out_cap == 0) {
        return;
    }
    if (n == 0) {
        out[0] = '\0';
        return;
    }
    if (n * 2 + 1 > out_cap) {
        n = (out_cap - 1) / 2;
    }
    for (i = 0; i < n; i++) {
        out[i * 2]     = digits[(b[i] >> 4) & 0xF];
        out[i * 2 + 1] = digits[b[i] & 0xF];
    }
    out[n * 2] = '\0';
}

/* Which enumerated list a kind reads. Loopback listens to render endpoints, so it shares the
   playback list; duplex is addressed by its input side. */
static ma_result kind_device_list(int32_t kind, const ma_device_info** ppInfos, ma_uint32* pCount,
                                  const char* where)
{
    ma_device_info* pPlayback = NULL;
    ma_device_info* pCapture  = NULL;
    ma_uint32 playbackCount   = 0;
    ma_uint32 captureCount    = 0;
    ma_result result = ma_context_get_devices(&g_ctx.context, &pPlayback, &playbackCount,
                                              &pCapture, &captureCount);

    if (result != MA_SUCCESS) {
        return ea_fail(where, result);
    }
    if (kind == EA_PLAYBACK || kind == EA_LOOPBACK) {
        *ppInfos = pPlayback;
        *pCount  = playbackCount;
    } else {
        *ppInfos = pCapture;
        *pCount  = captureCount;
    }
    if (*pCount == 0) {
        ea_set_error("%s: the system has no %s devices", where, kind_label(kind));
        return MA_NO_DEVICE;
    }
    return MA_SUCCESS;
}

/* id_or_null: NULL / "" / "default" = the system default for this kind, otherwise an ID string
   from ea_device_get() or a device name (exact, else first case-insensitive substring hit).
   Returns 1 with *pInfo filled, 0 for the default device, -1 with the error text set. */
static int resolve_device(int32_t kind, const char* id_or_null, ma_device_info* pInfo,
                          const char* where)
{
    const ma_device_info* pInfos = NULL;
    ma_uint32 count = 0, i;
    char hex[EA_ID_HEX_CAP];

    if (id_or_null == NULL || id_or_null[0] == '\0' || ea_ascii_ieq(id_or_null, "default")) {
        return 0;
    }
    if (kind_device_list(kind, &pInfos, &count, where) != MA_SUCCESS) {
        return -1;
    }
    for (i = 0; i < count; i++) {
        id_to_text(&pInfos[i].id, hex, sizeof(hex));
        if (ea_ascii_ieq(hex, id_or_null) || ea_ascii_ieq(pInfos[i].name, id_or_null)) {
            *pInfo = pInfos[i];
            return 1;
        }
    }
    for (i = 0; i < count; i++) {
        if (ea_ascii_contains(pInfos[i].name, id_or_null)) {
            *pInfo = pInfos[i];
            return 1;
        }
    }
    ea_set_error("%s: no %s device matching '%s' (%u devices searched)", where, kind_label(kind),
                 id_or_null, count);
    return -1;
}

/* ------------------------------------------------------------------ device callbacks */

static void ea_data_callback(ma_device* pDevice, void* pOutput, const void* pInput, ma_uint32 frameCount)
{
    ea_stream* s = (ea_stream*)pDevice->pUserData;
    ma_uint32 got;

    if (s == NULL || frameCount == 0) {
        return;
    }

    if (pInput != NULL && (s->kind & (EA_CAPTURE | EA_LOOPBACK | EA_DUPLEX)) != 0) {
        gate_lock(&s->in.gate);
        got = ring_push_locked(&s->in, (const unsigned char*)pInput, frameCount);
        if (got < frameCount) {
            s->in.dropped += frameCount - got;   /* reader fell behind: keep the newest audio */
        }
        if (got > 0) {
            gate_wake(&s->in.gate, EA_CV_NOT_EMPTY);
        }
        gate_unlock(&s->in.gate);
    }

    if (pOutput != NULL && (s->kind & (EA_PLAYBACK | EA_DUPLEX)) != 0) {
        gate_lock(&s->out.gate);
        got = ring_pull_locked(&s->out, (unsigned char*)pOutput, frameCount);
        if (got < frameCount) {
            /* Underrun: the rest of the period is silence, and a blocked writer can continue. */
            MA_ZERO_MEMORY((unsigned char*)pOutput + (size_t)got * s->frame_bytes,
                           (size_t)(frameCount - got) * s->frame_bytes);
            gate_wake(&s->out.gate, EA_CV_NOT_FULL);
        }
        gate_unlock(&s->out.gate);
    }
}

static void ea_notification_callback(const ma_device_notification* pNotification)
{
    ea_stream* s;

    if (pNotification == NULL || pNotification->pDevice == NULL) {
        return;
    }
    s = (ea_stream*)pNotification->pDevice->pUserData;
    if (s == NULL) {
        return;
    }

    if (pNotification->type == ma_device_notification_type_started) {
        s->running = 1;
    } else if (pNotification->type == ma_device_notification_type_stopped ||
               pNotification->type == ma_device_notification_type_interruption_began) {
        s->running = 0;
        gate_lock(&s->in.gate);
        gate_wake(&s->in.gate, EA_CV_NOT_EMPTY);
        gate_unlock(&s->in.gate);
        gate_lock(&s->out.gate);
        gate_wake(&s->out.gate, EA_CV_NOT_FULL);
        gate_unlock(&s->out.gate);
    }
}

static ea_stream* lookup(int32_t handle, const char* where)
{
    ea_stream* s = NULL;

    if (handle <= 0 || handle > EA_MAX_STREAMS) {
        ea_set_error("%s: invalid handle %d", where, handle);
        return NULL;
    }
    table_lock();
    s = g_streams[handle - 1];
    table_unlock();
    if (s == NULL) {
        ea_set_error("%s: handle %d is closed", where, handle);
    }
    return s;
}

/* ------------------------------------------------------------------ context and version */

int32_t ea_context_init(int32_t backend_mask)
{
    g_error[0] = '\0';
    return context_ensure(backend_mask, "ea_context_init");
}

/* Stops the device and wakes anyone parked in ea_read/ea_write. */
static void stream_shutdown(ea_stream* s)
{
    s->running = 0;
    gate_lock(&s->in.gate);
    gate_wake(&s->in.gate, EA_CV_NOT_EMPTY);
    gate_wake(&s->in.gate, EA_CV_NOT_FULL);
    gate_unlock(&s->in.gate);
    gate_lock(&s->out.gate);
    gate_wake(&s->out.gate, EA_CV_NOT_EMPTY);
    gate_wake(&s->out.gate, EA_CV_NOT_FULL);
    gate_unlock(&s->out.gate);

    ma_device_stop(&s->device);
    ma_device_uninit(&s->device);
}

void ea_context_uninit(void)
{
    int i;

    table_lock();
    for (i = 0; i < EA_MAX_STREAMS; i++) {
        ea_stream* s = g_streams[i];
        if (s != NULL) {
            g_streams[i] = NULL;
            stream_shutdown(s);
            ring_free(&s->in);
            ring_free(&s->out);
            free(s);
        }
    }
    table_unlock();

    if (g_ctx.up) {
        ma_context_uninit(&g_ctx.context);
        ma_log_uninit(&g_ctx.log);
        g_ctx.up = 0;
    }
    g_error[0] = '\0';
}

const char* ea_version_string(void)
{
    static char text[128];

    if (text[0] == '\0') {
        snprintf(text, sizeof(text), "eve_audio 0.1.0 / miniaudio %s", ma_version_string());
    }
    return text;
}

int32_t ea_is_loopback_supported(void)
{
    CONTEXT_OR_FAIL("ea_is_loopback_supported");
    return ma_context_is_loopback_supported(&g_ctx.context) ? MA_SUCCESS
                                                            : MA_DEVICE_TYPE_NOT_SUPPORTED;
}

/* ------------------------------------------------------------------ enumeration */

int32_t ea_device_count(int32_t kind)
{
    const ma_device_info* pInfos = NULL;
    ma_uint32 count = 0;

    g_error[0] = '\0';
    CONTEXT_OR_FAIL("ea_device_count");
    if (kind_device_list(kind, &pInfos, &count, "ea_device_count") != MA_SUCCESS) {
        return 0;
    }
    return (int32_t)count;
}

int32_t ea_device_get(int32_t kind, int32_t index, char* id_out, int32_t id_cap,
                      char* name_out, int32_t name_cap, int32_t* is_default_out)
{
    const ma_device_info* pInfos = NULL;
    ma_uint32 count = 0;
    char hex[EA_ID_HEX_CAP];

    g_error[0] = '\0';
    CONTEXT_OR_FAIL("ea_device_get");
    if (index < 0) {
        ea_set_error("ea_device_get: negative index %d", index);
        return MA_INVALID_ARGS;
    }
    if (kind_device_list(kind, &pInfos, &count, "ea_device_get") != MA_SUCCESS) {
        return MA_NO_DEVICE;
    }
    if ((ma_uint32)index >= count) {
        ea_set_error("ea_device_get: index %d out of range (%u %s devices)", index, count,
                     kind_label(kind));
        return MA_OUT_OF_RANGE;
    }

    id_to_text(&pInfos[index].id, hex, sizeof(hex));
    copy_text(id_out, id_cap, hex);
    copy_text(name_out, name_cap, pInfos[index].name);
    if (is_default_out != NULL) {
        *is_default_out = pInfos[index].isDefault ? 1 : 0;
    }
    return MA_SUCCESS;
}

int32_t ea_device_find(const char* name_substring, int32_t kind, char* id_out, int32_t id_cap)
{
    const ma_device_info* pInfos = NULL;
    ma_uint32 count = 0, i;
    char hex[EA_ID_HEX_CAP];

    g_error[0] = '\0';
    CONTEXT_OR_FAIL("ea_device_find");
    if (name_substring == NULL) {
        ea_set_error("ea_device_find: NULL substring");
        return MA_INVALID_ARGS;
    }
    if (kind_device_list(kind, &pInfos, &count, "ea_device_find") != MA_SUCCESS) {
        return MA_NO_DEVICE;
    }
    for (i = 0; i < count; i++) {
        if (ea_ascii_contains(pInfos[i].name, name_substring)) {
            id_to_text(&pInfos[i].id, hex, sizeof(hex));
            copy_text(id_out, id_cap, hex);
            return MA_SUCCESS;
        }
    }
    ea_set_error("ea_device_find: no %s device with '%s' in its name", kind_label(kind),
                 name_substring);
    return MA_DOES_NOT_EXIST;
}

/* ------------------------------------------------------------------ streams */

int32_t ea_stream_open(int32_t kind, const char* device_id_or_null, int32_t sample_rate,
                       int32_t channels, int32_t format)
{
    const char* where = "ea_stream_open";
    ma_device_config config;
    ma_device_info info;
    ma_format fmt;
    ma_device_type type;
    ma_result result;
    ea_stream* s;
    ma_uint32 frame_bytes, cap_in, cap_out;
    int slot, handle = 0, rc;

    g_error[0] = '\0';
    CONTEXT_OR_FAIL(where);

    if (kind != EA_CAPTURE && kind != EA_PLAYBACK && kind != EA_LOOPBACK && kind != EA_DUPLEX) {
        ea_set_error("ea_stream_open: kind must be exactly one of 1, 2, 4, 8 (got %d)", kind);
        return MA_INVALID_ARGS;
    }
    if (format != EA_FORMAT_F32 && format != EA_FORMAT_S16) {
        ea_set_error("ea_stream_open: format must be 0 (f32) or 1 (s16), got %d", format);
        return MA_INVALID_ARGS;
    }
    if (sample_rate <= 0 || sample_rate > 192000) {
        ea_set_error("ea_stream_open: sample rate %d out of range", sample_rate);
        return MA_INVALID_ARGS;
    }
    if (channels <= 0 || channels > MA_MAX_CHANNELS) {
        ea_set_error("ea_stream_open: channel count %d out of range", channels);
        return MA_INVALID_ARGS;
    }
    if (kind == EA_LOOPBACK && !ma_context_is_loopback_supported(&g_ctx.context)) {
        ea_set_error("ea_stream_open: loopback needs the WASAPI backend; the context is using %s",
                     ma_get_backend_name(g_ctx.context.backend));
        return MA_DEVICE_TYPE_NOT_SUPPORTED;
    }

    fmt         = (format == EA_FORMAT_S16) ? ma_format_s16 : ma_format_f32;
    type        = (kind == EA_PLAYBACK) ? ma_device_type_playback :
                  (kind == EA_LOOPBACK) ? ma_device_type_loopback :
                  (kind == EA_DUPLEX)   ? ma_device_type_duplex  : ma_device_type_capture;
    frame_bytes = ma_get_bytes_per_frame(fmt, (ma_uint32)channels);

    s = (ea_stream*)calloc(1, sizeof(*s));
    if (s == NULL) {
        return ea_fail(where, MA_OUT_OF_MEMORY);
    }
    s->kind        = kind;
    s->rate        = (ma_uint32)sample_rate;
    s->channels    = (ma_uint32)channels;
    s->format      = fmt;
    s->frame_bytes = frame_bytes;

    /* Two seconds in, a third of a second out. The input side has to outlast a Python scheduling
       hiccup; the output side stays small so that a queued sentence is what a flush throws away,
       not several seconds of it. */
    cap_in  = (kind & (EA_CAPTURE | EA_LOOPBACK | EA_DUPLEX)) ? (ma_uint32)sample_rate * 2 : 256;
    cap_out = (kind & (EA_PLAYBACK | EA_DUPLEX))              ? (ma_uint32)sample_rate / 3 : 256;

    result = ring_init(&s->in, cap_in, frame_bytes);
    if (result == MA_SUCCESS) {
        result = ring_init(&s->out, cap_out, frame_bytes);
        if (result != MA_SUCCESS) {
            ring_free(&s->in);
        }
    }
    if (result != MA_SUCCESS) {
        free(s);
        return ea_fail(where, result);
    }

    config = ma_device_config_init(type);
    config.sampleRate           = s->rate;
    config.dataCallback         = ea_data_callback;
    config.notificationCallback = ea_notification_callback;
    config.pUserData            = s;

    if (kind & (EA_CAPTURE | EA_DUPLEX | EA_LOOPBACK)) {
        config.capture.format   = fmt;
        config.capture.channels = s->channels;
    }
    if (kind & EA_PLAYBACK) {
        config.playback.format   = fmt;
        config.playback.channels = s->channels;
    }

    rc = resolve_device(kind, device_id_or_null, &info, where);
    if (rc < 0) {
        ring_free(&s->in);
        ring_free(&s->out);
        free(s);
        return MA_DOES_NOT_EXIST;
    }
    if (rc > 0) {
        s->id = info.id;
        if (kind & (EA_CAPTURE | EA_DUPLEX | EA_LOOPBACK)) {
            /* miniaudio takes the loopback endpoint from the capture descriptor. */
            config.capture.pDeviceID = &s->id;
        }
        if (kind == EA_PLAYBACK) {
            config.playback.pDeviceID = &s->id;
        }
        if (kind == EA_LOOPBACK) {
            /* and reads the endpoint name from the playback side, so point that at it too. */
            config.playback.format     = fmt;
            config.playback.channels   = s->channels;
            config.playback.pDeviceID  = &s->id;
        }
        if (kind == EA_DUPLEX) {
            /* An endpoint ID belongs to one data flow, so duplex captures from the named device
               and plays back through the default output. */
            config.playback.format     = fmt;
            config.playback.channels   = s->channels;
            config.playback.pDeviceID  = NULL;
        }
    }

    result = ma_device_init(&g_ctx.context, &config, &s->device);
    if (result != MA_SUCCESS) {
        ring_free(&s->in);
        ring_free(&s->out);
        free(s);
        return ea_fail(where, result);
    }

    table_lock();
    for (slot = 0; slot < EA_MAX_STREAMS; slot++) {
        if (g_streams[slot] == NULL) {
            g_streams[slot] = s;
            handle = slot + 1;
            break;
        }
    }
    table_unlock();

    if (handle == 0) {
        ma_device_uninit(&s->device);
        ring_free(&s->in);
        ring_free(&s->out);
        free(s);
        ea_set_error("ea_stream_open: %d streams are already open", EA_MAX_STREAMS);
        return MA_TOO_BIG;
    }
    return handle;
}

int32_t ea_stream_start(int32_t handle)
{
    ea_stream* s = lookup(handle, "ea_stream_start");
    ma_result result;

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    s->running = 1;      /* the started notification may land after the first callback */
    result = ma_device_start(&s->device);
    if (result != MA_SUCCESS) {
        s->running = 0;
        return ea_fail("ea_stream_start", result);
    }
    return MA_SUCCESS;
}

int32_t ea_stream_stop(int32_t handle)
{
    ea_stream* s = lookup(handle, "ea_stream_stop");
    ma_result result;

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    s->running = 0;
    gate_lock(&s->in.gate);
    gate_wake(&s->in.gate, EA_CV_NOT_EMPTY);
    gate_unlock(&s->in.gate);
    gate_lock(&s->out.gate);
    gate_wake(&s->out.gate, EA_CV_NOT_FULL);
    gate_unlock(&s->out.gate);

    result = ma_device_stop(&s->device);
    if (result != MA_SUCCESS && result != MA_ALREADY_EXISTS && result != MA_DEVICE_NOT_STARTED) {
        return ea_fail("ea_stream_stop", result);
    }
    return MA_SUCCESS;
}

void ea_stream_close(int32_t handle)
{
    ea_stream* s;

    if (handle <= 0 || handle > EA_MAX_STREAMS) {
        return;
    }
    table_lock();
    s = g_streams[handle - 1];
    g_streams[handle - 1] = NULL;
    table_unlock();
    if (s == NULL) {
        return;
    }

    stream_shutdown(s);
    ring_free(&s->in);
    ring_free(&s->out);
    free(s);
}

int32_t ea_read(int32_t handle, void* pcm_out, int32_t n_frames)
{
    ea_stream* s = lookup(handle, "ea_read");
    ea_ring* r;
    unsigned char* dst;
    ma_uint32 remaining, want, got;

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    if (!(s->kind & (EA_CAPTURE | EA_LOOPBACK | EA_DUPLEX))) {
        ea_set_error("ea_read: handle %d is a %s stream", handle, kind_label(s->kind));
        return MA_INVALID_OPERATION;
    }
    if (n_frames < 0 || (n_frames > 0 && pcm_out == NULL)) {
        ea_set_error("ea_read: n_frames %d with pcm_out %p", n_frames, pcm_out);
        return MA_INVALID_ARGS;
    }
    if (n_frames == 0) {
        return MA_SUCCESS;
    }

    r         = &s->in;
    dst       = (unsigned char*)pcm_out;
    remaining = (ma_uint32)n_frames;

    while (remaining > 0) {
        ma_uint32 seen = 0xFFFFFFFFu;
        unsigned long long since = ea_now_ms();
        /* Never wait for more than the ring can hold; a bigger request is pulled in slices. */
        want = (remaining > r->cap_frames) ? r->cap_frames : remaining;

        gate_lock(&r->gate);
        while (r->fill < want) {
            if (!s->running) {
                got = ring_pull_locked(r, dst, remaining);
                gate_unlock(&r->gate);
                ea_set_error("ea_read: stream stopped with %u of %u frames available", got,
                             remaining);
                return MA_NO_DATA_AVAILABLE;
            }
            gate_wait(&r->gate, EA_CV_NOT_EMPTY);
            if (r->fill != seen) {
                seen = r->fill;
                since = ea_now_ms();
            } else if (ea_now_ms() - since > EA_STALL_MS) {
                gate_unlock(&r->gate);
                ea_set_error("ea_read: the %s device delivered nothing for %d ms",
                             kind_label(s->kind), EA_STALL_MS);
                return MA_TIMEOUT;
            }
        }
        got = ring_pull_locked(r, dst, want);
        gate_wake(&r->gate, EA_CV_NOT_FULL);
        gate_unlock(&r->gate);

        dst       += (size_t)got * r->frame_bytes;
        remaining -= got;
    }
    return MA_SUCCESS;
}

int32_t ea_read_poll(int32_t handle, int32_t* frames_available_out)
{
    ea_stream* s = lookup(handle, "ea_read_poll");

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    if (!(s->kind & (EA_CAPTURE | EA_LOOPBACK | EA_DUPLEX))) {
        ea_set_error("ea_read_poll: handle %d is a %s stream", handle, kind_label(s->kind));
        return MA_INVALID_OPERATION;
    }
    if (frames_available_out == NULL) {
        ea_set_error("ea_read_poll: NULL out pointer");
        return MA_INVALID_ARGS;
    }
    gate_lock(&s->in.gate);
    *frames_available_out = (int32_t)s->in.fill;
    gate_unlock(&s->in.gate);
    return MA_SUCCESS;
}

int32_t ea_write(int32_t handle, const void* pcm_in, int32_t n_frames)
{
    ea_stream* s = lookup(handle, "ea_write");
    ea_ring* r;
    const unsigned char* src;
    ma_uint32 remaining, chunk, gen, seen;
    unsigned long long since;

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    if (!(s->kind & (EA_PLAYBACK | EA_DUPLEX))) {
        ea_set_error("ea_write: handle %d is a %s stream", handle, kind_label(s->kind));
        return MA_INVALID_OPERATION;
    }
    if (n_frames < 0 || (n_frames > 0 && pcm_in == NULL)) {
        ea_set_error("ea_write: n_frames %d with pcm_in %p", n_frames, pcm_in);
        return MA_INVALID_ARGS;
    }
    if (n_frames == 0) {
        return MA_SUCCESS;
    }

    r         = &s->out;
    src       = (const unsigned char*)pcm_in;
    remaining = (ma_uint32)n_frames;

    gate_lock(&r->gate);
    gen = s->flush_gen;
    seen = ring_room_locked(r);
    since = ea_now_ms();
    while (remaining > 0) {
        if (s->flush_gen != gen) {
            gate_unlock(&r->gate);      /* barge-in: this call's unwritten tail is dropped */
            return MA_SUCCESS;
        }
        if (!s->running) {
            gate_unlock(&r->gate);
            ea_set_error("ea_write: %u frames left when the stream stopped", remaining);
            return MA_DEVICE_NOT_STARTED;
        }
        while (ring_room_locked(r) == 0) {
            gate_wait(&r->gate, EA_CV_NOT_FULL);
            if (s->flush_gen != gen) {
                gate_unlock(&r->gate);
                return MA_SUCCESS;
            }
            if (!s->running) {
                gate_unlock(&r->gate);
                ea_set_error("ea_write: the stream stopped with %u frames left", remaining);
                return MA_DEVICE_NOT_STARTED;
            }
            if (ring_room_locked(r) != seen) {
                seen = ring_room_locked(r);
                since = ea_now_ms();
            } else if (ea_now_ms() - since > EA_STALL_MS) {
                gate_unlock(&r->gate);
                ea_set_error("ea_write: the %s device took nothing for %d ms",
                             kind_label(s->kind), EA_STALL_MS);
                return MA_TIMEOUT;
            }
        }
        seen = ring_room_locked(r);
        since = ea_now_ms();
        chunk = ring_push_locked(r, src, remaining);
        src       += (size_t)chunk * r->frame_bytes;
        remaining -= chunk;
        gate_wake(&r->gate, EA_CV_NOT_EMPTY);
    }
    gate_unlock(&r->gate);
    return MA_SUCCESS;
}

int32_t ea_write_room(int32_t handle, int32_t* frames_out)
{
    ea_stream* s = lookup(handle, "ea_write_room");

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    if (!(s->kind & (EA_PLAYBACK | EA_DUPLEX))) {
        ea_set_error("ea_write_room: handle %d is a %s stream", handle, kind_label(s->kind));
        return MA_INVALID_OPERATION;
    }
    if (frames_out == NULL) {
        ea_set_error("ea_write_room: NULL out pointer");
        return MA_INVALID_ARGS;
    }
    gate_lock(&s->out.gate);
    *frames_out = (int32_t)ring_room_locked(&s->out);
    gate_unlock(&s->out.gate);
    return MA_SUCCESS;
}

int32_t ea_flush(int32_t handle)
{
    ea_stream* s = lookup(handle, "ea_flush");

    if (s == NULL) {
        return MA_INVALID_ARGS;
    }
    if (!(s->kind & (EA_PLAYBACK | EA_DUPLEX))) {
        ea_set_error("ea_flush: handle %d is a %s stream", handle, kind_label(s->kind));
        return MA_INVALID_OPERATION;
    }
    gate_lock(&s->out.gate);
    s->flush_gen += 1;                  /* aborts any ea_write already parked on this ring */
    ring_clear_locked(&s->out);
    gate_wake(&s->out.gate, EA_CV_NOT_FULL);
    gate_unlock(&s->out.gate);
    return MA_SUCCESS;
}

int32_t ea_stream_rate(int32_t handle)
{
    ea_stream* s = lookup(handle, "ea_stream_rate");

    if (s == NULL) {
        return -1;
    }
    /* miniaudio converts between the endpoint's native format and this rate itself, so the rate
       the callback sees is the negotiated one; report what the device ended up with. */
    return (int32_t)(s->device.sampleRate ? s->device.sampleRate : s->rate);
}

/* ------------------------------------------------------------------ offline helpers */

int32_t ea_resample(const void* src, int32_t src_frames, int32_t src_rate, void** dst_out,
                    int32_t dst_rate, int32_t channels, int32_t format)
{
    const char* where = "ea_resample";
    ma_format fmt;
    ma_uint32 frame_bytes, dst_frames;
    ma_uint64 written;
    void* buf;

    g_error[0] = '\0';
    if (dst_out == NULL) {
        ea_set_error("ea_resample: dst_out is NULL");
        return MA_INVALID_ARGS;
    }
    *dst_out = NULL;
    if (format != EA_FORMAT_S16 && format != EA_FORMAT_F32) {
        ea_set_error("ea_resample: format must be 0 (f32) or 1 (s16), got %d", format);
        return MA_INVALID_ARGS;
    }
    if (src == NULL || src_frames < 0 || channels <= 0 || src_rate <= 0 || dst_rate <= 0) {
        ea_set_error("ea_resample: src=%p frames=%d rate=%d -> %d, channels=%d", src, src_frames,
                     src_rate, dst_rate, channels);
        return MA_INVALID_ARGS;
    }

    fmt         = (format == EA_FORMAT_S16) ? ma_format_s16 : ma_format_f32;
    frame_bytes = ma_get_bytes_per_frame(fmt, (ma_uint32)channels);
    dst_frames  = (ma_uint32)(((int64_t)src_frames * dst_rate + src_rate - 1) / src_rate);
    if (dst_frames == 0) {
        dst_frames = 1;
    }

    /* calloc: a linear resample can come up one frame short at the tail, and silence there is the
       right answer. */
    buf = calloc((size_t)dst_frames, frame_bytes);
    if (buf == NULL) {
        return ea_fail(where, MA_OUT_OF_MEMORY);
    }

    written = ma_convert_frames(buf, dst_frames, fmt, (ma_uint32)channels, (ma_uint32)dst_rate,
                                src, (ma_uint64)src_frames, fmt, (ma_uint32)channels,
                                (ma_uint32)src_rate);
    if (written == 0 && src_frames > 0) {
        free(buf);
        return ea_fail(where, MA_FORMAT_NOT_SUPPORTED);
    }
    *dst_out = buf;
    return MA_SUCCESS;
}

int32_t ea_decode(const void* data, int32_t len, int32_t* rate_out, int32_t* ch_out,
                  int32_t* frames_out, void** pcm_out)
{
    const char* where = "ea_decode";
    ma_decoder decoder;
    ma_decoder_config config;
    ma_format outFormat = ma_format_unknown;
    ma_uint32 outChannels = 0, outRate = 0, bytesPerFrame;
    ma_uint64 framesRead = 0, total = 0, capFrames = 0, chunk = 4096;
    unsigned char* buf = NULL;
    ma_result result;

    g_error[0] = '\0';
    if (data == NULL || len <= 0 || pcm_out == NULL) {
        ea_set_error("ea_decode: data=%p len=%d pcm_out=%p", data, len, pcm_out);
        return MA_INVALID_ARGS;
    }
    *pcm_out = NULL;
    if (rate_out != NULL)   { *rate_out = 0; }
    if (ch_out != NULL)     { *ch_out = 0; }
    if (frames_out != NULL) { *frames_out = 0; }

    /* s16 out; 0 channels and 0 rate keep whatever the file itself uses. */
    config = ma_decoder_config_init(ma_format_s16, 0, 0);
    result = ma_decoder_init_memory(data, (size_t)len, &config, &decoder);
    if (result != MA_SUCCESS) {
        ea_set_error("%s: not a WAV/MP3/FLAC file miniaudio can read (%s)", where,
                     ma_result_description(result));
        return result;
    }
    result = ma_decoder_get_data_format(&decoder, &outFormat, &outChannels, &outRate, NULL, 0);
    if (result != MA_SUCCESS || outChannels == 0 || outRate == 0) {
        ma_decoder_uninit(&decoder);
        free(buf);
        return ea_fail(where, (result != MA_SUCCESS) ? result : MA_INVALID_DATA);
    }
    bytesPerFrame = ma_get_bytes_per_frame(outFormat, outChannels);

    for (;;) {
        if (total + chunk > capFrames) {
            unsigned char* grown;
            capFrames = (capFrames == 0) ? chunk : capFrames * 2;
            grown = (unsigned char*)realloc(buf, (size_t)capFrames * bytesPerFrame);
            if (grown == NULL) {
                free(buf);
                ma_decoder_uninit(&decoder);
                return ea_fail(where, MA_OUT_OF_MEMORY);
            }
            buf = grown;
        }
        result = ma_decoder_read_pcm_frames(&decoder, buf + (size_t)total * bytesPerFrame, chunk,
                                            &framesRead);
        total += framesRead;
        if (framesRead < chunk) {
            break;                                   /* end of stream */
        }
        if (result != MA_SUCCESS) {
            ma_decoder_uninit(&decoder);
            free(buf);
            return ea_fail(where, result);
        }
    }
    ma_decoder_uninit(&decoder);

    if (buf == NULL) {
        buf = (unsigned char*)calloc(1, bytesPerFrame);
        if (buf == NULL) {
            return ea_fail(where, MA_OUT_OF_MEMORY);
        }
    }

    *pcm_out = buf;
    if (rate_out != NULL)   { *rate_out = (int32_t)outRate; }
    if (ch_out != NULL)     { *ch_out = (int32_t)outChannels; }
    if (frames_out != NULL) { *frames_out = (int32_t)total; }
    return MA_SUCCESS;
}

/* Growing in-memory sink so the WAV encoder never touches the disk. */
typedef struct ea_sink {
    unsigned char* data;
    size_t len;
    size_t cap;
    size_t pos;
    ma_result err;
} ea_sink;

static ma_result ea_sink_write(ma_encoder* pEncoder, const void* pBufferIn, size_t bytesToWrite,
                               size_t* pBytesWritten)
{
    ea_sink* sink = (ea_sink*)pEncoder->pUserData;
    size_t need = sink->pos + bytesToWrite;

    if (need > sink->cap) {
        size_t cap = (sink->cap == 0) ? 4096 : sink->cap;
        unsigned char* grown;

        while (cap < need) {
            cap *= 2;
        }
        grown = (unsigned char*)realloc(sink->data, cap);
        if (grown == NULL) {
            sink->err = MA_OUT_OF_MEMORY;
            return MA_OUT_OF_MEMORY;
        }
        sink->data = grown;
        sink->cap  = cap;
    }
    MA_COPY_MEMORY(sink->data + sink->pos, pBufferIn, bytesToWrite);
    sink->pos += bytesToWrite;
    if (sink->pos > sink->len) {
        sink->len = sink->pos;
    }
    if (pBytesWritten != NULL) {
        *pBytesWritten = bytesToWrite;
    }
    return MA_SUCCESS;
}

static ma_result ea_sink_seek(ma_encoder* pEncoder, ma_int64 offset, ma_seek_origin origin)
{
    ea_sink* sink = (ea_sink*)pEncoder->pUserData;
    ma_int64 pos;

    if (origin == ma_seek_origin_start) {
        pos = offset;
    } else if (origin == ma_seek_origin_end) {
        pos = (ma_int64)sink->len + offset;
    } else {
        pos = (ma_int64)sink->pos + offset;
    }
    if (pos < 0) {
        sink->err = MA_BAD_SEEK;
        return MA_BAD_SEEK;
    }
    sink->pos = (size_t)pos;
    return MA_SUCCESS;
}

int32_t ea_encode_wav(const void* pcm, int32_t frames, int32_t rate, int32_t ch, void** out,
                      int32_t* out_len)
{
    const char* where = "ea_encode_wav";
    ma_encoder_config config;
    ma_encoder encoder;
    ea_sink sink;
    ma_uint64 framesWritten = 0;
    ma_result result;

    g_error[0] = '\0';
    if (out == NULL || out_len == NULL) {
        ea_set_error("ea_encode_wav: out and out_len must not be NULL");
        return MA_INVALID_ARGS;
    }
    *out     = NULL;
    *out_len = 0;
    if (pcm == NULL || frames < 0 || rate <= 0 || ch <= 0) {
        ea_set_error("ea_encode_wav: pcm=%p frames=%d rate=%d ch=%d", pcm, frames, rate, ch);
        return MA_INVALID_ARGS;
    }

    MA_ZERO_OBJECT(&sink);
    config = ma_encoder_config_init(ma_encoding_format_wav, ma_format_s16, (ma_uint32)ch,
                                    (ma_uint32)rate);
    result = ma_encoder_init(ea_sink_write, ea_sink_seek, &sink, &config, &encoder);
    if (result != MA_SUCCESS) {
        return ea_fail(where, result);
    }
    result = ma_encoder_write_pcm_frames(&encoder, pcm, (ma_uint64)frames, &framesWritten);
    ma_encoder_uninit(&encoder);        /* seeks back over the header to patch the sizes */

    if (result != MA_SUCCESS || sink.err != MA_SUCCESS) {
        free(sink.data);
        return ea_fail(where, (result != MA_SUCCESS) ? result : sink.err);
    }
    if (sink.data == NULL) {
        sink.data = (unsigned char*)calloc(1, 4);
        if (sink.data == NULL) {
            return ea_fail(where, MA_OUT_OF_MEMORY);
        }
        sink.len = 4;
    }
    *out     = sink.data;
    *out_len = (int32_t)sink.len;
    return MA_SUCCESS;
}

void ea_free(void* p)
{
    free(p);
}

const char* ea_last_error(void)
{
    return g_error;
}
