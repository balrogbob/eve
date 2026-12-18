/* eve_audio.h - frozen native audio ABI for Eve (see docs/CONTRACT.md).
 *
 * Built as eve_audio.dll over the vendored miniaudio single header. Every function returns a
 * miniaudio ma_result: 0 (MA_SUCCESS) is success, anything else is an error. Handles are positive
 * integers, 0 is invalid. Call ea_context_init() once per process before anything else.
 *
 * Streams carry an internal ring buffer in front of the miniaudio device thread, which is what
 * makes ea_read()/ea_write() behave like a blocking file handle while ea_flush() can drop queued
 * playback immediately (voice barge-in). A blocked ea_write() returns right away when a flush
 * lands in the middle of it and the unwritten remainder of that call is discarded.
 *
 * Buffers handed back by ea_decode(), ea_resample() and ea_encode_wav() are freed with ea_free().
 * ea_last_error() returns a thread-local string, valid until the next failing call on that thread.
 */
#ifndef EVE_AUDIO_H
#define EVE_AUDIO_H

#include <stdint.h>

#if defined(_WIN32)
  #if defined(EA_BUILD_DLL)
    #define EA_API __declspec(dllexport)
  #else
    #define EA_API __declspec(dllimport)
  #endif
#else
  #define EA_API __attribute__((visibility("default")))
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef enum ea_kind {
  EA_CAPTURE = 1, EA_PLAYBACK = 2, EA_LOOPBACK = 4, EA_DUPLEX = 8
} ea_kind;
/* formats: 0 = f32, 1 = s16 */
#define EA_FORMAT_F32 0
#define EA_FORMAT_S16 1

/* backend_mask bits for ea_context_init(); 0 = auto (wasapi, dsound, winmm) */
#define EA_BACKEND_WASAPI 1
#define EA_BACKEND_DSOUND 2
#define EA_BACKEND_WINMM  4
#define EA_BACKEND_NULL   8

EA_API int32_t     ea_context_init(int32_t backend_mask);
EA_API void        ea_context_uninit(void);
EA_API const char* ea_version_string(void);
EA_API int32_t     ea_is_loopback_supported(void);
EA_API int32_t     ea_device_count(int32_t kind);           /* kind is one of ea_kind */
EA_API int32_t     ea_device_get(int32_t kind, int32_t index, char* id_out, int32_t id_cap,
                                 char* name_out, int32_t name_cap, int32_t* is_default_out);
EA_API int32_t     ea_device_find(const char* name_substring, int32_t kind,
                                  char* id_out, int32_t id_cap);   /* case-insensitive */

EA_API int32_t     ea_stream_open(int32_t kind, const char* device_id_or_null,
                                  int32_t sample_rate, int32_t channels, int32_t format);
EA_API int32_t     ea_stream_start(int32_t handle);
EA_API int32_t     ea_stream_stop(int32_t handle);
EA_API void        ea_stream_close(int32_t handle);
EA_API int32_t     ea_read(int32_t handle, void* pcm_out, int32_t n_frames);       /* blocks */
EA_API int32_t     ea_read_poll(int32_t handle, int32_t* frames_available_out);
EA_API int32_t     ea_write(int32_t handle, const void* pcm_in, int32_t n_frames); /* blocks */
EA_API int32_t     ea_write_room(int32_t handle, int32_t* frames_out);
EA_API int32_t     ea_flush(int32_t handle);                 /* drop queued playback now */
EA_API int32_t     ea_stream_rate(int32_t handle);           /* negotiated rate */
EA_API int32_t     ea_resample(const void* src, int32_t src_frames, int32_t src_rate,
                               void** dst_out, int32_t dst_rate, int32_t channels, int32_t format);

EA_API int32_t     ea_decode(const void* data, int32_t len, int32_t* rate_out, int32_t* ch_out,
                             int32_t* frames_out, void** pcm_out);           /* wav/mp3/flac -> s16 */
EA_API int32_t     ea_encode_wav(const void* pcm, int32_t frames, int32_t rate, int32_t ch,
                                 void** out, int32_t* out_len);              /* s16 -> wav */
EA_API void        ea_free(void* p);
EA_API const char* ea_last_error(void);

/* Results worth branching on, beyond MA_SUCCESS:
 *   ea_read:  MA_NO_DATA_AVAILABLE  the stream stopped with fewer frames queued than asked for;
 *                                   what was available was still copied to pcm_out.
 *   both:     MA_TIMEOUT            the device went 10 s without moving a single frame, so the
 *                                   call gave up instead of hanging the caller.
 *   ea_write: MA_DEVICE_NOT_STARTED the stream is stopped or the backend died.
 *   open/get: MA_DOES_NOT_EXIST     the device or index is not there.
 *   any:      MA_INVALID_ARGS       bad handle, argument or format code.
 */

#ifdef __cplusplus
}
#endif
#endif /* EVE_AUDIO_H */
