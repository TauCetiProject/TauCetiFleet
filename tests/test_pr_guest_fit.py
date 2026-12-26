import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, capacity, github, store, vm
from tauceti_fleet.host import WORKER_FOOTPRINT, Scaler, worker_headroom

REAL_CI_CEILING = vm.ci_ceiling
REAL_CONTROL_BOOT_RESERVATION = vm.control_boot_reservation

GIB = 1024**3
# No measurable CI ceiling: only host memory limits the guest.
UNBOUNDED = None
# The CI slice's ancestor ceiling in the ceiling tests.
CEILING_TOTAL = 96 * GIB


def ceiling(available_gib):
    return (CEILING_TOTAL, available_gib * GIB)


def peers(untouched):
    """A stand-in for vm.untouched_by_peer: one other guest with `untouched` bytes left to touch."""
    return lambda slot, deadline=None: {0: untouched} if untouched else {}


class PRGuestFit(unittest.TestCase):
    """A PR guest must not take the RAM the workers' admission reserve needs (ref-568, ref-569)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_STATE": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name, value in (("control_boot_reservation", 0), ("ci_ceiling", None)):
            # No hard CI ceiling unless a test measures one (the test home has no CI slice).
            patcher = patch.object(vm, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        vm._scan_budget.update(anchor=None, spent=0.0, controller=False)
        vm._unit_groups.clear()
        vm._known_groups.clear()
        # tauchonki: 96 CPUs and 125 GiB, so PR guests get 96 vCPUs and 112 GiB, and the workers'
        # reserve with CI busy is about 20 GiB. Its PR slot is a shared VM slot that also advertises
        # staging (no staging reservation), beside a protected nightly slot.
        self.caps = dict(cpus=96.0, memory_total=125 * GIB, memory_available=120 * GIB)
        self.config = dict(ci_kinds=["pr", "staging"], ci_max_jobs=2, ci_vcpus=8, ci_memory_gib=64,
                           workers_enabled=True, max_workers=60)
        self.untouched = 0
        self.clock = 1_000_000.0

    def start(self, available, config=None, fail=False, ceiling=UNBOUNDED):  # noqa: F811
        """Return the shape the slot would launch, or None if the start was deferred.

        `available` is host MemAvailable in GiB, `ceiling` the CI ceilings' (total, headroom), measured
        apart from host memory (vm.ci_ceiling).
        `fail` is True for a launch that returns nothing, or an exception for one that raises it.
        """
        launched = []

        def launch(config):
            if isinstance(fail, Exception):
                raise fail
            if fail:
                return {}
            shape = capacity.guest_shape(config, self.caps)
            launched.append(shape)
            return dict(started=True, **shape)

        caps = dict(self.caps, memory_available=int(available * GIB))
        with (
            patch.object(capabilities, "resources", return_value=caps),
            patch.object(vm, "ci_ceiling", **({"side_effect": ceiling} if isinstance(ceiling, Exception)
                                              else {"return_value": ceiling})),
            patch.object(vm.time, "monotonic", return_value=self.clock),
            patch.object(vm.time, "time", return_value=self.clock),
            patch.object(vm, "_start", side_effect=launch),
            patch.object(vm, "untouched_by_peer", side_effect=peers(self.untouched)),
            patch.object(vm, "event") as event,
        ):
            try:
                value = vm.start(dict(config or self.config, ci_slot=1))
            finally:
                self.events = [call.args[0] for call in event.call_args_list]
                self.fitted_event = next((call.kwargs for call in event.call_args_list
                                          if call.args[0] == "ci_pr_guest_fitted"), None)
                self.clock += vm.CI_START_GAP_SECONDS  # The next call is past the start pacing interval.
        return launched[0] if value else None

    def wait(self, available, seconds, **kwargs):
        """Retry the start every pacing interval for `seconds`, each still deferred."""
        end = self.clock + seconds
        while self.clock < end:
            self.assertIsNone(self.start(available, **kwargs))

    def test_full_shape_when_the_workers_reserve_survives_it(self):
        self.assertEqual(self.start(140), dict(vcpus=96, memory_gib=112))
        self.assertEqual(self.events, [])

    def test_regression_tauchonki_guest_is_sized_to_leave_the_reserve(self):
        # 26 Dec 07:39: after one 112 GiB PR guest retired, about 58 GiB was available; the next
        # full-size guest touched about 40 GB of it and held all 60 workers for hours.
        shape = self.start(58)
        self.assertEqual(shape, dict(vcpus=29, memory_gib=34))
        self.assertEqual(self.events, ["ci_pr_guest_fitted"])
        reserve = worker_headroom(dict(self.caps, memory_available=58 * GIB), ci_busy=True)
        qemu = (shape["memory_gib"] + vm.PR_QEMU_OVERHEAD_GIB) * GIB
        self.assertGreaterEqual(58 * GIB - qemu, reserve + WORKER_FOOTPRINT)

    def test_a_fully_touched_guest_lets_the_scaler_recover_from_zero_workers(self):
        # Leaving exactly the reserve is not enough: Scaler grows only by whole footprints above
        # it, so a host whose workers were all paused would stay at 0 for the guest's whole job.
        shape = self.start(58)
        caps = dict(self.caps, memory_available=(58 - shape["memory_gib"] - vm.PR_QEMU_OVERHEAD_GIB) * GIB)
        reserve = worker_headroom(caps, ci_busy=True)
        now = 1000.0
        scaler = Scaler(dict(worker_admission=dict(memory_limited=True, memory_target=0, changed_at=now - 600)))
        target, reason = scaler.step(now=now, enabled=True, ci_busy=True, available=caps["memory_available"],
                                     reserve=reserve, idle=0, maximum=60)
        self.assertGreaterEqual(target, 1, reason)

    def test_other_guests_untouched_ram_is_counted(self):
        # The nightly guest beside it still has 20 GiB of its shape to touch.
        self.untouched = 20 * GIB
        self.assertEqual(self.start(78), dict(vcpus=29, memory_gib=34))

    def test_the_ci_ceiling_bounds_the_guest(self):
        # 120 GiB free on the host but only 60 GiB under CI's ceiling: the guest leaves CI's
        # two-file compiler margin of its 96 GiB total (about 20 GiB) and QEMU's overhead under it.
        self.assertEqual(self.start(120, ceiling=ceiling(60)), dict(vcpus=32, memory_gib=38))

    def test_the_fallback_minimum_waits_for_the_ci_ceiling(self):
        self.assertIsNone(self.start(40, ceiling=ceiling(40)))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS, ceiling=ceiling(40))
        # Past the deadline the minimum would still not fit under the ceiling.
        self.wait(40, 120, ceiling=ceiling(40))
        # Once CI's ceiling holds it, the minimum starts, though the host is still short.
        self.assertEqual(self.start(40, ceiling=ceiling(80)), dict(vcpus=27, memory_gib=32))

    def test_host_pressure_alone_does_not_hold_the_minimum_back(self):
        # Host memory is the limit (40 GiB free); the hard ceilings have 90 GiB of headroom. The
        # minimum dips into the workers' reserve, as designed, rather than waiting for ever.
        self.assertIsNone(self.start(40, ceiling=ceiling(90)))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS, ceiling=ceiling(90))
        self.assertEqual(self.start(40, ceiling=ceiling(90)), dict(vcpus=27, memory_gib=32))

    def test_tauchonki_with_its_nightly_guest_warm(self):
        # Measured 26 Dec 2026: tauceti.slice and the CI slice limited to 120145596416 bytes, MemTotal
        # 125.4 GiB; the idle nightly guest (64 GiB shape) holds about 2 GiB of guest RAM.
        total = 120145596416
        self.caps = dict(cpus=96.0, memory_total=131531400 * 1024, memory_available=0)
        # Idle nightly, PR slot empty, workers holding 25 GiB under the shared ceiling.
        self.untouched = 62 * GIB
        warm = (total, total - 27 * GIB)
        self.assertIsNone(self.start(70, ceiling=warm))
        self.wait(70, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS, ceiling=warm)
        self.assertEqual(self.start(70, ceiling=warm), dict(vcpus=27, memory_gib=32))
        # Its nightly job running and touching 60 GiB: no room under the ceiling now, so the
        # minimum waits rather than push the ceiling's compiler margin away.
        self.untouched = 4 * GIB
        busy = (total, total - 87 * GIB)
        self.assertIsNone(self.start(20, ceiling=busy))
        self.wait(20, vm.PR_MEMORY_DEFER_SECONDS + 60, ceiling=busy)

    def test_an_expired_wait_is_not_revived_by_a_later_fit(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        self.clock += 3600
        # 34 GiB fits, but the launch fails; then less than the minimum fits again.
        self.assertIsNone(self.start(58, fail=True))
        self.assertIsNone(self.start(40))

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

    def test_a_launch_error_and_the_controllers_back_off_keep_the_wait_done(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        with self.assertRaises(store.FleetError):
            self.start(40, fail=store.FleetError("broker answered HTTP 502"))
        # The controller backs the slot off for 60 s after an error (host.py, slot_errors).
        self.clock += 65
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))

    def test_a_wait_not_retried_starts_afresh(self):
        self.assertIsNone(self.start(40))
        # The slot was held for other reasons (nightly, cooling) far past the wait.
        self.clock += 4 * 3600
        self.assertIsNone(self.start(40))

    def test_recovered_memory_ends_the_wait_early(self):
        self.assertIsNone(self.start(40))
        self.assertEqual(self.start(140), dict(vcpus=96, memory_gib=112))
        # And the next shortfall waits afresh.
        self.assertIsNone(self.start(40))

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
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)):
            value = vm.pr_guest_fit(config, caps=dict(self.caps, memory_available=140 * GIB))
        # The full shape, pinned.
        self.assertEqual(value["_ci_shape"], dict(vcpus=96, memory_gib=112))
        self.assertEqual(value["_ci_fit"]["full_memory_gib"], 112)

    def refit(self, config, available, ceiling=UNBOUNDED):
        with (
            patch.object(capabilities, "resources", return_value=dict(self.caps, memory_available=int(available * GIB))),
            patch.object(vm, "ci_ceiling", return_value=ceiling),
            patch.object(vm, "untouched_by_peer", side_effect=peers(self.untouched)),
        ):
            return capacity.guest_shape(vm.pr_guest_refit(config), self.caps)

    def fitted(self, available):
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)):
            return vm.pr_guest_fit(dict(self.config, ci_slot=1), caps=dict(self.caps, memory_available=available * GIB))

    def test_refit_shrinks_to_memory_taken_during_registration(self):
        # 68 GiB at the fit; running rounds took 10 GiB while the JIT registration was in flight.
        config = self.fitted(68)
        self.assertEqual(capacity.guest_shape(config, self.caps)["memory_gib"], 44)
        self.assertEqual(self.refit(config, 58), dict(vcpus=29, memory_gib=34))
        # A full-size fit is checked too, and the CI ceiling with it.
        self.assertEqual(self.refit(self.fitted(140), 140, ceiling=ceiling(60)), dict(vcpus=32, memory_gib=38))

    def test_refit_never_grows_and_never_goes_below_the_minimum(self):
        config = self.fitted(68)
        self.assertEqual(self.refit(config, 140), dict(vcpus=37, memory_gib=44))
        self.assertEqual(self.refit(config, 30), dict(vcpus=27, memory_gib=32))
        # Out of scope (no fit recorded): unchanged.
        self.assertEqual(vm.pr_guest_refit(dict(self.config)), dict(self.config))

    def test_the_launch_uses_the_refitted_shape(self):
        # Through _start: registration, disk and seed creation, then the systemd-run of QEMU.
        config = dict(self.fitted(68), ci_slot=1, machine_id="0123456789abcdef", ci_disk_gib=200,
                      _ci_backend="vm")
        (store.data_dir() / "images").mkdir(parents=True, exist_ok=True)
        store.atomic(store.data_dir() / "images/prepared.json", {})
        launches = []

        def run(argv, **kwargs):
            if argv[:1] == ["systemd-run"]:
                launches.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch.object(vm.shutil, "disk_usage", return_value=Mock(free=1024 * GIB)),
            patch.object(github, "jit_config", return_value=(7, "jit")),
            patch.object(vm, "run", side_effect=run),
            patch.object(vm, "executable", side_effect=lambda name: name),
            patch.object(vm, "cloud_seed", return_value=Path("/no/seed")),
            patch.object(vm, "event"),
            patch.object(capabilities, "resources", return_value=dict(self.caps, memory_available=58 * GIB)),
            patch.object(vm, "ci_ceiling", return_value=UNBOUNDED),
            patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
        ):
            value = vm._start(config)
        self.assertEqual((value["vcpus"], value["memory_gib"]), (29, 34))
        # The guest keeps the launch-time figures, which its fitted event reports.
        self.assertEqual(value["pr_fit"]["spare_gib"], 34)
        argv = launches[0]
        self.assertEqual(argv[argv.index("-m") + 1], str(34 * 1024))

    def test_a_withheld_launch_through_start_retires_its_registration_defers_and_keeps_the_wait(self):
        config = dict(self.fitted(68), ci_slot=1, machine_id="0123456789abcdef", ci_disk_gib=200,
                      _ci_backend="vm")
        (store.data_dir() / "images").mkdir(parents=True, exist_ok=True)
        store.atomic(store.data_dir() / "images/prepared.json", {})
        wait = vm.slot_file(config, "pr-fit-wait.json")
        store.atomic(wait, dict(since=1.0, seen=2.0, ceiling=False))
        launches = []

        def run(argv, **kwargs):
            if argv[:1] == ["systemd-run"]:
                launches.append(argv)
            if argv[2:3] == ["stop"]:
                # Nothing was launched; a stop that timed out must not skip the retirement.
                raise store.FleetError("systemctl timed out after 30s")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch.object(vm.shutil, "disk_usage", return_value=Mock(free=1024 * GIB)),
            patch.object(github, "jit_config", return_value=(7, "jit")),
            patch.object(github, "retire_runner") as retire,
            patch.object(vm, "run", side_effect=run),
            patch.object(vm, "executable", side_effect=lambda name: name),
            patch.object(vm, "cloud_seed", return_value=Path("/no/seed")),
            patch.object(vm, "event"),
            patch.object(capabilities, "resources", return_value=dict(self.caps, memory_available=68 * GIB)),
            # During registration the ceilings' headroom fell to 30 GiB.
            patch.object(vm, "ci_ceiling", return_value=ceiling(30)),
            patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
        ):
            # A deferral, retried at the ordinary interval, rather than an error the controller
            # would back off for 60 s.
            self.assertEqual(vm._start(config), {})
        self.assertEqual(launches, [])
        retire.assert_called_once()
        self.assertEqual(retire.call_args.args[1], 7)
        self.assertIsNone(store.read(vm.slot_file(config, "vm.json")))
        self.assertEqual(store.read(wait)["since"], 1.0)

    def test_refit_withholds_a_launch_the_ci_ceiling_cannot_hold(self):
        config = self.fitted(68)
        with self.assertRaisesRegex(store.FleetError, "launch withheld"):
            self.refit(config, 68, ceiling=ceiling(30))

    def test_refit_caps_a_guest_whose_ceiling_cannot_be_read_again_at_the_minimum(self):
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)), \
                patch.object(vm, "ci_ceiling", return_value=ceiling(80)):
            config = vm.pr_guest_fit(dict(self.config, ci_slot=1), caps=dict(self.caps, memory_available=68 * GIB))
        self.assertEqual(capacity.guest_shape(config, self.caps)["memory_gib"], 44)
        with (patch.object(capabilities, "resources", return_value=dict(self.caps, memory_available=140 * GIB)),
              patch.object(vm, "ci_ceiling", side_effect=OSError("memory.stat: No such device")),
              patch.object(vm, "untouched_by_peer", side_effect=peers(0))):
            # Neither blocked nor taken as unlimited.
            self.assertEqual(capacity.guest_shape(vm.pr_guest_refit(config), self.caps), dict(vcpus=27, memory_gib=32))

    def test_an_unreadable_ceiling_starts_the_minimum_without_waiting(self):
        # Unmeasurable memory never blocks CI, but the guest is no bigger than the minimum.
        self.assertEqual(self.start(140, ceiling=OSError("the CI slice has no control group")),
                         dict(vcpus=27, memory_gib=32))
        self.assertEqual(self.fitted_event["ceiling_spare_gib"], None)

    def test_the_approved_full_shape_is_pinned_against_a_later_host_probe(self):
        # The first host probe failed, so the full shape was the configured 64 GiB; QEMU's
        # arguments must not recompute 112 GiB once the probe recovers.
        failed = dict(cpus=0, memory_total=0, memory_available=0, cgroup=None)
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)), \
                patch.object(vm, "ci_ceiling", return_value=ceiling(90)):
            config = vm.pr_guest_fit(dict(self.config, ci_slot=1), caps=failed)
        self.assertEqual(capacity.guest_shape(config, self.caps), dict(vcpus=8, memory_gib=64))

    def test_the_ceiling_is_read_again_after_the_peer_scan(self):
        # The nightly guest touched 20 GiB under the ceiling while its peers were scanned.
        with (patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
              patch.object(vm, "ci_ceiling", side_effect=[ceiling(80), ceiling(60)])):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=140 * GIB))
        with (patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
              patch.object(vm, "ci_ceiling", return_value=ceiling(60))):
            settled = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=140 * GIB))
        self.assertEqual(room["ceiling_now"], settled["ceiling_now"])

    def test_a_zero_ceiling_is_measured_with_no_room(self):
        with (patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
              patch.object(vm, "ci_ceiling", return_value=(0, 0))):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=140 * GIB))
        self.assertLess(room["ceiling_now"], 0)
        self.assertFalse(room["ceiling_unreadable"])

    def test_a_spent_scan_budget_does_not_skip_a_readable_ceiling(self):
        # Successful but slow peer queries spend the pass's budget on the first slots; a later
        # slot still reads the hard ceiling (42 GiB free under 96 GiB) rather than taking it as unreadable.
        for index in range(2, 22):
            store.atomic(vm.slot_file(dict(ci_slot=index), "vm.json"),
                         dict(unit=f"g{index}.service", memory_gib=16, ci_kinds=["pr"]))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ci").mkdir()
            (root / "ci/memory.max").write_text(str(96 * GIB))
            (root / "ci/memory.current").write_text(str(54 * GIB))
            (root / "ci/memory.stat").write_text("file 0\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")
            clock = [0.0]

            def run(argv, check=False, timeout=30):
                if argv[3] == "tauceti-fleet-ci.slice":
                    return subprocess.CompletedProcess(argv, 0, "/ci\n", "")
                clock[0] += 3  # A slow but successful peer query.
                return subprocess.CompletedProcess(argv, 0, f"/{argv[3]}\n", "")

            real = Path
            with (patch.object(vm, "run", side_effect=run), patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]),
                  patch.object(vm, "ci_ceiling", REAL_CI_CEILING), patch.object(vm, "guest_held_bytes", return_value=0),
                  patch.object(vm, "Path", side_effect=lambda *a: root if a == ("/sys/fs/cgroup",) else real(*a))):
                vm.peer_scan_pass()
                rooms = [vm.pr_fit_room(dict(self.config, ci_slot=slot), 0, dict(self.caps, memory_available=40 * GIB))
                         for slot in range(22, 26)]
        self.assertGreaterEqual(vm._scan_budget["spent"], vm.PR_PEER_SCAN_PASS_SECONDS)
        self.assertEqual({room["ceiling_unreadable"] for room in rooms}, {False})
        self.assertEqual({room["ceiling_now"] for room in rooms}, {rooms[0]["ceiling_now"]})
        self.assertLess(rooms[-1]["ceiling_now"], vm.PR_MIN_MEMORY_GIB)

    def test_a_long_controller_pass_gets_no_second_budget(self):
        clock = [0.0]
        with patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]):
            vm.peer_scan_pass()
            vm._scan_budget["spent"] = vm.PR_PEER_SCAN_PASS_SECONDS
            clock[0] += vm.PR_PEER_SCAN_WINDOW_SECONDS + 60
            self.assertLessEqual(vm.scan_budget_left(), 0)
            # The next pass starts its own.
            vm.peer_scan_pass()
            self.assertEqual(vm.scan_budget_left(), vm.PR_PEER_SCAN_PASS_SECONDS)
            # Outside a controller pass (an enable) a spent budget renews after the window.
            vm.peer_scan_pass(controller=False)
            vm._scan_budget["spent"] = vm.PR_PEER_SCAN_PASS_SECONDS
            clock[0] += vm.PR_PEER_SCAN_WINDOW_SECONDS + 1
            self.assertEqual(vm.scan_budget_left(), vm.PR_PEER_SCAN_PASS_SECONDS)

    def booting_control_guest(self):
        store.atomic(vm.slot_file(dict(ci_slot=5), "vm.json"),
                     dict(ci_kinds=["queue-control"], memory_gib=8, started_at=1, unit="booting.service"))

    def test_the_launch_time_reservation_falls_back_once_the_budget_is_spent(self):
        self.booting_control_guest()
        config = dict(self.fitted(68), _ci_start_boot_reservation=10 * GIB)
        vm.peer_scan_pass()
        vm._scan_budget["spent"] = vm.PR_PEER_SCAN_PASS_SECONDS
        with (patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
              patch.object(vm, "run", side_effect=AssertionError("no query once the budget is spent"))):
            self.assertIsNone(vm.control_boot_reservation(budgeted=True))
            # The reservation measured before registration (10 GiB) takes its place: 44 less 10 GiB.
            self.assertEqual(self.refit(config, 68)["memory_gib"], 34)

    def test_a_launch_time_reservation_query_that_times_out_keeps_the_full_reservation(self):
        self.booting_control_guest()
        with (patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
              patch.object(vm, "run", side_effect=store.FleetError("systemctl timed out after 5s"))):
            self.assertEqual(vm.control_boot_reservation(budgeted=True), 8 * GIB)

    def test_a_failed_launch_time_measurement_keeps_the_approved_shape(self):
        config = self.fitted(68)
        with patch.object(vm, "pr_fit_room", side_effect=ValueError("worst-file RSS measurement has not been installed")):
            self.assertEqual(vm.pr_guest_refit(config), config)

    def test_the_pre_fit_queries_are_made_once_per_pass(self):
        # 28 PR slots deferring in one pass on slow but successful systemd: the CI slice and the
        # booting control guest are each looked up once, not once per slot.
        self.booting_control_guest()
        calls = []

        def run(argv, check=False, timeout=30):
            calls.append(argv[3])
            return subprocess.CompletedProcess(argv, 0, "/no/such/group\n", "")

        with patch.object(vm, "run", side_effect=run), \
                patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION):
            vm.peer_scan_pass()
            for _ in range(28):
                vm.start_memory_available()
                vm.control_boot_reservation()
                vm.control_boot_reservation(fit=True)
        self.assertEqual(sorted(calls), ["booting.service", "tauceti-fleet-ci.slice"])

    def pass_lookups(self, slots, fit_defers=True):
        """Run one controller pass of vm.start over `slots` ({index: config}) beside a booting
        control guest whose systemctl lookup fails after 12 s; return (elapsed, shared lookups,
        results). The fit defers every in-scope slot (the minimum does not fit the ceiling)."""
        self.booting_control_guest()
        clock = [self.clock]
        calls = []

        def run(argv, check=False, timeout=30):
            unit = argv[3]
            calls.append((unit, timeout))
            if unit == "booting.service":
                if timeout < 12:
                    clock[0] += timeout
                    raise store.FleetError(f"systemctl timed out after {timeout}s")
                clock[0] += 12
                return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")
            return subprocess.CompletedProcess(argv, 0, "/ci\n", "")

        started = []
        caps = dict(self.caps, memory_available=40 * GIB)
        results = {}
        with (
            patch.object(vm, "run", side_effect=run),
            patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
            patch.object(vm.lean_pressure, "memory", return_value=(96 * GIB, 60 * GIB)),
            patch.object(capabilities, "resources", return_value=caps),
            patch.object(vm, "ci_ceiling", return_value=ceiling(20 if fit_defers else 200)),
            patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(vm.time, "time", side_effect=lambda: clock[0]),
            patch.object(vm, "_start", side_effect=lambda config: started.append(config["ci_slot"]) or dict(started=True)),
            patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
            patch.object(vm, "event"),
            patch.object(vm, "pr_guest_launched"),
        ):
            vm.peer_scan_pass()
            for index, config in slots.items():
                try:
                    results[index] = vm.start(dict(config, ci_slot=index))
                except store.FleetError as exc:
                    results[index] = exc
        shared = [unit for unit, timeout in calls if unit == "booting.service" and timeout == 30]
        return clock[0] - self.clock, shared, results, started

    def test_a_pass_of_deferring_slots_publishes_worker_admission_in_time(self):
        # 18 PR slots defer in one controller pass beside a booting control guest whose systemctl
        # lookup fails after 12 s, through vm.start. On main the first slot launches and the start
        # pacing holds the other 17 before they measure anything (12 s). A fit deferral leaves the
        # pacing open, so each slot used to repeat the shared check's failing lookup (226 s, past
        # host.ADMISSION_HOLD). The slots now share its outcome; the fits' own lookups stay within
        # the pass's budget.
        from tauceti_fleet import host

        elapsed, shared, results, started = self.pass_lookups(
            {index: self.config for index in range(19) if index != 5})
        self.assertEqual(shared, ["booting.service"])  # Main's one lookup.
        self.assertEqual(started, [])
        self.assertLessEqual(elapsed, 12 + vm.PR_PEER_SCAN_PASS_SECONDS)
        self.assertLess(elapsed, host.ADMISSION_HOLD)

    def test_a_mixed_pass_makes_no_more_lookups_than_main_and_skips_no_slot(self):
        # Deferring PR slots, with a protected staging, control or native PR slot behind them.
        # The later slot reuses the shared check's failed lookup instead of repeating it, and
        # still launches: none is skipped or starved. (After a launch the start pacing holds the
        # rest of the pass, on main as here, so each case is its own pass.)
        from tauceti_fleet import host, native_runner

        cases = dict(protected=dict(self.config, ci_kinds=["staging"], ci_staging_reserved=True),
                     control=dict(self.config, ci_kinds=["queue-control"]),
                     native=dict(self.config, ci_kinds=["pr"]))
        for name, later in cases.items():
            with self.subTest(name):
                (store.state_dir() / "ci-start-pace.json").unlink(missing_ok=True)
                slots = {0: self.config, 1: self.config, 2: self.config, 3: later}
                chosen = lambda config, available: name == "native" and config["ci_slot"] == 3  # noqa: E731
                with patch.object(native_runner, "choose", side_effect=chosen):
                    elapsed, shared, results, started = self.pass_lookups(slots)
                self.assertEqual(shared, ["booting.service"])
                self.assertEqual([results[index] for index in (0, 1, 2)], [{}, {}, {}])
                self.assertEqual(started, [3])
                self.assertLessEqual(elapsed, 12 + vm.PR_PEER_SCAN_PASS_SECONDS)
                self.assertLess(elapsed, host.ADMISSION_HOLD)

    def test_a_shared_lookup_that_times_out_raises_for_each_slot_without_asking_again(self):
        calls = []

        def run(argv, check=False, timeout=30):
            calls.append(argv[3])
            raise store.FleetError("systemctl timed out after 30s")

        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            for _ in range(5):
                vm._shared_check["active"] = True
                try:
                    with self.assertRaises(store.FleetError):
                        vm.start_memory_available()
                finally:
                    vm._shared_check["active"] = False
        self.assertEqual(calls, [vm.CI_SLICE])

    def test_the_shared_check_keeps_mains_error_when_systemctl_cannot_start(self):
        vm.peer_scan_pass()
        with patch.object(vm, "run", side_effect=BlockingIOError(11, "Resource temporarily unavailable")):
            vm._shared_check["active"] = True
            try:
                with self.assertRaises(BlockingIOError):
                    vm.start_memory_available()
            finally:
                vm._shared_check["active"] = False

    def test_an_unreadable_wait_is_no_wait(self):
        path = vm.slot_file(dict(self.config, ci_slot=1), "pr-fit-wait.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertIsNone(self.start(40, ceiling=ceiling(90)))  # A fresh wait, not a slot error.
        self.assertEqual(store.read(path)["since"], self.clock - vm.CI_START_GAP_SECONDS)

    def test_a_systemctl_that_cannot_start_is_a_failed_lookup(self):
        vm.peer_scan_pass()
        with patch.object(vm, "run", side_effect=BlockingIOError(11, "Resource temporarily unavailable")):
            self.assertIsNone(vm.unit_group(vm.CI_SLICE, timeout=5, budgeted=True))
            # The fit's ceiling read treats it as an unreadable ceiling, not a slot error.
            with self.assertRaises(OSError):
                REAL_CI_CEILING()
        self.assertIsNotNone(self.start(58))

    def test_an_unreadable_booting_guest_keeps_the_start_checks_reservation(self):
        self.booting_control_guest()
        vm.peer_scan_pass()
        calls, run = self.lookups("/no/such/group\n")
        with patch.object(vm, "run", side_effect=run), \
                patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION):
            self.assertIsNone(vm.control_boot_reservation(budgeted=True))
            self.assertEqual(vm.pr_fit_reservation(dict(_ci_start_boot_reservation=3 * GIB)), 3 * GIB)

    def test_fit_queries_stop_late_in_a_controller_pass(self):
        with patch.object(vm.time, "monotonic", return_value=self.clock):
            vm.peer_scan_pass()
        with patch.object(vm.time, "monotonic", return_value=self.clock + vm.PR_PEER_SCAN_PASS_DEADLINE_SECONDS), \
                patch.object(vm, "run", side_effect=AssertionError("no query past the deadline")):
            self.assertLessEqual(vm.scan_budget_left(), 0)
            self.assertEqual(vm.unit_group("peer.service", budgeted=True), vm.UNQUERIED)

    def test_retired_guests_are_forgotten_each_pass(self):
        vm._known_groups.update({"retired.service": "/r", vm.CI_SLICE: "/ci"})
        self.booting_control_guest()
        vm._known_groups["booting.service"] = "/b"
        vm.peer_scan_pass()
        self.assertEqual(set(vm._known_groups), {vm.CI_SLICE, "booting.service"})

    def lookups(self, stdout):
        calls = []

        def run(argv, check=False, timeout=30):
            calls.append(argv[3])
            if isinstance(stdout, Exception):
                raise stdout
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        return calls, run

    def test_a_missing_ci_slice_cgroup_is_looked_up_once_per_pass(self):
        calls, run = self.lookups("/gone\n")
        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            for _ in range(3):
                with self.assertRaises(OSError):
                    REAL_CI_CEILING()
                self.assertIsNone(vm.start_memory_available())
        self.assertEqual(calls, ["tauceti-fleet-ci.slice"])

    def test_an_absent_ci_slice_is_trusted_only_while_its_cgroup_is_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = Path
            vm._known_groups[vm.CI_SLICE] = "/ci"  # Seen before, at that path.
            calls, run = self.lookups("\n")
            with (patch.object(vm, "run", side_effect=run),
                  patch.object(vm, "Path", side_effect=lambda *a: root if a == ("/sys/fs/cgroup",) else real(*a)),
                  patch.object(vm.lean_pressure, "memory", return_value=(96 * GIB, 10 * GIB))):
                vm.peer_scan_pass()
                for _ in range(3):
                    self.assertIsNone(vm.start_memory_available())
                self.assertEqual(calls, ["tauceti-fleet-ci.slice"])
                # A guest's start brings the slice up within the pass: the next start measures it,
                # as main would, without another query.
                (root / "ci").mkdir()
                self.assertEqual(vm.start_memory_available(), 10 * GIB)
                self.assertEqual(calls, ["tauceti-fleet-ci.slice"])
        # A unit never seen with a control group is asked again, since its absence cannot be checked.
        vm._known_groups.clear()
        calls, run = self.lookups("\n")
        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            vm.start_memory_available()
            vm.start_memory_available()
        self.assertEqual(len(calls), 2)

    def test_a_timed_out_lookup_is_asked_again_by_the_next_start(self):
        calls, run = self.lookups(store.FleetError("systemctl timed out after 30s"))
        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            with self.assertRaises(store.FleetError):
                vm.start_memory_available()
        # systemd recovers within the pass: the next slot's start measures, as on main.
        calls, run = self.lookups("/gone\n")
        with patch.object(vm, "run", side_effect=run):
            self.assertIsNone(vm.start_memory_available())
        self.assertEqual(calls, ["tauceti-fleet-ci.slice"])

    def test_the_repair_slice_is_looked_up_once_per_pass(self):
        calls, run = self.lookups("/no/repair\n")
        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            for _ in range(28):
                self.assertFalse(vm.repair_forced_to_swap())
        self.assertEqual(calls, [vm.REPAIR_SLICE])
        calls, run = self.lookups(store.FleetError("systemctl timed out after 30s"))
        with patch.object(vm, "run", side_effect=run):
            vm.peer_scan_pass()
            with self.assertRaises(store.FleetError):
                vm.repair_forced_to_swap()

    def test_booting_control_guests_are_read_on_both_sides_of_the_free_memory_sample(self):
        # The reservation is 2 GiB when first read and 8 GiB after the sample (the guest
        # returned 6 GiB of RAM it can touch again in between): the fit takes 8.
        readings = iter([2 * GIB, 8 * GIB])
        with (patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
              patch.object(vm, "ci_ceiling", return_value=None)):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), lambda: next(readings),
                                  dict(self.caps, memory_available=120 * GIB))
            settled = vm.pr_fit_room(dict(self.config, ci_slot=1), 8 * GIB,
                                     dict(self.caps, memory_available=120 * GIB))
        self.assertEqual(room["workers"], settled["workers"])

    def test_a_timed_out_slice_lookup_still_fails_main_s_start_check(self):
        with patch.object(vm, "run", side_effect=store.FleetError("systemctl timed out after 30s")):
            vm.peer_scan_pass()
            for _ in range(2):
                with self.assertRaises(store.FleetError):
                    vm.start_memory_available()

    def test_either_ceiling_read_that_succeeds_is_used(self):
        config = self.fitted(68)
        for reads in ([OSError("memory.stat"), ceiling(30)], [ceiling(30), OSError("memory.stat")]):
            with (patch.object(capabilities, "resources", return_value=dict(self.caps, memory_available=68 * GIB)),
                  patch.object(vm, "ci_ceiling", side_effect=reads),
                  patch.object(vm, "untouched_by_peer", side_effect=peers(0))):
                with self.assertRaisesRegex(store.FleetError, "launch withheld"):
                    vm.pr_guest_refit(config)

    def test_a_fleet_error_measuring_at_launch_time_keeps_the_approved_shape(self):
        config = self.fitted(68)
        with patch.object(vm, "pr_fit_room", side_effect=store.FleetError("Invalid state file vm.json")):
            self.assertEqual(vm.pr_guest_refit(config), config)

    def test_the_fit_reserves_booting_control_guests_by_guest_ram(self):
        # An 8 GiB queue-control guest charged 5 GiB, 2 GiB of it anonymous (1 GiB of that
        # QEMU's own allowance at most 2 GiB) and 3 GiB of file cache. The shared start check
        # keeps main's arithmetic (8 - 5); the fit counts guest RAM only (8 - (2 - 2)).
        self.booting_control_guest()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "boot").mkdir()
            (root / "boot/memory.current").write_text(str(5 * GIB))
            (root / "boot/memory.stat").write_text(f"anon {2 * GIB}\nfile {3 * GIB}\n")
            real = Path
            with (patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0, "/boot\n", "")),
                  patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
                  patch.object(vm, "Path", side_effect=lambda *a: root if a == ("/sys/fs/cgroup",) else real(*a))):
                vm.peer_scan_pass(controller=False)
                self.assertEqual(vm.control_boot_reservation(), 3 * GIB)
                self.assertEqual(vm.control_boot_reservation(fit=True), 8 * GIB)

    def test_the_fit_s_control_reservation_never_raises_and_falls_back_to_the_start_check(self):
        config = dict(self.config, _ci_start_boot_reservation=3 * GIB)
        for failure in (store.FleetError("Invalid state file vm.json"), store.FleetError("systemctl timed out")):
            with patch.object(vm, "control_boot_reservation", side_effect=failure):
                self.assertEqual(vm.pr_fit_reservation(config), 3 * GIB)
        # Once the budget is spent the booting guest is not queried at all.
        self.booting_control_guest()
        vm.peer_scan_pass()
        vm._scan_budget["spent"] = vm.PR_PEER_SCAN_PASS_SECONDS
        with (patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
              patch.object(vm, "run", side_effect=AssertionError("no query once the budget is spent"))):
            self.assertEqual(vm.pr_fit_reservation(config), 3 * GIB)
        # A query that times out inside the fit keeps the full reservation, without raising.
        vm.peer_scan_pass()
        with (patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
              patch.object(vm, "run", side_effect=store.FleetError("systemctl timed out after 5s"))):
            self.assertEqual(vm.pr_fit_reservation(config), 8 * GIB)

    def test_a_slow_failing_control_lookup_costs_the_fit_nothing_past_the_budget(self):
        # 18 deferring slots, a booting control guest whose lookup fails after 4 s every time:
        # the fits' reads of it stay within the pass's budget.
        self.booting_control_guest()
        clock = [0.0]
        spent = []

        def run(argv, check=False, timeout=30):
            clock[0] += min(4, timeout)
            spent.append(min(4, timeout))
            return subprocess.CompletedProcess(argv, 1, "", "")

        with (patch.object(vm, "run", side_effect=run), patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(vm, "control_boot_reservation", REAL_CONTROL_BOOT_RESERVATION),
              patch.object(vm, "untouched_by_peer", side_effect=peers(0))):
            vm.peer_scan_pass()
            for slot in range(2, 20):
                vm.pr_guest_fit(dict(self.config, ci_slot=slot), caps=dict(self.caps, memory_available=40 * GIB))
        self.assertLessEqual(sum(spent), vm.PR_PEER_SCAN_PASS_SECONDS)

    def test_booting_control_guests_do_not_hold_the_minimum_back(self):
        # 56 GiB free under a 96 GiB ceiling holds the 32 GiB minimum now; an 8 GiB control guest
        # still booting is the overcommit already shared, so the elapsed wait starts the minimum.
        with (patch.object(vm, "untouched_by_peer", side_effect=peers(0)),
              patch.object(vm, "ci_ceiling", return_value=ceiling(56))):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 8 * GIB, dict(self.caps, memory_available=40 * GIB))
            alone = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=40 * GIB))
        self.assertEqual(room["ceiling_now"], alone["ceiling_now"])
        self.assertGreaterEqual(room["ceiling_now"], vm.PR_MIN_MEMORY_GIB)
        # The projected fit still counts the guest's growth.
        self.assertEqual(room["ceiling"], alone["ceiling"] - 8)

    def test_every_fit_in_a_controller_pass_shares_one_scan_budget(self):
        for index in range(2, 22):
            store.atomic(vm.slot_file(dict(ci_slot=index), "vm.json"),
                         dict(unit=f"g{index}.service", memory_gib=16, ci_kinds=["pr"]))
        clock = [0.0]
        timeouts = []

        def slow(argv, check=False, timeout=30):
            timeouts.append(timeout)
            clock[0] += timeout
            raise store.FleetError("systemctl timed out")

        with (patch.object(vm, "run", side_effect=slow), patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(vm, "ci_ceiling", REAL_CI_CEILING)):
            vm.peer_scan_pass()
            # Ten empty PR slots, each deferring in the same pass.
            for slot in range(22, 32):
                vm.pr_fit_room(dict(self.config, ci_slot=slot), 0, dict(self.caps, memory_available=40 * GIB))
        # Every query, the CI slice's that keeps failing included, within the pass's budget.
        self.assertLessEqual(sum(timeouts), vm.PR_PEER_SCAN_PASS_SECONDS)
        # The next pass has its own budget.
        timeouts.clear()
        with patch.object(vm, "run", side_effect=slow), patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]):
            vm.peer_scan_pass()
            vm.pr_fit_room(dict(self.config, ci_slot=22), 0, dict(self.caps, memory_available=40 * GIB))
        self.assertGreater(sum(timeouts), 0)

    def test_ci_ceiling_reads_only_hard_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            slice_, parent = root / "a/ci", root / "a"
            slice_.mkdir(parents=True)
            for group, maximum, current in ((parent, str(100 * GIB), 60 * GIB), (slice_, "max", 30 * GIB)):
                (group / "memory.max").write_text(maximum)
                (group / "memory.current").write_text(str(current))
                (group / "memory.stat").write_text(f"file {10 * GIB}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")
            real = Path
            with (patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0, "/a/ci\n", "")),
                  patch.object(vm, "Path", side_effect=lambda *a: root if a == ("/sys/fs/cgroup",) else real(*a))):
                self.assertEqual(REAL_CI_CEILING(), (100 * GIB, 50 * GIB))
                (parent / "memory.max").write_text("max")
                self.assertIsNone(REAL_CI_CEILING())  # Counters are read afresh; the lookup is cached.
            for result in (subprocess.CompletedProcess([], 1, "", ""), subprocess.CompletedProcess([], 0, "\n", "")):
                # A failed query, and a slice with no control group: unreadable, not unbounded.
                vm.peer_scan_pass(controller=False)  # A new pass looks the slice up again.
                with patch.object(vm, "run", return_value=result):
                    with self.assertRaises(OSError):
                        REAL_CI_CEILING()
            # A listed slice whose cgroup has gone is unreadable, not unbounded.
            vm.peer_scan_pass(controller=False)
            with (patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0, "/a/gone\n", "")),
                  patch.object(vm, "Path", side_effect=lambda *a: root if a == ("/sys/fs/cgroup",) else real(*a))):
                with self.assertRaises(OSError):
                    REAL_CI_CEILING()

    def test_other_guests_are_read_before_free_memory(self):
        # A peer that grows between the reads is then counted twice, not missed.
        order = []

        def untouched(slot, deadline=None):
            order.append("peers")
            return {}

        def resources():
            order.append("free")
            return dict(self.caps, memory_available=120 * GIB)

        with (patch.object(vm, "untouched_by_peer", side_effect=untouched),
              patch.object(capabilities, "resources", side_effect=resources),
              patch.object(vm, "ci_ceiling", side_effect=lambda: order.append("ceiling"))):
            vm.pr_guest_fit(dict(self.config, ci_slot=1))
        self.assertEqual(order, ["peers", "free", "ceiling", "peers", "ceiling"])

    def test_a_peer_returning_ram_between_the_reads_does_not_enlarge_the_fit(self):
        # A 48 GiB peer has 20 GiB left to touch, then free-page reporting returns 10 GiB of it
        # just before free memory is read: 30 GiB left to touch, as the second peer read shows.
        with (patch.object(vm, "untouched_by_peer", side_effect=[{0: 20 * GIB}, {0: 30 * GIB}]),
              patch.object(vm, "ci_ceiling", return_value=None)):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=88 * GIB))
        with patch.object(vm, "untouched_by_peer", side_effect=peers(30 * GIB)), \
                patch.object(vm, "ci_ceiling", return_value=None):
            settled = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=88 * GIB))
        self.assertEqual(room["workers"], settled["workers"])

    def test_peers_are_bracketed_one_by_one(self):
        # Peer 2 returns 20 GiB before free memory is read, and peer 3 touches 20 GiB after it:
        # both scans total 20 GiB, but 40 GiB was still to be touched when free memory was read.
        scans = [{2: 0, 3: 20 * GIB}, {2: 20 * GIB, 3: 0}]
        with (patch.object(vm, "untouched_by_peer", side_effect=scans),
              patch.object(vm, "ci_ceiling", return_value=None)):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=100 * GIB))
        with patch.object(vm, "untouched_by_peer", side_effect=peers(40 * GIB)), \
                patch.object(vm, "ci_ceiling", return_value=None):
            settled = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=100 * GIB))
        self.assertEqual(room["workers"], settled["workers"])

    def test_peer_scans_are_bounded_together(self):
        guests = {index: dict(unit=f"g{index}.service", memory_gib=16, ci_kinds=["pr"]) for index in range(2, 12)}
        for index, value in guests.items():
            store.atomic(vm.slot_file(dict(ci_slot=index), "vm.json"), value)
        clock = [0.0]
        timeouts = []

        def slow(argv, check=False, timeout=30):
            # Every query hangs until its timeout.
            timeouts.append(timeout)
            clock[0] += timeout
            raise store.FleetError("systemctl timed out")

        with (patch.object(vm, "run", side_effect=slow), patch.object(vm.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(vm, "ci_ceiling", return_value=None)):
            room = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=400 * GIB))
        self.assertLessEqual(sum(timeouts), vm.PR_PEER_SCAN_SECONDS)
        # Peers left unread count their whole shape.
        with patch.object(vm, "untouched_by_peer", side_effect=peers(10 * 16 * GIB)), \
                patch.object(vm, "ci_ceiling", return_value=None):
            whole = vm.pr_fit_room(dict(self.config, ci_slot=1), 0, dict(self.caps, memory_available=400 * GIB))
        self.assertEqual(room["workers"], whole["workers"])

    def test_a_ceiling_too_small_for_the_minimum_caps_it(self):
        # A 48 GiB ceiling holds at most about 27 GiB of guest after its compiler margin and QEMU,
        # even idle: the minimum is capped there instead of waiting for ever.
        small = (48 * GIB, 48 * GIB)
        self.assertIsNone(self.start(40, ceiling=small))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS, ceiling=small)
        shape = self.start(40, ceiling=small)
        self.assertEqual(shape["memory_gib"], 27)
        self.assertLessEqual(shape["memory_gib"], vm.PR_MIN_MEMORY_GIB)
        # The fitted event says the ceiling capped the minimum.
        self.assertEqual(self.fitted_event["minimum_capped_by_ceiling"], True)
        self.assertEqual(self.fitted_event["minimum_gib"], 27)
        # Not below the floor, and no cap where the ceiling can hold the setting.
        self.assertEqual(vm.pr_fit_minimum(self.config, dict(vcpus=96, memory_gib=112), dict(ceiling_cap=3)),
                         (vm.PR_MIN_MEMORY_FLOOR_GIB, True))
        self.assertEqual(vm.pr_fit_minimum(self.config, dict(vcpus=96, memory_gib=112), dict(ceiling_cap=90)),
                         (vm.PR_MIN_MEMORY_GIB, False))

    def test_the_first_fit_keeps_the_ceiling_when_the_host_probe_fails(self):
        failed = dict(cpus=0, memory_total=0, memory_available=0, cgroup=None)
        config = dict(self.config, ci_slot=1)
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)):
            with patch.object(vm, "ci_ceiling", return_value=ceiling(30)):
                # 8 GiB fits under the ceiling: the 64 GiB configured guest waits.
                self.assertIsNone(vm.pr_guest_fit(config, caps=failed))
            with patch.object(vm, "ci_ceiling", return_value=ceiling(70)):
                fitted = vm.pr_guest_fit(config, caps=failed)
        self.assertEqual(capacity.guest_shape(fitted, failed)["memory_gib"], 48)
        self.assertIn("_ci_fit", fitted)  # So the launch-time check runs too.

    def test_a_failed_full_size_launch_keeps_an_elapsed_wait(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        # Memory briefly allows the full shape, but its launch fails; then it drops again.
        self.assertIsNone(self.start(140, fail=True))
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))

    def test_refit_keeps_the_ceiling_when_the_host_probe_fails(self):
        with patch.object(vm, "untouched_by_peer", side_effect=peers(0)), \
                patch.object(vm, "ci_ceiling", return_value=ceiling(90)):
            config = vm.pr_guest_fit(dict(self.config, ci_slot=1), caps=dict(self.caps, memory_available=68 * GIB))
        self.assertEqual(capacity.guest_shape(config, self.caps)["memory_gib"], 44)
        failed = dict(cpus=0, memory_total=0, memory_available=0, cgroup=None)
        with (patch.object(capabilities, "resources", return_value=failed),
              patch.object(vm, "ci_ceiling", return_value=ceiling(30)),
              patch.object(vm, "untouched_by_peer", side_effect=peers(0))):
            with self.assertRaisesRegex(store.FleetError, "launch withheld"):
                vm.pr_guest_refit(config)

    def test_retries_that_fit_keep_a_due_wait_from_going_stale(self):
        self.assertIsNone(self.start(40))
        self.wait(40, vm.PR_MEMORY_DEFER_SECONDS - vm.CI_START_GAP_SECONDS)
        # 34 GiB fits for longer than the staleness window, but every launch fails.
        end = self.clock + vm.PR_DEFER_STALE_SECONDS + 60
        while self.clock < end:
            self.assertIsNone(self.start(58, fail=True))
        # Memory drops again: the wait already ran, so the minimum starts at once.
        self.assertEqual(self.start(40), dict(vcpus=27, memory_gib=32))

    def test_untouched_guest_bytes_counts_other_live_vm_guests(self):
        from tauceti_fleet import native_runner
        guests = {0: dict(unit="nightly.service", memory_gib=64, ci_kinds=["nightly"]),
                  1: dict(unit="own.service", memory_gib=112, ci_kinds=["pr", "staging"]),
                  2: dict(unit="native.service", memory_gib=96, runtime=native_runner.RUNTIME),
                  3: dict(unit="booting.service", memory_gib=4, ci_kinds=["control"]),
                  4: dict(unit="stopped.service", memory_gib=64, ci_kinds=["pr"]),
                  5: dict(unit="queue.service", memory_gib=8, ci_kinds=["queue-control"], online_observed_at=1.0),
                  6: dict(unit="unknown.service", memory_gib=16, ci_kinds=["docs"])}
        for index, value in guests.items():
            store.atomic(vm.slot_file(dict(ci_slot=index), "vm.json"), value)

        def show(argv, check=False, timeout=30):
            unit = argv[3]
            if unit == "unknown.service":
                return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")
            # The stopped guest has no control group.
            return subprocess.CompletedProcess(argv, 0, "" if unit == "stopped.service" else f"/{unit}", "")

        # The nightly QEMU holds 24 GiB besides clean host file cache, 2 GiB of it QEMU's own; the
        # online queue-control guest holds 2 GiB, all of which may be QEMU's. The booting control
        # guest is control_boot_reservation's.
        held = {"/sys/fs/cgroup/nightly.service": 24 * GIB, "/sys/fs/cgroup/queue.service": 2 * GIB}
        with (patch.object(vm, "run", side_effect=show),
              patch.object(vm, "guest_held_bytes", side_effect=lambda group: held[str(group)])):
            self.assertEqual(vm.untouched_guest_bytes(1), ((64 - 22) + 8 + 16) * GIB)

            # A query that times out counts the whole shape too.
            def slow(argv, check=False, timeout=30):
                if argv[3] == "nightly.service":
                    raise store.FleetError("systemctl timed out after 5s")
                return show(argv, check)

            vm.peer_scan_pass(controller=False)  # In a later pass.
            with patch.object(vm, "run", side_effect=slow):
                self.assertEqual(vm.untouched_guest_bytes(1), (64 + 8 + 16) * GIB)

    def test_guest_held_bytes_leaves_out_clean_file_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            group = Path(directory)
            (group / "memory.current").write_text(str(30 * GIB))
            (group / "memory.stat").write_text(
                f"anon {24 * GIB}\nfile {7 * GIB}\nshmem {GIB}\nfile_dirty 0\nfile_writeback 0\n")
            self.assertEqual(vm.guest_held_bytes(group), 24 * GIB)
            # Dirty qcow2 cache awaiting writeback is not guest RAM either.
            (group / "memory.stat").write_text(f"anon {20 * GIB}\nfile {6 * GIB}\nshmem 0\nfile_dirty {4 * GIB}\n"
                                               "file_writeback 0\n")
            self.assertEqual(vm.guest_held_bytes(group), 20 * GIB)
            self.assertEqual(vm.guest_held_bytes(group / "missing"), 0)

    def test_qemu_receives_the_fitted_shape(self):
        args = vm.qemu_args(dict(self.config, _ci_shape=dict(vcpus=32, memory_gib=38)), vm.Path("/tmp/x"),
                            "disk", "seed", events=False)
        self.assertEqual(args[args.index("-smp") + 1], "32")
        self.assertEqual(args[args.index("-m") + 1], str(38 * 1024))


if __name__ == "__main__":
    unittest.main()
