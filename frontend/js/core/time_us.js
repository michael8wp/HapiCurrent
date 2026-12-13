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
