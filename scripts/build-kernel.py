#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Build the pinned RAM, disk-test or installed kernel without device access."""
from pathlib import Path
import argparse
import fcntl
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import sys
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parent))
from camera_checks import CAMERA_MODULES, check_camera_wiring
from display_checks import DISPLAY_MODULES, check_native_display_wiring, check_panel_packets
from gmu_checks import check_gmu_lifecycle
from linear_checks import check_linear_scanout

ROOT = Path(__file__).resolve().parents[1]
INSTALLED_SPLASH_ARGS = (
    'quiet', 'loglevel=3', 'splash', 'logo.nologo',
    'plymouth.ignore-serial-consoles', 'systemd.show_status=false',
)


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def capture(args):
    return subprocess.check_output([str(x) for x in args], text=True).strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_gcc_cx_dependency(dtb, expected=True):
    """Validate the selected GCC/CX dependency model."""
    if not expected:
        assert 'power-domains' not in capture([
            'fdtget', '-p', dtb, '/soc@0/clock-controller@100000']).splitlines()
        return
    parent = capture(['fdtget', '-t', 'x', dtb,
                      '/soc@0/rsc@16500000/power-controller', 'phandle'])
    assert capture(['fdtget', '-t', 'x', dtb,
                    '/soc@0/clock-controller@100000', 'power-domains']) == parent + ' 0'


def check_idle_comparison(dtb, system_ss3=True):
    """Verify the selected idle diagnostic and retained-buffer layout."""
    def value(node, prop):
        return capture(['fdtget', '-t', 'x', dtb, node, prop])

    def ref(node):
        return value(node, 'phandle')

    system = '/psci/power-domain-system'
    if system_ss3:
        assert value(system, 'domain-idle-states') == ref('/cpus/domain-idle-states/domain-sleep-0')
    else:
        assert 'domain-idle-states' not in capture(['fdtget', '-p', dtb, system]).splitlines()
    assert value(system, '#power-domain-cells') == '0'
    for i in range(2):
        cluster = '/psci/power-domain-cluster' + str(i)
        assert value(cluster, 'power-domains') == ref(system)
        assert value(cluster, 'domain-idle-states') == ref('/cpus/domain-idle-states/cluster-sleep-0')
    for i in range(8):
        cluster = 0 if i < 6 else 1
        cpu = '/psci/power-domain-cpu' + str(i)
        assert value(cpu, 'power-domains') == ref('/psci/power-domain-cluster' + str(cluster))
        assert value(cpu, 'domain-idle-states') == ref('/cpus/idle-states/cpu-sleep-' + str(cluster))
    assert value('/soc@0/rsc@16500000', 'power-domains') == ref(system)
    for node, param, timing in (
        ('/cpus/idle-states/cpu-sleep-0', 4, (93, 129, 560)),
        ('/cpus/idle-states/cpu-sleep-1', 4, (172, 130, 686)),
        ('/cpus/domain-idle-states/cluster-sleep-0', 0x01000054, (2150, 1983, 9144)),
        ('/cpus/domain-idle-states/domain-sleep-0', 0x0200c354, (2800, 4400, 10150)),
    ):
        assert int(value(node, 'arm,psci-suspend-param'), 16) == param
        for prop, expected in zip(('entry-latency-us', 'exit-latency-us', 'min-residency-us'), timing):
            assert int(value(node, prop), 16) == expected
    ramoops = '/reserved-memory/ramoops-region@c2000000'
    assert value(ramoops, 'reg') == '0 c2000000 0 c0000'
    assert 'no-map' in capture(['fdtget', '-p', dtb, ramoops]).splitlines()
    assert 'ftrace-size' not in capture(['fdtget', '-p', dtb, ramoops]).splitlines()
    for prop, expected in (('mem-type', 2), ('record-size', 0x10000),
                           ('console-size', 0x40000), ('pmsg-size', 0x40000),
                           ('ecc-size', 16), ('max-reason', 4)):
        assert int(value(ramoops, prop), 16) == expected, prop


def check_keyboard_wiring(dtb):
    uart = '/soc@0/geniqup@8c0000/serial@89c000'
    assert capture(['fdtget', '-t', 's', dtb, '/aliases', 'serial0']) == uart
    assert capture(['fdtget', '-t', 's', dtb, uart, 'status']) == 'okay'
    assert capture(['fdtget', '-t', 's', dtb, uart + '/keyboard', 'compatible']) == 'lenovo,tb522fu-keyboard'
    # Resolve the controller phandle from this DT, then check number/polarity.
    controller = int(capture(['fdtget', '-t', 'i', dtb, '/soc@0/pinctrl@f100000', 'phandle']))
    for prop, gpio, active_low in [('vcc3-enable-gpios', 105, 0), ('vcc5-enable-gpios', 106, 0),
                                  ('ocp-enable-gpios', 110, 0), ('mode-gpios', 42, 0),
                                  ('detect-gpios', 43, 1),
                                  ('lid-gpios', 11, 1)]:
        cells = capture(['fdtget', '-t', 'i', dtb, uart + '/keyboard', prop]).split()
        assert list(map(int, cells)) == [controller, gpio, active_low], prop
    assert capture(['fdtget', '-t', 'i', dtb, uart, 'rts-gpios']) == f'{controller} 60 0'
    assert capture(['fdtget', '-t', 'i', dtb, uart, 'rs485-rts-delay']) == '1 0'
    assert {'linux,rs485-enabled-at-boot-time', 'rs485-rx-during-tx'} <= set(
        capture(['fdtget', '-p', dtb, uart]).splitlines())
    assert 'tx-enable-gpios' not in capture(['fdtget', '-p', dtb, uart+'/keyboard']).splitlines()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--busybox', type=Path, default=Path('/usr/bin/busybox'))
    parser.add_argument('--arm64-disk-helpers', type=Path,
                        help='Extracted ARM64 disk utilities and libraries for a local cross-build')
    parser.add_argument('--reuse-work-from', type=Path,
                        help='Reuse the Kbuild directory of a verified private installed build')
    parser.add_argument('--wcn-resume-probe', action='store_true',
                        help='Enable early WCN7861 probing in the installed initramfs')
    parser.add_argument('--profile', choices=['ram', 'disk-test', 'installed'], default='ram')
    parser.add_argument('--root-environment', choices=['debian', 'ubuntu-test', 'fedora45-test', 'maintenance'], default='debian')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 2)
    args = parser.parse_args()
    assert args.root_environment == 'debian' or args.profile == 'disk-test', \
        'Trial directory selection is limited to the bounded test profile'
    assert not args.wcn_resume_probe or args.profile == 'installed'
    disk = args.profile != 'ram'
    # Actions containers can mount the checkout with a different owner. Trust
    # only this explicitly selected recipe checkout, and validate before build.
    recipe_commit = capture(['git', '-c', f'safe.directory={ROOT}', '-C', ROOT,
                             'rev-parse', 'HEAD'])
    spec = json.loads((ROOT / 'kernel/source.json').read_text())
    number = os.environ.get('GITHUB_RUN_NUMBER', '0')
    assert number.isdigit()
    work = ROOT / 'work'
    cache = ROOT / '.ccache'
    prefix = []
    previous_tree = None
    if args.reuse_work_from:
        assert args.profile == 'installed' and args.root_environment == 'debian'
        previous = args.reuse_work_from.resolve()
        verification = previous / 'verification.json'
        assert verification.is_file(), 'The source build must finish offline verification first'
        report = json.loads(verification.read_text())
        assert report['result'] == 'offline artifact verification passed'
        assert report['kernel_release'] != '7.3.0-tb522fu-installed-ci' + number
        previous_recipe = previous / 'recipe'
        work = (previous_recipe / 'work').resolve()
        assert (work / 'kernel/.git').exists()
        work_lock = (work / '.private-build.lock').open('a')
        fcntl.flock(work_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest_path = previous_recipe / 'artifacts/kernel/manifest.json'
        assert sha(manifest_path) == report['artifact_manifest']['sha256']
        previous_build = json.loads(manifest_path.read_text())
        assert previous_build['recipe_commit'] == report['recipe_commit']
        assert previous_build['source']['commit'] == spec['commit']
        previous_tree = previous_build['source']['patched_tree']
        assert previous_tree == report['kernel_tree']
        prefix = previous_build['source']['applied_patches']
        assert prefix == spec['applied_patches'][:len(prefix)]
        if prefix == spec['applied_patches']:
            assert args.wcn_resume_probe and spec['patched_tree'] == previous_tree
            assert recipe_commit != report['recipe_commit']
        for patch in prefix:
            assert sha(ROOT / patch) == previous_build['patch_sha256'][patch], patch
        cache = (previous_recipe / '.ccache').resolve()
        assert (work / 'kernel-out/include/config/kernel.release').read_text().strip() == report['kernel_release']
        assert sha(work / 'kernel-out/.config') == previous_build['files']['kernel.config']['sha256']
    source = work / 'kernel'
    out = work / 'kernel-out'
    target = ROOT / 'artifacts/kernel'
    work.mkdir(exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    assert not (target / 'manifest.json').exists(), 'Preserve existing artifacts before rebuilding'
    if not source.exists():
        run(['git', 'init', source])
        run(['git', '-C', source, 'remote', 'add', 'origin', spec['repository']])
        run(['git', '-C', source, 'fetch', '--depth=1', 'origin', spec['commit']])
        run(['git', '-C', source, 'checkout', '--detach', 'FETCH_HEAD'])
    assert capture(['git', '-C', source, 'rev-parse', 'HEAD']) == spec['commit']
    if previous_tree:
        assert capture(['git', '-C', source, 'write-tree']) == previous_tree
        assert not capture(['git', '-C', source, 'diff', '--name-only'])
        assert not capture(['git', '-C', source, 'ls-files', '--others', '--exclude-standard'])
    else:
        assert not capture(['git', '-C', source, 'status', '--porcelain']), 'Source checkout must be clean'
    for patch in spec['applied_patches'][len(prefix):]:
        run(['git', '-C', source, 'apply', '--check', '--index', ROOT / patch])
        run(['git', '-C', source, 'apply', '--index', ROOT / patch])
    assert capture(['git', '-C', source, 'write-tree']) == spec['patched_tree'], 'Patched source tree mismatch'
    check_panel_packets(source)
    check_gmu_lifecycle(source)
    check_linear_scanout(source)
    run(['python3', ROOT / 'tests/check_ath12k_reg_ranges.py', source])
    run(['python3', ROOT / 'tests/check_pci_hibernation.py', source])
    run(['python3', ROOT / 'tests/check_noirq_restore.py', source])
    run(['python3', ROOT / 'tests/check_hibernate_wake_irqs.py', source])
    run(['python3', ROOT / 'tests/check_y900_fdt_reclaim.py', source])
    epoch = capture(['git', '-C', source, 'show', '-s', '--format=%ct', 'HEAD'])
    os.environ.update(SOURCE_DATE_EPOCH=epoch, KBUILD_BUILD_TIMESTAMP='@' + epoch,
                      KBUILD_BUILD_USER='builder', KBUILD_BUILD_HOST='tb522fu-ci',
                      KBUILD_BUILD_VERSION='1', CCACHE_DIR=str(cache))
    cross = '' if platform.machine() in ['aarch64', 'arm64'] else 'aarch64-linux-gnu-'
    compiler = cross + 'gcc'
    run(['ccache', '--max-size=2G'])
    run(['ccache', '--zero-stats'])
    make = ['make', '-C', source, f'O={out}', 'ARCH=arm64', f'CROSS_COMPILE={cross}',
            f'CC=ccache {compiler}', f'-j{args.jobs}']
    run(make + ['defconfig'])
    # gen_init_cpio is a standalone host program, not a top-level make target.
    gen_cpio = work / 'gen_init_cpio'
    run(['cc', '-O2', '-Wall', source / 'usr/gen_init_cpio.c', '-o', gen_cpio])

    binary = args.busybox.read_bytes()
    assert binary[:4] == b'\x7fELF' and struct.unpack_from('<H', binary, 18)[0] == 183, 'BusyBox must be ARM64'
    launcher = []
    if cross:
        emulator = shutil.which('qemu-aarch64-static') or shutil.which('qemu-aarch64')
        assert emulator, 'qemu-user is needed to validate ARM64 BusyBox on x86_64'
        launcher = [emulator]
    applets = set(capture(launcher + [args.busybox, '--list']).split())
    required = {'grep', 'sed', 'dirname', 'umount', 'sync', 'sh', 'mount', 'mkdir', 'mdev', 'blockdev', 'ip', 'udhcpd', 'telnetd',
                'setsid', 'sleep', 'seq', 'cat', 'ls', 'ln', 'reboot', 'poweroff', 'dmesg', 'stty',
                'wget', 'sha256sum', 'tar', 'losetup', 'switch_root', 'cut', 'awk', 'mv', 'killall', 'touch', 'readlink', 'modprobe', 'rm'}
    if args.wcn_resume_probe:
        required.add('tr')
    assert required <= applets, required - applets
    scripts = ['ram-probe-init', 'ram-desktop-prepare', 'ram-storage-probe']
    if disk:
        scripts += ['disk-init', 'disk-root-prepare']
    for script in scripts:
        run(launcher + [args.busybox, 'sh', '-n', ROOT / 'configs' / script])
    init = (ROOT / 'configs/ram-probe-init').read_text()
    assert [s.strip() for s in init.splitlines() if s.strip().startswith('reboot ')] == ['reboot -f -n']
    assert 'poweroff -f -n' in init and 'probe_edl_ready' in init
    init_script = 'disk-init' if disk else 'ram-probe-init'
    identity = work / 'probe-id'
    identity.write_text('tb522fu-ci-ram-probe\n')
    cpio_spec = [f'dir /{d} 0755 0 0' for d in ['bin','sbin','dev','proc','sys','etc','run','tmp','root']]
    cpio_spec += ['nod /dev/console 0600 0 0 c 5 1', 'nod /dev/null 0666 0 0 c 1 3',
                 f'file /bin/busybox {args.busybox.resolve()} 0755 0 0',
                 f'file /init {ROOT / "configs" / init_script} 0755 0 0',
                 f'file /bin/ram-desktop-prepare {ROOT / "configs/ram-desktop-prepare"} 0755 0 0',
                 f'file /bin/ram-storage-probe {ROOT / "configs/ram-storage-probe"} 0755 0 0',
                 f'file /etc/udhcpd.conf {ROOT / "configs/udhcpd.conf"} 0644 0 0',
                 f'file /etc/port-device-id {identity} 0644 0 0']
    cpio_spec += [f'slink /bin/{a} busybox 0777 0 0' for a in sorted(applets) if a != 'busybox']
    if disk:
        profile_file = work / 'boot-profile'
        profile_file.write_text(args.profile + '\n')
        environment_file = work / 'root-environment'
        environment_file.write_text(args.root_environment + '\n')
        cpio_spec += [f'dir /{d} 0755 0 0' for d in ['lib', 'usr', 'usr/lib']]
        cpio_spec += [f'file /etc/boot-profile {profile_file} 0644 0 0',
                      f'file /etc/root-environment {environment_file} 0644 0 0',
                      f'file /bin/disk-root-prepare {ROOT / "configs/disk-root-prepare"} 0755 0 0',
                      'slink /lib/modules /usr/lib/modules 0777 0 0']
        if args.wcn_resume_probe:
            cpio_spec.append(f'file /etc/tb522fu-wcn-resume-probe {identity} 0644 0 0')
        resume = work / 'tb522fu-resume'
        run([compiler, '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-static',
             ROOT / 'device/hibernate/resume.c', '-o', resume])
        cpio_spec.append(f'file /sbin/tb522fu-resume {resume} 0755 0 0')
        if cross:
            guest = args.arm64_disk_helpers
            assert guest is not None, 'Cross-built disk profiles need ARM64 disk utilities'
            helpers = [guest / 'sbin' / name for name in ('e2fsck', 'resize2fs', 'mkswap')]
            helpers.append(guest / 'lib/ld-linux-aarch64.so.1')
            libraries = sorted((guest / 'lib/aarch64-linux-gnu').glob('*.so.*'))
            assert libraries, 'ARM64 shared libraries are missing'
            cpio_spec += ['dir /lib/aarch64-linux-gnu 0755 0 0']
            for path in helpers + libraries:
                header = path.read_bytes()[:20]
                assert header[:4] == b'\x7fELF' and struct.unpack_from('<H', header, 18)[0] == 183, path
                cpio_spec.append(f'file /{path.relative_to(guest)} {path.resolve()} 0755 0 0')
        else:
            tools = ['e2fsck', 'resize2fs', 'mkswap']
            checkers = [Path(capture(['sh', '-c', 'command -v ' + t])).resolve() for t in tools]
            libraries = [lib for checker in checkers for lib in
                         re.findall(r'(/[^\s()]+)', capture(['ldd', checker]))]
            copied_dirs = {'/lib', '/usr', '/usr/lib', '/sbin'}
            for library in sorted(set(libraries)):
                lib = Path(library)
                for parent in reversed(lib.parents):
                    if str(parent) == '/' or str(parent) in copied_dirs:
                        continue
                    cpio_spec.append(f'dir {parent} 0755 0 0')
                    copied_dirs.add(str(parent))
                cpio_spec.append(f'file {lib} {lib.resolve()} 0755 0 0')
            cpio_spec += [f'file /sbin/{name} {checker} 0755 0 0'
                          for name, checker in zip(tools, checkers)]
    (work / 'cpio.spec').write_text('\n'.join(cpio_spec) + '\n')
    cpio = work / 'initramfs.cpio'
    with cpio.open('wb') as stream:
        run([gen_cpio, '-t', epoch, work / 'cpio.spec'], stdout=stream)
    run([source / 'scripts/kconfig/merge_config.sh', '-m', '-O', out, out / '.config',
         source / 'arch/arm64/configs/y900-display.fragment', ROOT / 'configs/ram-probe.fragment'], cwd=source)
    run([source / 'scripts/config', '--file', out / '.config', '--set-str', 'INITRAMFS_SOURCE', cpio])
    # A stable config avoids invalidating every ccache direct-mode key. The
    # command-line suffix keeps each build/profile ABI uniquely identifiable.
    run([source / 'scripts/config', '--file', out / '.config', '--set-str', 'LOCALVERSION',
         '-tb522fu'])
    make.append('LOCALVERSION=-' + args.profile + '-ci' + number)
    # Expose a temporary userspace wakeup-latency request for the bounded
    # CPU-versus-shared-domain comparison. Installed/RAM policy is unchanged.
    run([source / 'scripts/config', '--file', out / '.config',
         '--enable' if args.profile == 'disk-test' else '--disable',
         'PM_QOS_CPU_SYSTEM_WAKEUP'])
    # Buffer-only tracing for the intermittent display wake investigation.
    # Keep this instrumentation out of installed/RAM profiles. No tracer or
    # event is selected at boot; a bounded private probe owns activation.
    run([source / 'scripts/config', '--file', out / '.config',
         '--enable' if args.profile == 'disk-test' else '--disable', 'FTRACE'])
    # ttyGS0 remains the data port. A diagnostic can explicitly create ttyGS1
    # after boot and register it as a kernel console on the direct USB cable.
    run([source / 'scripts/config', '--file', out / '.config',
         '--enable' if disk else '--disable', 'U_SERIAL_CONSOLE'])
    if args.profile == 'disk-test':
        run([source / 'scripts/config', '--file', out / '.config',
             '--enable', 'FUNCTION_TRACER', '--enable', 'FUNCTION_GRAPH_TRACER',
             '--disable', 'FTRACE_STARTUP_TEST'])
    if disk:
        fragment = (ROOT / 'configs/ram-probe.fragment').read_text()
        cmdline = json.loads(re.search(r'^CONFIG_CMDLINE=(.*)$', fragment, re.M)[1])
        cmdline = cmdline.replace(' console=tty0', ' console=ttyGS1 console=tty0', 1)
        if args.profile == 'disk-test':
            cmdline = cmdline.replace('probe_seconds=600', 'probe_seconds=900')
            cmdline += ' msm.dpu_linear_scanout=1'
        else:
            cmdline = cmdline.replace(' qcom_scm.probe_edl_return=1', '')
            cmdline = cmdline.replace(' qcom_scm.probe_seconds=600', '')
            cmdline = cmdline.replace(' loglevel=7', ' ' + ' '.join(INSTALLED_SPLASH_ARGS), 1)
        # CI24 verified Wi-Fi initialization and real 5 GHz traffic. Both disk
        # profiles now exercise normal coldplug, retaining the accepted keyboard
        # in peripheral tests. Native display coldplug is part of the wake candidate;
        # camera and FastRPC activation remain explicit. Legacy RAM is manual.
        accepted = {'lenovo_yoga_keyboard', 'pwrseq_qcom_wcn',
                    'pci_pwrctrl_pwrseq', 'ath12k', 'ath12k_wifi7'} | DISPLAY_MODULES

        def retain_unverified(match):
            names = [name for name in match[1].split(',') if name not in accepted]
            return ' modprobe.blacklist=' + ','.join(names) if names else ''

        cmdline = re.sub(r' modprobe\.blacklist=([^ ]+)', retain_unverified, cmdline)
        run([source / 'scripts/config', '--file', out / '.config', '--set-str', 'CMDLINE', cmdline])
    run(make + ['olddefconfig'])
    config = (out / '.config').read_text().splitlines()
    for setting in ['CONFIG_Y900_ACM_DIAG_DTB=y', 'CONFIG_INITRAMFS_FORCE=y',
                    'CONFIG_CMDLINE_FORCE=y', 'CONFIG_PANIC_TIMEOUT=5',
                    'CONFIG_PM_DEBUG=y', 'CONFIG_PM_SLEEP_DEBUG=y',
                    'CONFIG_HIBERNATION=y', 'CONFIG_SWAP=y',
                    'CONFIG_HIBERNATION_COMP_LZO=y',
                    'CONFIG_DEBUG_INFO_NONE=y', 'CONFIG_CRC32=y', 'CONFIG_USB_CONFIGFS=y',
                    'CONFIG_DRM_SIMPLEDRM=y', 'CONFIG_DRM=y', 'CONFIG_BACKLIGHT_CLASS_DEVICE=y',
                    'CONFIG_FONT_TER16x32=y', 'CONFIG_DEBUG_FS=y',
                    'CONFIG_OVERLAY_FS=y', 'CONFIG_SQUASHFS=y', 'CONFIG_SQUASHFS_ZLIB=y',
                    'CONFIG_SCSI_UFS_QCOM=m', 'CONFIG_PHY_QCOM_QMP_UFS=m',
                    'CONFIG_SPI_QCOM_GENI=m', 'CONFIG_QCOM_GPI_DMA=m', 'CONFIG_TOUCHSCREEN_NT36536_SPI=m',
                    'CONFIG_SERIAL_DEV_BUS=y', 'CONFIG_SERIAL_DEV_CTRL_TTYPORT=y',
                    'CONFIG_INPUT_LENOVO_YOGA_KEYBOARD=m',
                    'CONFIG_QCOM_APR=m', 'CONFIG_SND_SOC_SC8280XP=m',
                    'CONFIG_SND_SOC_AW88461=m', 'CONFIG_RESET_GPIO=m',
                    'CONFIG_SND_SOC_WCD939X=m', 'CONFIG_SND_SOC_WCD939X_SDW=m',
                    'CONFIG_SND_SOC_LPASS_RX_MACRO=m', 'CONFIG_SND_SOC_LPASS_TX_MACRO=m',
                    'CONFIG_SND_SOC_LPASS_VA_MACRO=m', 'CONFIG_SOUNDWIRE_QCOM=m',
                    'CONFIG_PINCTRL_SM8650_LPASS_LPI=m',
                    'CONFIG_PCIE_QCOM=y', 'CONFIG_PHY_QCOM_QMP_PCIE=y',
                    'CONFIG_POWER_SEQUENCING=y', 'CONFIG_POWER_SEQUENCING_QCOM_WCN=m',
                    'CONFIG_PCI_PWRCTRL_PWRSEQ=m', 'CONFIG_ATH12K=m',
                    'CONFIG_ATH12K_DEBUG=y', 'CONFIG_ATH12K_DEBUGFS=y', 'CONFIG_DYNAMIC_DEBUG=y',
                    'CONFIG_EXPERT=y', 'CONFIG_CFG80211_CERTIFICATION_ONUS=y',
                    'CONFIG_CFG80211_REQUIRE_SIGNED_REGDB=y', 'CONFIG_CFG80211_USE_KERNEL_REGDB_KEYS=y',
                    'CONFIG_ATH_REG_DYNAMIC_USER_REG_HINTS=y',
                    'CONFIG_QCOM_Q6V5_PAS=m', 'CONFIG_RPMSG_QCOM_GLINK_SMEM=m',
                    'CONFIG_QRTR_SMD=m', 'CONFIG_QCOM_PD_MAPPER=m', 'CONFIG_BATTERY_QCOM_BATTMGR=m',
                    'CONFIG_DETECT_HUNG_TASK=y', 'CONFIG_SOFTLOCKUP_DETECTOR=y',
                    'CONFIG_USB_CONFIGFS_NCM=y', 'CONFIG_USB_CONFIGFS_ACM=y',
                    'CONFIG_IP_ADVANCED_ROUTER=y', 'CONFIG_IP_MULTIPLE_TABLES=y',
                    'CONFIG_IPV6_MULTIPLE_TABLES=y', 'CONFIG_NF_CONNTRACK=y',
                    'CONFIG_NF_CONNTRACK_MARK=y',
                    'CONFIG_NF_CT_NETLINK=y',
                    'CONFIG_NF_NAT=y',
                    'CONFIG_NF_TABLES=y',
                    'CONFIG_NF_TABLES_INET=y',
                    'CONFIG_NF_TABLES_IPV4=y',
                    'CONFIG_NF_TABLES_IPV6=y',
                    'CONFIG_NFT_CT=y',
                    'CONFIG_NFT_NAT=y',
                    'CONFIG_NFT_REDIR=y', 'CONFIG_NFT_REJECT=y', 'CONFIG_NFT_REJECT_INET=y',
                    'CONFIG_NFT_MASQ=y',
                    'CONFIG_TUN=y',
                    'CONFIG_PHY_QCOM_M31_EUSB=y', 'CONFIG_PHY_QCOM_EUSB2_REPEATER=y',
                    'CONFIG_SM_TCSRCC_8750=y', 'CONFIG_SM_GCC_8750=y',
                    'CONFIG_QCOM_CLK_RPMH=y', 'CONFIG_QCOM_RPMHPD=y',
                    'CONFIG_QCOM_AOSS_QMP=y', 'CONFIG_QCOM_COMMAND_DB=y',
                    'CONFIG_REGULATOR_QCOM_RPMH=y', 'CONFIG_REGULATOR_FIXED_VOLTAGE=y',
                    'CONFIG_SPMI_MSM_PMIC_ARB=y', 'CONFIG_MFD_SPMI_PMIC=y',
                    'CONFIG_QCOM_PDC=y', 'CONFIG_ARM_SMMU=y', 'CONFIG_ARM_SMMU_QCOM=y',
                    'CONFIG_INTERCONNECT_QCOM_SM8750=y', 'CONFIG_USB_DWC3_QCOM=y']:
        assert setting in config, setting
    for setting in ['CONFIG_SM_CAMCC_8750=m', 'CONFIG_I2C_QCOM_CCI=m',
                    'CONFIG_PHY_QCOM_MIPI_CSI2=m', 'CONFIG_VIDEO_QCOM_CAMSS=m',
                    'CONFIG_VIDEO_OV02B10=m', 'CONFIG_VIDEO_V4L2_SUBDEV_API=y']:
        assert setting in config, setting
    for setting in ['CONFIG_DRM_MSM=m', 'CONFIG_SM_DISPCC_8750=m',
                    'CONFIG_BACKLIGHT_KTZ8866=m', 'CONFIG_QCOM_FASTRPC=m',
                    'CONFIG_DRM_PANEL_NOVATEK_NT36536=m', 'CONFIG_SM_GPUCC_8750=m']:
        assert setting in config, setting
    assert 'CONFIG_QCOM_SCM=y' in config
    for setting in ['CONFIG_BT=m', 'CONFIG_BT_BREDR=y', 'CONFIG_BT_LE=y',
                    'CONFIG_BT_HIDP=m', 'CONFIG_UHID=m', 'CONFIG_BT_QCA=m',
                    'CONFIG_BT_HCIUART=m', 'CONFIG_BT_HCIUART_SERDEV=y',
                    'CONFIG_BT_HCIUART_H4=y', 'CONFIG_BT_HCIUART_QCA=y']:
        assert setting in config, setting
    assert '# CONFIG_CFG80211_REG_RELAX_NO_IR is not set' in config
    assert '# CONFIG_ATH_REG_DYNAMIC_USER_CERT_TESTING is not set' in config
    # PMIC coldplug must not replace Debian's saved time with its raw counter.
    assert '# CONFIG_PM_TEST_SUSPEND is not set' in config
    assert '# CONFIG_RTC_HCTOSYS is not set' in config
    assert '# CONFIG_RTC_SYSTOHC is not set' in config
    assert 'CONFIG_SWIOTLB_DEFAULT_SIZE_MB=4' in config
    assert 'CONFIG_SWIOTLB_DYNAMIC=y' in config
    cmdline = json.loads(next(s.split('=', 1)[1] for s in config
                             if s.startswith('CONFIG_CMDLINE=')))
    assert 'dyndbg=' not in cmdline
    serial_console = ('CONFIG_U_SERIAL_CONSOLE=y' if disk
                      else '# CONFIG_U_SERIAL_CONSOLE is not set')
    assert serial_console in config
    assert [arg for arg in cmdline.split() if arg.startswith('console=')] == (
        ['console=ttyGS1', 'console=tty0'] if disk else ['console=tty0'])
    assert ('msm.dpu_linear_scanout=1' in cmdline.split()) == (args.profile == 'disk-test')
    assert 'log_buf_len=4M' not in cmdline.split()
    assert set(INSTALLED_SPLASH_ARGS).intersection(cmdline.split()) == (
        set(INSTALLED_SPLASH_ARGS) if args.profile == 'installed' else set())
    assert ('loglevel=7' in cmdline.split()) == (args.profile != 'installed')
    assert 'clk_ignore_unused' in cmdline.split(), 'Retain the verified boot clock policy'
    assert 'pd_ignore_unused' in cmdline.split(), 'Keep the power-domain policy unchanged'
    qos_setting = ('CONFIG_PM_QOS_CPU_SYSTEM_WAKEUP=y' if args.profile == 'disk-test'
                   else '# CONFIG_PM_QOS_CPU_SYSTEM_WAKEUP is not set')
    assert qos_setting in config, 'Wakeup QoS must be limited to the diagnostic profile'
    if args.profile == 'disk-test':
        for setting in ('CONFIG_FTRACE=y', 'CONFIG_FUNCTION_TRACER=y',
                        'CONFIG_FUNCTION_GRAPH_TRACER=y', 'CONFIG_DYNAMIC_FTRACE=y',
                        'CONFIG_TRACING=y', 'CONFIG_EVENT_TRACING=y',
                        '# CONFIG_FTRACE_STARTUP_TEST is not set'):
            assert setting in config, setting
    else:
        assert '# CONFIG_FTRACE is not set' in config
    assert not re.search(r'(?:^| )(?:ftrace|ftrace_filter|ftrace_graph_filter|trace_event|tracing_on)=',
                         cmdline), 'Tracing must not start from the boot command line'
    assert ('qcom_scm.probe_edl_return=1' in cmdline) == (args.profile != 'installed')
    blocked = {name for value in re.findall(r'modprobe.blacklist=([^ \"]+)', cmdline)
               for name in value.split(',')}
    assert ('lenovo_yoga_keyboard' in blocked) == (not disk)
    assert 'qcom_q6v5_pas' not in blocked
    assert DISPLAY_MODULES.isdisjoint(blocked) if disk else DISPLAY_MODULES <= blocked
    assert 'fastrpc' in blocked
    assert 'module_blacklist=' not in cmdline
    assert 'hci_uart' not in blocked
    assert CAMERA_MODULES <= blocked, 'Camera activation must remain explicit'
    wifi_modules = {'pwrseq_qcom_wcn', 'pci_pwrctrl_pwrseq', 'ath12k', 'ath12k_wifi7'}
    assert wifi_modules.isdisjoint(blocked) if disk else wifi_modules <= blocked
    if disk:
        assert 'CONFIG_EXT4_FS=y' in config
    run(make + [spec['board_dtb']])
    dtb = out / 'arch/arm64/boot/dts' / spec['board_dtb']
    check_idle_comparison(dtb,
        system_ss3='patches/0220-tb522fu-ss3-isolation-diagnostic.patch' not in spec['applied_patches'])
    check_gcc_cx_dependency(dtb,
        expected='patches/0224-sm8750-gcc-cx-domain.patch' in spec['applied_patches'])
    bt_uart = '/soc@0/geniqup@8c0000/serial@898000'
    bt = bt_uart + '/bluetooth'
    assert capture(['fdtget', '-t', 's', dtb, '/aliases', 'serial1']) == bt_uart
    assert capture(['fdtget', '-t', 's', dtb, bt_uart, 'status']) == 'okay'
    assert capture(['fdtget', '-t', 's', dtb, bt, 'compatible']) == 'qcom,wcn7861-bt'
    assert capture(['fdtget', '-t', 'i', dtb, bt, 'max-speed']) == '8000000'
    assert capture(['fdtget', '-t', 's', dtb, bt, 'firmware-name']) == (
        'lenovo/tb522fu/brhbtnv20.bin brhbtfw20.tlv')
    assert 'local-bd-address' not in capture(['fdtget', '-p', dtb, bt]).splitlines()
    pmic = '/soc@0/spmi@c400000/pmic@5/gpio@8800'
    bt_gpio = capture(['fdtget', '-t', 'x', dtb, '/wcn7861-pmu', 'bt-enable-gpios'])
    assert bt_gpio == capture(['fdtget', '-t', 'x', dtb, pmic, 'phandle']) + ' 3 0'
    for prop, ldo in [('vddrfacmn', 0), ('vddaon', 1), ('vddwlcx', 2),
                      ('vddwlmx', 3), ('vddrfa0p8', 5), ('vddrfa1p2', 6),
                      ('vddrfa1p8', 7)]:
        assert capture(['fdtget', '-t', 'x', dtb, bt, prop + '-supply']) == capture(
            ['fdtget', '-t', 'x', dtb, '/wcn7861-pmu/regulators/ldo' + str(ldo), 'phandle'])
    check_keyboard_wiring(dtb)
    check_camera_wiring(dtb, source)
    check_native_display_wiring(dtb)
    for node, prop, typ, expected in [
        ('/soc@0/remoteproc@6800000', 'status', 's', 'okay'),
        ('/soc@0/remoteproc@6800000', 'firmware-name', 's',
         'qcom/sm8750/lenovo/tb522fu/adsp.mdt qcom/sm8750/lenovo/tb522fu/adsp_dtb.mdt'),
        ('/reserved-memory/adspslpi@9ee00000', 'reg', 'x', '0 9ee00000 0 5600000'),
        ('/reserved-memory/q6-adsp-dtb@9ed80000', 'reg', 'x', '0 9ed80000 0 80000'),
        ('/soc@0/remoteproc@6800000/glink-edge/fastrpc', 'status', 's', 'okay'),
        ('/soc@0/remoteproc@6800000/glink-edge/gpr', 'status', 's', 'okay'),
    ]:
        assert capture(['fdtget', '-t', typ, dtb, node, prop]) == expected, (node, prop)
    reserved_nodes = set(capture(['fdtget', '-l', dtb, '/reserved-memory']).splitlines())
    for dropped in ('mpss@8ba00000', 'qdss@82800000', 'trust-ui-vm@f3800000', 'oem-vm@f7c00000'):
        assert dropped not in reserved_nodes, dropped
    assert capture(['fdtget', '-t', 'x', dtb, '/reserved-memory/framebuffer@fc800000', 'reg']) == '0 fc800000 0 2b00000'
    assert 'adsp-rpc-remote-heap' in reserved_nodes
    # Check board-specific speaker wiring and the first-test gain cap.
    assert capture(['fdtget', '-t', 's', dtb, '/sound', 'model']) == 'TB522FU'
    # Stock WCD939x rails and pin routing: do not import MTP voltages.
    codec = '/audio-codec'
    supplies = '/soc@0/rsc@16500000/regulators-b/'
    l15 = capture(['fdtget', '-t', 'x', dtb, supplies + 'ldo15', 'phandle'])
    bob1 = capture(['fdtget', '-t', 'x', dtb, supplies + 'bob1', 'phandle'])
    for prop in ['vdd-buck-supply', 'vdd-rxtx-supply', 'vdd-io-supply', 'vdd-px-supply']:
        assert capture(['fdtget', '-t', 'x', dtb, codec, prop]) == l15
    assert capture(['fdtget', '-t', 'x', dtb, codec, 'vdd-mic-bias-supply']) == bob1
    for name, low, high in [('ldo15', '1800000', '1800000'),
                           ('bob1', '3008000', '4000000')]:
        assert capture(['fdtget', '-t', 'i', dtb, supplies + name, 'regulator-min-microvolt']) == low
        assert capture(['fdtget', '-t', 'i', dtb, supplies + name, 'regulator-max-microvolt']) == high
    # Preserve the working BOB1 range. The exact downstream 3296000 uV vote
    # is not a selector in mainline's PMIC5 BOB table; a fixed constraint would
    # reject the entire regulator provider, including USB/UFS supply rails.
    regulator_source = (source / 'drivers/regulator/qcom-rpmh-regulator.c').read_text()
    bob = regulator_source.split('static const struct rpmh_vreg_hw_data pmic5_bob = {', 1)[1].split('\n};', 1)[0]
    base, first, last, step = map(int, re.search(r'REGULATOR_LINEAR_RANGE\((\d+), (\d+), (\d+), (\d+)\)', bob).groups())
    low = int(capture(['fdtget', '-t', 'i', dtb, supplies + 'bob1', 'regulator-min-microvolt']))
    high = int(capture(['fdtget', '-t', 'i', dtb, supplies + 'bob1', 'regulator-max-microvolt']))
    assert any(low <= base + step * (selector - first) <= high for selector in range(first, last + 1)), 'BOB1 range has no voltage selector'
    assert capture(['fdtget', '-t', 'i', dtb, codec, 'reset-gpios']).split()[1:] == ['101', '1']
    for bias, voltage in [(1, 2800000), (2, 1800000), (3, 2800000), (4, 1800000)]:
        assert capture(['fdtget', '-t', 'i', dtb, codec, f'qcom,micbias{bias}-microvolt']) == str(voltage)
    assert capture(['fdtget', '-t', 's', dtb, '/soc@0/pinctrl@7760000', 'status']) == 'okay'
    for bus, address, prop, mapping in [('6ad0000', '4', 'rx', '1 2 3 4 5 9'),
                                        ('7630000', '3', 'tx', '2 2 3 4')]:
        parent = '/soc@0/soundwire@' + bus
        assert capture(['fdtget', '-t', 's', dtb, parent, 'status']) == 'okay'
        assert capture(['fdtget', '-t', 'i', dtb, parent + '/codec@0,' + address,
                        f'qcom,{prop}-port-mapping']) == mapping
    for bus, channels in [('a88000', [0, 2, 4]), ('a98000', [5, 1, 3])]:
        parent = '/soc@0/geniqup@ac0000/i2c@' + bus
        assert capture(['fdtget', '-t', 's', dtb, parent, 'status']) == 'okay'
        for addr, channel in zip(['34', '35', '36'], channels):
            node = parent + '/amplifier@' + addr
            assert capture(['fdtget', '-t', 's', dtb, node, 'compatible']) == 'awinic,aw88461'
            assert capture(['fdtget', '-t', 'i', dtb, node, 'awinic,audio-channel']) == str(channel)
            assert capture(['fdtget', '-t', 'i', dtb, node, 'awinic,maximum-volume']) == '767'
            assert capture(['fdtget', '-t', 'i', dtb, node, 'reset-gpios']).split()[1:] == ['120', '1']
            assert capture(['fdtget', '-t', 's', dtb, node, 'firmware-name']) == (
                'qcom/sm8750/lenovo/tb522fu/aw88461_acf.bin')
    # Disk profiles retain automatic Wi-Fi and accepted keyboard startup.
    wifi = '/soc@0/pcie@1c00000/pcie@0/wifi@0'
    assert capture(['fdtget', '-t', 's', dtb, wifi, 'compatible']) == 'pci17cb,110e'
    assert capture(['fdtget', '-t', 's', dtb, '/wcn7861-pmu', 'compatible']) == 'qcom,wcn7861-pmu'
    assert capture(['fdtget', '-t', 's', dtb, '/soc@0/phy@1c06000', 'status']) == 'okay'
    pmu = '/wcn7861-pmu'
    assert capture(['fdtget', '-t', 's', dtb, pmu, 'qcom,vreg-pdc-map']) == 's5f:rf s4d:bb s3g:rf s7i:rf'
    assert capture(['fdtget', '-t', 's', dtb, pmu, 'qcom,pmu-vreg-map']) == (
        'VDDD_AON_0P9:s5f VDDA_RFA_1P9:s3g VDDA_RFA_1P3:s7i VDDA_RFA_0P9:s5f '
        'VDDD_WLMX_0P9:s4d VDDD_WLCX_0P9:s5f VDDD_BTCX_0P9:s5f VDDD_BTCMX_0P9:s5f '
        'VDDA_PCIE_1P2:s7i VDDA_PCIE_0P9:s7i')
    assert capture(['fdtget', '-t', 'x', dtb, pmu, 'vdd-supply']) == capture(
        ['fdtget', '-t', 'x', dtb, pmu, 'vdddig-supply'])
    for node, prop, expected in [
        ('/wcn7861-pmu', 'wlan-enable-gpios', [16, 0]),
        ('/soc@0/pcie@1c00000/pcie@0', 'reset-gpios', [102, 1]),
        ('/soc@0/pcie@1c00000/pcie@0', 'wake-gpios', [104, 1]),
    ]:
        cells = list(map(int, capture(['fdtget', '-t', 'i', dtb, node, prop]).split()))
        assert len(cells) == 3 and cells[1:] == expected, (node, prop)
    iommu = capture(['fdtget', '-t', 'x', dtb, '/soc@0/pcie@1c00000', 'iommu-map']).split()
    assert len(iommu) == 10 and iommu[2:5] == ['1400', '0', '1'] and iommu[7:] == ['1401', '0', '1']
    run(make + ['Image', 'modules'])
    # DRM=y with a modular backlight core silently compiles the panel helper
    # to a stub. Verify the real call survives in the built consumer too.
    panel_symbols = capture([cross + 'nm', '--undefined-only',
                             out / 'drivers/gpu/drm/panel/panel-novatek-nt36536.ko'])
    assert re.search(r'^\s+U drm_panel_of_backlight$', panel_symbols, re.M), \
        'Panel/backlight association was compiled out'
    modules = work / ('modules-ci' + number if args.reuse_work_from else 'modules')
    run(make + ['modules_install', f'INSTALL_MOD_PATH={modules}', 'INSTALL_MOD_STRIP=1'])
    release = (out / 'include/config/kernel.release').read_text().strip()
    assert release.endswith('-' + args.profile + '-ci' + number) and '+' not in release
    installed = modules / 'lib/modules' / release
    # Check names against the built modules; Kconfig symbols are not filenames.
    explicit = set(re.findall(r'^blacklist ([\w-]+)$',
                             (ROOT / 'configs/ram-desktop-prepare').read_text(), re.M))
    explicit.update(re.findall(r'^modprobe -v ([\w-]+)$',
                               (ROOT / 'configs/ram-storage-probe').read_text(), re.M))
    explicit.update(['lenovo_yoga_keyboard', 'qcom_q6v5_pas', 'qcom_glink_smem',
                     'qrtr_smd', 'qcom_pd_mapper', 'qcom_battmgr',
                     'pwrseq_qcom_wcn', 'pci_pwrctrl_pwrseq', 'ath12k', 'ath12k_wifi7',
                     'snd_soc_aw88461', 'snd_soc_sc8280xp', 'reset_gpio',
                     'hci_uart', 'btqca', 'bluetooth', 'hidp', 'uhid', 'rfcomm', 'bnep'])
    explicit.update(CAMERA_MODULES | DISPLAY_MODULES)
    for name in sorted(explicit):
        actual = capture(['modinfo', '-b', modules, '-k', release, '-F', 'name', name])
        assert actual.replace('-', '_') == name.replace('-', '_'), (name, actual)
    for name in ['build', 'source']:
        (installed / name).unlink(missing_ok=True)
    # Debian is usr-merged; keep the archive independent of its /lib symlink.
    (modules / 'usr/lib').mkdir(parents=True)
    (modules / 'lib/modules').rename(modules / 'usr/lib/modules')
    run(['tar', '--owner=0', '--group=0', '--mode=a=rX,u+w',
         '-czf', target / 'modules.tar.gz', '-C', modules, 'usr/lib/modules'])
    if disk:
        cpio_spec.append(f'file /modules.tar.gz {target / "modules.tar.gz"} 0644 0 0')
        (work / 'cpio.spec').write_text('\n'.join(cpio_spec) + '\n')
        with cpio.open('wb') as stream:
            run([gen_cpio, '-t', epoch, work / 'cpio.spec'], stdout=stream)
        # Only initramfs and final link change; module ABI/config are unchanged.
        run(make + ['Image'])
    image = out / 'arch/arm64/boot/Image'
    dtb = out / 'arch/arm64/boot/dts' / spec['board_dtb']
    data = image.read_bytes()
    assert len(data) < 94 * 1024**2, 'Kernel/initramfs must leave room in boot_b'
    assert data[0x38:0x3c] == b'ARMd' and dtb.read_bytes() in data
    for path, name in [(image, 'Image'), (dtb, 'mainline-board.dtb'),
                       (out / '.config', 'kernel.config'),
                       (out / 'include/config/kernel.release', 'kernel.release'),
                       (cpio, 'initramfs.cpio')]:
        shutil.copy2(path, target / name)
    (target / 'initramfs.cpio.gz').write_bytes(gzip.compress(cpio.read_bytes(), mtime=0))
    shutil.copy2(ROOT / 'kernel/source.json', target / 'source.json')
    recipe_files = ['configs/' + s for s in scripts] + [
        'configs/ram-probe.fragment', 'configs/udhcpd.conf', 'scripts/build-kernel.py',
        'scripts/camera_checks.py', 'scripts/display_checks.py', 'scripts/gmu_checks.py',
        'scripts/linear_checks.py']
    if disk:
        recipe_files += ['device/hibernate/resume.c']
    seconds = 900 if args.profile == 'disk-test' else 600
    manifest = {'profile': args.profile, 'root_environment': args.root_environment,
                'source': spec, 'compiler': capture([compiler, '--version']).splitlines()[0],
                'recipe_commit': recipe_commit,
                'recipe_sha256': {p: sha(ROOT / p) for p in recipe_files},
                'source_date_epoch': int(epoch), 'gadget_serial': identity.read_text().strip(),
                'busybox_sha256': sha(args.busybox),
                'patch_sha256': {p: sha(ROOT / p) for p in spec['applied_patches']},
                'hardware_tested': False,
                'runtime_tracing_available': args.profile == 'disk-test',
                'runtime_tracing_boot_enabled': False,
                'return_mode': ('normal restart; no test timer' if args.profile == 'installed' else
                    f'EDL; kernel timer {seconds} seconds from SCM readiness; host stock restore required'),
                'test_stage': 'ram-desktop' if args.profile == 'ram' else args.profile,
                'files': {p.name: {'bytes': p.stat().st_size, 'sha256': sha(p)}
                          for p in target.iterdir() if p.is_file()}}
    (target / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    (target / 'SHA256SUMS').write_text(''.join(f'{sha(p)}  {p.name}\n' for p in sorted(target.iterdir()) if p.is_file()))
    run(['tar', '--exclude=.git', '-I', 'zstd -3 -T0', '-cf', ROOT / 'artifacts/kernel-source.tar.zst', '-C', source, '.'])
    run(['ccache', '--show-stats'])
    print('Kernel and source artifacts:', target)


if __name__ == '__main__':
    main()
