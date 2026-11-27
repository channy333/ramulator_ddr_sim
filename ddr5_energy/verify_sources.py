#!/usr/bin/env python3
"""Verify pinned, bundled source bytes before compilation."""
import hashlib
import json
from pathlib import Path

def main():
    root = Path(__file__).resolve().parent
    manifest = json.loads((root / 'vendor_manifest.json').read_text())
    for name, expected in manifest['files'].items():
        p = root / name
        if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != expected:
            raise SystemExit(f'Vendor source differs from bundled pin: {name}')
    print(f"PASS: {len(manifest['files'])} pinned vendor files; DRAMPower {manifest['DRAMPower']['commit']}")

if __name__ == '__main__':
    main()
