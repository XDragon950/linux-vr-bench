// linux-vr-bench OpenXR API layer: frame timing for any OpenXR app (including OpenVR games running
// through OpenComposite or xrizer), plus optional FSR 1 upscaling (fsr.c) and fake controller input (press.c).
//
// For every frame it logs one CSV line to $XRBENCH_LOG:
//   wait_return_s, frame_interval_ms, begin_to_end_ms, predicted_period_ms, layers
// wait_return_s is CLOCK_MONOTONIC seconds when xrWaitFrame returned;
// frame_interval_ms is the time since the previous xrWaitFrame returned, i.e.
// the app's real frame time as paced by the runtime.
//
// Enable with:
//   XR_API_LAYER_PATH=<dir with xrbench_layer.json> XR_ENABLE_API_LAYERS=XR_APILAYER_linuxvrbench
#include <openxr/openxr.h>
#include <openxr/openxr_loader_negotiation.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <pthread.h>
#include <dlfcn.h>
#include <stdarg.h>

#define LAYER_NAME "XR_APILAYER_linuxvrbench"
#define EXPORT __attribute__((visibility("default")))

static PFN_xrGetInstanceProcAddr next_gipa;
static PFN_xrWaitFrame next_wait;
static PFN_xrBeginFrame next_begin;
PFN_xrEndFrame next_end;                 // shared with fsr.c
PFN_xrCreateSwapchain next_create_sc;
static PFN_xrCreateSession next_create_session;
PFN_xrAcquireSwapchainImage next_acq;
PFN_xrWaitSwapchainImage next_wimg;
PFN_xrReleaseSwapchainImage next_rel;
extern PFN_xrEnumerateSwapchainImages next_enum_img;
extern PFN_xrDestroySwapchain next_destroy_sc;
// fsr.c
int fsr_enabled(void);
void fsr_session(const void *chain);
int fsr_is_proxy(XrSwapchain sc);
XrResult fsr_create_swapchain(XrSession s, const XrSwapchainCreateInfo *ci, XrSwapchain *out);
XrResult fsr_enum_images(XrSwapchain sc, uint32_t cap, uint32_t *count, XrSwapchainImageBaseHeader *imgs);
XrResult fsr_acquire(XrSwapchain sc, uint32_t *idx);
XrResult fsr_release(XrSwapchain sc);
XrResult fsr_destroy(XrSwapchain sc);
XrResult fsr_end_frame(XrSession s, const XrFrameEndInfo *info);
// press.c
extern PFN_xrCreateAction next_create_action;
extern PFN_xrGetActionStateBoolean next_get_bool;
extern PFN_xrGetActionStateFloat next_get_float;
XrResult XRAPI_CALL press_create_action(XrActionSet, const XrActionCreateInfo *, XrAction *);
XrResult XRAPI_CALL press_get_bool(XrSession, const XrActionStateGetInfo *, XrActionStateBoolean *);
XrResult XRAPI_CALL press_get_float(XrSession, const XrActionStateGetInfo *, XrActionStateFloat *);
void press_tick(void);
// time spent blocked inside each call, summed and written as '# timing' every 300 frames
enum { T_WAITFRAME, T_ACQ, T_WAITIMG, T_REL, T_END, T_N };
static const char *tname[T_N] = {"waitframe", "acquire", "waitimage", "release", "endframe"};
static double tsum[T_N]; static unsigned tframes;
static FILE *out;
static double last_wait, begin_t, period_ms;
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;

void flog(const char *fmt, ...) {
  pthread_mutex_lock(&mu);
  if (out) { va_list ap; va_start(ap, fmt); vfprintf(out, fmt, ap); va_end(ap); fflush(out); }
  pthread_mutex_unlock(&mu);
}

static double now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }

static XrResult XRAPI_CALL my_acq(XrSwapchain sc, const XrSwapchainImageAcquireInfo *i, uint32_t *idx) {
  double t = now_s(); XrResult r = fsr_is_proxy(sc) ? fsr_acquire(sc, idx) : next_acq(sc, i, idx); tsum[T_ACQ] += now_s() - t; return r;
}
static XrResult XRAPI_CALL my_wimg(XrSwapchain sc, const XrSwapchainImageWaitInfo *i) {
  double t = now_s(); XrResult r = fsr_is_proxy(sc) ? XR_SUCCESS : next_wimg(sc, i); tsum[T_WAITIMG] += now_s() - t; return r;
}
static XrResult XRAPI_CALL my_rel(XrSwapchain sc, const XrSwapchainImageReleaseInfo *i) {
  double t = now_s(); XrResult r = fsr_is_proxy(sc) ? fsr_release(sc) : next_rel(sc, i); tsum[T_REL] += now_s() - t; return r;
}
static XrResult XRAPI_CALL my_wait(XrSession s, const XrFrameWaitInfo *i, XrFrameState *fs) {
  double t0 = now_s();
  XrResult r = next_wait(s, i, fs);
  double t = now_s();
  tsum[T_WAITFRAME] += t - t0;
  pthread_mutex_lock(&mu);
  if (XR_SUCCEEDED(r)) {
    period_ms = fs->predictedDisplayPeriod / 1e6;
    if (out && last_wait) fprintf(out, "%.6f,%.3f,", t, (t - last_wait) * 1000);
    else if (out) fprintf(out, "%.6f,,", t);
    last_wait = t;
  }
  pthread_mutex_unlock(&mu);
  return r;
}
static XrResult XRAPI_CALL my_begin(XrSession s, const XrFrameBeginInfo *i) {
  begin_t = now_s();
  return next_begin(s, i);
}
static XrResult XRAPI_CALL my_end(XrSession s, const XrFrameEndInfo *i) {
  double t0 = now_s();
  press_tick();
  XrResult r = fsr_end_frame(s, i);   // passes straight to next_end unless FSR proxies exist
  double t = now_s();
  tsum[T_END] += t - t0;
  pthread_mutex_lock(&mu);
  if (out) {
    fprintf(out, "%.3f,%.3f,%u\n", (t - begin_t) * 1000, period_ms, i->layerCount);
    if (++tframes == 300) {
      fprintf(out, "# timing avg ms/frame:");
      for (int k = 0; k < T_N; k++) { fprintf(out, " %s=%.2f", tname[k], tsum[k] * 1000 / tframes); tsum[k] = 0; }
      fprintf(out, "\n"); tframes = 0;
    }
    fflush(out);
  }
  pthread_mutex_unlock(&mu);
  return r;
}

static XrResult XRAPI_CALL my_create_session(XrInstance inst, const XrSessionCreateInfo *ci, XrSession *s) {
  fsr_session(ci->next);
  return next_create_session(inst, ci, s);
}

static XrResult XRAPI_CALL my_create_sc(XrSession s, const XrSwapchainCreateInfo *ci, XrSwapchain *sc) {
  pthread_mutex_lock(&mu);
  if (out) { fprintf(out, "# swapchain %ux%u format %lld samples %u usage 0x%llx array %u faces %u mips %u flags 0x%llx\n", ci->width, ci->height,
                   (long long)ci->format, ci->sampleCount, (unsigned long long)ci->usageFlags, ci->arraySize, ci->faceCount, ci->mipCount,
                   (unsigned long long)ci->createFlags); fflush(out); }
  pthread_mutex_unlock(&mu);
  return fsr_enabled() ? fsr_create_swapchain(s, ci, sc) : next_create_sc(s, ci, sc);
}
static XrResult XRAPI_CALL my_enum_img(XrSwapchain sc, uint32_t cap, uint32_t *n, XrSwapchainImageBaseHeader *im) {
  return fsr_enum_images(sc, cap, n, im);
}
static XrResult XRAPI_CALL my_destroy_sc(XrSwapchain sc) { return fsr_destroy(sc); }

static XrResult XRAPI_CALL my_gipa(XrInstance inst, const char *name, PFN_xrVoidFunction *fn) {
  XrResult r = next_gipa(inst, name, fn);
  if (XR_FAILED(r)) return r;
  if (!strcmp(name, "xrWaitFrame")) { next_wait = (PFN_xrWaitFrame)*fn; *fn = (PFN_xrVoidFunction)my_wait; }
  else if (!strcmp(name, "xrBeginFrame")) { next_begin = (PFN_xrBeginFrame)*fn; *fn = (PFN_xrVoidFunction)my_begin; }
  else if (!strcmp(name, "xrEndFrame")) { next_end = (PFN_xrEndFrame)*fn; *fn = (PFN_xrVoidFunction)my_end; }
  else if (!strcmp(name, "xrAcquireSwapchainImage")) { next_acq = (PFN_xrAcquireSwapchainImage)*fn; *fn = (PFN_xrVoidFunction)my_acq; }
  else if (!strcmp(name, "xrWaitSwapchainImage")) { next_wimg = (PFN_xrWaitSwapchainImage)*fn; *fn = (PFN_xrVoidFunction)my_wimg; }
  else if (!strcmp(name, "xrReleaseSwapchainImage")) { next_rel = (PFN_xrReleaseSwapchainImage)*fn; *fn = (PFN_xrVoidFunction)my_rel; }
  else if (!strcmp(name, "xrCreateSession")) { next_create_session = (PFN_xrCreateSession)*fn; *fn = (PFN_xrVoidFunction)my_create_session; }
  else if (!strcmp(name, "xrEnumerateSwapchainImages")) { next_enum_img = (PFN_xrEnumerateSwapchainImages)*fn; *fn = (PFN_xrVoidFunction)my_enum_img; }
  else if (!strcmp(name, "xrDestroySwapchain")) { next_destroy_sc = (PFN_xrDestroySwapchain)*fn; *fn = (PFN_xrVoidFunction)my_destroy_sc; }
  else if (!strcmp(name, "xrCreateAction")) { next_create_action = (PFN_xrCreateAction)*fn; *fn = (PFN_xrVoidFunction)press_create_action; }
  else if (!strcmp(name, "xrGetActionStateBoolean")) { next_get_bool = (PFN_xrGetActionStateBoolean)*fn; *fn = (PFN_xrVoidFunction)press_get_bool; }
  else if (!strcmp(name, "xrGetActionStateFloat")) { next_get_float = (PFN_xrGetActionStateFloat)*fn; *fn = (PFN_xrVoidFunction)press_get_float; }
  else if (!strcmp(name, "xrCreateSwapchain")) { next_create_sc = (PFN_xrCreateSwapchain)*fn; *fn = (PFN_xrVoidFunction)my_create_sc; }
  return r;
}

static XrResult XRAPI_CALL my_create_layer_instance(const XrInstanceCreateInfo *ci, const XrApiLayerCreateInfo *li, XrInstance *inst) {
  next_gipa = li->nextInfo->nextGetInstanceProcAddr;
  XrApiLayerCreateInfo next = *li;
  next.nextInfo = li->nextInfo->next;
  XrResult r = li->nextInfo->nextCreateApiLayerInstance(ci, &next, inst);
  if (XR_SUCCEEDED(r)) {
    // pre-resolve so the hooks are in place even if the app caches pointers
    PFN_xrVoidFunction f;
    my_gipa(*inst, "xrWaitFrame", &f); my_gipa(*inst, "xrBeginFrame", &f); my_gipa(*inst, "xrEndFrame", &f); my_gipa(*inst, "xrCreateSwapchain", &f); my_gipa(*inst, "xrCreateSession", &f);
    my_gipa(*inst, "xrAcquireSwapchainImage", &f); my_gipa(*inst, "xrWaitSwapchainImage", &f); my_gipa(*inst, "xrReleaseSwapchainImage", &f);
    my_gipa(*inst, "xrEnumerateSwapchainImages", &f); my_gipa(*inst, "xrDestroySwapchain", &f);
    my_gipa(*inst, "xrCreateAction", &f); my_gipa(*inst, "xrGetActionStateBoolean", &f); my_gipa(*inst, "xrGetActionStateFloat", &f);
    const char *path = getenv("XRBENCH_LOG");
    if (path && !out) {
      out = fopen(path, "a");
      if (out) fprintf(out, "# app=%s\nwait_return_s,frame_interval_ms,begin_to_end_ms,predicted_period_ms,layers\n",
                       ci->applicationInfo.applicationName);
    }
  }
  return r;
}

EXPORT XrResult XRAPI_CALL xrNegotiateLoaderApiLayerInterface(const XrNegotiateLoaderInfo *li, const char *name,
                                                              XrNegotiateApiLayerRequest *req) {
  if (!li || !req || li->structType != XR_LOADER_INTERFACE_STRUCT_LOADER_INFO ||
      req->structType != XR_LOADER_INTERFACE_STRUCT_API_LAYER_REQUEST) return XR_ERROR_INITIALIZATION_FAILED;
  if (name && strcmp(name, LAYER_NAME)) return XR_ERROR_INITIALIZATION_FAILED;
  req->layerInterfaceVersion = XR_CURRENT_LOADER_API_LAYER_VERSION;
  req->layerApiVersion = XR_CURRENT_API_VERSION;
  req->getInstanceProcAddr = my_gipa;
  req->createApiLayerInstance = my_create_layer_instance;
  return XR_SUCCESS;
}
