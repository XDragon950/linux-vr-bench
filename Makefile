# Builds the OpenXR layer: layer/libxrbench_layer.so + layer/xrbench_layer.json
# Needs: gcc, glslc (shaderc), OpenXR headers (openxr-devel), Vulkan headers (vulkan-headers)
CC ?= gcc
CFLAGS ?= -O2 -Wall
L := layer
SHADERS := $(L)/shaders/fullscreen.vert.inc $(L)/shaders/easu.frag.inc $(L)/shaders/rcas.frag.inc

all: $(L)/libxrbench_layer.so $(L)/xrbench_layer.json

$(L)/shaders/%.inc: $(L)/shaders/% $(L)/ffx/ffx_a.h $(L)/ffx/ffx_fsr1.h
	glslc -O -I $(L)/ffx -mfmt=num -o $@ $<

$(L)/libxrbench_layer.so: $(L)/xrbench_layer.c $(L)/fsr.c $(L)/press.c $(SHADERS)
	$(CC) $(CFLAGS) -shared -fPIC -fvisibility=hidden -I $(L) -o $@ $(L)/xrbench_layer.c $(L)/fsr.c $(L)/press.c -lpthread -ldl -lm

$(L)/xrbench_layer.json:
	printf '%s\n' '{' '  "file_format_version": "1.0.0",' '  "api_layer": {' \
	  '    "name": "XR_APILAYER_linuxvrbench",' '    "library_path": "./libxrbench_layer.so",' \
	  '    "api_version": "1.1",' '    "implementation_version": "1",' \
	  '    "description": "linux-vr-bench: frame timing, FSR 1 upscaling, fake controller input"' '  }' '}' > $@

clean:
	rm -f $(L)/libxrbench_layer.so $(L)/xrbench_layer.json $(SHADERS)

.PHONY: all clean
