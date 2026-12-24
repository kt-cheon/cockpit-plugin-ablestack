"""Connect a joining Cube only to agreed, unauthenticated GFS2 iSCSI paths."""
import ipaddress
import re
import subprocess
import time

import gfs_writesame as disks


def node_command(target, address, port, group):
    ip = ipaddress.IPv4Address(address)
    if (ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local
            or not re.fullmatch(r'iqn\.[A-Za-z0-9.:-]{1,219}', target)
            or not 1 <= int(port) <= 65535 or not 0 <= int(group) <= 65535):
        raise ValueError('GFS2 iSCSI 대상 또는 포털을 확인해 주세요.')
    return ['iscsiadm', '-m', 'node', '-T', target, '-p', f'{ip}:{int(port)},{int(group)}', '-I', 'default']


def known_record(cmd):
    # Do not send the node database or any CHAP fields over the agent.
    result = subprocess.run([*cmd, '-o', 'show'], capture_output=True, text=True, timeout=10)
    if result.returncode == 21:  # ISCSI_ERR_NO_OBJS_FOUND
        return False
    values = dict(line.split(' = ', 1) for line in result.stdout.splitlines() if ' = ' in line)
    if (result.returncode or values.get('node.session.auth.authmethod') != 'None' or
            values.get('iface.iscsi_ifacename') != 'default' or values.get('iface.transport_name') != 'tcp'):
        raise ValueError('인증 또는 전용 인터페이스를 사용하는 iSCSI 경로는 먼저 연결해 주세요.')
    return True


def portals(devices):
    """Resolve SCSI paths, not the host's other iSCSI sessions."""
    result = {}
    for wwid, item in disks.inventory(disks.policy_for(devices)).items():
        paths = []
        for hctl in item['paths']:
            disk = (disks.SYS / 'class/scsi_disk' / hctl).resolve(strict=True)
            session = next((p.name for p in disk.parents if re.fullmatch(r'session\d+', p.name)), None)
            if session is None:
                raise ValueError(f'{wwid}: 새 호스트에서 공유 디스크의 SCSI 경로를 찾을 수 없습니다.')
            info = disks.SYS / 'class/iscsi_session' / session
            connections = list((disks.SYS / 'class/iscsi_connection').glob('connection' + session[7:] + ':*'))
            if len(connections) != 1 or disks.attribute(info / 'ifacename') != 'default':
                raise ValueError(f'{wwid}: 기본 iSCSI 연결을 확인해 주세요.')
            conn = connections[0]
            path = [disks.attribute(info / 'targetname'), disks.attribute(conn / 'persistent_address'),
                    disks.attribute(conn / 'persistent_port'), disks.attribute(info / 'tpgt')]
            if not known_record(node_command(*path)):
                raise ValueError(f'{wwid}: iSCSI 대상 설정을 확인해 주세요.')
            paths.append(path)
        result[wwid] = sorted(paths)
    return result


def wait_for_paths(devices, expected):
    deadline = time.monotonic() + 30
    while True:
        disks.output('udevadm', 'settle', '--timeout=10', timeout=15)
        try:
            if portals(devices) == expected:
                return
        except (OSError, ValueError):
            if time.monotonic() >= deadline:
                raise
        if time.monotonic() >= deadline:
            raise ValueError('연결한 GFS2 iSCSI 포털과 기존 호스트의 WWID별 경로가 일치하지 않습니다.')
        time.sleep(1)


def prepare_luns(devices, peers):
    """Never discover arbitrary targets, replace node records or log out existing sessions."""
    missing = {k: devices[k] for k, v in disks.scsi_paths(devices).items() if not v}
    if not missing:
        return disks.protect_luns(devices, [None], reference_hosts=peers)
    plans = [disks.on_host(host, 'iscsi-portals', missing) for host in peers]
    if (not plans or set(plans[0]) != set(missing) or not all(plans[0].values()) or
            any(other != plans[0] for other in plans[1:])):
        raise ValueError('기존 호스트의 GFS2 iSCSI 포털이 일치하지 않습니다.')
    targets = sorted({tuple(path) for paths in plans[0].values() for path in paths})
    commands = [node_command(*path) for path in targets]
    if any(known_record(cmd) for cmd in commands):
        raise ValueError('추가 호스트에 이미 등록된 iSCSI 대상의 연결 상태를 확인해 주세요.')

    created, logged_in = [], []
    try:
        for cmd in commands:
            disks.output(*cmd, '-o', 'new')
            created.append(cmd)
            if not known_record(cmd):
                raise ValueError('새 iSCSI 대상 설정을 확인할 수 없습니다.')
            disks.output(*cmd, '--login', timeout=60)
            logged_in.append(cmd)
        wait_for_paths(missing, plans[0])
        for cmd in created:
            disks.output(*cmd, '-o', 'update', '-n', 'node.startup', '-v', 'automatic')
        return disks.protect_luns(devices, [None], reference_hosts=peers)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        failures = []
        for cmd in reversed(created):
            try:
                if cmd in logged_in:
                    disks.output(*cmd, '--logout')
                disks.output(*cmd, '-o', 'delete')
            except (OSError, ValueError) as cleanup:
                failures.append(str(cleanup))
        if failures:
            raise ValueError(f'{error} · 새 iSCSI 연결 정리 실패: ' + ', '.join(failures)) from error
        raise
