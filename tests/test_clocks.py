import unittest
from unittest.mock import patch

from backend import clocks
from backend.time_us import Instant


class ClockTests(unittest.TestCase):
    def test_system_clock_keeps_raw_wall_sample_and_separate_ticks(self):
        with patch("time.time_ns", return_value=-1), patch("time.monotonic_ns", return_value=321):
            clock = clocks.SystemClock()
            sample = clock.wall()
            self.assertEqual(sample.instant, Instant(-1))
            self.assertEqual(sample.remainder_ns, 999)
            self.assertEqual(clock.monotonic_ns(), 321)

    def test_deadline_ignores_frozen_backward_and_forward_utc(self):
        clock = clocks.ManualClock(clocks.WallSample(Instant(42)))
        deadline = clocks.Deadline(clock, 10)
        clock.advance_ns(9)
        self.assertEqual(clock.wall().instant, Instant(42))
        clock.set_wall(clocks.WallSample(Instant(999)))
        self.assertFalse(deadline.expired())
        clock.set_wall(clocks.WallSample(Instant(-1)))
        clock.advance_ns(1)
        self.assertTrue(deadline.expired())
        for invalid in (-1, True, 1.5):
            self.assertRaises(ValueError, clock.advance_ns, invalid)
            self.assertRaises(ValueError, clocks.Deadline, clock, invalid)
        self.assertEqual(clock.monotonic_ns(), 10)

    def test_replay_uses_recorded_elapsed_offsets_not_host_or_wall_time(self):
        first = clocks.WallSample(Instant(20), 7)
        second = clocks.WallSample(Instant(-5))
        with (patch("time.time_ns", side_effect=AssertionError),
              patch("time.monotonic_ns", side_effect=AssertionError),
              patch("time.time", side_effect=AssertionError),
              patch("time.monotonic", side_effect=AssertionError)):
            for _ in range(2):
                clock = clocks.ReplayClock(first)
                deadline = clocks.Deadline(clock, 7)
                clock.apply(second, elapsed_ns=0)
                self.assertEqual(clock.wall(), second)
                self.assertFalse(deadline.expired())
                clock.apply(second, elapsed_ns=7)
                self.assertTrue(deadline.expired())
                with self.assertRaises(ValueError):
                    clock.apply(first, elapsed_ns=6)
                self.assertEqual((clock.wall(), clock.monotonic_ns()), (second, 7))
