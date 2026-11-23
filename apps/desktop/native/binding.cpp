// Minimal Godot 4.7 GDExtension adapter for a static, main-window-only operation.
#include "gdextension_interface.h"
#include "wayland_region.h"
#include <cstring>

namespace {
GDExtensionInterfaceGetProcAddress get;
GDExtensionClassLibraryPtr library;
GDExtensionInterfaceStringNameNewWithLatin1Chars make_name;
GDExtensionPtrDestructor destroy_name, destroy_string;
GDExtensionInterfaceVariantGetType variant_type;
GDExtensionVariantGetInternalPtrFunc int_value, bytes_value;
GDExtensionVariantFromTypeConstructorFunc make_bool;
GDExtensionInterfacePackedByteArrayOperatorIndexConst bytes_at;
GDExtensionPtrBuiltInMethod bytes_size;
GDExtensionInterfaceObjectMethodBindPtrcall invoke;
GDExtensionMethodBindPtr native_handle;
GDExtensionObjectPtr display_server;
bool is_wayland = false;

template <typename F> F api(const char *name) { return reinterpret_cast<F>(get(name)); }

// StringName and String each own a single pointer in the supported Godot ABI.
struct Name {
    void *storage = nullptr;
    explicit Name(const char *s) { make_name(&storage, s, false); }
    ~Name() { destroy_name(&storage); }
    operator void *() { return &storage; }
};

bool wayland_ready() {
    if (display_server) return is_wayland;
    Name ds("DisplayServer"), get_handle("window_get_native_handle"), backend("get_name");
    const auto bind = api<GDExtensionInterfaceClassdbGetMethodBind>("classdb_get_method_bind");
    native_handle = bind(ds, get_handle, 1096425680);
    display_server = api<GDExtensionInterfaceGlobalGetSingleton>("global_get_singleton")(ds);
    if (!display_server || !native_handle) return false;
    invoke = api<GDExtensionInterfaceObjectMethodBindPtrcall>("object_method_bind_ptrcall");
    void *name_string = nullptr;
    invoke(bind(ds, backend, 201670096), display_server, nullptr, &name_string);
    char name[32] = {};
    const auto to_chars = api<GDExtensionInterfaceStringToUtf8Chars>("string_to_utf8_chars");
    const auto length = to_chars(&name_string, name, sizeof(name) - 1);
    is_wayland = length == 7 && std::memcmp(name, "Wayland", 7) == 0;
    destroy_string(&name_string);
    return is_wayland;
}

intptr_t handle(int64_t kind) {
    const int64_t main_window = 0;
    const void *args[] = {&kind, &main_window};
    int64_t value = 0;
    invoke(native_handle, display_server, args, &value);
    return static_cast<intptr_t>(value);
}

void apply(void *, GDExtensionClassInstancePtr, const GDExtensionConstVariantPtr *args,
           GDExtensionInt count, GDExtensionVariantPtr result, GDExtensionCallError *error) {
    GDExtensionBool success = false;
    error->error = GDEXTENSION_CALL_OK;
    if (count != 5) {
        error->error = count < 5 ? GDEXTENSION_CALL_ERROR_TOO_FEW_ARGUMENTS : GDEXTENSION_CALL_ERROR_TOO_MANY_ARGUMENTS;
        error->expected = 5;
    } else if (wayland_ready()) {
        int dims[4] = {};
        bool valid = true;
        for (int i = 0; i < 5; ++i) {
            const auto type = i == 0 ? GDEXTENSION_VARIANT_TYPE_PACKED_BYTE_ARRAY : GDEXTENSION_VARIANT_TYPE_INT;
            if (variant_type(args[i]) != type) {
                error->error = GDEXTENSION_CALL_ERROR_INVALID_ARGUMENT;
                error->argument = i;
                error->expected = type;
                valid = false;
                break;
            }
            if (i) {
                const int64_t value = *static_cast<const int64_t *>(int_value(const_cast<void *>(args[i])));
                if (value < 0 || value > 8192) { valid = false; break; }
                dims[i - 1] = static_cast<int>(value);
            }
        }
        if (valid && dims[2] > 0 && dims[3] > 0) {
            void *bytes = bytes_value(const_cast<void *>(args[0]));
            int64_t size = 0;
            bytes_size(bytes, nullptr, &size, 0);
            if (size == static_cast<int64_t>(dims[0]) * dims[1] * 4) {
                success = update_region(reinterpret_cast<wl_display *>(handle(0)),
                                        reinterpret_cast<wl_surface *>(handle(1)),
                                        size ? bytes_at(bytes, 0) : nullptr,
                                        dims[0], dims[1], dims[2], dims[3]);
            }
        }
    }
    make_bool(result, &success);
}

void initialize(void *, GDExtensionInitializationLevel level) {
    if (level != GDEXTENSION_INITIALIZATION_SCENE) return;
    make_name = api<GDExtensionInterfaceStringNameNewWithLatin1Chars>("string_name_new_with_latin1_chars");
    const auto destructor = api<GDExtensionInterfaceVariantGetPtrDestructor>("variant_get_ptr_destructor");
    destroy_name = destructor(GDEXTENSION_VARIANT_TYPE_STRING_NAME);
    destroy_string = destructor(GDEXTENSION_VARIANT_TYPE_STRING);
    variant_type = api<GDExtensionInterfaceVariantGetType>("variant_get_type");
    const auto internal = api<GDExtensionInterfaceGetVariantGetInternalPtrFunc>("variant_get_ptr_internal_getter");
    int_value = internal(GDEXTENSION_VARIANT_TYPE_INT);
    bytes_value = internal(GDEXTENSION_VARIANT_TYPE_PACKED_BYTE_ARRAY);
    make_bool = api<GDExtensionInterfaceGetVariantFromTypeConstructor>("get_variant_from_type_constructor")(GDEXTENSION_VARIANT_TYPE_BOOL);
    bytes_at = api<GDExtensionInterfacePackedByteArrayOperatorIndexConst>("packed_byte_array_operator_index_const");
    Name size_name("size");
    bytes_size = api<GDExtensionInterfaceVariantGetPtrBuiltinMethod>("variant_get_ptr_builtin_method")(
            GDEXTENSION_VARIANT_TYPE_PACKED_BYTE_ARRAY, size_name, 3173160232);

    Name cls("AngelaWaylandInput"), base("Object"), method_name("apply_frame"), empty("");
    GDExtensionClassCreationInfo6 class_info{};
    class_info.is_abstract = true;
    class_info.is_exposed = true;
    api<GDExtensionInterfaceClassdbRegisterExtensionClass6>("classdb_register_extension_class6")(library, cls, base, &class_info);
    GDExtensionPropertyInfo return_type{};
    return_type.type = GDEXTENSION_VARIANT_TYPE_BOOL;
    return_type.name = empty;
    return_type.class_name = empty;
    void *empty_string = nullptr;
    return_type.hint_string = &empty_string;
    GDExtensionClassMethodInfo method{};
    method.name = method_name;
    method.call_func = apply;
    method.method_flags = GDEXTENSION_METHOD_FLAG_STATIC | GDEXTENSION_METHOD_FLAG_VARARG;
    method.has_return_value = true;
    method.return_value_info = &return_type;
    api<GDExtensionInterfaceClassdbRegisterExtensionClassMethod>("classdb_register_extension_class_method")(library, cls, &method);
}

void deinitialize(void *, GDExtensionInitializationLevel level) {
    if (level != GDEXTENSION_INITIALIZATION_SCENE) return;
    release_region();
    Name cls("AngelaWaylandInput");
    api<GDExtensionInterfaceClassdbUnregisterExtensionClass>("classdb_unregister_extension_class")(library, cls);
}
} // namespace

extern "C" __attribute__((visibility("default"))) GDExtensionBool angela_input_init(
        GDExtensionInterfaceGetProcAddress procedures, GDExtensionClassLibraryPtr lib, GDExtensionInitialization *init) {
    get = procedures;
    library = lib;
    init->minimum_initialization_level = GDEXTENSION_INITIALIZATION_SCENE;
    init->initialize = initialize;
    init->deinitialize = deinitialize;
    return true;
}
