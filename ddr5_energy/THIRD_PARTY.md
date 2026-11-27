# Bundled third-party sources

These upstream sources are included for offline compilation. Upstream implementation files are unmodified.
The source manifest records SHA-256 for every bundled vendor file. Run `verify_sources.py` before compiling.

| Component | Source | Version / pin | License |
| --- | --- | --- | --- |
| DRAMPower | https://github.com/tukl-msd/DRAMPower | `a2068bc58411ff36abb2f6aab74b1a5fbe98e93d` (6.3.1) | BSD-3-Clause; `vendor/DRAMPower/LICENSE.txt` |
| DRAMUtils | https://github.com/tukl-msd/DRAMUtils | v1.16.0 source archive | BSD-3-Clause; `vendor/DRAMUtils/LICENSE.txt` |
| nlohmann/json | https://github.com/nlohmann/json | v3.11.3 source archive | MIT; `vendor/json/LICENSE.MIT` |

DRAMPower is pinned to an inspected upstream commit, not an automatically moving master branch.
The adapters, shell/Python runner, documentation and tests are supplied separately in this kit.

Micron data-sheet numerical current limits are transcribed for the x8 organization. They are factual device parameters,
not a claim of measured typical power or calibration of the existing AN timing setup. The original PDFs are not redistributed.
