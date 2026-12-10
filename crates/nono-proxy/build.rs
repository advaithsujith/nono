//! Build script for nono-proxy

fn main() {
    println!("cargo::rerun-if-changed=build.rs");

    // Linux and Android share the same kernel sandbox primitives (Landlock,
    // seccomp), but Rust reports Android as `target_os = "android"`. Expose a
    // single `linux_android` cfg covering both.
    println!("cargo::rustc-check-cfg=cfg(linux_android)");
    if matches!(
        std::env::var("CARGO_CFG_TARGET_OS").as_deref(),
        Ok("linux" | "android")
    ) {
        println!("cargo::rustc-cfg=linux_android");
    }
}
