// fsr.c — FSR 1 upscaling inside the linux-vr-bench OpenXR layer (Vulkan sessions only).
//
// With FSR_RATIO=<r> (e.g. 1.333), every single-layer color swapchain the app creates is replaced by a
// proxy: the app gets our own images at the size it asked for, and the runtime gets a swapchain r times
// larger. At xrEndFrame each released proxy image is upscaled with EASU + RCAS into the runtime image,
// and the layer's swapchain/imageRect are rewritten. The app keeps rendering at the low resolution.
//   XRBENCH_FSR_RATIO      output/input size ratio (> 1.01 enables FSR)
//   XRBENCH_FSR_SHARPNESS  RCAS sharpness in stops, 0 = sharpest (default 0.25)
//   XRBENCH_FSR_DUMP       frame number at which to write src/out PPM images next to $XRBENCH_LOG
#define XR_USE_GRAPHICS_API_VULKAN
#include <vulkan/vulkan.h>
#include <openxr/openxr.h>
#include <openxr/openxr_platform.h>
#include <dlfcn.h>
#include <math.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

void flog(const char *fmt, ...);  // xrbench_layer.c
extern PFN_xrAcquireSwapchainImage next_acq;
extern PFN_xrWaitSwapchainImage next_wimg;
extern PFN_xrReleaseSwapchainImage next_rel;
extern PFN_xrEndFrame next_end;
extern PFN_xrCreateSwapchain next_create_sc;
PFN_xrEnumerateSwapchainImages next_enum_img;
PFN_xrDestroySwapchain next_destroy_sc;

static const uint32_t vert_spv[] = {
#include "shaders/fullscreen.vert.inc"
};
static const uint32_t easu_spv[] = {
#include "shaders/easu.frag.inc"
};
static const uint32_t rcas_spv[] = {
#include "shaders/rcas.frag.inc"
};

#define MAXIMG 8
#define MIDFMT VK_FORMAT_R8G8B8A8_UNORM
typedef struct Proxy {
  struct Proxy *next;
  XrSwapchain real;
  uint32_t in_w, in_h, out_w, out_h, n, acq, rel; int released, used;
  VkFormat fmt; int srgb_fix; int proj;   // proj: last used in a projection (eye) layer
  VkImage img[MAXIMG]; VkDeviceMemory mem[MAXIMG]; VkImageView view[MAXIMG]; VkDescriptorSet ds[MAXIMG];
  uint32_t rn, ridx; VkImage rimg[MAXIMG]; VkImageView rview[MAXIMG]; VkFramebuffer rfb[MAXIMG];
  VkImage mid; VkDeviceMemory mid_mem; VkImageView mid_view; VkFramebuffer mid_fb; VkDescriptorSet mid_ds;
  VkPipeline rcas;
} Proxy;

static float ratio, sharpness = 0.25f; static long dump_at = -1, dump_every, frame_no;
static pthread_mutex_t fmu = PTHREAD_MUTEX_INITIALIZER;
static Proxy *proxies;
// Vulkan state from the session's graphics binding
static VkInstance vi; static VkPhysicalDevice vpd; static VkDevice vd; static VkQueue vq; static uint32_t vqf;
static int vk_ok;
static VkRenderPass rp_easu; static VkPipeline pl_easu; static VkPipelineLayout pll; static VkDescriptorSetLayout dsl;
static VkDescriptorPool dpool; static VkSampler samp; static VkCommandPool cpool;
static VkShaderModule sm_vert, sm_easu, sm_rcas;
#define RING 3
static VkCommandBuffer cbs[RING]; static VkFence fences[RING]; static unsigned ring;
static struct { VkFormat f; VkRenderPass rp; VkPipeline pl; } rcas_cache[4]; static int nrcas;

#define VKF(X) X(vkGetDeviceQueue) X(vkCreateImage) X(vkDestroyImage) X(vkGetImageMemoryRequirements) \
  X(vkAllocateMemory) X(vkFreeMemory) X(vkBindImageMemory) X(vkCreateImageView) X(vkDestroyImageView) \
  X(vkCreateRenderPass) X(vkCreateFramebuffer) X(vkDestroyFramebuffer) X(vkCreateShaderModule) \
  X(vkCreateGraphicsPipelines) X(vkCreatePipelineLayout) X(vkCreateDescriptorSetLayout) X(vkCreateDescriptorPool) \
  X(vkAllocateDescriptorSets) X(vkFreeDescriptorSets) X(vkUpdateDescriptorSets) X(vkCreateSampler) X(vkCreateCommandPool) \
  X(vkAllocateCommandBuffers) X(vkBeginCommandBuffer) X(vkEndCommandBuffer) X(vkResetCommandBuffer) \
  X(vkCmdPipelineBarrier) X(vkCmdBeginRenderPass) X(vkCmdEndRenderPass) X(vkCmdBindPipeline) \
  X(vkCmdBindDescriptorSets) X(vkCmdPushConstants) X(vkCmdSetViewport) X(vkCmdSetScissor) X(vkCmdDraw) \
  X(vkCmdCopyImageToBuffer) X(vkQueueSubmit) X(vkCreateFence) X(vkWaitForFences) X(vkResetFences) \
  X(vkCreateBuffer) X(vkDestroyBuffer) X(vkGetBufferMemoryRequirements) X(vkBindBufferMemory) X(vkMapMemory) \
  X(vkDeviceWaitIdle)
#define DECL(n) static PFN_##n p_##n;
VKF(DECL)
static PFN_vkGetPhysicalDeviceMemoryProperties p_vkGetPhysicalDeviceMemoryProperties;

int fsr_enabled(void) {
  static int init;
  if (!init) {
    init = 1;
    const char *r = getenv("XRBENCH_FSR_RATIO"), *s = getenv("XRBENCH_FSR_SHARPNESS"), *d = getenv("XRBENCH_FSR_DUMP");
    ratio = r ? strtof(r, NULL) : 0;
    if (ratio > 2.0f) ratio = 2.0f;
    if (s) sharpness = strtof(s, NULL);
    if (d) dump_at = strtol(d, NULL, 10);
    const char *de = getenv("XRBENCH_FSR_DUMP_EVERY");     // also write the upscaled image every N frames (small, for watching)
    if (de) dump_every = strtol(de, NULL, 10);
    if (ratio > 1.01f) flog("# fsr: ratio %.3f sharpness %.2f\n", ratio, sharpness);
  }
  return ratio > 1.01f;
}

static uint32_t memtype(uint32_t bits, VkMemoryPropertyFlags want) {
  VkPhysicalDeviceMemoryProperties mp; p_vkGetPhysicalDeviceMemoryProperties(vpd, &mp);
  for (uint32_t i = 0; i < mp.memoryTypeCount; i++)
    if ((bits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & want) == want) return i;
  return 0;
}
static VkShaderModule shader(const uint32_t *code, size_t size) {
  VkShaderModuleCreateInfo ci = {VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO, .codeSize = size, .pCode = code};
  VkShaderModule m = VK_NULL_HANDLE; p_vkCreateShaderModule(vd, &ci, NULL, &m); return m;
}
static VkRenderPass renderpass(VkFormat f, VkAttachmentLoadOp load, VkImageLayout final) {
  VkAttachmentDescription a = {0, f, VK_SAMPLE_COUNT_1_BIT, load, VK_ATTACHMENT_STORE_OP_STORE,
    VK_ATTACHMENT_LOAD_OP_DONT_CARE, VK_ATTACHMENT_STORE_OP_DONT_CARE, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL, final};
  VkAttachmentReference ref = {0, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
  VkSubpassDescription sp = {0, VK_PIPELINE_BIND_POINT_GRAPHICS, .colorAttachmentCount = 1, .pColorAttachments = &ref};
  VkRenderPassCreateInfo ci = {VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO, .attachmentCount = 1, .pAttachments = &a,
    .subpassCount = 1, .pSubpasses = &sp};
  VkRenderPass rp = VK_NULL_HANDLE; p_vkCreateRenderPass(vd, &ci, NULL, &rp); return rp;
}
static VkPipeline pipeline(VkRenderPass rp, VkShaderModule frag) {
  VkPipelineShaderStageCreateInfo st[2] = {
    {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_VERTEX_BIT, .module = sm_vert, .pName = "main"},
    {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_FRAGMENT_BIT, .module = frag, .pName = "main"}};
  VkPipelineVertexInputStateCreateInfo vin = {VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
  VkPipelineInputAssemblyStateCreateInfo ia = {VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO,
    .topology = VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST};
  VkPipelineViewportStateCreateInfo vp = {VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO, .viewportCount = 1, .scissorCount = 1};
  VkPipelineRasterizationStateCreateInfo rs = {VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO,
    .polygonMode = VK_POLYGON_MODE_FILL, .cullMode = VK_CULL_MODE_NONE, .lineWidth = 1.0f};
  VkPipelineMultisampleStateCreateInfo ms = {VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO,
    .rasterizationSamples = VK_SAMPLE_COUNT_1_BIT};
  VkPipelineColorBlendAttachmentState cba = {.colorWriteMask = 0xF};
  VkPipelineColorBlendStateCreateInfo cb = {VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO, .attachmentCount = 1, .pAttachments = &cba};
  VkDynamicState dyn[2] = {VK_DYNAMIC_STATE_VIEWPORT, VK_DYNAMIC_STATE_SCISSOR};
  VkPipelineDynamicStateCreateInfo ds = {VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO, .dynamicStateCount = 2, .pDynamicStates = dyn};
  VkGraphicsPipelineCreateInfo ci = {VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO, .stageCount = 2, .pStages = st,
    .pVertexInputState = &vin, .pInputAssemblyState = &ia, .pViewportState = &vp, .pRasterizationState = &rs,
    .pMultisampleState = &ms, .pColorBlendState = &cb, .pDynamicState = &ds, .layout = pll, .renderPass = rp};
  VkPipeline p = VK_NULL_HANDLE; p_vkCreateGraphicsPipelines(vd, VK_NULL_HANDLE, 1, &ci, NULL, &p); return p;
}

// Called from xrCreateSession with the app's graphics binding chain.
void fsr_session(const void *chain) {
  if (!fsr_enabled()) return;
  const XrGraphicsBindingVulkanKHR *b = chain;
  while (b && b->type != XR_TYPE_GRAPHICS_BINDING_VULKAN_KHR) b = b->next;
  if (!b) { flog("# fsr: session is not Vulkan, disabled\n"); ratio = 0; return; }
  void *lib = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
  PFN_vkGetInstanceProcAddr gipa = lib ? (PFN_vkGetInstanceProcAddr)dlsym(lib, "vkGetInstanceProcAddr") : NULL;
  if (!gipa) { flog("# fsr: no libvulkan, disabled\n"); ratio = 0; return; }
  vi = b->instance; vpd = b->physicalDevice; vd = b->device; vqf = b->queueFamilyIndex;
  PFN_vkGetDeviceProcAddr gdpa = (PFN_vkGetDeviceProcAddr)gipa(vi, "vkGetDeviceProcAddr");
  p_vkGetPhysicalDeviceMemoryProperties = (PFN_vkGetPhysicalDeviceMemoryProperties)gipa(vi, "vkGetPhysicalDeviceMemoryProperties");
  int missing = !gdpa || !p_vkGetPhysicalDeviceMemoryProperties;
#define LOAD(n) if (!missing && !(p_##n = (PFN_##n)gdpa(vd, #n))) { flog("# fsr: missing %s\n", #n); missing = 1; }
  VKF(LOAD)
  if (missing) { ratio = 0; return; }
  p_vkGetDeviceQueue(vd, vqf, b->queueIndex, &vq);

  sm_vert = shader(vert_spv, sizeof vert_spv); sm_easu = shader(easu_spv, sizeof easu_spv); sm_rcas = shader(rcas_spv, sizeof rcas_spv);
  VkDescriptorSetLayoutBinding bind = {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_FRAGMENT_BIT};
  VkDescriptorSetLayoutCreateInfo dci = {VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO, .bindingCount = 1, .pBindings = &bind};
  p_vkCreateDescriptorSetLayout(vd, &dci, NULL, &dsl);
  VkPushConstantRange pcr = {VK_SHADER_STAGE_FRAGMENT_BIT, 0, 96};
  VkPipelineLayoutCreateInfo lci = {VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO, .setLayoutCount = 1, .pSetLayouts = &dsl,
    .pushConstantRangeCount = 1, .pPushConstantRanges = &pcr};
  p_vkCreatePipelineLayout(vd, &lci, NULL, &pll);
  VkDescriptorPoolSize ps = {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 128};
  VkDescriptorPoolCreateInfo pci = {VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
    .flags = VK_DESCRIPTOR_POOL_CREATE_FREE_DESCRIPTOR_SET_BIT, .maxSets = 128, .poolSizeCount = 1, .pPoolSizes = &ps};
  p_vkCreateDescriptorPool(vd, &pci, NULL, &dpool);
  VkSamplerCreateInfo sci = {VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO, .magFilter = VK_FILTER_LINEAR, .minFilter = VK_FILTER_LINEAR,
    .addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE, .addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
    .addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE, .maxLod = 0};
  p_vkCreateSampler(vd, &sci, NULL, &samp);
  VkCommandPoolCreateInfo cpi = {VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
    .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT, .queueFamilyIndex = vqf};
  p_vkCreateCommandPool(vd, &cpi, NULL, &cpool);
  VkCommandBufferAllocateInfo cai = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = cpool,
    .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = RING};
  p_vkAllocateCommandBuffers(vd, &cai, cbs);
  for (int i = 0; i < RING; i++) {
    VkFenceCreateInfo fci = {VK_STRUCTURE_TYPE_FENCE_CREATE_INFO, .flags = VK_FENCE_CREATE_SIGNALED_BIT};
    p_vkCreateFence(vd, &fci, NULL, &fences[i]);
  }
  rp_easu = renderpass(MIDFMT, VK_ATTACHMENT_LOAD_OP_DONT_CARE, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
  pl_easu = pipeline(rp_easu, sm_easu);
  vk_ok = pl_easu != VK_NULL_HANDLE;
  flog("# fsr: Vulkan session %s\n", vk_ok ? "ready" : "pipeline creation failed");
  if (!vk_ok) ratio = 0;
}

static VkFormat unorm_of(VkFormat f) {
  switch (f) {
  case VK_FORMAT_R8G8B8A8_SRGB: return VK_FORMAT_R8G8B8A8_UNORM;
  case VK_FORMAT_B8G8R8A8_SRGB: return VK_FORMAT_B8G8R8A8_UNORM;
  case VK_FORMAT_A8B8G8R8_SRGB_PACK32: return VK_FORMAT_A8B8G8R8_UNORM_PACK32;
  default: return VK_FORMAT_UNDEFINED;
  }
}
static VkImageView make_view(VkImage img, VkFormat f) {
  VkImageViewCreateInfo ci = {VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO, .image = img, .viewType = VK_IMAGE_VIEW_TYPE_2D,
    .format = f, .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1}};
  VkImageView v = VK_NULL_HANDLE; p_vkCreateImageView(vd, &ci, NULL, &v); return v;
}
static VkImage make_image(uint32_t w, uint32_t h, VkFormat f, VkImageUsageFlags usage, VkImageCreateFlags flags, VkDeviceMemory *mem) {
  VkImageCreateInfo ci = {VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .flags = flags, .imageType = VK_IMAGE_TYPE_2D, .format = f,
    .extent = {w, h, 1}, .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT,
    .tiling = VK_IMAGE_TILING_OPTIMAL, .usage = usage, .initialLayout = VK_IMAGE_LAYOUT_UNDEFINED};
  VkImage img = VK_NULL_HANDLE;
  if (p_vkCreateImage(vd, &ci, NULL, &img) != VK_SUCCESS) return VK_NULL_HANDLE;
  VkMemoryRequirements mr; p_vkGetImageMemoryRequirements(vd, img, &mr);
  VkMemoryAllocateInfo ai = {VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = mr.size,
    .memoryTypeIndex = memtype(mr.memoryTypeBits, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT)};
  p_vkAllocateMemory(vd, &ai, NULL, mem);
  p_vkBindImageMemory(vd, img, *mem, 0);
  return img;
}
static VkDescriptorSet make_ds(VkImageView v) {
  VkDescriptorSetAllocateInfo ai = {VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO, .descriptorPool = dpool,
    .descriptorSetCount = 1, .pSetLayouts = &dsl};
  VkDescriptorSet ds = VK_NULL_HANDLE; p_vkAllocateDescriptorSets(vd, &ai, &ds);
  VkDescriptorImageInfo ii = {samp, v, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
  VkWriteDescriptorSet w = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = ds, .descriptorCount = 1,
    .descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, .pImageInfo = &ii};
  p_vkUpdateDescriptorSets(vd, 1, &w, 0, NULL);
  return ds;
}
static VkFramebuffer make_fb(VkRenderPass rp, VkImageView v, uint32_t w, uint32_t h) {
  VkFramebufferCreateInfo ci = {VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO, .renderPass = rp, .attachmentCount = 1,
    .pAttachments = &v, .width = w, .height = h, .layers = 1};
  VkFramebuffer fb = VK_NULL_HANDLE; p_vkCreateFramebuffer(vd, &ci, NULL, &fb); return fb;
}
static void barrier(VkCommandBuffer cb, VkImage img, VkImageLayout from, VkImageLayout to,
                    VkPipelineStageFlags ss, VkAccessFlags sa, VkPipelineStageFlags ds, VkAccessFlags da) {
  VkImageMemoryBarrier b = {VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER, .srcAccessMask = sa, .dstAccessMask = da,
    .oldLayout = from, .newLayout = to, .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
    .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .image = img, .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1}};
  p_vkCmdPipelineBarrier(cb, ss, ds, 0, 0, NULL, 0, NULL, 1, &b);
}
static VkCommandBuffer begin_cb(void) {
  unsigned i = ring++ % RING;
  p_vkWaitForFences(vd, 1, &fences[i], VK_TRUE, UINT64_MAX);
  p_vkResetFences(vd, 1, &fences[i]);
  p_vkResetCommandBuffer(cbs[i], 0);
  VkCommandBufferBeginInfo bi = {VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO, .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
  p_vkBeginCommandBuffer(cbs[i], &bi);
  return cbs[i];
}
static VkFence submit_cb(VkCommandBuffer cb) {
  unsigned i = (ring - 1) % RING;
  p_vkEndCommandBuffer(cb);
  VkSubmitInfo si = {VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &cb};
  VkResult r = p_vkQueueSubmit(vq, 1, &si, fences[i]);
  if (r != VK_SUCCESS) flog("# fsr: vkQueueSubmit -> %d\n", r);
  return fences[i];
}
static VkPipeline rcas_pipeline(VkFormat f, VkRenderPass *rp) {
  for (int i = 0; i < nrcas; i++) if (rcas_cache[i].f == f) { *rp = rcas_cache[i].rp; return rcas_cache[i].pl; }
  if (nrcas == 4) return VK_NULL_HANDLE;
  VkRenderPass r = renderpass(f, VK_ATTACHMENT_LOAD_OP_LOAD, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL);
  VkPipeline p = pipeline(r, sm_rcas);
  rcas_cache[nrcas].f = f; rcas_cache[nrcas].rp = r; rcas_cache[nrcas].pl = p; nrcas++;
  *rp = r; return p;
}
static Proxy *find(XrSwapchain sc) {
  for (Proxy *p = proxies; p; p = p->next) if ((XrSwapchain)(uintptr_t)p == sc) return p;
  return NULL;
}

// XRBENCH_FSR_ONLY="1920x1080,..." limits proxying to swapchains of those sizes (e.g. only a game's
// menu layer, to watch it with XRBENCH_FSR_DUMP_EVERY without touching the eye buffers)
static int size_allowed(uint32_t w, uint32_t h) {
  const char *only = getenv("XRBENCH_FSR_ONLY");
  if (!only || !*only) return 1;
  char want[32]; snprintf(want, sizeof want, "%ux%u", w, h);
  for (const char *c = only; c && *c; c = strchr(c, ',') ? strchr(c, ',') + 1 : NULL) {
    size_t n = strcspn(c, ",");
    if (n == strlen(want) && !strncmp(c, want, n)) return 1;
  }
  return 0;
}

XrResult fsr_create_swapchain(XrSession s, const XrSwapchainCreateInfo *ci, XrSwapchain *out) {
  // OpenComposite asks only for TRANSFER_DST (it copies the game's eye texture in)
  if (!vk_ok || !size_allowed(ci->width, ci->height) || !(ci->usageFlags & (XR_SWAPCHAIN_USAGE_COLOR_ATTACHMENT_BIT | XR_SWAPCHAIN_USAGE_TRANSFER_DST_BIT)) ||
      (ci->usageFlags & XR_SWAPCHAIN_USAGE_DEPTH_STENCIL_ATTACHMENT_BIT) || ci->arraySize != 1 || ci->faceCount != 1 ||
      ci->mipCount != 1 || ci->sampleCount != 1 || ci->width < 512)
    return next_create_sc(s, ci, out);
  Proxy *p = calloc(1, sizeof *p);
  p->in_w = ci->width; p->in_h = ci->height;
  p->out_w = (uint32_t)lroundf(ci->width * ratio); p->out_h = (uint32_t)lroundf(ci->height * ratio);
  p->fmt = (VkFormat)ci->format;
  VkFormat unorm = unorm_of(p->fmt);
  p->srgb_fix = unorm != VK_FORMAT_UNDEFINED;
  VkRenderPass rrp;
  p->rcas = rcas_pipeline(p->fmt, &rrp);
  XrSwapchainCreateInfo rci = *ci;
  rci.width = p->out_w; rci.height = p->out_h;
  rci.usageFlags = XR_SWAPCHAIN_USAGE_COLOR_ATTACHMENT_BIT | XR_SWAPCHAIN_USAGE_SAMPLED_BIT | XR_SWAPCHAIN_USAGE_TRANSFER_SRC_BIT;
  XrResult r = p->rcas ? next_create_sc(s, &rci, &p->real) : XR_ERROR_RUNTIME_FAILURE;
  if (XR_FAILED(r)) { flog("# fsr: runtime swapchain %ux%u failed (%d), passing through\n", p->out_w, p->out_h, r); free(p); return next_create_sc(s, ci, out); }
  XrSwapchainImageVulkanKHR ri[MAXIMG];
  for (int i = 0; i < MAXIMG; i++) ri[i] = (XrSwapchainImageVulkanKHR){XR_TYPE_SWAPCHAIN_IMAGE_VULKAN_KHR};
  next_enum_img(p->real, MAXIMG, &p->rn, (XrSwapchainImageBaseHeader *)ri);
  for (uint32_t i = 0; i < p->rn; i++) {
    p->rimg[i] = ri[i].image;
    p->rview[i] = make_view(p->rimg[i], p->fmt);
    p->rfb[i] = make_fb(rrp, p->rview[i], p->out_w, p->out_h);
  }
  // app-facing images: same format and usage the app asked for, plus sampling through a UNORM view
  VkImageUsageFlags usage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT | VK_IMAGE_USAGE_SAMPLED_BIT |
                            VK_IMAGE_USAGE_TRANSFER_SRC_BIT | VK_IMAGE_USAGE_TRANSFER_DST_BIT;
  if (ci->usageFlags & XR_SWAPCHAIN_USAGE_UNORDERED_ACCESS_BIT) usage |= VK_IMAGE_USAGE_STORAGE_BIT;
  p->n = 3;
  VkCommandBuffer cb = begin_cb();
  for (uint32_t i = 0; i < p->n; i++) {
    p->img[i] = make_image(p->in_w, p->in_h, p->fmt, usage, p->srgb_fix ? VK_IMAGE_CREATE_MUTABLE_FORMAT_BIT : 0, &p->mem[i]);
    p->view[i] = make_view(p->img[i], p->srgb_fix ? unorm : p->fmt);
    p->ds[i] = make_ds(p->view[i]);
    barrier(cb, p->img[i], VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL,
            VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, 0, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, 0);
  }
  p->mid = make_image(p->out_w, p->out_h, MIDFMT, VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT | VK_IMAGE_USAGE_SAMPLED_BIT, 0, &p->mid_mem);
  p->mid_view = make_view(p->mid, MIDFMT);
  p->mid_fb = make_fb(rp_easu, p->mid_view, p->out_w, p->out_h);
  p->mid_ds = make_ds(p->mid_view);
  VkFence f = submit_cb(cb);
  p_vkWaitForFences(vd, 1, &f, VK_TRUE, UINT64_MAX);
  pthread_mutex_lock(&fmu); p->next = proxies; proxies = p; pthread_mutex_unlock(&fmu);
  *out = (XrSwapchain)(uintptr_t)p;
  flog("# fsr: proxy swapchain app %ux%u -> runtime %ux%u format %d (%u runtime images)\n",
       p->in_w, p->in_h, p->out_w, p->out_h, p->fmt, p->rn);
  return XR_SUCCESS;
}

int fsr_is_proxy(XrSwapchain sc) { pthread_mutex_lock(&fmu); Proxy *p = find(sc); pthread_mutex_unlock(&fmu); return p != NULL; }

XrResult fsr_enum_images(XrSwapchain sc, uint32_t cap, uint32_t *count, XrSwapchainImageBaseHeader *imgs) {
  pthread_mutex_lock(&fmu); Proxy *p = find(sc); pthread_mutex_unlock(&fmu);
  if (!p) return next_enum_img(sc, cap, count, imgs);
  *count = p->n;
  if (!cap) return XR_SUCCESS;
  if (cap < p->n) return XR_ERROR_SIZE_INSUFFICIENT;
  XrSwapchainImageVulkanKHR *v = (XrSwapchainImageVulkanKHR *)imgs;
  for (uint32_t i = 0; i < p->n; i++) v[i].image = p->img[i];
  return XR_SUCCESS;
}
XrResult fsr_acquire(XrSwapchain sc, uint32_t *idx) {
  Proxy *p = (Proxy *)(uintptr_t)sc; *idx = p->acq; p->acq = (p->acq + 1) % p->n; return XR_SUCCESS;
}
XrResult fsr_release(XrSwapchain sc) {
  Proxy *p = (Proxy *)(uintptr_t)sc; p->rel = (p->acq + p->n - 1) % p->n; p->released = 1; return XR_SUCCESS;
}
XrResult fsr_destroy(XrSwapchain sc) {
  pthread_mutex_lock(&fmu);
  Proxy **pp = &proxies;
  while (*pp && (XrSwapchain)(uintptr_t)*pp != sc) pp = &(*pp)->next;
  Proxy *p = *pp;
  if (p) *pp = p->next;
  pthread_mutex_unlock(&fmu);
  if (!p) return next_destroy_sc(sc);
  p_vkDeviceWaitIdle(vd);
  for (uint32_t i = 0; i < p->n; i++) {
    p_vkFreeDescriptorSets(vd, dpool, 1, &p->ds[i]); p_vkDestroyImageView(vd, p->view[i], NULL);
    p_vkDestroyImage(vd, p->img[i], NULL); p_vkFreeMemory(vd, p->mem[i], NULL);
  }
  for (uint32_t i = 0; i < p->rn; i++) { p_vkDestroyFramebuffer(vd, p->rfb[i], NULL); p_vkDestroyImageView(vd, p->rview[i], NULL); }
  p_vkFreeDescriptorSets(vd, dpool, 1, &p->mid_ds); p_vkDestroyFramebuffer(vd, p->mid_fb, NULL);
  p_vkDestroyImageView(vd, p->mid_view, NULL); p_vkDestroyImage(vd, p->mid, NULL); p_vkFreeMemory(vd, p->mid_mem, NULL);
  XrResult r = next_destroy_sc(p->real);
  free(p);
  return r;
}

static uint32_t fbits(float f) { uint32_t u; memcpy(&u, &f, 4); return u; }

// Upscale one view: rect `in` of proxy image p->rel into rect `o` of runtime image p->ridx.
static void record_view(VkCommandBuffer cb, Proxy *p, XrRect2Di in, XrRect2Di o) {
  struct { uint32_t con[16]; int32_t off[4]; float clampr[4]; } pc = {{0}};
  float iw = in.extent.width, ih = in.extent.height, ow = o.extent.width, oh = o.extent.height;
  float rw = 1.0f / p->in_w, rh = 1.0f / p->in_h;
  pc.con[0] = fbits(iw / ow); pc.con[1] = fbits(ih / oh);
  pc.con[2] = fbits(0.5f * iw / ow - 0.5f + in.offset.x); pc.con[3] = fbits(0.5f * ih / oh - 0.5f + in.offset.y);
  pc.con[4] = fbits(rw); pc.con[5] = fbits(rh); pc.con[6] = fbits(rw); pc.con[7] = fbits(-rh);
  pc.con[8] = fbits(-rw); pc.con[9] = fbits(2 * rh); pc.con[10] = fbits(rw); pc.con[11] = fbits(2 * rh);
  pc.con[12] = fbits(0); pc.con[13] = fbits(4 * rh);
  pc.off[0] = o.offset.x; pc.off[1] = o.offset.y;
  // a gather at u covers texels floor(u*W - 0.5) and +1: keep both inside [offset, offset + extent)
  pc.clampr[0] = (in.offset.x + 1.0f) * rw; pc.clampr[1] = (in.offset.y + 1.0f) * rh;
  pc.clampr[2] = (in.offset.x + iw - 1.0f) * rw; pc.clampr[3] = (in.offset.y + ih - 1.0f) * rh;
  VkViewport vp = {o.offset.x, o.offset.y, ow, oh, 0, 1};
  VkRect2D sc = {{o.offset.x, o.offset.y}, {o.extent.width, o.extent.height}};
  VkRect2D full = {{0, 0}, {p->out_w, p->out_h}};

  barrier(cb, p->mid, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL,
          VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT, 0, VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT, VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT);
  VkRenderPassBeginInfo rb = {VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO, .renderPass = rp_easu, .framebuffer = p->mid_fb, .renderArea = full};
  p_vkCmdBeginRenderPass(cb, &rb, VK_SUBPASS_CONTENTS_INLINE);
  p_vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, pl_easu);
  p_vkCmdBindDescriptorSets(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, pll, 0, 1, &p->ds[p->rel], 0, NULL);
  p_vkCmdPushConstants(cb, pll, VK_SHADER_STAGE_FRAGMENT_BIT, 0, sizeof pc, &pc);
  p_vkCmdSetViewport(cb, 0, 1, &vp); p_vkCmdSetScissor(cb, 0, 1, &sc);
  p_vkCmdDraw(cb, 3, 1, 0, 0);
  p_vkCmdEndRenderPass(cb);
  barrier(cb, p->mid, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL,
          VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT, VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT,
          VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT);

  struct { uint32_t con[4]; int32_t misc[4]; } rc = {{fbits(exp2f(-sharpness)), 0, 0, 0}, {p->srgb_fix, 0, 0, 0}};
  VkRenderPass rrp; rcas_pipeline(p->fmt, &rrp);
  rb.renderPass = rrp; rb.framebuffer = p->rfb[p->ridx];
  p_vkCmdBeginRenderPass(cb, &rb, VK_SUBPASS_CONTENTS_INLINE);
  p_vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, p->rcas);
  p_vkCmdBindDescriptorSets(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, pll, 0, 1, &p->mid_ds, 0, NULL);
  p_vkCmdPushConstants(cb, pll, VK_SHADER_STAGE_FRAGMENT_BIT, 0, sizeof rc, &rc);
  p_vkCmdSetViewport(cb, 0, 1, &vp); p_vkCmdSetScissor(cb, 0, 1, &sc);
  p_vkCmdDraw(cb, 3, 1, 0, 0);
  p_vkCmdEndRenderPass(cb);
}

// --- one-off image dump (FSR_DUMP) to check the output visually ---------------------------------
typedef struct { VkBuffer buf; VkDeviceMemory mem; uint32_t w, h; VkFormat f; const char *name; int small, idx; } Dump;
static void dump_record(VkCommandBuffer cb, Dump *d, VkImage img, VkImageLayout layout) {
  VkBufferCreateInfo bi = {VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = (VkDeviceSize)d->w * d->h * 4,
    .usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT};
  p_vkCreateBuffer(vd, &bi, NULL, &d->buf);
  VkMemoryRequirements mr; p_vkGetBufferMemoryRequirements(vd, d->buf, &mr);
  VkMemoryAllocateInfo ai = {VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = mr.size,
    .memoryTypeIndex = memtype(mr.memoryTypeBits, VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT)};
  p_vkAllocateMemory(vd, &ai, NULL, &d->mem); p_vkBindBufferMemory(vd, d->buf, d->mem, 0);
  barrier(cb, img, layout, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_WRITE_BIT,
          VK_PIPELINE_STAGE_TRANSFER_BIT, VK_ACCESS_TRANSFER_READ_BIT);
  VkBufferImageCopy c = {.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1}, .imageExtent = {d->w, d->h, 1}};
  p_vkCmdCopyImageToBuffer(cb, img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, d->buf, 1, &c);
  barrier(cb, img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, layout, VK_PIPELINE_STAGE_TRANSFER_BIT, 0,
          VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_READ_BIT | VK_ACCESS_MEMORY_WRITE_BIT);
}
static void dump_write(Dump *d) {
  const char *log = getenv("XRBENCH_LOG");
  char path[4096];
  if (d->small) snprintf(path, sizeof path, "%s.f%06ld-%d.ppm", log ? log : "/tmp/fsr", frame_no, d->idx);
  else snprintf(path, sizeof path, "%s.%s.ppm", log ? log : "/tmp/fsr", d->name);
  unsigned char *px; p_vkMapMemory(vd, d->mem, 0, VK_WHOLE_SIZE, 0, (void **)&px);
  FILE *f = fopen(path, "wb");
  if (f) {
    int bgr = d->f == VK_FORMAT_B8G8R8A8_SRGB || d->f == VK_FORMAT_B8G8R8A8_UNORM;
    uint32_t step = d->small ? d->small : 1, ow = d->w / step, oh = d->h / step;   // small: every Nth pixel
    fprintf(f, "P6\n%u %u\n255\n", ow, oh);
    for (uint32_t y = 0; y < oh; y++)
      for (uint32_t x = 0; x < ow; x++) {
        size_t i = (size_t)y * step * d->w + (size_t)x * step;
        unsigned char rgb[3] = {px[i * 4 + (bgr ? 2 : 0)], px[i * 4 + 1], px[i * 4 + (bgr ? 0 : 2)]};
        fwrite(rgb, 1, 3, f);
      }
    fclose(f);
  }
  flog("# fsr: dumped %s\n", path);
  p_vkDestroyBuffer(vd, d->buf, NULL); p_vkFreeMemory(vd, d->mem, NULL);
}

// periodic dumps stop once "$XRBENCH_LOG.nowatch" exists (checked once per dump interval)
static int watching(void) {
  static long checked = -1; static int on = 1;
  if (checked != frame_no) {
    checked = frame_no;
    const char *log = getenv("XRBENCH_LOG"); char path[4096];
    snprintf(path, sizeof path, "%s.nowatch", log ? log : "/tmp/fsr");
    on = access(path, F_OK) != 0;
  }
  return on;
}

// XRBENCH_FSR_DUMP_STEP for eye layers, once $XRBENCH_LOG.full exists (so menu-time snapshots stay small and cheap)
static int full_step(void) {
  static int step = -1;
  if (step < 0) { const char *e = getenv("XRBENCH_FSR_DUMP_STEP"); step = e ? atoi(e) : 0; }
  if (step <= 0) return 0;
  const char *log = getenv("XRBENCH_LOG"); char path[4096];
  snprintf(path, sizeof path, "%s.full", log ? log : "/tmp/fsr");
  return access(path, F_OK) == 0 ? step : 0;
}

// Rewrite projection/quad layers that use proxy swapchains; returns next_end's result.
XrResult fsr_end_frame(XrSession s, const XrFrameEndInfo *info) {
  frame_no++;
  if (!vk_ok || !proxies || !info->layerCount) return next_end(s, info);
  uint32_t nl = info->layerCount;
  const XrCompositionLayerBaseHeader *layers[16];
  XrCompositionLayerProjection proj[16]; XrCompositionLayerProjectionView views[16][4]; XrCompositionLayerQuad quad[16];
  if (nl > 16) return next_end(s, info);
  Proxy *used[16]; int nused = 0;
  VkCommandBuffer cb = VK_NULL_HANDLE;
  Dump dump[16]; int ndump = 0;
  pthread_mutex_lock(&fmu);
  for (Proxy *p = proxies; p; p = p->next) p->used = 0;
  for (uint32_t l = 0; l < nl; l++) {
    layers[l] = info->layers[l];
    XrSwapchainSubImage *subs[4]; int nsub = 0;
    if (info->layers[l]->type == XR_TYPE_COMPOSITION_LAYER_PROJECTION) {
      proj[l] = *(const XrCompositionLayerProjection *)info->layers[l];
      if (proj[l].viewCount > 4) continue;
      for (uint32_t v = 0; v < proj[l].viewCount; v++) { views[l][v] = proj[l].views[v]; subs[nsub++] = &views[l][v].subImage; }
      proj[l].views = views[l];
      layers[l] = (const XrCompositionLayerBaseHeader *)&proj[l];
    } else if (info->layers[l]->type == XR_TYPE_COMPOSITION_LAYER_QUAD) {
      quad[l] = *(const XrCompositionLayerQuad *)info->layers[l];
      subs[nsub++] = &quad[l].subImage;
      layers[l] = (const XrCompositionLayerBaseHeader *)&quad[l];
    }
    for (int k = 0; k < nsub; k++) {
      Proxy *p = find(subs[k]->swapchain);
      if (!p || !p->released) continue;
      if (!cb) cb = begin_cb();
      if (!p->used) {
        XrSwapchainImageWaitInfo wi = {XR_TYPE_SWAPCHAIN_IMAGE_WAIT_INFO, .timeout = XR_INFINITE_DURATION};
        if (XR_FAILED(next_acq(p->real, NULL, &p->ridx)) || XR_FAILED(next_wimg(p->real, &wi))) continue;
        p->used = 1; used[nused++] = p;
        barrier(cb, p->img[p->rel], VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL,
                VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_WRITE_BIT, VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT);
      }
      XrRect2Di in = subs[k]->imageRect, o;
      o.offset.x = (int32_t)lroundf(in.offset.x * (float)p->out_w / p->in_w);
      o.offset.y = (int32_t)lroundf(in.offset.y * (float)p->out_h / p->in_h);
      o.extent.width = (int32_t)lroundf(in.extent.width * (float)p->out_w / p->in_w);
      o.extent.height = (int32_t)lroundf(in.extent.height * (float)p->out_h / p->in_h);
      record_view(cb, p, in, o);
      subs[k]->swapchain = p->real; subs[k]->imageRect = o;
      p->proj = info->layers[l]->type == XR_TYPE_COMPOSITION_LAYER_PROJECTION;
      if (p->proj) views[l][k].next = NULL;  // drop depth info (size mismatch)
    }
  }
  for (int i = 0; i < nused; i++) {
    Proxy *p = used[i];
    if (dump_every && frame_no % dump_every == 0 && ndump < 16 && watching()) {   // every layer: eyes and overlays (menus)
      int step = full_step();    // every Nth pixel for eye layers (1 = full size); default 2, or 4 if wide
      dump[ndump] = (Dump){.w = p->out_w, .h = p->out_h, .f = p->fmt, .name = "every",
                           .small = step > 0 && p->proj ? step : (p->out_w > 2000 ? 4 : 2), .idx = i};
      dump_record(cb, &dump[ndump], p->rimg[p->ridx], VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL);
      ndump++;
    }
    if (frame_no == dump_at && !dump_every && ndump == 0) {
      dump[0] = (Dump){.w = p->in_w, .h = p->in_h, .f = p->fmt, .name = "src"};
      dump_record(cb, &dump[0], p->img[p->rel], VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
      dump[1] = (Dump){.w = p->out_w, .h = p->out_h, .f = p->fmt, .name = "fsr"};
      dump_record(cb, &dump[1], p->rimg[p->ridx], VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL);
      ndump = 2;
    }
    barrier(cb, p->img[p->rel], VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL,
            VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT | VK_PIPELINE_STAGE_TRANSFER_BIT, 0,
            VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_READ_BIT | VK_ACCESS_MEMORY_WRITE_BIT);
  }
  if (cb) {
    VkFence f = submit_cb(cb);
    if (ndump) { p_vkWaitForFences(vd, 1, &f, VK_TRUE, UINT64_MAX); for (int k = 0; k < ndump; k++) dump_write(&dump[k]); }
  }
  for (int i = 0; i < nused; i++) next_rel(used[i]->real, NULL);
  pthread_mutex_unlock(&fmu);
  XrFrameEndInfo e = *info; e.layers = layers;
  return next_end(s, &e);
}
