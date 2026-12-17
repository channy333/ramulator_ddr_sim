# 접근 이력을 사용하는 DDR5 REFsb 실험

## 설치

기존 `kv_refresh_probe`가 적용된 Ramulator 2.1 dev container용이다. 이 묶음을 풀면 `/workspace/refsb_limit` 폴더가 생기도록 한다. GPT-2의 KV decode 바이너리와 DDR5 energy kit를 사용한다.

```bash
cd /workspace
bash refsb_limit/install.sh /workspace
JOBS=4 bash /workspace/build.sh
```

설치 스크립트는 패치가 맞는지 검사한 후 적용한다. 실패하면 기존 파일은 보존된다. 빌드 과정에서 Python의 `DDR5SameBank` wrapper를 다시 생성한다. 테스트한 C++에서는 기본 설정으로 기존 RR이 유지된다.

## 실행

```bash
cd /workspace
bash refsb_limit/run_compare.sh tiny /workspace/results/refsb_limit_tiny
bash refsb_limit/run_compare.sh full /workspace/results/refsb_limit_t16 rr queue hybrid
```

Tiny는 4개 정책의 연결과 파일 출력을 점검한다. Full은 기존 `results/gpt2_length_inputs/tokens_16.txt`로 16토큰을 prefill하고, 1-token decode를 측정한다. `history`도 따로 비교하려면 마지막 인자에 추가한다. 결과 폴더에는 실험 이름과 정책별 하위 폴더가 생긴다. 프리필부터 DRAM 명령을 기록하므로 full은 정책마다 수 GB의 디스크 공간을 사용할 수 있다.

| 정책 | BA 점수 |
|---|---|
| rr | 고정 BA 0 → 1 → 2 → 3 |
| queue | 현재 DRAM 읽기·쓰기·active 버퍼에 있는 요청 수 |
| history | 이전 예약 시점 이후 DRAM에 실제로 접수된 읽기·쓰기 요청 수 |
| hybrid | queue와 history의 합 |

모든 적응형 정책에서 낮은 점수의 BA를 먼저 고려하고, 동점이면 마지막 refresh가 오래된 BA를 우선한다. 한 순회에서 BA0~3을 각각 한 번 처리한다. 이번 후보를 선택한 뒤 남은 BA를 마감 순서로 배치할 수 있는지도 확인한다. 기본 최대 간격은 예약 슬롯 5개이며 슬롯은 평균 487.5 ns다. 실제 시간은 PREsb 등으로 인한 발행 지연까지 포함해 따로 확인한다. 한 슬롯 내에 기존 maintenance 명령이 처리되지 않으면 적응형 실험을 중단한다. 이는 1 rank와 4 BA의 비교를 위한 실험 조건이다.

## 해석

- `stats.txt`의 `simTicks`와 L1D demand miss latency로 CPU 측 결과를 확인한다. `ramulator_stats.yaml`의 row hit 수와 read latency도 함께 비교한다.
- `refresh_validation.json`에 실제 REFsb 명령의 순회 커버리지, BA별 횟수, 최대 발행 간격, 최대 지연이 담긴다. 측정 구간이 다르면 REFsb 개수가 약간 달라질 수 있다. 전체 실행의 검증은 startup부터 수행한다.
- `energy/energy.json`과 `energy/energy.txt`는 첫 decode ROI의 DRAM core energy를 기록한다. 같은 DRAMPower 전류 프로파일과 `rho=0`을 사용한다.
- 우선 Hybrid와 Queue를 비교해 최근 접근 정보를 추가할 가치가 있는지 본다. RR과 비교해서 개선이 있어도 Queue와 차이가 거의 없으면 접근 이력의 추가 효과는 작다.
- 시간과 에너지 개선을 재현하면 다른 입력 및 길이에도 적용한다. 기존 트레이스에서 중첩 감소만 확인한 상태에서는 실제 실행시간과 에너지 개선율이 미측정이다.

## 기존 T16 트레이스 분석 재현

```bash
python refsb_limit/screen.py /path/to/refsb_windows.csv --output refsb_screen.csv
```

예약 슬롯이 이어지는 완전한 순회만 사용한다. 이 분석의 History는 CSV에 남은 직전 REFsb 구간의 요청 수를 사용한다. 실제 컨트롤러의 History는 명령 사이 전체 기간에 접수한 요청 수를 사용한다. Oracle 행은 현재 트레이스의 시각과 요청이 고정되어 있다고 가정하고, 최대 간격을 지키면서 전체 순회의 순서를 최적화한 결과다. 두 지표는 각각 최적화한다. 요청과 refresh 구간의 중첩 쌍은 같은 구간에 5개 요청이 겹치면 5건이다.

## 검증 범위

Ramulator C++ 빌드와 합성 트래픽 3종의 4개 정책을 테스트했다. 실제 REFsb 순회와 최대 간격을 검증하고 같은 DRAMPower로 명령을 재생했다. 이 환경에는 gem5 실행 파일과 GPT-2 Small 체크포인트가 없어 full 비교 수치는 dev container에서 실행한 후 확인할 수 있다.
