#version 450
#extension GL_GOOGLE_include_directive : enable
// FSR 1 EASU: upscale the app's eye image (sampled through a UNORM view, i.e. gamma space)
layout(set = 0, binding = 0) uniform sampler2D src;
// off.xy = output rect origin; clampr = gather-centre limits (normalized) that keep taps inside the input rect
layout(push_constant) uniform PC { uvec4 con0, con1, con2, con3; ivec4 off; vec4 clampr; } pc;
layout(location = 0) out vec4 o;
#define A_GPU 1
#define A_GLSL 1
#include "ffx_a.h"
#define FSR_EASU_F 1
AF4 FsrEasuRF(AF2 p) { return textureGather(src, clamp(p, pc.clampr.xy, pc.clampr.zw), 0); }
AF4 FsrEasuGF(AF2 p) { return textureGather(src, clamp(p, pc.clampr.xy, pc.clampr.zw), 1); }
AF4 FsrEasuBF(AF2 p) { return textureGather(src, clamp(p, pc.clampr.xy, pc.clampr.zw), 2); }
#include "ffx_fsr1.h"
void main() {
  AF3 c;
  FsrEasuF(c, AU2(ivec2(gl_FragCoord.xy) - pc.off.xy), pc.con0, pc.con1, pc.con2, pc.con3);
  o = vec4(c, 1.0);
}
