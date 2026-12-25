import os
import subprocess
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
        vm._pr_fit_deferred.clear()
        self.addCleanup(vm._pr_fit_deferred.clear)
        # tauchonki: 96 CPUs and 125 GiB, so PR guests get 96 vCPUs and 112 GiB, and the workers'
        # reserve with CI busy is about 20 GiB. Its PR slot is a shared VM slot that also advertises
        # staging (no staging reservation), beside a protected nightly slot.
        self.caps = dict(cpus=96.0, memory_total=125 * GIB, memory_available=120 * GIB)
        self.config = dict(ci_kinds=["pr", "staging"], ci_max_jobs=2, ci_vcpus=8, ci_memory_gib=64,
                           workers_enabled=True, max_workers=60)
        self.untouched = 0
        self.clock = 1000.0

    def start(self, available, config=None, fail=False):
        """Return the shape the slot would launch, or None if the start was deferred."""
        launched = []

        def launch(config):
            if fail:
                return {}
            launched.append(capacity.guest_shape(config, self.caps))
            return {"started": True}

        caps = dict(self.caps, memory_available=int(available * GIB))
        with (
            patch.object(capabilities, "resources", return_value=caps),
            patch.object(vm.time, "monotonic", return_value=self.clock),
            patch.object(vm, "_start", side_effect=launch),
            patch.object(vm, "untouched_guest_bytes", return_value=self.untouched),
            patch.object(vm, "event") as event,
        ):
            value = vm.start(dict(config or self.config, ci_slot=1))
        self.events = [call.args[0] for call in event.call_args_list]
        self.clock += vm.CI_START_GAP_SECONDS  # The next call is past the start pacing interval.
        return launched[0] if value else None

    def wait(self, available, seconds):
        """Retry the start every pacing interval for `seconds`, each still deferred."""
        end = self.clock + seconds
        while self.clock < end:
            self.assertIsNone(self.start(available))

    def test_full_shape_when_the_workers_reserve_survives_it(self):
        self.assertEqual(self.start(140), dict(vcpus=96, memory_gib=112))

    def test_regression_tauchonki_guest_is_sized_to_leave_the_reserve(self):
        # 26 Dec 07:39: after one 112 GiB PR guest retired, about 58 GiB was available; the next
        # full-size guest touched about 40 GB of it and held all 60 workers for hours.
        shape = self.start(58)
        self.assertEqual(shape, dict(vcpus=30, memory_gib=36))
        self.assertEqual(self.events, ["ci_pr_guest_fitted"])
        from tauceti_fleet.host import worker_headroom
        reserve = worker_headroom(dict(self.caps, memory_available=58 * GIB), ci_busy=True)
        qemu = (shape["memory_gib"] + vm.PR_QEMU_OVERHEAD_GIB) * GIB
        self.assertGreaterEqual(58 * GIB - qemu, reserve)

    def test_other_guests_untouched_ram_is_counted(self):
        # The nightly guest beside it still has 20 GiB of its shape to touch.
        self.untouched = 20 * GIB
        self.assertEqual(self.start(78), dict(vcpus=30, memory_gib=36))

    def test_too_little_memory_defers_briefly_then_starts_at_the_minimum(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))
        self.assertEqual(self.events, ["ci_pr_guest_fitted"])
        # The wait starts afresh for the slot's next guest.
        self.assertIsNone(self.start(40))

    def test_failed_launch_keeps_the_wait_done(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        self.assertIsNone(self.start(40, fail=True))
        self.assertEqual(self.events, [])
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))

    def test_a_wait_not_retried_starts_afresh(self):
        self.assertIsNone(self.start(40))
        # The slot was held for other reasons (nightly, cooling) far past the wait.
        self.clock += 4 * 3600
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
        # Reserved staging and protected slots keep their shape.
        config = dict(self.config, ci_slot=1, ci_staging_reserved=True)
        self.assertEqual(vm.pr_guest_fit(config, caps=dict(self.caps, memory_available=40 * GIB)), config)
        config = dict(self.config, ci_slot=1, ci_kinds=["nightly"], ci_slot_runner_group_id=7)
        self.assertEqual(vm.pr_guest_fit(config, caps=dict(self.caps, memory_available=40 * GIB)), config)
        # Invalid settings, including a minimum too small for one Lean file, fall back to the defaults.
        for minimum in (True, 8, -1):
            self.assertEqual(vm.pr_fit_settings(dict(ci_pr_min_memory_gib=minimum, ci_pr_memory_defer_seconds=-1)),
                             (vm.PR_MIN_MEMORY_GIB, vm.PR_MEMORY_DEFER_SECONDS))

    def test_unmeasurable_memory_does_not_change_the_guest(self):
        config = dict(self.config, ci_slot=1)
        self.assertEqual(vm.pr_guest_fit(config, caps=dict(cpus=0, memory_total=0, memory_available=0)), config)

    def test_fitting_ignores_an_earlier_fit(self):
        config = dict(self.config, ci_slot=1, _ci_shape=dict(vcpus=27, memory_gib=32), _ci_fit={})
        with patch.object(vm, "untouched_guest_bytes", return_value=0):
            self.assertEqual(vm.pr_guest_fit(config, caps=dict(self.caps, memory_available=140 * GIB)),
                             dict(self.config, ci_slot=1))

    def test_untouched_guest_bytes_counts_other_running_vm_guests(self):
        from tauceti_fleet import native_runner, store
        guests = {0: dict(unit="nightly.service", memory_gib=64, ci_kinds=["nightly"]),
                  1: dict(unit="own.service", memory_gib=112, ci_kinds=["pr", "staging"]),
                  2: dict(unit="native.service", memory_gib=96, runtime=native_runner.RUNTIME),
                  3: dict(unit="control.service", memory_gib=4, ci_kinds=["control"]),
                  4: dict(unit="stopped.service", memory_gib=64, ci_kinds=["pr"])}
        for index, value in guests.items():
            store.atomic(vm.slot_file(dict(ci_slot=index), "vm.json"), value)

        def show(argv, check=False):
            # The stopped guest has no control group; the nightly's usage cannot be read here.
            return subprocess.CompletedProcess(argv, 0, "" if argv[3] == "stopped.service" else "/no/such/cgroup", "")

        with patch.object(vm, "run", side_effect=show):
            self.assertEqual(vm.untouched_guest_bytes(1), 64 * GIB)

    def test_qemu_receives_the_fitted_shape(self):
        args = vm.qemu_args(dict(self.config, _ci_shape=dict(vcpus=32, memory_gib=38)), vm.Path("/tmp/x"),
                            "disk", "seed", events=False)
        self.assertEqual(args[args.index("-smp") + 1], "32")
        self.assertEqual(args[args.index("-m") + 1], str(38 * 1024))


if __name__ == "__main__":
    unittest.main()
