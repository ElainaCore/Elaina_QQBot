#include <dlfcn.h>
#include <node_api.h>

// Forward QQ's module descriptor to the stock Node-API registry.
extern "C" NAPI_MODULE_EXPORT void qq_magic_napi_register(napi_module *module) {
    napi_module_register(module);
}

// QQ's Electron build exports this query, stock Node may not. Each bridge
// owns a single Node environment and runs in its own process.
namespace v8 { class Isolate; }
static bool stopping = false;
static void on_cleanup(void *) {
    __atomic_store_n(&stopping, true, __ATOMIC_RELEASE);
}

namespace node {
NAPI_MODULE_EXPORT bool IsEnvironmentStopping(v8::Isolate *) {
    return __atomic_load_n(&stopping, __ATOMIC_ACQUIRE);
}
}

NAPI_MODULE_INIT() {
    // libbugly resolves its GnuTLS imports from the host process.
    if (!dlopen("libgnutls.so.30", RTLD_NOW | RTLD_GLOBAL)) {
        napi_throw_error(env, nullptr, dlerror());
        return nullptr;
    }
    if (napi_add_env_cleanup_hook(env, on_cleanup, nullptr) != napi_ok) {
        napi_throw_error(env, nullptr, "Cannot track Node environment shutdown");
        return nullptr;
    }
    return exports;
}
