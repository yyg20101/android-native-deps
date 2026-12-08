#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <harfbuzz/hb.h>
#include <harfbuzz/hb-subset.h>
#include <unicode/unum.h>
#include <unicode/uversion.h>

#include "include/core/SkFontMgr.h"
#include "include/core/SkImageInfo.h"
#include "include/core/SkSurface.h"
#include "include/gpu/ganesh/GrDirectContext.h"
#include "include/gpu/ganesh/gl/GrGLDirectContext.h"
#include "modules/skshaper/include/SkShaper_harfbuzz.h"
#include "modules/skunicode/include/SkUnicode_icu.h"

extern "C" __attribute__((visibility("default"))) int android_native_deps_link_probe() {
    EGLDisplay display = eglGetDisplay(EGL_DEFAULT_DISPLAY);
    const auto* gl_version = glGetString(GL_VERSION);
    auto raster = SkSurfaces::Raster(SkImageInfo::MakeN32Premul(1, 1));
    auto gpu = GrDirectContexts::MakeGL();
    auto shaper = SkShapers::HB::ShapeDontWrapOrReorder(SkUnicodes::ICU::Make(), nullptr);
    hb_buffer_t* buffer = hb_buffer_create();
    hb_buffer_destroy(buffer);
    hb_subset_input_t* subset = hb_subset_input_create_or_fail();
    hb_subset_input_destroy(subset);
    UVersionInfo version;
    u_getVersion(version);
    UErrorCode error = U_ZERO_ERROR;
    UNumberFormat* number = unum_open(UNUM_DECIMAL, nullptr, 0, "en", nullptr, &error);
    unum_close(number);
    return (display != EGL_NO_DISPLAY) + (gl_version != nullptr) + bool(raster) +
           bool(gpu) + bool(shaper) + version[0] + U_SUCCESS(error);
}
