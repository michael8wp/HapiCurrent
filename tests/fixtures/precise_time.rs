//! Standalone compile-time parity check; no Rust runtime or dependencies required.
#![crate_type = "lib"]
const fn verify(ns: i128, micros: i64, remainder: u16) {
    assert!(remainder < 1000);
    assert!(ns.div_euclid(1000) == micros as i128);
    assert!(ns.rem_euclid(1000) == remainder as i128);
    assert!(micros as i128 * 1000 + remainder as i128 == ns);
}

const _: () = {
    verify(i64::MIN as i128 * 1000, i64::MIN, 0);
    verify(-1, -1, 999);
    verify(0, 0, 0);
    verify(1, 0, 1);
    verify(1797127080830379200, 1797127080830379, 200);
    verify(i64::MAX as i128 * 1000 + 999, i64::MAX, 999);
};
