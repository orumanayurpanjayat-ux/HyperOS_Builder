import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import samsung_fixups


class SamsungFixupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.vendor_selinux = self.work / "vendor/etc/selinux"
        self.vendor_selinux.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_removes_only_old_battery_alias_when_donor_owns_type(self):
        vendor = self.write(
            self.vendor_selinux / "vendor_sepolicy.cil",
            "(type vendor_sysfs_battery_supply)\n"
            "(typealias sysfs_battery_supply)\n"
            "(typealiasactual sysfs_battery_supply vendor_sysfs_battery_supply)\n"
            "(allow hal_health vendor_sysfs_battery_supply (file (read open)))\n",
        )
        platform = self.write(
            self.work / "system/etc/selinux/plat_sepolicy.cil",
            "(type sysfs_battery_supply)\n",
        )

        samsung_fixups.fix_s24u_battery_typealias(self.work, [platform])

        result = Path(vendor).read_text(encoding="utf-8")
        self.assertNotIn("(typealias sysfs_battery_supply)", result)
        self.assertNotIn("(typealiasactual sysfs_battery_supply", result)
        self.assertIn("(type vendor_sysfs_battery_supply)", result)
        self.assertIn("(allow hal_health vendor_sysfs_battery_supply", result)

    def test_keeps_alias_when_donor_does_not_define_type(self):
        vendor = self.write(
            self.vendor_selinux / "vendor_sepolicy.cil",
            "(type vendor_sysfs_battery_supply)\n"
            "(typealias sysfs_battery_supply)\n"
            "(typealiasactual sysfs_battery_supply vendor_sysfs_battery_supply)\n",
        )
        platform = self.write(
            self.work / "system/etc/selinux/plat_sepolicy.cil",
            "(type another_type)\n",
        )

        samsung_fixups.fix_s24u_battery_typealias(self.work, [platform])

        result = Path(vendor).read_text(encoding="utf-8")
        self.assertIn("(typealias sysfs_battery_supply)", result)
        self.assertIn("(typealiasactual sysfs_battery_supply", result)

    def test_keeps_alias_when_vendor_layout_has_other_references(self):
        vendor = self.write(
            self.vendor_selinux / "vendor_sepolicy.cil",
            "(type vendor_sysfs_battery_supply)\n"
            "(typealias sysfs_battery_supply)\n"
            "(typealiasactual sysfs_battery_supply vendor_sysfs_battery_supply)\n"
            "(allow hal_health sysfs_battery_supply (file (read open)))\n",
        )
        platform = self.write(
            self.work / "system/etc/selinux/plat_sepolicy.cil",
            "(type sysfs_battery_supply)\n",
        )

        samsung_fixups.fix_s24u_battery_typealias(self.work, [platform])

        result = Path(vendor).read_text(encoding="utf-8")
        self.assertIn("(typealias sysfs_battery_supply)", result)
        self.assertIn("(allow hal_health sysfs_battery_supply", result)

    def test_keeps_s24u_exported_fingerprint_property_context(self):
        vendor_contexts = self.write(
            self.vendor_selinux / "vendor_property_contexts",
            "ro.vendor.fingerprint. u:object_r:exported_default_prop:s0\n",
        )
        platform = self.write(
            self.work / "system/etc/selinux/plat_sepolicy.cil",
            "(type exported_default_prop)\n",
        )

        samsung_fixups.fix_property_contexts(self.work, [platform])

        self.assertIn(
            "ro.vendor.fingerprint. u:object_r:exported_default_prop:s0",
            Path(vendor_contexts).read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
