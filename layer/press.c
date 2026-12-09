// press.c — fake controller button presses for unattended runs (part of the linux-vr-bench layer).
// Every action the app creates is logged as "# action <name> type <t>". When the file
// $XRBENCH_LOG.press appears ("<substring> [frames]"), boolean/float actions whose name contains
// <substring> read as pressed for [frames] frames (default 10), then released. The file is deleted.
#include <openxr/openxr.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

void flog(const char *fmt, ...);
PFN_xrCreateAction next_create_action;
PFN_xrGetActionStateBoolean next_get_bool;
PFN_xrGetActionStateFloat next_get_float;

#define MAXA 512
static struct { XrAction a; char name[XR_MAX_ACTION_NAME_SIZE]; } acts[MAXA];
static int nacts;
static pthread_mutex_t pmu = PTHREAD_MUTEX_INITIALIZER;
static char pattern[64]; static int frames_left, release_pending; static long fno;

XrResult XRAPI_CALL press_create_action(XrActionSet set, const XrActionCreateInfo *ci, XrAction *a) {
  XrResult r = next_create_action(set, ci, a);
  if (XR_SUCCEEDED(r)) {
    pthread_mutex_lock(&pmu);
    if (nacts < MAXA) { acts[nacts].a = *a; snprintf(acts[nacts].name, sizeof acts[0].name, "%s", ci->actionName); nacts++; }
    pthread_mutex_unlock(&pmu);
    flog("# action %s type %d\n", ci->actionName, (int)ci->actionType);
  }
  return r;
}
static int matches(XrAction a) {
  if (!frames_left && !release_pending) return 0;
  for (int i = 0; i < nacts; i++) if (acts[i].a == a) return strstr(acts[i].name, pattern) != NULL;
  return 0;
}
XrResult XRAPI_CALL press_get_bool(XrSession s, const XrActionStateGetInfo *gi, XrActionStateBoolean *st) {
  XrResult r = next_get_bool(s, gi, st);
  if (XR_SUCCEEDED(r) && matches(gi->action)) {
    XrBool32 want = frames_left > 0;
    st->changedSinceLastSync = st->currentState != want;
    st->currentState = want; st->isActive = XR_TRUE;
  }
  return r;
}
XrResult XRAPI_CALL press_get_float(XrSession s, const XrActionStateGetInfo *gi, XrActionStateFloat *st) {
  XrResult r = next_get_float(s, gi, st);
  if (XR_SUCCEEDED(r) && matches(gi->action)) {
    float want = frames_left > 0 ? 1.0f : 0.0f;
    st->changedSinceLastSync = st->currentState != want;
    st->currentState = want; st->isActive = XR_TRUE;
  }
  return r;
}
// called once per xrEndFrame
void press_tick(void) {
  if (release_pending && !frames_left) release_pending--;
  if (frames_left && !--frames_left) { release_pending = 3; flog("# press: released %s\n", pattern); }
  if (++fno % 15) return;
  const char *log = getenv("XRBENCH_LOG");
  if (!log) return;
  char path[4096]; snprintf(path, sizeof path, "%s.press", log);
  FILE *f = fopen(path, "r");
  if (!f) return;
  char pat[64] = ""; int n = 10;
  if (fscanf(f, "%63s %d", pat, &n) < 1) pat[0] = 0;
  fclose(f); unlink(path);
  if (!pat[0]) return;
  int hits = 0;
  for (int i = 0; i < nacts; i++) hits += strstr(acts[i].name, pat) != NULL;
  snprintf(pattern, sizeof pattern, "%s", pat); frames_left = n > 0 ? n : 10;
  flog("# press: '%s' for %d frames (%d matching actions)\n", pattern, frames_left, hits);
}
