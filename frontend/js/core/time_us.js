// New domain instants only. Existing v1 candle times remain Unix seconds.
export function formatTimeUs(us) {
    if (typeof us !== "bigint") throw new TypeError("Expected BigInt microseconds");
    if (BigInt.asIntN(64, us) !== us) throw new RangeError("Timestamp outside signed i64");
    return us.toString();
}

export function parseTimeUs(value) {
    if (typeof value !== "string") throw new TypeError("Expected timestamp string");
    if (value.length > 20 || !/^-?[0-9]+$/.test(value)) throw new RangeError("Invalid timestamp");
    const us = BigInt(value);
    if (formatTimeUs(us) !== value) throw new RangeError("Noncanonical timestamp");
    return us;
}

// Full-range totals need BigInt. Unknown legacy precision is not a sampled zero.
export function parsePreciseTime(pair) {
    if (!pair || Object.keys(pair).length !== 2 || !Object.hasOwn(pair, "unix_us") ||
        !Object.hasOwn(pair, "remainder_ns")) throw new TypeError("Expected timestamp pair");
    const r = pair.remainder_ns;
    if (!Number.isInteger(r) || r < 0 || r > 999) throw new RangeError("Invalid remainder");
    return parseTimeUs(pair.unix_us) * 1000n + BigInt(r);
}

export function formatPreciseTime(ns) {
    if (typeof ns !== "bigint") throw new TypeError("Expected BigInt nanoseconds");
    const r = ((ns % 1000n) + 1000n) % 1000n;
    return {unix_us: formatTimeUs((ns - r) / 1000n), remainder_ns: Number(r)};
}
