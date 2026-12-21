#!/usr/bin/env python3
"""Prepare the TB128FU owner-root inputs on macOS: host keys, OS/SystemOS policies, Data seed, trust bundle, pins."""
import argparse, hashlib, importlib.util, json, os, plistlib, re, shutil, subprocess, sys, uuid
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--device', type=Path, required=True)
parser.add_argument('--ipsw-cache', type=Path, required=True)
parser.add_argument('--seed-out', type=Path, required=True)
parser.add_argument('--openssl-prefix', type=Path)
parser.add_argument('--reuse-seed', action='store_true',
                    help='keep an existing --seed-out installation seed instead of generating a new APFS UUID')
args = parser.parse_args()

ROOT = Path(__file__).resolve().parents[1]
# The recorded IOBlockStorageDevice ABI of the pinned iPad7,1 17.7.11 kernelcache; the block-driver
# bindings scripts read build/storage-abi/interface-audit.json and the qualification is image-wide.
audit_path = ROOT / 'build/storage-abi/interface-audit.json'
audit_path.parent.mkdir(parents=True, exist_ok=True)
if not audit_path.is_file():
    shutil.copyfile(ROOT / 'scripts/data/tb128fu-storage-interface-audit.json', audit_path)
need_os = not (ROOT / 'build/verified-root-os/verification.json').is_file()
need_sys = not (ROOT / 'build/verified-root-systemos/verification.json').is_file()
seed = args.seed_out
need_seed = not (args.reuse_seed and seed.is_file())
trust = ROOT / 'build/original-static-system-trust/original-static-system.bundle'
need_trust = not trust.is_file()

volumes = ROOT / '.cache/firmware/target-volumes'
volumes.mkdir(parents=True, exist_ok=True)
ipsw_cache = args.ipsw_cache.resolve()
if need_os or need_sys or need_seed:
    for name in ('044-76040-038.dmg', '044-76034-038.dmg'):
        src, dst = ipsw_cache / name, volumes / name
        if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
            shutil.copyfile(src, dst)
if need_os or need_sys:
    openssl_prefix = args.openssl_prefix
    if openssl_prefix is None:
        openssl_prefix = Path(subprocess.check_output(['brew', '--prefix', 'openssl@3'], text=True).strip())
    host = ROOT / 'build/verified-root-host'
    if not (host / 'keys/owner.pem').is_file() or not (host / 'verified-root.dylib').is_file():
        subprocess.run([sys.executable, str(ROOT / 'kits/VerifiedRoot/tests/check.py'), '--output', str(host),
                        '--openssl-prefix', str(openssl_prefix)], cwd=ROOT, check=True)
if need_os or need_seed:
    mount = volumes / 'os-mount'
    mount.mkdir(parents=True, exist_ok=True)
    dmg = volumes / '044-76040-038.dmg'
    attached = plistlib.loads(subprocess.check_output(['hdiutil', 'attach', '-readonly', '-nobrowse', '-noverify',
                                                       '-noautofsck', '-mountpoint', str(mount), '-plist', str(dmg)]))
    whole = next(e['dev-entry'] for e in attached['system-entities'] if e.get('content-hint') == 'GUID_partition_scheme')
    try:
        if need_os:
            subprocess.run([sys.executable, str(ROOT / 'scripts/build-owner-os-policy.py')], cwd=ROOT, check=True)
        seed.parent.mkdir(parents=True, exist_ok=True)
        if not need_seed:
            print(f'keeping the existing Data seed {seed} (the APFS installation/UUID and the tablet userdata stay valid)')
        else:
            seed.unlink(missing_ok=True)
            subprocess.run([sys.executable, str(ROOT / 'scripts/make-data-seed.py'), str(mount), str(seed),
                            '--gib', '8', '--build', '21H461', '--skip-setup'], cwd=ROOT, check=True)
    finally:
        subprocess.run(['hdiutil', 'detach', whole], check=False)
else:
    print(f'reusing cached OS policy and existing Data seed {seed} (skipping DMG attach)')
if need_sys:
    subprocess.run([sys.executable, str(ROOT / 'scripts/build-owner-systemos-policy.py')], cwd=ROOT, check=True)
_libsa_exports = ROOT / 'build/xnu/ios-obj/EXPORT_HDRS/libsa'
if not _libsa_exports.is_dir():
    _libsa_exports.mkdir(parents=True, exist_ok=True)
if need_trust:
    trust.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, str(ROOT / 'scripts/bundle-ipsw-trust.py'), str(trust),
                    str(ipsw_cache / '044-76040-038.dmg.trustcache'),
                    str(ipsw_cache / '044-76034-038.dmg.trustcache')], cwd=ROOT, check=True)
digest = hashlib.sha256(trust.read_bytes()).hexdigest()
if digest != '7416ca4f8377146626bb284e2133c76bee6cb4e3ee0af5d648b186235a7323a7':
    raise SystemExit(f'trust bundle hash {digest} differs from board pin')
anchor = hashlib.sha256((ROOT / 'build/verified-root-os/trusted-key.bin').read_bytes()).hexdigest()
spec = importlib.util.spec_from_file_location('packed_ramdisk', ROOT / 'drivers/DarwinBoot/Test/packed_ramdisk.py')
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
_, extents = mod.regions(seed.read_bytes())
ids = set()
for _, data in extents:
    for at in range(0, len(data), 4096):
        block = data[at:at + 4096]
        if block[32:36] == b'APSB':
            ids.add(str(uuid.UUID(bytes=bytes(block[240:256]))).upper())
if len(ids) != 1:
    raise SystemExit(f'expected one Data volume UUID, got {sorted(ids)}')
seed_uuid = ids.pop()
dev = args.device.resolve()
old_anchor = '70a5ea346d2d779a7ef43eb4ed8b17f54488e160d8c2a6d6420969664e3ae798'
board = dev / 'board.toml'
text = board.read_text()
if old_anchor not in text:
    raise SystemExit('old owner anchor pin not found in board.toml')
board.write_text(text.replace(old_anchor, anchor))
cfg = dev / 'configs/tb128fu_defconfig'
text = cfg.read_text()
text, count = re.subn(r'^CONFIG_XNU_OWNER_DATA_VOLUME_UUID=.*$',
                      f'CONFIG_XNU_OWNER_DATA_VOLUME_UUID="{seed_uuid}"', text, flags=re.M)
if count != 1:
    raise SystemExit('CONFIG_XNU_OWNER_DATA_VOLUME_UUID not found exactly once')
cfg.write_text(text)
chk = dev / 'scripts/check-boot-inputs.py'
text = chk.read_text().replace(old_anchor, anchor)
text, count = re.subn(r"^DATA_UUID = '.*'$", f"DATA_UUID = '{seed_uuid}'", text, flags=re.M)
if count != 1:
    raise SystemExit('DATA_UUID not found exactly once')
chk.write_text(text)
report = {'volume_uuid': seed_uuid, 'data_volume_uuid': seed_uuid, 'bytes': seed.stat().st_size,
          'sha256': hashlib.sha256(seed.read_bytes()).hexdigest(), 'gib': 8, 'build': '21H461',
          'skip_setup': True, 'anchor_sha256': anchor}
(seed.parent / 'seed.json').write_text(json.dumps(report, indent=2) + '\n')
print(json.dumps({'seed_uuid': seed_uuid, 'anchor_sha256': anchor, 'seed': str(seed), 'trust': str(trust),
                  'os_manifest': str(ROOT / 'build/verified-root-os/manifest.bin'),
                  'systemos_manifest': str(ROOT / 'build/verified-root-systemos/manifest.bin')}, indent=2))
