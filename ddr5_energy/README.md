# Ramulator + gem5 DDR5 energy kit

현재 수정 버전: **precharge-noop-v2**.

## 기존 설치에서 `Command during refresh/precharge recovery`가 났을 때

초기 분석기의 추가 상태 검사는 PREpb 직후 PREab/PREsb가 이미 닫힌 bank를 다시 포함하는
정상적인 no-op PRE까지 거절했다. 이 수정본은 이미 진행 중인 precharge의 완료 시각을 유지하면서
중복 PRE를 허용한다. 진행 중 refresh에 대한 접근과 너무 이른 ACT/RD/REF는 계속 거절한다.
DRAMPower의 에너지 계산식, 전류 profile, gem5/Ramulator 시뮬레이션은 변경하지 않았다.

업데이트 ZIP을 `/workspace`에 놓은 뒤:

```bash
cd /workspace
unzip -o ddr5_energy_kit_precharge_fix.zip
bash ddr5_energy/setup.sh
python ddr5_energy/analyze.py /workspace/results/gpt2_block1_energy/allbank
```

기존 build 폴더는 ZIP에 없으므로 setup이 변경된 backend를 다시 빌드한다.
`results`는 ZIP에 포함하지 않는다. 완료된 allbank의 gem5 시뮬레이션은 다시 실행하지 않아도 된다.
에너지 출력에 `Adapter revision: precharge-noop-v2`가 표시되는지 확인한다.
기존 `energy` 폴더가 이미 있다면 `--output-dir .../energy_fixed`처럼 새 출력 위치를 지정한다.

실패 당시 `--policy all`은 allbank 분석에서 중단됐으므로 off/refsb는 아직 실행되지 않았다.
allbank 분석이 성공하면 나머지 조건을 실행한다.

```bash
for policy in off refsb; do
  bash /workspace/ddr5_energy/run_energy.sh \
    --workload block1 --policy "$policy" --cpu timing --prefetch l1 \
    --outdir "/workspace/results/gpt2_block1_energy/$policy" || break
done
```

이렇게 각 조건을 따로 실행하면 개별 에너지 결과는 모두 생기지만 상위 폴더의
`energy_comparison.csv`는 자동 생성하지 않는다. 기존 결과를 지우고 `--policy all`을 다시 실행할 필요는 없다.

기존 GPT-2 실행 환경에 **DRAMPower 6.3.1의 실제 DDR5 core 모델**을 연결하는 패키지다.
Ramulator/gem5 소스나 기존 실행 파일을 덮어쓰지 않는다. 별도 gem5 설정으로
시작 시점부터 WORKEND까지 명령을 기록한 다음, 그 trace를 재생해 ROI 에너지를 계산한다.

## 1. 설치

ZIP을 dev container의 `/workspace`에 복사한 뒤:

```bash
cd /workspace
unzip ddr5_energy_kit.zip
bash ddr5_energy/setup.sh
```

필요 조건: Linux, Python 3.10+, GCC/Clang C++17, CMake 3.24+.
공식 DRAMPower/DRAMUtils/nlohmann-json 소스를 고정 버전으로 포함했으므로 설치 시 GitHub 다운로드나
추가 Python 패키지가 필요 없다. 바이너리는 해당 컨테이너에서 빌드한다. 기본 빌드 병렬도는 2다.
기존 gem5나 Ramulator를 재빌드하지 않는다.

```bash
JOBS=4 bash ddr5_energy/setup.sh
# cmake 실행 파일이 별도 위치에 있을 때:
CMAKE_BIN=/absolute/path/to/cmake bash ddr5_energy/setup.sh
```

setup 마지막에 22개 검사가 `OK`이면 에너지 backend가 준비된 것이다.
현재 활성 가상환경의 Python을 명시하려면 `PYTHON_BIN=python`을 사용할 수 있다.

## 2. tiny로 먼저 확인

```bash
cd /workspace
bash ddr5_energy/run_energy.sh \
  --workload tiny --policy all \
  --cpu timing --prefetch l1 \
  --outdir /workspace/results/ddr5_energy_tiny
```

`allbank`, `off`, `refsb` 세 하위 폴더가 만들어지고 각각 끝난 뒤 에너지가 자동 계산된다.
기존 결과가 있는 출력 폴더는 덮어쓰지 않는다. REFsb는 기존 `DDR5SameBank` 업데이트가 설치되어 있어야 한다.
이 kit는 CAP 코드를 설치하지 않는다.

## 3. GPT-2 첫 block 실행

```bash
cd /workspace
bash ddr5_energy/run_energy.sh \
  --workload block1 --policy all \
  --cpu timing --prefetch l1 \
  --outdir /workspace/results/gpt2_block1_energy
```

O3CPU 비교는 같은 설정에서 `--cpu o3`와 새 출력 폴더를 사용한다.

```bash
bash ddr5_energy/run_energy.sh \
  --workload block1 --policy all --cpu o3 --prefetch l1 \
  --outdir /workspace/results/gpt2_block1_energy_o3
```

한 조건만 실행할 때는 지정한 폴더 바로 아래에 결과가 생성된다.

```bash
bash ddr5_energy/run_energy.sh \
  --workload block1 --policy refsb --cpu timing --prefetch l1 \
  --outdir /workspace/results/gpt2_REFsb_energy
```

`--workload full`은 기존 GPT-2 CPU 포트의 전체 forward다. 첫 단계에는 tiny -> block1을 권한다.
워크로드 결과의 수치 정확성은 이전 native/Hugging Face 비교로 검증한 바이너리를 전제로 한다.
이 kit가 출력 checksum을 새로 검증하거나 모델을 다운로드하지는 않는다.

기본 경로:

| 항목 | 기본값 |
| --- | --- |
| Ramulator root | 이 폴더의 상위 폴더 (`/workspace`) |
| gem5 | `tools/gem5/build/X86/gem5.opt` |
| m5ops GPT-2 바이너리 | `gpt2_cpu_port/bin/gpt2_cpu_m5` |
| 실제 모델 | `workloads/gpt2/models/gpt2_cpu.bin` |
| 실제 입력 | `workloads/gpt2/models/tokens.txt` |
| tiny 모델/입력 | `gpt2_cpu_port/tiny_fixture/tiny.bin`, `tokens.txt` |

위 경로는 `--root`, `--gem5`, `--binary`, `--model`, `--tokens`로 바꿀 수 있다.
`--dry-run`은 명령만 출력하며 시뮬레이션과 결과 파일 쓰기를 하지 않는다.

## 4. 고정 환경과 옵션

기본값은 기존 비교 환경을 유지한다.

| 항목 | 값 |
| --- | --- |
| CPU | X86, 1 core, 3 GHz, TimingSimpleCPU (`--cpu o3` 지원) |
| cache | L1I/L1D 각 32 KiB, L2 256 KiB |
| prefetch | L1D ON, L2 OFF; L1I는 기존 gem5 기본값 |
| DRAM | DDR5_16Gb_x8, DDR5_4800AN, tCK=416 ps |
| 조직 | 32-bit channel 1개, rank 1개, 8 BG x 4 banks, 8 GiB |
| controller | GenericDDR, FRFCFS, Open, RoBaRaCoCh, CAP 없음 |
| ROI | WORKBEGIN 이후부터 WORKEND까지; 초기화·파일 출력 제외 |

`--prefetch none/l1/l2/both`, `--cache none/l1/l1l2`를 지원한다.
실험 비교에서는 한 번에 바꿀 요소를 제한한다.

현재 전류 profile은 Micron 16Gb **x8**, DDR5-4800 Die Rev A의 데이터시트 최대 전류다.
해당 부품 문서의 speed bin은 4800B이며, 기존 AN 설정에 연결한 결과는
**AN 타이밍 + 공개 전류 reference를 합친 모델**이다. 특정 실물 부품을 교정한 측정으로 해석하지 않는다.
타이밍도 B로 맞추려면 `--timing-preset DDR5_4800B`를 모든 비교 조건에 동일하게 적용해 새로 실행한다.
기존 AN 실행과 B 실행의 결과를 policy 차이로 비교하면 안 된다.

## 5. 결과를 읽는 위치

예: `results/gpt2_block1_energy/refsb/`:

| 파일 | 내용 |
| --- | --- |
| `energy/energy.txt` | 읽기 쉬운 ROI 에너지·평균 전력·구성 비율 |
| `energy/energy.json` | J/W 단위 수치, provenance, bank별 통계, 모델 가정 |
| `energy/memspec.json` | 해당 실행에 실제 사용한 DRAMPower 입력 |
| `energy/replay_job.json` | native backend 재실행 입력 |
| `energy_run.json` | 실제 resolve된 조직/타이밍, CA 지연, 설정, 완료 여부 |
| `commands.csv.ch0` | 초기화부터 WORKEND까지 전체 DRAM 명령 기록 |
| `roi.json` | 원래 gem5 ROI tick 경계 |
| `stats.txt`, `ramulator_stats*.yaml` | 기존 CPU/cache/DRAM 성능 통계 |
| `command.sh`, `terminal.log` | 실제 실행 명령과 로그 |

`--policy all`의 상위 폴더에는 `energy_comparison.csv`도 생성된다.
에너지는 `core_energy_J`, 평균 전력은 `core_average_power_W`다.
`core_energy_J / roi_seconds = core_average_power_W`다. 실행시간이 달라지면 두 지표의 변화 방향도 다를 수 있다.

에너지 구성: ACT, PRE, RD, WR, REFab, REFsb, active/precharged background.
4개의 x8 칩을 포함한 32-bit channel 합계이므로 **다시 4배 하지 않는다**.
REFsb 하나는 bank 하나가 아니라 BG 8개에서 같은 bank ID를 가진 8개 bank에 적용된다.
이 변환과 칩 배율은 별도 테스트로 확인했다.

### 포함하지 않는 범위

- DQ/VDDQ·CA/CK 인터페이스, termination, PHY, PMIC와 DIMM 부품 에너지
- CPU, cache, 시스템 전체 에너지
- 실제 power-down/self-refresh 진입 정책 또는 retention/ECC 오류 모델

따라서 출력은 **DRAM core(VDD+VPP) 에너지 추정**이다. `interface_energy_J`,
`dimm_total_energy_J`, `system_energy_J`는 0이 아닌 `null`로 남긴다.
새 저전력 모드를 자동으로 넣거나 기존 명령 trace를 임의로 재스케줄하지 않는다.
Ramulator DDR5 모델에 현재 power-down 명령이 없으므로, 해당 정책의 성능 평가에는 이후 상태·타이밍 구현이 필요하다.

### 모델 가정과 민감도

`rho`는 active bank 수에 따른 background current의 공유 부분을 정하는 모델 파라미터다.
공개 전류표만으로 실측 rho를 얻을 수 없어서 기본값 **0.0(선형 bank 모델)**을 명시적으로 사용한다.
`iBeta`는 DRAMPower 기본 방식대로 IDD0/IPP0를 사용한다.
이는 실측값이 아니므로 작은 에너지 차이의 결론에는 가정 민감도 확인이 필요하다.

```bash
python ddr5_energy/analyze.py /workspace/results/gpt2_block1_energy/refsb \
  --rho 0.1 \
  --output-dir /workspace/results/gpt2_block1_energy/refsb/energy_rho01
```

부적절한 rho/전류 조합으로 음수 ACT 또는 refresh 에너지가 나오면 자동 보정하거나 0으로 숨기지 않고 실패한다.
기본 profile에서 rho=0.5는 이 검사를 통과하지 않는다. 임의의 rho로 에너지 이득을 만들면 안 된다.
전류값을 변경할 때는 `profiles/micron_16gb_x8_4800_reva.json`을 복사하고 `--profile`로 지정한다.
변경한 profile은 결과 JSON에도 보존된다.

## 6. ROI와 명령 타임스탬프 처리

1. trace recorder는 WORKBEGIN에서 초기화하지 않는다. 처음부터의 ACT/PRE/REF를 재생해 시작 상태를 복원한다.
2. DRAMPower의 누적 에너지를 ROI 시작/끝에서 구한 차이로 ROI 에너지를 계산한다.
3. DRAMPower의 integer CK 시간축에 맞춰 각 경계를 다음 CK edge로 올림한다.
   각 끝점 이동은 0 이상 1 tCK 미만(최대 415 ps)이고 실제 이동값을 JSON에 남긴다.
4. controller clock 1은 gem5 tick 0에 해당한다. checkpoint·CPU 전환·fast-forward 없는 SE timing 실행으로 범위를 제한한다.
5. Ramulator의 2-cycle ACT/RD/WR는 `command_cycles - 1`만큼 이동시켜 실제 내부 동작 시작에 맞춘다.
   구버전 serializer가 multi-cycle 정보를 제공하지 않으면 해당 모델의 단일-cycle 의미를 따른다.
6. 마지막에 강제 PRE나 가짜 END 명령을 넣지 않는다. ROI 끝까지 열린 row의 background를 그대로 계산한다.

동적 명령 에너지는 DRAMPower의 **명령 시작 시점에 부과하는 회계 방식**을 따른다.
ROI 직전에 시작한 refresh의 동적 에너지는 ROI 이전에 부과되고, ROI 중 남아 있는 refresh 상태의
background는 ROI에 포함된다. 경계에 걸친 개별 명령의 실제 아날로그 전력 파형을 잘라 적분한 값은 아니다.
내부 시작 시점이 ROI에 포함되는 명령 수와 기존 issue 시점 command counter는 경계에서 한두 명령 다를 수 있다.

## 7. 기존 결과를 재분석할 수 있나?

이번 runner가 만든 폴더는 시뮬레이션을 다시 하지 않고 분석할 수 있다.
기존 `energy` 폴더는 보호하므로 새 출력 위치를 선택한다.

```bash
python ddr5_energy/analyze.py /workspace/results/gpt2_block1_energy/refsb \
  --output-dir /workspace/results/gpt2_block1_energy/refsb/energy_recheck
```

예전 결과의 command count와 평균 latency만으로는 background energy를 복원할 수 없다.
전체 명령 trace와 시작 상태·타이밍·ROI/clock 정렬 정보가 필요하다.
잘못된 상태로 숫자를 만드는 것을 막기 위해 이 kit는 완료 metadata가 없는 예전 결과를 자동 추정하지 않는다.
현재 tiny/block1을 새 runner로 실행하는 것이 가장 간단하다.

에너지 분석에 실패해도 gem5 결과는 보존된다. 원인을 해결한 뒤 `analyze.py`로 다시 분석하면 된다.
성공한 에너지 결과는 덮어쓰지 않으며, 실패한 분석은 최종 energy 폴더로 게시하지 않는다.

## 8. 검증

```bash
python ddr5_energy/verify.py
# 해당 Ramulator 빌드에 _ramulator_test 모듈이 있을 때 추가 통합 확인:
python ddr5_energy/smoke_ramulator.py --root /workspace \
  --outdir /workspace/results/ddr5_energy_controller_smoke
```

22개 기본 검사: idle closed-form, 시작 전 열린 row, BG7 주소 변환,
REFab/REFsb 에너지 공식과 대상 수, PREsb scope, pending auto-precharge,
칩 4배 배율, 다중-cycle 명령, 반열린 ROI 경계, 진행 중 refresh,
누락된 warmup/지원하지 않는 명령/잘못된 좌표/정렬 오류 거절, rho 검증,
결과 파일 생성과 기존 결과 보호, 경로 공백/dry-run.
추가 회귀 검사는 중복 PREab/PREsb, 중복 PRE의 에너지 중립성, 기존 tRP 유지,
너무 이른 ACT 및 refresh 중 PRE 거절을 확인한다.

추가 C++ controller 통합 검증: REFno/REFab/REFsb x DDR5_4800AN/B 6조건.
실제 CmdTraceRecorder와 WORKBEGIN에 해당하는 stats reset을 사용한다.
검증 로그는 `VALIDATION.md`에 정리했다. 이 패키지를 만든 환경에서 실제 gem5+GPT-2 실행은 하지 않았고,
사용자 dev container의 tiny 실행이 gem5 통합 최종 확인이다.

## 9. DRAMsim3에 DDR5 config만 추가하면 더 쉬웠을까?

공식 DRAMsim3 `29817593b3389f1337235d63cac515024ab8fd6e`를 확인하면
`src/configuration.cc`의 protocol 목록에 DDR5가 없고,
`src/common.h`는 REFRESH/REFRESH_BANK를 정의하지만 DDR5 REFsb의 별도 명령/상태 의미를 제공하지 않는다.
GDDR5는 DDR5와 다른 규격이다.

DDR5 config만 만들면 REFsb를 비롯한 명령 범위, 타이밍, FGR 주기와 전력 회계를 검증한 DDR5 모델이 되지는 않는다.
따라서 **이미 DDR5와 GPT-2가 실행되는 현재 Ramulator에 power backend를 연결하는 편이 작업 범위가 작다.**
DDR5를 지원하는 별도 DRAMsim3 fork가 있다면 판단은 달라질 수 있다.

## 10. 이후 단계

먼저 block1의 에너지 구성을 보고 refresh와 background의 비중을 확인한다.
그다음 실제 rank 유휴 구간을 별도로 계측해 power-down으로 절약할 기회가 있는지 판단한다.
여기서 `rank_precharged_cycles`는 모든 bank가 닫힌 시간일 뿐, request queue와 전송까지 비었다는 뜻은 아니다.
이 수치만으로 power-down 가능 시간을 단정하지 않는다.

## 출처

- DRAMPower: https://github.com/tukl-msd/DRAMPower
- DRAMPower 5 논문: https://doi.org/10.1145/3721848.3721850
- Micron 전류/조직/전압: https://www.mouser.com/datasheet/2/671/16gb_ddr5_sdram_diereva-3193781.pdf
- Micron core 명령/측정 조건: https://www.avnet.com/wcm/connect/dacdfea7-999f-4ee0-b514-6f9e0bf68c6d/ddr5-sdram-core.pdf?MOD=AJPERES
- DRAMsim3: https://github.com/umd-memsys/DRAMsim3

원본 데이터시트 PDF는 포함하지 않는다. 라이선스와 소스 고정 정보는 `THIRD_PARTY.md`, `vendor_manifest.json` 참조.
