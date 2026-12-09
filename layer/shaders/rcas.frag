#version 450
#extension GL_GOOGLE_include_directive : enable
// FSR 1 RCAS: sharpen the EASU output; linearize if the target is an sRGB format (it re-encodes on write)
layout(set = 0, binding = 0) uniform sampler2D src;
layout(push_constant) uniform PC { uvec4 con; ivec4 misc; } pc;  // misc.x = 1 -> output sRGB-encoded target
layout(location = 0) out vec4 o;
#define A_GPU 1
#define A_GLSL 1
#include "ffx_a.h"
#define FSR_RCAS_F 1
AF4 FsrRcasLoadF(ASU2 p) { return texelFetch(src, p, 0); }
void FsrRcasInputF(inout AF1 r, inout AF1 g, inout AF1 b) {}
#include "ffx_fsr1.h"
vec3 to_linear(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(vec3(0.04045), c)); }
void main() {
  AF3 c;
  FsrRcasF(c.r, c.g, c.b, AU2(gl_FragCoord.xy), pc.con);
  o = vec4(pc.misc.x != 0 ? to_linear(clamp(c, 0.0, 1.0)) : c, 1.0);
}
