import unittest
from datetime import datetime, timedelta, timezone

from backend.time_us import Instant


class InstantTests(unittest.TestCase):
    def test_signed_range_and_strict_types(self):
        for n in (-(1 << 63), -1, 0, 1, (1 << 63) - 1):
            self.assertEqual(Instant(n).unix_us, n)
        for n in (-(1 << 63) - 1, 1 << 63):
            with self.assertRaises(OverflowError):
                Instant(n)
        for value in (True, False, 1.0, "1", None):
            self.assertRaises(TypeError, Instant, value)

    def test_explicit_units_are_exact_or_rejected(self):
        for method, scale in (("from_seconds", 1_000_000), ("from_milliseconds", 1_000)):
            convert = getattr(Instant, method)
            for n in (-1, 0, 2**31, (2**63 - 1) // scale):
                self.assertEqual(convert(n), Instant(n * scale))
            with self.assertRaises(OverflowError):
                convert(2**63 // scale + 1)
            for bad in (True, 1.5, "0"):
                with self.assertRaises(TypeError):
                    convert(bad)
        self.assertEqual(Instant.from_nanoseconds(-1000), Instant(-1))
        for bad in (-1, 1001):
            with self.assertRaises(ValueError):
                Instant.from_nanoseconds(bad)

    def test_utc_calendar_is_not_the_storage_range(self):
        utc = timezone.utc
        epoch = datetime(1970, 1, 1, tzinfo=utc)
        self.assertEqual(Instant(-1).to_datetime(), epoch - timedelta(microseconds=1))
        self.assertEqual(Instant.from_datetime(epoch.astimezone(timezone(timedelta(hours=-9)))), Instant(0))
        future = datetime(2040, 1, 1, 0, 0, 0, 1, tzinfo=utc)
        for dt in (future, datetime.min.replace(tzinfo=utc), datetime.max.replace(tzinfo=utc)):
            self.assertEqual(Instant.from_datetime(dt).to_datetime(), dt)
        with self.assertRaises(ValueError):
            Instant.from_datetime(datetime(1970, 1, 1))
        for n in (-(1 << 63), (1 << 63) - 1):
            with self.assertRaises(OverflowError):
                Instant(n).to_datetime()
