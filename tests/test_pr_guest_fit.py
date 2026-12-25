import os
import tempfile
import unittest
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, capacity, vm

GIB = 1024**3


class PRGuestFit(unittest.TestCase):
    """A PR guest must not take the RAM the workers' admission reserve needs (ref-568, ref-569)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_STATE": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        for target, name, value in ((vm, "start_memory_available", 100 * GIB), (vm, "control_boot_reservation", 0)):
            patcher = patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        vm._pr_fit_deferred_since.clear()
        self.addCleanup(vm._pr_fit_deferred_since.clear)
        # tauchonki: 96 CPUs and 125 GiB, so PR guests get 96 vCPUs and 112 GiB, and the workers'
        # reserve with CI busy is about 20 GiB.
        self.caps = dict(cpus=96.0, memory_total=125 * GIB, memory_available=120 * GIB)
        self.config = dict(ci_kinds=["pr"], ci_vcpus=8, ci_memory_gib=64, workers_enabled=True, max_workers=60)
        self.clock = 1000.0

    def start(self, available, config=None):
        """Return the shape the slot would launch, or None if the start was deferred."""
        launched = []

        def launch(config):
            launched.append(capacity.guest_shape(config, self.caps))
            return {"started": True}

        caps = dict(self.caps, memory_available=int(available * GIB))
        with (
            patch.object(capabilities, "resources", return_value=caps),
            patch.object(vm.time, "monotonic", return_value=self.clock),
            patch.object(vm, "_start", side_effect=launch),
        ):
            value = vm.start(dict(config or self.config, ci_slot=1))
        self.clock += 60  # Past the start pacing interval for the next call.
        return launched[0] if value else None

    def test_full_shape_when_the_workers_reserve_survives_it(self):
        self.assertEqual(self.start(140), dict(vcpus=96, memory_gib=112))

    def test_regression_tauchonki_guest_is_sized_to_leave_the_reserve(self):
        # 26 Dec 07:39: after one 112 GiB PR guest retired, about 58 GiB was available; the next
        # full-size guest touched about 40 GB of it and held all 60 workers for hours.
        shape = self.start(58)
        self.assertEqual(shape, dict(vcpus=32, memory_gib=38))
        from tauceti_fleet.host import worker_headroom
        reserve = worker_headroom(dict(self.caps, memory_available=58 * GIB), ci_busy=True)
        self.assertGreaterEqual(58 * GIB - shape["memory_gib"] * GIB, reserve)

    def test_too_little_memory_defers_briefly_then_starts_at_the_minimum(self):
        self.assertIsNone(self.start(40))
        self.clock += vm.PR_MEMORY_DEFER_SECONDS - 120
        self.assertIsNone(self.start(40))
        self.clock += 60
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))
        # The wait starts afresh for the slot's next guest.
        self.assertIsNone(self.start(40))

    def test_recovered_memory_ends_the_wait_early(self):
        self.assertIsNone(self.start(40))
        self.assertEqual(self.start(140), dict(vcpus=96, memory_gib=112))

    def test_settings_and_scope(self):
        # Turned off per host.
        self.assertEqual(self.start(40, dict(self.config, ci_pr_min_memory_gib=0)), dict(vcpus=96, memory_gib=112))
        # A custom minimum and no wait.
        self.assertEqual(self.start(40, dict(self.config, ci_pr_min_memory_gib=48, ci_pr_memory_defer_seconds=0)),
                         dict(vcpus=41, memory_gib=48))
        # Hosts without workers, and guests that may take staging, keep their shape.
        self.assertEqual(self.start(40, dict(self.config, workers_enabled=False)), dict(vcpus=96, memory_gib=112))
        self.assertEqual(self.start(40, dict(self.config, max_workers=0)), dict(vcpus=96, memory_gib=112))
        self.assertEqual(self.start(40, dict(self.config, ci_kinds=["pr", "staging"])), dict(vcpus=96, memory_gib=112))
        # Invalid settings fall back to the defaults.
        self.assertEqual(vm.pr_fit_settings(dict(ci_pr_min_memory_gib=True, ci_pr_memory_defer_seconds=-1)),
                         (vm.PR_MIN_MEMORY_GIB, vm.PR_MEMORY_DEFER_SECONDS))

    def test_unmeasurable_memory_does_not_change_the_guest(self):
        config = dict(self.config, ci_slot=1)
        self.assertIs(vm.pr_guest_fit(config, caps=dict(cpus=0, memory_total=0, memory_available=0)), config)

    def test_qemu_receives_the_fitted_shape(self):
        args = vm.qemu_args(dict(self.config, _ci_shape=dict(vcpus=32, memory_gib=38)), vm.Path("/tmp/x"),
                            "disk", "seed", events=False)
        self.assertEqual(args[args.index("-smp") + 1], "32")
        self.assertEqual(args[args.index("-m") + 1], str(38 * 1024))


if __name__ == "__main__":
    unittest.main()
