#!/usr/bin/env python3
"""Fetch the pinned GPU user space sources into the TB128FU build tree.

Mesa (for Turnip, the Darwin kernel backend patches applied) goes to .cache/mesa-work; the pinned translator goes to
.cache/gpu-reference/metal2vulkan. Both repositories are checked out at the exact commits named by
scripts/data/adreno-compiler-inputs.json and scripts/data/gpu-metal-vulkan-inputs.json. Nothing here runs a GPU."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fetch(name, url, commit, dest):
    if (dest / '.git').is_dir():
        head = subprocess.check_output(['git', '-C', str(dest), 'rev-parse', 'HEAD'], text=True).strip()
        if head == commit:
            print(f'{name}: already at {commit}')
            return
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', '-C', str(dest), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(dest), 'remote', 'add', 'origin', url], check=True)
    subprocess.run(['git', '-C', str(dest), 'fetch', '--depth', '1', '--filter=blob:none', 'origin', commit], check=True)
    subprocess.run(['git', '-C', str(dest), 'checkout', '-q', 'FETCH_HEAD'], check=True)
    head = subprocess.check_output(['git', '-C', str(dest), 'rev-parse', 'HEAD'], text=True).strip()
    if head != commit:
        sys.exit(f'{name}: checked out {head}, expected {commit}')
    print(f'{name}: fetched {commit}')


def main():
    pins = json.loads((ROOT / 'scripts/data/adreno-compiler-inputs.json').read_text())
    mesa = pins['mesa']
    mesa_dir = ROOT / '.cache/mesa-work'
    if not (mesa_dir / '.git').is_dir():
        # The Chromium mirror of the freedesktop tree is faster and usually reachable when gitlab.freedesktop.org is not.
        for url in (mesa.get('mirror'), mesa['repository']):
            if not url:
                continue
            try:
                fetch('Mesa', url, mesa['commit'], mesa_dir)
                break
            except (subprocess.CalledProcessError, SystemExit) as error:
                print(f'Mesa: {url} failed: {error}', file=sys.stderr)
                shutil.rmtree(mesa_dir, ignore_errors=True)
        else:
            sys.exit('Mesa: no source mirror worked')
    else:
        fetch('Mesa', mesa.get('mirror') or mesa['repository'], mesa['commit'], mesa_dir)
    for patch in pins['patches']:
        subprocess.run(['git', '-C', str(mesa_dir), 'apply', str(ROOT / patch)], check=True)
    print(f'Mesa: applied {len(pins["patches"])} recorded patches')
    sys.path.insert(0, str(ROOT / 'scripts'))
    from mesa_patch_identity import validate_recorded_patches
    validate_recorded_patches(ROOT, mesa_dir, pins)

    translator = json.loads((ROOT / 'scripts/data/gpu-metal-vulkan-inputs.json').read_text())['translator']
    translator_dir = ROOT / '.cache/gpu-reference/metal2vulkan'
    fetch('translator', translator['repository'], translator['commit'], translator_dir)
    print('PASS: GPU user space sources are at their pinned revisions')


if __name__ == '__main__':
    main()
