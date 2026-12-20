//! A killed server cannot remove its system-wide GPU power cap. While a cap
//! is set, the server keeps `<base>/gpu_power_cap.active` with its PID
//! (wardex/utils/gpu_power.py). When that server is gone, lift the cap here.
//! A marker left by another server is not touched.

use std::path::Path;

const MARKER: &str = "gpu_power_cap.active";

/// True when the marker names `server_pid`.
fn marker_belongs_to(base: &Path, server_pid: i32) -> bool {
    std::fs::read_to_string(base.join(MARKER))
        .ok()
        .and_then(|text| text.trim().parse::<i32>().ok())
        == Some(server_pid)
}

pub fn remove_leftover(base: &Path, server_pid: i32) {
    if !marker_belongs_to(base, server_pid) {
        return;
    }
    if platform::lift_cap() {
        let _ = std::fs::remove_file(base.join(MARKER));
        crate::log!("removed the GPU power cap left by server pid {server_pid}");
    } else {
        crate::log!("could not remove the GPU power cap left by server pid {server_pid}");
    }
}

#[cfg(target_os = "macos")]
mod platform {
    use core_foundation::base::{CFTypeRef, TCFType};
    use core_foundation::boolean::CFBoolean;
    use core_foundation::dictionary::{CFDictionary, CFDictionaryRef, CFMutableDictionaryRef};
    use core_foundation::number::CFNumber;
    use core_foundation::string::CFString;
    use std::ffi::{c_char, c_int};

    type IoObject = u32;

    #[link(name = "IOKit", kind = "framework")]
    extern "C" {
        fn IOServiceMatching(name: *const c_char) -> CFMutableDictionaryRef;
        // Consumes one reference to `matching`.
        fn IOServiceGetMatchingService(main_port: u32, matching: CFDictionaryRef) -> IoObject;
        fn IORegistryEntrySetCFProperties(entry: IoObject, properties: CFTypeRef) -> c_int;
        fn IOObjectRelease(object: IoObject) -> c_int;
    }

    /// Ask the GPU driver for its default power limit again.
    pub fn lift_cap() -> bool {
        unsafe {
            let matching = IOServiceMatching(c"AGXAccelerator".as_ptr());
            if matching.is_null() {
                return false;
            }
            // 0 is kIOMainPortDefault.
            let service = IOServiceGetMatchingService(0, matching as CFDictionaryRef);
            if service == 0 {
                return false;
            }
            let uncap = CFDictionary::from_CFType_pairs(&[
                (
                    CFString::from_static_string("SetMaxGPUAbsolutePower").as_CFType(),
                    CFBoolean::true_value().as_CFType(),
                ),
                (
                    CFString::from_static_string("AbsoluteTarget").as_CFType(),
                    CFNumber::from(-1000i32).as_CFType(),
                ),
            ]);
            let result =
                IORegistryEntrySetCFProperties(service, uncap.as_concrete_TypeRef() as CFTypeRef);
            IOObjectRelease(service);
            result == 0
        }
    }
}

#[cfg(not(target_os = "macos"))]
mod platform {
    /// The cap only exists on Apple GPUs.
    pub fn lift_cap() -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_named_server_owns_the_marker() {
        let dir = tempfile::tempdir().unwrap();
        assert!(!marker_belongs_to(dir.path(), 42));
        std::fs::write(dir.path().join(MARKER), "42\n").unwrap();
        assert!(marker_belongs_to(dir.path(), 42));
        assert!(!marker_belongs_to(dir.path(), 43));
        std::fs::write(dir.path().join(MARKER), "garbage").unwrap();
        assert!(!marker_belongs_to(dir.path(), 42));

        // Another server's marker stays where it is.
        std::fs::write(dir.path().join(MARKER), "7").unwrap();
        remove_leftover(dir.path(), 42);
        assert!(dir.path().join(MARKER).exists());
    }
}
