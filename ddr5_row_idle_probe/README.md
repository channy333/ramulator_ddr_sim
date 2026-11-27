# Refresh 직전 열린 row의 미사용 시간 관찰

기존 `ddr5_energy` 실험의 full command trace를 재분석한다. **gem5 재실행, Ramulator 재빌드, policy 변경이 필요 없다.** Python 3.10 이상 표준 라이브러리만 사용한다.

## 설치와 실행

압축을 `/workspace`에 풀어 다음 경로에 둔다.

```bash
cd /workspace
unzip ddr5_row_idle_probe.zip -d /workspace
```

기존 첫 block의 세 policy를 한꺼번에 분석:

```bash
bash /workspace/ddr5_row_idle_probe/run_probe.sh \
    --group /workspace/results/gpt2_block1_energy \
    --output-dir /workspace/results/gpt2_block1_row_idle
```

입력은 `gpt2_block1_energy/allbank`, `off`, `refsb` 폴더다. 각 폴더에 아래 파일이 있어야 한다.

- `commands.csv.ch0`: 초기화부터 WORKEND까지의 **전체** 텍스트 command trace
- `energy_run.json`: 완료 표시, resolved timing, command delay 포함
- `roi.json`: `begin_tick`, `end_tick` 포함

`energy/energy.json`이나 DRAMPower 빌드 결과는 필요 없다. 과거 `--record-commands`만 켜서 저장한 결과 중 `energy_run.json`이 없는 결과에는 적용하지 않는다. timing과 trace 원점을 임의로 추측하지 않기 위해서다.

한 policy만 분석하거나 output 위치를 바꾸려면:

```bash
python /workspace/ddr5_row_idle_probe/analyze.py \
    /workspace/results/gpt2_block1_energy/refsb \
    --output-dir /workspace/results/gpt2_refsb_row_idle
```

다른 workload/CPU도 `ddr5_energy`로 저장한 동일 형식이면 결과 폴더만 바꾼다. 입력은 읽기만 하고, output은 **새 경로 또는 빈 폴더**만 허용한다. 다시 실행할 때는 다른 output을 지정한다. 실패하면 부분 결과를 최종 output에 남기지 않는다.

선택한 policy만 분석:

```bash
bash /workspace/ddr5_row_idle_probe/run_probe.sh \
    --group /workspace/results/gpt2_block1_energy --policies allbank refsb \
    --output-dir /workspace/results/gpt2_row_idle_refresh_only
```

## 무엇을 측정하는가

**한 ACT로 연 row가 PRE로 닫힐 때까지**를 한 episode로 본다. 그 안에서 마지막 RD/WR 이후 같은 열린 row에 RD/WR이 더 발행되지 않은 구간을 관찰한다. 동일 row가 refresh 이후 다시 ACT되는 것은 별개 episode이며, 앞으로 다시 쓰지 않는 데이터라는 뜻이 아니다.

현재 Open controller에서 다음 조건으로 refresh와 연관된 종료를 확인한다.

1. 실제 열린 bank를 `PREab` 또는 `PREsb`가 닫았다.
2. 해당 PRE의 `type=-1`이다. 현재 Ramulator의 명시적 command request 표기이며, demand/prefetch 구분이 아니다.
3. 같은 범위의 `REFab` 또는 `REFsb`가 뒤따른다.
4. 그 전에 해당 bank에 ACT가 다시 나오지 않는다.

이는 현재 trace에서 확인할 수 있는 **refresh-associated closure**다. request ID/final command가 trace에 없으므로, 임의로 수정된 controller에서 PRE의 원인을 완벽하게 복원하는 도구는 아니다. 현재 Open/AllBank/DDR5SameBank 실험에 맞춘다.

REFsb 한 명령은 같은 bank ID를 가진 8개 bank group의 **8개 bank**를 대상으로 한다. PREsb로 실제 열린 bank 3개가 닫혔다면 표본은 3개다. 이미 PREpb로 닫힌 bank를 뒤따르는 PREab/PREsb가 다시 덮더라도 refresh 종료 표본으로 잘못 세지 않는다.

### 두 시간 지표

`roi_tail`은 마지막 RD/WR의 내부 시작부터 실제 PRE의 내부 시작까지의 시간이다. ROI에 걸친 부분만 집계한다.

`eligible_tail`은 다음 bank-local 제한까지 기다린 뒤에도 남는 시간이다.

```text
pre_ready = max(
    ACT + nRAS,
    모든 RD/RDA + nRTP,
    모든 WR/WRA + nCWL + nBL + nWR
)
eligible_tail = max(0, PRE - max(pre_ready, ROI_begin))
```

뒤에 RD가 나와도 이전 WR의 긴 복구 시간이 남으면 그것을 보존한다. `full_tail`은 ROI 시작에 자르기 전 값이며, 주 판단에는 `roi_tail`과 `eligible_tail`을 사용한다.

**eligible은 완전한 JEDEC/실행 가능성 검증이 아니다.** command bus, 다른 bank와의 공유 제한, policy 판단 지연을 고려하지 않은 낙관적인 bank-local 기회다. 실제 정책을 넣었을 때 절감되는 시간이나 에너지 측정값이 아니다.

### ROI와 시간축

- 기존 energy adapter와 같이 `internal_cycle = CSV_clock - 1 + command_delays[command]`로 계산한다.
- tick 단위는 1ps, tCK는 metadata에서 읽는다. ACT/RD/WR의 2-cycle 명령 차이를 무시하지 않는다.
- ROI는 `[ceil(begin_tick/tCK), ceil(end_tick/tCK))`다. 각 경계 오차는 1tCK 미만이다.
- warmup을 처음부터 replay하여 ROI 전에 열렸거나 접근된 row도 복원한다.
- ROI 마지막에 열린 row를 강제로 PRE하지 않는다. 별도 `roi_end_open` 표본으로 기록한다.
- PRE가 ROI 안에 있지만 해당 REF가 ROI 끝까지 나오지 않으면 `unmatched_scoped_precharge`로 분리한다.

## 결과에서 볼 부분

그룹 분석이면 먼저 `comparison.csv`와 그룹 `summary.txt`를 본다. 각 policy 폴더에는 다음이 생성된다.

| 파일 | 내용 |
|---|---|
| `summary.txt` | 표본 수, mean/p50/p95/max 시간, 합산 bank-time, timeout 기회 요약 |
| `report.json` | 정확한 정의, 전체/범주별 분포, 명령 수, ROI, 제한 사항 |
| `timeout_screen.csv` | 접근 후 50/100/250/500/1000ns 기다린다고 가정했을 때 남는 구간 |
| `eligible_tail_histogram.csv` | refresh 종료 표본의 eligible 시간별 정확한 개수 |
| `per_bank.csv` | bank별 열린 시간과 refresh 종료 표본 |
| `row_intervals.csv` | 개별 row episode의 ACT, 마지막 RD/WR, PRE, REF, 시간 지표 |

`row_intervals.csv`의 `kind`:

| kind | 의미 |
|---|---|
| `refresh_ab` / `refresh_sb` | 위 조건으로 REF와 대응된 PRE가 닫은 bank |
| `other_precharge` | PREpb 등 다른 PRE가 닫은 bank |
| `auto_precharge` | RDA/WRA의 내부 auto-precharge로 닫힘 |
| `unmatched_scoped_precharge` | scope PRE는 있지만 matching REF를 ROI 안에서 확인하지 못함 |
| `roi_end_open` | ROI 끝까지 열려 있던 row. 오른쪽 관측 중단이며 실제 PRE 아님 |

RD/WR이 아예 없던 ACT episode는 따로 개수를 세고 시간 분포에서 제외한다. `REFno`에서 refresh 표본 수가 0인 것은 정상이다. 평균은 표본이 없으므로 빈칸/N/A이며, 미측정 값을 0ns 평균으로 만들지 않는다. REFno의 `other_precharge`, `roi_end_open`은 관찰한다.

### 합산 bank-time을 실행시간과 혼동하지 않기

8개 bank가 동시에 100ns씩 기회를 가지면 합산값은 800 bank-ns다. 실행시간 800ns가 절감된다는 뜻이 아니다.

- `average_equivalent_banks = 합산 eligible bank-cycles / ROI cycles`
- `bank_capacity_percent = 합산 eligible bank-cycles / (32 × ROI cycles) × 100`
- `percent_of_observed_open_bank_cycles`는 refresh로 닫히는 row의 eligible 구간이 **전체 관측 open-bank 시간**에서 차지하는 비율이다. refresh 동작 자체의 시간을 open-row 시간에 포함하지 않는다.

이 비율은 energy 절감률이 아니다. 현재 에너지 모델의 bank-dependent 전류, shared 전류, 실제 PRE 발행 가능성 등을 추가로 고려해야 한다.

### Timeout screen의 의미

각 refresh 종료 표본에서 `max(last_access + timeout, pre_ready, ROI_begin)` 이후 실제 PRE 전까지 남는 구간을 합한다. threshold는 retention/refresh timing을 바꾸는 값이 아니다.

이것은 **마지막 접근을 사후에 알고 선택한 낙관적 표본 분석**이다. 실제 timeout 정책은 “아직 마지막 접근이 아닌 구간”에서도 잘못 PRE할 수 있으므로, 결과를 실제 정책 성능으로 해석하지 않는다.

threshold를 바꾸거나 상세 CSV 생성을 생략할 수 있다.

```bash
python /workspace/ddr5_row_idle_probe/analyze.py \
    /workspace/results/gpt2_block1_energy/refsb \
    --timeouts-ns 0,25,50,100,250,500,1000,2000 --no-events \
    --output-dir /workspace/results/gpt2_refsb_row_idle_custom
```

## 이 도구로 알 수 없는 것

- queue가 비었는지, 진행 중인 데이터 전송이 끝났는지, rank가 power-down에 들어갈 수 있는지.
- 요청이 CPU demand인지 prefetch인지, prefetch가 유용했는지.
- “마지막 접근”을 실제 controller가 얼마나 정확히 예측할지.
- 실제 early-PRE 정책의 실행시간, ACT 증가, 에너지 절감률.

긴 eligible tail은 후보 정책을 시험할 이유이며, 성과를 증명하는 값은 아니다. 짧은 refresh-tail은 **이 특정한 조기 PRE 방향**의 기회가 작다는 증거이며, 다른 저전력 정책 전체가 불가능하다는 뜻은 아니다. ROI 끝의 censored row와 다른 PRE 표본을 확인하지 않고 모든 기회가 작다고 단정하지 않는다.

## 검증

```bash
python -m unittest discover -s /workspace/ddr5_row_idle_probe/tests -v
```

수작업으로 계산한 trace, warmup/ROI 경계, 쓰기 복구, REFsb 8-bank 범위, redundant PRE, PRE 원인 구분, auto-precharge, output 보존을 검증한다. `validation.json`에 제작 환경에서 수행한 검증을 기록한다. 사용자 GPT-2의 전체 trace는 이 패키지에 포함하지 않는다.

결과를 공유할 때는 그룹 `comparison.csv`와 각 policy의 `summary.txt`, `timeout_screen.csv`, `report.json`을 보내면 된다. 이상한 표본을 확인할 때만 `row_intervals.csv`를 추가하면 된다.
