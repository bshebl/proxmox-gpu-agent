"""Unit tests for proxmox-gpu-agent's local logic (no Proxmox needed).

Run:  python -m unittest test_proxmox_gpu_agent -v   (from the project directory)
"""

import importlib.machinery
import importlib.util
import os
import shutil
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))

_SRC = os.path.join(_HERE, "proxmox-gpu-agent")
_spec = importlib.util.spec_from_file_location(
    "proxmox_gpu_agent", _SRC, loader=importlib.machinery.SourceFileLoader("proxmox_gpu_agent", _SRC)
)
gk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gk)


def make_cfg(**kw):
    cfg = gk.Config("/dev/null")
    cfg.pci_ids = set(kw.pop("pci_ids", ["10de:1287"]))
    cfg.tag = kw.pop("tag", "gpu")
    cfg.mapping_id = kw.pop("mapping_id", "gpu-pool")
    cfg.description_marker = kw.pop("description_marker", "")
    return cfg


def tmp_conf(content: str):
    fd, path = tempfile.mkstemp(suffix=".conf")
    with os.fdopen(fd, "w") as fh:
        fh.write(content)
    return path


def fake_pool():
    def unit(slot, grp=44):
        return gk.PoolUnit(
            [
                gk.PCIFunc(f"{slot}.0", "10de:1287", grp, "vfio-pci", "10de:0001"),
                gk.PCIFunc(f"{slot}.1", "10de:0e0f", grp, "vfio-pci", "10de:0001"),
            ]
        )

    return {"0000:01:00": unit("0000:01:00"), "0000:02:00": unit("0000:02:00", 45)}


class TestParse(unittest.TestCase):
    def test_parse_vm_config(self):
        content = (
            "#Test%20VM%20notes\n"
            "#%20gpu%20agent%20target\n"
            "bios: ovmf\n"
            "machine: pc-q35-11.0+pve1\n"
            "description: legacy%20text\n"
            "tags: gpu,prod\n"
            "hostpci0: 0000:86:00,pcie=1\n"
            "ostype: win11\n"
            "hostpci3: mapping=other\n"
            "template: 0\n"
        )
        path = tmp_conf(content)
        try:
            vm = gk.parse_vm_config(path, 100)
            self.assertEqual(vm.tags, "gpu,prod")
            self.assertEqual(vm.machine, "pc-q35-11.0+pve1")
            self.assertEqual(vm.hostpci[0], (6, "0000:86:00,pcie=1"))
            self.assertEqual(vm.hostpci[3], (8, "mapping=other"))
            self.assertIn("Test VM notes", vm.description)
            self.assertIn("gpu agent target", vm.description)
            self.assertIn("legacy text", vm.description)
            self.assertFalse(vm.is_template())
        finally:
            os.unlink(path)

    def test_parse_snapshot_comments_not_main(self):
        content = (
            "#RealMainDescription\n"
            "bios: ovmf\n"
            "[snap1]\n"
            "#Snapshot%20GPU%20agent%20note\n"
            "parent: snap0\n"
            "[PENDING]\n"
            "net1: something\n"
        )
        path = tmp_conf(content)
        try:
            vm = gk.parse_vm_config(path, 101)
            self.assertEqual(vm.description.strip(), "RealMainDescription")
        finally:
            os.unlink(path)

    def test_nodename_strips_domain(self):
        # mirrors PVE::INotify::nodename (domain part stripped, case kept)
        saved_uname = os.uname
        try:
            os.uname = lambda: type("U", (), {"nodename": "MyHost.example.com"})()
            self.assertEqual(gk.nodename(), "MyHost")
            os.uname = lambda: type("U", (), {"nodename": "pve"})()
            self.assertEqual(gk.nodename(), "pve")
        finally:
            os.uname = saved_uname

    def test_template_detected(self):
        path = tmp_conf("template: 1\ntags: gpu\n")
        try:
            vm = gk.parse_vm_config(path, 101)
            self.assertTrue(vm.is_template())
        finally:
            os.unlink(path)

    def test_tag_count(self):
        vm = gk.VMInfo(1)
        vm.tags = "prod, gpu2 ,x"
        self.assertEqual(gk.vm_tag_count(vm, "gpu"), 2)
        vm.tags = "gpu"
        self.assertEqual(gk.vm_tag_count(vm, "gpu"), 1)
        vm.tags = "gpuish"
        self.assertEqual(gk.vm_tag_count(vm, "gpu"), 0)
        vm.tags = "GPU2"
        self.assertEqual(gk.vm_tag_count(vm, "gpu"), 0)  # PVE tags are case-sensitive

    def test_split_hostpci_value(self):
        self.assertEqual(
            gk.split_hostpci_value("0000:86:00,pcie=1"),
            ("host:0000:86:00", ["pcie=1"]),
        )
        self.assertEqual(
            gk.split_hostpci_value("host=0000:01:00.0;0000:01:00.1,x-vga=1"),
            ("host:0000:01:00.0;0000:01:00.1", ["x-vga=1"]),
        )
        self.assertEqual(
            gk.split_hostpci_value("mapping=gpu-pool,pcie=1"),
            ("mapping:gpu-pool", ["pcie=1"]),
        )
        self.assertEqual(
            gk.split_hostpci_value("mapping=other-pool"),
            ("mapping:other-pool", []),
        )
        self.assertEqual(
            gk.split_hostpci_value("pcie=1,mapping=other-pool"),  # non-head primary key
            ("mapping:other-pool", ["pcie=1"]),
        )
        self.assertEqual(
            gk.split_hostpci_value("mdev=i915-GT1,rombar=0"),
            ("unknown", ["mdev=i915-GT1", "rombar=0"]),
        )
        self.assertEqual(
            gk.split_hostpci_value("mapping=a,host=00:01:00"),  # invalid: both keys
            ("unknown", ["mapping=a", "host=00:01:00"]),
        )

    def test_addr_slots(self):
        self.assertEqual(gk.hostpci_addr_slots("0000:86:00"), ["0000:86:00"])
        self.assertEqual(gk.hostpci_addr_slots("86:00"), ["0000:86:00"])
        self.assertEqual(
            gk.hostpci_addr_slots("0000:01:00.0;0000:01:00.1"),
            ["0000:01:00", "0000:01:00"],
        )


class TestPatch(unittest.TestCase):
    def setUp(self):
        self.lockdir = tempfile.mkdtemp()
        self.rundir = tempfile.mkdtemp()
        self._saved = (gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR)
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self.lockdir, self.rundir

    def tearDown(self):
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self._saved

    def test_convert_static_entry(self):
        content = (
            "bios: ovmf\nmachine: pc-q35-11.0+pve1\ntags: gpu\n"
            "hostpci0: 0000:01:00,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            notes, changed = gk.patch_vm_config(path, 100, make_cfg(), fake_pool())
            self.assertTrue(changed)
            self.assertTrue(any("0000:01:00" in n for n in notes))
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=gpu-pool,pcie=1", text)
            self.assertIn("tags: gpu", text)
            self.assertIn("machine: pc-q35-11.0+pve1", text)
        finally:
            os.unlink(path)

    def test_skip_when_not_tagged(self):
        path = tmp_conf("bios: ovmf\nhostpci0: 0000:01:00,pcie=1\n")
        try:
            _notes, changed = gk.patch_vm_config(path, 110, make_cfg(), fake_pool())
            self.assertFalse(changed)
        finally:
            os.unlink(path)

    def test_skip_running(self):
        path = tmp_conf("bios: ovmf\ntags: gpu\nhostpci0: 0000:01:00,pcie=1\n")
        pidfile = os.path.join(self.rundir, "111.pid")
        with open(pidfile, "w") as fh:
            fh.write("12345\n")
        try:
            notes, changed = gk.patch_vm_config(path, 111, make_cfg(), fake_pool())
            self.assertFalse(changed)
            self.assertTrue(any("running" in n for n in notes))
        finally:
            os.unlink(path)
            os.unlink(pidfile)

    def test_skip_locked(self):
        path = tmp_conf("bios: ovmf\ntags: gpu\nlock: backup\n")
        try:
            notes, changed = gk.patch_vm_config(path, 112, make_cfg(), fake_pool())
            self.assertFalse(changed)
            self.assertTrue(any("lock" in n for n in notes))
        finally:
            os.unlink(path)

    def test_add_entries_for_gpu2(self):
        path = tmp_conf("bios: ovmf\nmachine: q35\ntags: gpu2\nostype: win11\n")
        try:
            notes, changed = gk.patch_vm_config(path, 113, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=gpu-pool,pcie=1", text)
            self.assertIn("hostpci1: mapping=gpu-pool,pcie=1", text)
            self.assertEqual(text.count("hostpci"), 2)
        finally:
            os.unlink(path)

    def test_add_after_existing_manual_entry(self):
        path = tmp_conf("machine: q35\ntags: gpu\nhostpci0: 0000:99:00,pcie=1\n")
        try:
            notes, changed = gk.patch_vm_config(path, 114, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: 0000:99:00,pcie=1", text)
            self.assertIn("hostpci1: mapping=gpu-pool", text)
        finally:
            os.unlink(path)

    def test_already_ok_no_rewrite(self):
        path = tmp_conf("machine: q35\ntags: gpu\nhostpci0: mapping=gpu-pool,pcie=1\n")
        try:
            with open(path) as fh:
                before = fh.read()
            notes, changed = gk.patch_vm_config(path, 115, make_cfg(), fake_pool())
            self.assertFalse(changed)
            with open(path) as fh:
                self.assertEqual(before, fh.read())
        finally:
            os.unlink(path)

    def test_description_marker_counts(self):
        path = tmp_conf("machine: q35\ndescription: this VM needs the GPU agent\n")
        try:
            cfg = make_cfg(description_marker="GPU agent")
            notes, changed = gk.patch_vm_config(path, 116, cfg, fake_pool())
            self.assertTrue(changed)
        finally:
            os.unlink(path)

    def test_description_marker_in_comment_lines(self):
        # PVE 9 style: description stored as URI-escaped '#' comment lines
        content = "#Production%20game%20VM%20(gpu%20agent%20managed)\nmachine: q35\n"
        path = tmp_conf(content)
        try:
            cfg = make_cfg(description_marker="GPU agent")
            notes, changed = gk.patch_vm_config(path, 119, cfg, fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=gpu-pool,pcie=1", text)
        finally:
            os.unlink(path)

    def test_trailing_newline_fixed(self):
        path = tmp_conf("machine: q35\ntags: gpu")  # last line without newline
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            self.assertFalse(data.endswith(b"\n"))
            gk.patch_vm_config(path, 117, make_cfg(), fake_pool())
            with open(path, "rb") as fh:
                self.assertTrue(fh.read().endswith(b"\n"))
        finally:
            os.unlink(path)

    def test_idempotent_on_second_run(self):
        path = tmp_conf("machine: q35\ntags: gpu\n")
        try:
            gk.patch_vm_config(path, 118, make_cfg(), fake_pool())
            notes2, changed2 = gk.patch_vm_config(path, 118, make_cfg(), fake_pool())
            self.assertFalse(changed2)
        finally:
            os.unlink(path)

    def test_snapshot_section_hostpci_ignored(self):
        # a snapshot's hostpci/tags must not be mistaken for the VM's hardware
        content = (
            "bios: ovmf\n"
            "machine: q35\n"
            "tags: gpu\n"
            "hostpci0: mapping=gpu-pool\n"
            "[snap1]\n"
            "hostpci0: 0000:86:00,pcie=1\n"
            "tags: gpu2\n"
            "description: snapshot\n"
        )
        path = tmp_conf(content)
        try:
            _notes, changed = gk.patch_vm_config(path, 130, make_cfg(), fake_pool())
            self.assertFalse(changed)  # have=1 (mapping) == need=1 -> no rewrite
            with open(path) as fh:
                self.assertIn("[snap1]\nhostpci0: 0000:86:00,pcie=1", fh.read())
        finally:
            os.unlink(path)

    def test_pending_section_skipped(self):
        content = (
            "bios: ovmf\n"
            "tags: gpu\n"
            "[PENDING]\n"
            "hostpci0: 0000:01:00,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            notes, changed = gk.patch_vm_config(path, 131, make_cfg(), fake_pool())
            self.assertFalse(changed)
            self.assertTrue(any("PENDING" in n for n in notes))
        finally:
            os.unlink(path)

    def test_mixed_pool_and_manual_entry_left_alone(self):
        content = (
            "machine: q35\n"
            "tags: gpu\n"
            "hostpci0: host=0000:01:00.0;0000:99:00.0,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            notes, changed = gk.patch_vm_config(path, 132, make_cfg(), fake_pool())
            self.assertFalse(changed)
            self.assertTrue(any("mixes pool" in n for n in notes))
        finally:
            os.unlink(path)

    def test_non_head_mapping_key_counts(self):
        content = "machine: q35\ntags: gpu\nhostpci0: pcie=1,mapping=gpu-pool\n"
        path = tmp_conf(content)
        try:
            _notes, changed = gk.patch_vm_config(path, 133, make_cfg(), fake_pool())
            self.assertFalse(changed)  # recognized, have=1 == need=1
        finally:
            os.unlink(path)

    def test_add_lands_in_main_section_not_snapshot(self):
        # main section without hostpci + trailing snapshot section: the new
        # entry must go into the main section, never into the snapshot
        content = (
            "machine: q35\n"
            "tags: gpu\n"
            "parent: snap1\n"
            "[snap1]\n"
            "machine: q35\n"
            "tags: gpu\n"
            "hostpci0: 0000:86:00,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            _notes, changed = gk.patch_vm_config(path, 141, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=gpu-pool,pcie=1\n[snap1]", text)
            self.assertEqual(text.count("hostpci"), 2)
        finally:
            os.unlink(path)

    def test_snapshot_duplicates_removed_keeps_first(self):
        # garbage from the EOF-insertion bug: identical copies of the mapping
        # entry appended into a snapshot section; dedupe, keep the first
        content = (
            "machine: q35\n"
            "tags: gpu\n"
            "[snap1]\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            notes, changed = gk.patch_vm_config(path, 142, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            # one in the (now populated) main section, the snapshot keeps its own
            self.assertEqual(text.count("hostpci0: mapping=gpu-pool,pcie=1"), 2)
            self.assertTrue(any("removed 2 duplicate" in n for n in notes))
            _notes2, changed2 = gk.patch_vm_config(path, 142, make_cfg(), fake_pool())
            self.assertFalse(changed2)
        finally:
            os.unlink(path)

    def test_duplicates_removed_while_running(self):
        # snapshot-section cleanup only touches sections, so it is safe to
        # apply while the VM is running
        content = (
            "machine: q35\n"
            "tags: gpu\n"
            "[snap1]\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
        )
        path = tmp_conf(content)
        pidfile = os.path.join(self.rundir, "143.pid")
        with open(pidfile, "w") as fh:
            fh.write("777\n")
        try:
            notes, changed = gk.patch_vm_config(path, 143, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertEqual(text.count("[snap1]\nhostpci0: mapping=gpu-pool,pcie=1\n"), 1)
            self.assertTrue(any("removed 1 duplicate" in n for n in notes))
            self.assertFalse(any("(added)" in n for n in notes))  # hardware untouched
        finally:
            os.unlink(path)
            os.unlink(pidfile)


class TestEnsureSnippet(unittest.TestCase):
    def test_creates_missing_snippet_dirs(self):
        base = tempfile.mkdtemp()
        try:
            path = os.path.join(base, "snippets", "proxmox-gpu-agent-hook.sh")
            gk._ensure_snippet(path, "/etc/proxmox-gpu-agent/proxmox-gpu-agent.conf")
            with open(path, encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn("proxmox-gpu-agent", content)
            self.assertIn("/etc/proxmox-gpu-agent/proxmox-gpu-agent.conf", content)
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestSnapshots(unittest.TestCase):
    def setUp(self):
        self.confdir = tempfile.mkdtemp()
        self.rundir = tempfile.mkdtemp()
        self._saved = (gk.PVE_CONF_DIR, gk.PVE_RUN_DIR)
        gk.PVE_CONF_DIR, gk.PVE_RUN_DIR = self.confdir, self.rundir

    def tearDown(self):
        gk.PVE_CONF_DIR, gk.PVE_RUN_DIR = self._saved
        shutil.rmtree(self.confdir, ignore_errors=True)
        shutil.rmtree(self.rundir, ignore_errors=True)

    def test_conf_snapshot_tracks_content_changes(self):
        with open(os.path.join(self.confdir, "100.conf"), "w") as fh:
            fh.write("tags: gpu\n")
        p2 = os.path.join(self.confdir, "101.conf")
        with open(p2, "w") as fh:
            fh.write("tags: prod\n")
        snap1 = gk._conf_snapshot(self.confdir)
        self.assertEqual(len(snap1), 2)
        # same-length in-place edit must still be detected (content hash)
        with open(p2, "w") as fh:
            fh.write("tags: gpub\n")
        snap2 = gk._conf_snapshot(self.confdir)
        self.assertNotEqual(snap1, snap2)
        # deletion changes the set
        os.unlink(p2)
        self.assertEqual(len(gk._conf_snapshot(self.confdir)), 1)
        # non-vmid files are ignored
        with open(os.path.join(self.confdir, "README"), "w") as fh:
            fh.write("x")
        self.assertEqual(len(gk._conf_snapshot(self.confdir)), 1)

    def test_run_snapshot_tracks_entry_changes(self):
        self.assertEqual(gk._run_snapshot(self.rundir), ())
        with open(os.path.join(self.rundir, "100.pid"), "w") as fh:
            fh.write("1\n")
        self.assertEqual(gk._run_snapshot(self.rundir), ("100.pid",))


class TestForeignMappingRefs(unittest.TestCase):
    def setUp(self):
        self.lockdir = tempfile.mkdtemp()
        self.rundir = tempfile.mkdtemp()
        self._saved = (gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR)
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self.lockdir, self.rundir

    def tearDown(self):
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self._saved

    def test_foreign_refs_only_skipped(self):
        path = tmp_conf("machine: q35\ntags: gpu\nhostpci0: mapping=other-pool,pcie=1\n")
        try:
            notes, changed = gk.patch_vm_config(path, 140, make_cfg(), fake_pool())
            self.assertFalse(changed)
            self.assertTrue(any("non-proxmox-gpu-agent mapping refs" in n for n in notes))
            with open(path) as fh:
                self.assertIn("mapping=other-pool", fh.read())  # untouched
        finally:
            os.unlink(path)

    def test_mix_of_ours_and_foreign_manages_ours_only(self):
        path = tmp_conf(
            "machine: q35\ntags: gpu2\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hostpci1: mapping=other-pool,pcie=1\n"
        )
        try:
            notes, changed = gk.patch_vm_config(path, 141, make_cfg(), fake_pool())
            self.assertTrue(changed)  # have=1 < need=2 -> one added
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci2: mapping=gpu-pool", text)
            self.assertIn("hostpci1: mapping=other-pool", text)
        finally:
            os.unlink(path)

    def test_foreign_plus_convertible_still_converts(self):
        path = tmp_conf(
            "machine: q35\ntags: gpu\n"
            "hostpci0: mapping=other-pool\n"
            "hostpci1: 0000:01:00,pcie=1\n"
        )
        try:
            _notes, changed = gk.patch_vm_config(path, 142, make_cfg(), fake_pool())
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=other-pool", text)
            self.assertIn("hostpci1: mapping=gpu-pool,pcie=1", text)
        finally:
            os.unlink(path)

    def test_hookscript_injected_when_stopped(self):
        path = tmp_conf("machine: q35\ntags: gpu\n")
        try:
            notes, changed = gk.patch_vm_config(
                path, 143, make_cfg(), fake_pool(), hs_volid="local:snippets/proxmox-gpu-agent-hook.sh"
            )
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hookscript: local:snippets/proxmox-gpu-agent-hook.sh", text)
            self.assertIn("hostpci0: mapping=gpu-pool", text)
            # idempotent second run
            _n2, changed2 = gk.patch_vm_config(
                path, 143, make_cfg(), fake_pool(), hs_volid="local:snippets/proxmox-gpu-agent-hook.sh"
            )
            self.assertFalse(changed2)
        finally:
            os.unlink(path)

    def test_hookscript_injected_while_running(self):
        path = tmp_conf("machine: q35\ntags: gpu\n")
        pidfile = os.path.join(self.rundir, "144.pid")
        with open(pidfile, "w") as fh:
            fh.write("99\n")
        try:
            notes, changed = gk.patch_vm_config(
                path, 144, make_cfg(), fake_pool(), hs_volid="local:snippets/proxmox-gpu-agent-hook.sh"
            )
            self.assertTrue(changed)  # injection writes even when running
            with open(path) as fh:
                self.assertIn("hookscript:", fh.read())
        finally:
            os.unlink(path)
            os.unlink(pidfile)

    def test_custom_hookscript_left_alone(self):
        # a user-run hookscript is not replaced - but the GPU assignment still happens
        path = tmp_conf(
            "machine: q35\ntags: gpu\nhookscript: local:snippets/custom.sh\n"
        )
        try:
            notes, changed = gk.patch_vm_config(
                path, 145, make_cfg(), fake_pool(), hs_volid="local:snippets/proxmox-gpu-agent-hook.sh"
            )
            self.assertTrue(changed)  # hostpci0 assignment happens
            with open(path) as fh:
                text = fh.read()
            self.assertIn("local:snippets/custom.sh", text)  # user hook preserved
            self.assertNotIn("proxmox-gpu-agent-hook.sh", text)  # ours not injected
            self.assertIn("hostpci0: mapping=gpu-pool", text)
        finally:
            os.unlink(path)

    def test_no_hookscript_without_volid(self):
        path = tmp_conf("machine: q35\ntags: gpu\n")
        try:
            note_s, _ = gk.patch_vm_config(path, 146, make_cfg(), fake_pool(), hs_volid=None)
            self.assertFalse(any("hookscript" in n for n in note_s))
        finally:
            os.unlink(path)


class TestUntagRemovesHookscript(unittest.TestCase):
    UNI = "local:snippets/proxmox-gpu-agent-hook.sh"

    def setUp(self):
        self.lockdir = tempfile.mkdtemp()
        self.rundir = tempfile.mkdtemp()
        self._saved = (gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR)
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self.lockdir, self.rundir

    def tearDown(self):
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self._saved

    def test_removed_when_untagged(self):
        # the tag moved to 'prod': our hook AND our mapping entry must go
        path = tmp_conf(
            "machine: q35\ntags: prod\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        try:
            notes, changed = gk.patch_vm_config(
                path, 160, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertNotIn("proxmox-gpu-agent-hook.sh", text)
            self.assertNotIn("mapping=gpu-pool", text)
            self.assertTrue(any("hookscript removed" in n for n in notes))
            self.assertTrue(any("hostpci0 (mapping=gpu-pool) removed" in n for n in notes))
            # idempotent second run
            _n2, changed2 = gk.patch_vm_config(
                path, 160, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertFalse(changed2)
        finally:
            os.unlink(path)

    def test_user_hookscript_kept_when_untagged(self):
        path = tmp_conf("machine: q35\ntags: prod\nhookscript: local:snippets/custom.sh\n")
        try:
            notes, changed = gk.patch_vm_config(
                path, 161, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertFalse(changed)
            self.assertFalse(any("hookscript" in n for n in notes))
            with open(path) as fh:
                self.assertIn("custom.sh", fh.read())
        finally:
            os.unlink(path)

    def test_removed_while_running(self):
        # like the injection, removal is safe while running (hook only runs at start)
        path = tmp_conf(
            "machine: q35\nhookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        pidfile = os.path.join(self.rundir, "162.pid")
        with open(pidfile, "w") as fh:
            fh.write("99\n")
        try:
            notes, changed = gk.patch_vm_config(
                path, 162, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                self.assertNotIn("hookscript", fh.read())
            self.assertTrue(any("hookscript removed" in n for n in notes))
        finally:
            os.unlink(path)
            os.unlink(pidfile)

    def test_removed_while_enforcement_disabled(self):
        # hookscript_storage switched to 'none' later (hs_volid resolves to
        # None): stale entries from an earlier config are still cleaned
        path = tmp_conf(
            "machine: q35\ntags: prod\n"
            "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        try:
            notes, changed = gk.patch_vm_config(
                path, 165, make_cfg(), fake_pool(), hs_volid=None
            )
            self.assertTrue(changed)
            with open(path) as fh:
                self.assertNotIn("hookscript", fh.read())
            self.assertTrue(any("hookscript removed" in n for n in notes))
        finally:
            os.unlink(path)

    def test_snapshot_section_copy_kept(self):
        # historical snapshot sections keep their copy: only the main section
        # is cleaned (a snapshot restore is re-cleaned on the next sync)
        content = (
            "machine: q35\n"
            "tags: prod\n"
            "[snap1]\n"
            "machine: q35\n"
            "tags: gpu\n"
            "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        path = tmp_conf(content)
        try:
            _notes, changed = gk.patch_vm_config(
                path, 163, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertFalse(changed)
            with open(path) as fh:
                self.assertIn(
                    "[snap1]\nmachine: q35\ntags: gpu\n"
                    "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n",
                    fh.read(),
                )
        finally:
            os.unlink(path)

    def test_retag_reinjects(self):
        path = tmp_conf(
            "machine: q35\ntags: prod\n"
            "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        try:
            _notes, changed = gk.patch_vm_config(
                path, 164, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                self.assertNotIn("hookscript", fh.read())
            # tag it again -> assignment and enforcement come back
            with open(path, "w") as fh:
                fh.write("machine: q35\ntags: gpu\n")
            notes, changed = gk.patch_vm_config(
                path, 164, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hookscript: local:snippets/proxmox-gpu-agent-hook.sh", text)
            self.assertIn("hostpci0: mapping=gpu-pool", text)
            self.assertTrue(any("hookscript ->" in n for n in notes))
        finally:
            os.unlink(path)


class TestUntagReleasesMapping(unittest.TestCase):
    UNI = "local:snippets/proxmox-gpu-agent-hook.sh"

    def setUp(self):
        self.lockdir = tempfile.mkdtemp()
        self.rundir = tempfile.mkdtemp()
        self._saved = (gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR)
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self.lockdir, self.rundir

    def tearDown(self):
        gk.PVE_LOCK_DIR, gk.PVE_RUN_DIR = self._saved

    def test_mapping_entries_removed_when_stopped(self):
        # only the agent's own mapping= entries go; foreign, manual, static
        # and even unparseable entries are never touched
        path = tmp_conf(
            "machine: q35\ntags: prod\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hostpci1: mapping=other-pool\n"
            "hostpci2: 0000:01:00\n"
            "hostpci3: 0000:99:00\n"
            "hostpci4: pcie=1,mapping=gpu-pool\n"
            "hostpci5: host=0000:02:00,host=0000:99:00\n"
        )
        try:
            notes, changed = gk.patch_vm_config(
                path, 170, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                text = fh.read()
            self.assertNotIn("gpu-pool", text)
            self.assertNotIn("hostpci4", text)
            self.assertIn("hostpci1: mapping=other-pool", text)
            self.assertIn("hostpci2: 0000:01:00", text)
            self.assertIn("hostpci3: 0000:99:00", text)
            self.assertIn("hostpci5: host=0000:02:00,host=0000:99:00", text)
            self.assertTrue(any("hostpci0 (mapping=gpu-pool) removed" in n for n in notes))
            self.assertTrue(any("hostpci4 (mapping=gpu-pool) removed" in n for n in notes))
            # idempotent second run
            _n2, changed2 = gk.patch_vm_config(
                path, 170, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertFalse(changed2)
        finally:
            os.unlink(path)

    def test_deferred_while_running_then_released_on_stop(self):
        path = tmp_conf(
            "machine: q35\ntags: prod\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
            "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n"
        )
        pidfile = os.path.join(self.rundir, "171.pid")
        with open(pidfile, "w") as fh:
            fh.write("7\n")
        try:
            notes, changed = gk.patch_vm_config(
                path, 171, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)  # hook goes immediately
            with open(path) as fh:
                text = fh.read()
            self.assertNotIn("hookscript", text)
            self.assertIn("hostpci0: mapping=gpu-pool,pcie=1", text)  # hardware untouched
            self.assertTrue(any("1 mapping release(s) scheduled for next stop" in n for n in notes))
            # the VM stops -> the entries release on the next sync
            os.unlink(pidfile)
            notes2, changed2 = gk.patch_vm_config(
                path, 171, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed2)
            with open(path) as fh:
                text = fh.read()
            self.assertNotIn("mapping=gpu-pool", text)
            self.assertTrue(any("hostpci0 (mapping=gpu-pool) removed" in n for n in notes2))
        finally:
            os.unlink(path)

    def test_retag_readds_entries(self):
        path = tmp_conf("machine: q35\ntags: prod\nhostpci0: mapping=gpu-pool,pcie=1\n")
        try:
            _notes, changed = gk.patch_vm_config(
                path, 172, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed)
            with open(path) as fh:
                self.assertNotIn("mapping=gpu-pool", fh.read())
            # tag it again -> the GPU entries come back
            with open(path, "w") as fh:
                fh.write("machine: q35\ntags: gpu\n")
            _notes2, changed2 = gk.patch_vm_config(
                path, 172, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertTrue(changed2)
            with open(path) as fh:
                text = fh.read()
            self.assertIn("hostpci0: mapping=gpu-pool", text)
        finally:
            os.unlink(path)

    def test_snapshot_section_mapping_copy_kept(self):
        content = (
            "machine: q35\n"
            "tags: prod\n"
            "[snap1]\n"
            "machine: q35\n"
            "tags: gpu\n"
            "hostpci0: mapping=gpu-pool,pcie=1\n"
        )
        path = tmp_conf(content)
        try:
            _notes, changed = gk.patch_vm_config(
                path, 173, make_cfg(), fake_pool(), hs_volid=self.UNI
            )
            self.assertFalse(changed)  # the main section holds nothing of ours
            with open(path) as fh:
                self.assertIn("hostpci0: mapping=gpu-pool,pcie=1", fh.read())
        finally:
            os.unlink(path)


class TestTemplates(unittest.TestCase):
    def test_unit_default_and_custom(self):
        unit = gk.SYSTEMD_UNIT.format(config_arg="")
        self.assertIn("proxmox-gpu-agent daemon", unit)
        self.assertNotIn("{config_arg}", unit)
        u2 = gk.SYSTEMD_UNIT.format(config_arg=' --config "/opt/cfg"')
        self.assertIn('proxmox-gpu-agent --config "/opt/cfg" daemon', u2)


class TestStripHookscripts(unittest.TestCase):
    def setUp(self):
        self.confdir = tempfile.mkdtemp()
        self.lockdir = tempfile.mkdtemp()
        self._saved = (gk.PVE_CONF_DIR, gk.PVE_LOCK_DIR)
        gk.PVE_CONF_DIR, gk.PVE_LOCK_DIR = self.confdir, self.lockdir

    def tearDown(self):
        gk.PVE_CONF_DIR, gk.PVE_LOCK_DIR = self._saved
        shutil.rmtree(self.confdir, ignore_errors=True)
        shutil.rmtree(self.lockdir, ignore_errors=True)

    def test_strips_only_ours(self):
        with open(os.path.join(self.confdir, "300.conf"), "w") as fh:
            fh.write("machine: q35\nhostpci0: mapping=gpu-pool,pcie=1\n"
                     "hookscript: local:snippets/proxmox-gpu-agent-hook.sh\n")
        with open(os.path.join(self.confdir, "301.conf"), "w") as fh:
            fh.write("machine: q35\nhookscript: local:snippets/custom.sh\n")
        touched = gk.strip_own_hookscripts()
        self.assertEqual(touched, [300])
        with open(os.path.join(self.confdir, "300.conf")) as fh:
            t = fh.read()
        self.assertNotIn("hookscript", t)
        self.assertIn("mapping=gpu-pool", t)  # GPU entry kept
        with open(os.path.join(self.confdir, "301.conf")) as fh:
            self.assertIn("custom.sh", fh.read())
        # idempotent
        self.assertEqual(gk.strip_own_hookscripts(), [])


class TestEvaluateStart(unittest.TestCase):
    def setUp(self):
        self.confdir = tempfile.mkdtemp()
        self._saved = gk.PVE_CONF_DIR
        gk.PVE_CONF_DIR = self.confdir

    def tearDown(self):
        gk.PVE_CONF_DIR = self._saved
        shutil.rmtree(self.confdir, ignore_errors=True)

    def write_vm(self, vmid, content):
        with open(os.path.join(self.confdir, f"{vmid}.conf"), "w") as fh:
            fh.write(content)

    def test_untagged_ok(self):
        self.write_vm(200, "machine: q35\n")
        ok, msg = gk.evaluate_start(200, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)

    def test_tagged_unbound_fails(self):
        self.write_vm(201, "machine: q35\ntags: gpu\n")
        ok, msg = gk.evaluate_start(201, make_cfg(), units=list(fake_pool().values()))
        self.assertFalse(ok)
        self.assertIn("needs 1 GPU", msg)
        self.assertIn("retry", msg)

    def test_tagged_bound_ok(self):
        self.write_vm(
            202,
            "machine: q35\ntags: gpu\nhostpci0: mapping=gpu-pool,pcie=1\n",
        )
        ok, _ = gk.evaluate_start(202, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)

    def test_static_pool_entry_counts_as_bound(self):
        self.write_vm(203, "machine: q35\ntags: gpu\nhostpci0: 0000:01:00,pcie=1\n")
        ok, _ = gk.evaluate_start(203, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)

    def test_gpu2_partial_fails(self):
        self.write_vm(
            204,
            "machine: q35\ntags: gpu2\nhostpci0: mapping=gpu-pool,pcie=1\n",
        )
        ok, msg = gk.evaluate_start(204, make_cfg(), units=list(fake_pool().values()))
        self.assertFalse(ok)
        self.assertIn("needs 2 GPU", msg)

    def test_foreign_refs_ok(self):
        self.write_vm(205, "machine: q35\ntags: gpu\nhostpci0: mapping=other\n")
        ok, _ = gk.evaluate_start(205, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)

    def test_pending_ok(self):
        self.write_vm(
            206,
            "machine: q35\ntags: gpu\n[PENDING]\nhostpci0: 0000:01:00,pcie=1\n",
        )
        ok, _ = gk.evaluate_start(206, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)

    def test_missing_config_ok(self):
        ok, _ = gk.evaluate_start(999999, make_cfg(), units=list(fake_pool().values()))
        self.assertTrue(ok)


class TestSnippetMaintenance(unittest.TestCase):
    def setUp(self):
        self.snapdir = tempfile.mkdtemp()
        self._saved = gk._hook_cache
        gk._hook_cache = None
        gk._snippet_warned.clear()
        cfg = make_cfg()
        self.volid = "local:snippets/proxmox-gpu-agent-hook.sh"
        self.path = os.path.join(self.snapdir, "proxmox-gpu-agent-hook.sh")
        self._saved_pvesm = gk.pvesm

        def fake_pvesm(*args, **kwargs):  # noqa: ANN001
            return self.path + "\n"

        gk.pvesm = fake_pvesm

    def tearDown(self):
        gk.pvesm = self._saved_pvesm
        gk._hook_cache = self._saved
        shutil.rmtree(self.snapdir, ignore_errors=True)

    def test_write_heal_and_idempotence(self):
        with open(os.path.join(self.snapdir, "note.txt"), "w") as fh:
            fh.write("marker")
        # first call: write file
        self.assertEqual(gk.hookscript_volid(make_cfg()), self.volid)
        self.assertTrue(os.path.exists(self.path))
        self.assertTrue(os.access(self.path, os.X_OK))
        # second call: no-op (same content), still resolves
        self.assertEqual(gk.hookscript_volid(make_cfg()), self.volid)
        # deleted snippet -> self-healed on next sync
        os.unlink(self.path)
        self.assertEqual(gk.hookscript_volid(make_cfg()), self.volid)
        self.assertTrue(os.path.exists(self.path))
        # tampered content -> rewritten
        with open(self.path, "w") as fh:
            fh.write("#!/bin/sh\nevil\n")
        self.assertEqual(gk.hookscript_volid(make_cfg()), self.volid)
        with open(self.path) as fh:
            self.assertIn("proxmox-gpu-agent", fh.read())
        # marker untouched
        with open(os.path.join(self.snapdir, "note.txt")) as fh:
            self.assertEqual(fh.read(), "marker")

    def test_snippet_carries_config_path(self):
        self.assertEqual(gk.hookscript_volid(make_cfg()), self.volid)
        with open(self.path) as fh:
            self.assertIn('--config "/dev/null"', fh.read())

    def test_unwritable_path_degrades(self):
        reserved = gk._snippet_warned.copy()
        try:
            # a file blocks the snippet's parent directory -> dirs cannot be
            # created, the write fails -> enforcement silently degrades to None
            blocker = os.path.join(self.snapdir, "no")
            with open(blocker, "a") as fh:
                fh.write("x")
            gk.pvesm = lambda *a, **kw: (
                os.path.join(self.snapdir, "no", "dir", "proxmox-gpu-agent-hook.sh") + "\n"
            )
            self.assertIsNone(gk.hookscript_volid(make_cfg()))
            self.assertIsNone(gk.hookscript_volid(make_cfg()))  # stays None, warns once
        finally:
            gk._snippet_warned.clear()
            gk._snippet_warned.update(reserved)


class TestMappingSync(unittest.TestCase):
    def setUp(self):
        self.node = "pvetest"
        self._saved = (gk.nodename, gk.pvesh, gk.get_mappings)
        gk.nodename = lambda: self.node

    def tearDown(self):
        gk.nodename, gk.pvesh, gk.get_mappings = self._saved

    def test_create_when_missing(self):
        calls = []

        def fake_pvesh(*args, **kwargs):
            calls.append(args)
            return "[]"

        gk.pvesh = fake_pvesh
        cfg = make_cfg()
        units = list(fake_pool().values())
        status = gk.sync_mapping(cfg, units)
        self.assertIn("created", status)
        create_call = next(c for c in calls if c[0] == "create")
        maps = [create_call[i + 1] for i, v in enumerate(create_call) if v == "--map"]
        self.assertEqual(
            maps,
            [
                "node=pvetest,id=10de:1287,path=0000:01:00,iommugroup=44,subsystem-id=10de:0001",
                "node=pvetest,id=10de:1287,path=0000:02:00,iommugroup=45,subsystem-id=10de:0001",
            ],
        )

    def test_no_change_when_same(self):
        mine = "node=pvetest,id=10de:1287,path=0000:01:00,iommugroup=44,subsystem-id=10de:0001"
        gk.get_mappings = lambda: ({"gpu-pool": [mine]}, "dg")
        calls = []
        gk.pvesh = lambda *a, **kw: calls.append(a) or ""
        status = gk.sync_mapping(make_cfg(), list(fake_pool().values())[:1])
        self.assertIn("unchanged", status)
        self.assertFalse([c for c in calls if c[0] == "set"])

    def test_update_replaces_own_entries_keeps_foreign(self):
        stale = "node=pvetest,id=10de:1287,path=0000:77:00,iommugroup=99,subsystem-id=10de:0001"
        # foreign entry with commas inside a value - must be preserved verbatim
        other = (
            "node=othernode,id=10de:1287,path=0000:88:00,iommugroup=9,"
            "description=hand made, with,many commas"
        )
        gk.get_mappings = lambda: ({"gpu-pool": [stale, other]}, "digest2")
        calls = []
        gk.pvesh = lambda *a, **kw: calls.append(a) or ""
        status = gk.sync_mapping(make_cfg(), list(fake_pool().values())[:1])
        self.assertIn("updated", status)
        put = next(c for c in calls if c[0] == "set")
        maps = [put[i + 1] for i, v in enumerate(put) if v == "--map"]
        self.assertEqual(len(maps), 2)
        self.assertIn(other, maps)
        self.assertEqual(maps[1], other)
        self.assertTrue(maps[0].startswith("node=pvetest"))
        self.assertIn("path=0000:01:00", maps[0])
        dgi = put.index("--digest")
        self.assertEqual(put[dgi + 1], "digest2")

    def test_entry_node_with_odd_values(self):
        self.assertEqual(gk.entry_node("node=pve,id=1:2,path=00:01:00"), "pve")
        self.assertEqual(
            gk.entry_node("node=n2,description=a, b ,c"), "n2"
        )
        self.assertEqual(gk.entry_node(""), "")

    def test_delete_when_pool_and_foreign_empty(self):
        gk.get_mappings = lambda: ({"gpu-pool": []}, "dg")
        calls = []
        gk.pvesh = lambda *a, **kw: calls.append(a) or ""
        status = gk.sync_mapping(make_cfg(), [])
        self.assertIn("deleted", status)
        self.assertEqual(calls[-1][0], "delete")

    def test_no_mapping_created_when_pool_empty(self):
        calls = []
        gk.pvesh = lambda *a, **kw: calls.append(a) or "[]"
        status = gk.sync_mapping(make_cfg(), [])
        self.assertIn("pool empty", status)
        self.assertFalse([c for c in calls if c[0] != "get"])


if __name__ == "__main__":
    unittest.main()
