"""Exercise automatic GFS2 login with synthetic SCSI paths and an isolated node database."""
from contextlib import ExitStack
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python/common'))
import gfs_iscsi as iscsi


class JoinIscsiTests(unittest.TestCase):
    def setUp(self):
        self.devices = {'naa.123': 'mpath-3123'}
        self.peers = ['cube1', 'cube2']
        self.paths = [['iqn.2000-01.example:shared', '192.0.2.' + n, '3260', '1'] for n in ('21', '22')]
        self.plan = {'naa.123': self.paths}
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.local = stack.enter_context(patch.object(iscsi.disks, 'scsi_paths', return_value={'naa.123': {}}))
        self.remote = stack.enter_context(patch.object(iscsi.disks, 'on_host', return_value=self.plan))
        self.output = stack.enter_context(patch.object(iscsi.disks, 'output'))
        self.protect = stack.enter_context(patch.object(iscsi.disks, 'protect_luns'))
        self.record = stack.enter_context(patch.object(iscsi, 'known_record', side_effect=[False, False, True, True]))
        self.check = stack.enter_context(patch.object(iscsi, 'wait_for_paths'))

    def run_join(self):
        iscsi.prepare_luns(self.devices, self.peers)

    def test_present_luns_only_use_existing_validation(self):
        self.local.return_value = {'naa.123': {'1:0:0:1': 'sda'}}
        self.run_join()
        self.remote.assert_not_called()
        self.output.assert_not_called()
        self.protect.assert_called_once_with(self.devices, [None], reference_hosts=self.peers)

    def test_only_specific_agreed_portals_are_connected(self):
        self.run_join()
        self.assertEqual([v.args[0] for v in self.remote.call_args_list], self.peers)
        cmds = [v.args for v in self.output.call_args_list]
        self.assertEqual([c for c in cmds if c[-1] == '--login'],
                         [(*iscsi.node_command(*p), '--login') for p in self.paths])
        self.check.assert_called_once_with(self.devices, self.plan)
        self.assertEqual(sum(c[-1] == 'automatic' for c in cmds), 2)
        self.protect.assert_called_once_with(self.devices, [None], reference_hosts=self.peers)

    def test_disagreement_stops_before_login(self):
        self.remote.side_effect = [self.plan, {'naa.123': self.paths[:1]}]
        with self.assertRaisesRegex(ValueError, '일치하지'):
            self.run_join()
        self.output.assert_not_called()

    def test_existing_record_is_not_changed(self):
        self.record.side_effect = [False, True]
        with self.assertRaisesRegex(ValueError, '이미 등록'):
            self.run_join()
        self.output.assert_not_called()

    def test_wrong_wwid_rolls_back_new_connections(self):
        self.check.side_effect = ValueError('WWID mismatch')
        with self.assertRaisesRegex(ValueError, 'WWID mismatch'):
            self.run_join()
        self.protect.assert_not_called()
        cmds = [v.args for v in self.output.call_args_list]
        for path in self.paths:
            self.assertIn((*iscsi.node_command(*path), '--logout'), cmds)
            self.assertIn((*iscsi.node_command(*path), '-o', 'delete'), cmds)
        self.assertFalse(any(c[-1] == 'automatic' for c in cmds))

    def test_sysfs_reports_only_the_selected_disk(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(iscsi.disks, 'SYS', Path(tmp)), \
                patch.object(iscsi.disks, 'inventory', return_value={'naa.123': {'paths': {'3:0:0:1': 'sdb'}}}):
            base = Path(tmp) / 'class'
            disk = Path(tmp) / 'session3/target3/3:0:0:1'
            disk.mkdir(parents=True)
            (base / 'scsi_disk').mkdir(parents=True)
            (base / 'scsi_disk/3:0:0:1').symlink_to(disk)
            for folder, values in [('iscsi_session/session3', {'ifacename': 'default', 'tpgt': '1',
                                                                'targetname': self.paths[0][0]}),
                                   ('iscsi_connection/connection3:0', {'persistent_address': '192.0.2.21',
                                                                      'persistent_port': '3260'})]:
                (base / folder).mkdir(parents=True)
                for name, text in values.items():
                    (base / folder / name).write_text(text)
            self.record.side_effect = [True]
            self.assertEqual(iscsi.portals(self.devices), {'naa.123': self.paths[:1]})


class NodeRecordTests(unittest.TestCase):
    def test_chap_is_not_copied(self):
        record = 'iface.transport_name = tcp\niface.iscsi_ifacename = default\nnode.session.auth.authmethod = CHAP'
        with patch.object(iscsi.subprocess, 'run', return_value=CompletedProcess([], 0, record, '')):
            with self.assertRaisesRegex(ValueError, '인증'):
                iscsi.known_record(['iscsiadm'])
