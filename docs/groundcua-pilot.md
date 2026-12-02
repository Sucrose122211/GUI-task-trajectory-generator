# GroundCUA 소량 trajectory 품질 확인

이 브랜치는 ScreenSpot-v2 실험에서 분리한 GroundCUA 입력과 교사 생성 확인용이다.
브랜치는 `codex/groundcua-adaptation`이며 기존 학생 학습과 결과 파일은 유지한다.

## 원본과 표본 범위

- 공식 데이터: [ServiceNow/GroundCUA](https://huggingface.co/datasets/ServiceNow/GroundCUA).
- 고정 revision: `5d6845b0116029d46ec762e734701c5b8ce207c3`.
- 확인 기준: `2026-12-02T14:47:08+09:00`.
- 공식 데이터 카드는 MIT 라이선스와 원본 픽셀 xyxy bbox를 명시한다.
- 약 202MB의 `instruction_tuning.tar.gz`와 선택한 화면의 PNG, 원본 주석 JSON만 받는다.
  전체 이미지나 학생 모델은 다운로드하지 않는다.
- 초기 파일럿은 seed 42, 6건. bbox가 있는 direct_text, direct_icon, functional,
  direct_general_templates, direct_miscellaneous, direct_description의 여섯 유형에서
  reservoir sampling하고 서로 다른 화면과 앱을 우선한다.
- 이 표본은 전체 GroundCUA의 무작위 대표 표본이 아니라 유형별 초기 점검 표본이다.
  초기 6건에서는 point-only인 functional extra와 spatial 및 remaining을 제외했다.
  현재 명령은 functional extra와 spatial까지 8개 유형을 지원하며 기본 표본 수는 8건이다.
  instruction을 별도 전개해야 하는 remaining은 아직 제외한다.
- 원문 instruction과 bbox를 변경하지 않는다. 각 원본 레코드 전체와 지시문 파일명,
  레코드 인덱스, 앱, 원본 화면 및 주석을 보존한다. label에서 지시문을 새로 만들지 않는다.

## 1. 준비와 변환

프로젝트 Docker 환경을 사용한다. 호스트에 Python 패키지를 설치하지 않는다.

```bash
docker build -t gui-trajectory:0.1 .
./pipeline fetch-groundcua --output data/groundcua-pilot-source --count 6 --seed 42 \
  --categories direct_text direct_icon functional direct_general_templates \
  direct_miscellaneous direct_description
./pipeline prepare --adapter mapped \
  --annotations data/groundcua-pilot-source/annotations.jsonl \
  --image-root data/groundcua-pilot-source/images \
  --dataset ServiceNow/GroundCUA \
  --source-info data/groundcua-pilot-source/source.json \
  --mapping data/groundcua-pilot-source/mapping.json \
  --role pilot_dev --output data/groundcua-pilot6.jsonl
```

`source.json`에는 revision, 표본 seed, 지시문 유형별 후보 수와 다운로드 hash를 남긴다.
아카이브는 Hub의 LFS SHA256과 대조하고, prepare에서 이미지 hash와 크기,
bbox 범위와 양의 면적을 확인한다. 이미 완성된 source 폴더는 덮어쓰지 않는다.
다른 seed나 표본 수는 새 경로에 만든다. 실패한 다운로드는 `.part`를 지우고
완전히 검증한 기존 아카이브만 재사용한다.

매핑은 `image_path`, `instruction`, 픽셀 `bbox`의 xyxy 형식이다.
공통 manifest에는 정규화한 xyxy bbox와 중심점, 원본 픽셀 bbox를 함께 유지한다.
원본 지시문 파일과 인덱스는 `source.record_id`에 기록한다. role은 `pilot_dev`다.

### Functional extra와 Spatial 연결

`fetch-groundcua`는 기본적으로 bbox 기반 6개와 functional_extra, spatial을 선택한다.
`--count 8`은 유형별 초기 점검을 위한 표본이며 전체 데이터 준비 명령은 아니다.
두 추가 유형만 확인하려면 다음 명령을 사용한다.

```bash
./pipeline fetch-groundcua --output data/groundcua-point-pilot-source \
  --count 2 --seed 42 --categories functional_extra spatial
./pipeline prepare --adapter mapped \
  --annotations data/groundcua-point-pilot-source/annotations.jsonl \
  --image-root data/groundcua-point-pilot-source/images \
  --dataset ServiceNow/GroundCUA \
  --source-info data/groundcua-point-pilot-source/source.json \
  --mapping data/groundcua-point-pilot-source/mapping.json \
  --role pilot_dev --output data/groundcua-point-pilot2.jsonl
```

원본 `functional_instructions_extra.json`과 `spatial_data.json`의 `cordinate`를
픽셀 점 좌표로 읽는다. 원본 필드명과 값은 annotations.jsonl에 그대로 유지하고
공통 manifest의 `answer.original.point`와 `answer.original.units=pixels`에 보존한다.
이미지의 실제 폭과 높이로 나눈 점은 `answer.point`에 저장하며
`answer_origin=source_point`, `bbox=null`로 기록한다. 원본에 없는 박스를 만들지 않는다.
같은 mapping.json으로 bbox형과 점형 레코드를 함께 변환할 수 있다.
유형 선택과 파일별 후보 수, revision, 이미지 및 원본 주석 hash는 source.json에 기록한다.

원본 첫 예시 두 건을 dense 주석과 대조했을 때 extra의 점은 Demo workspace 박스 안,
spatial의 점은 Cancel 오른쪽 Delete 박스 안에 위치했다. 원본 이미지 범위를 벗어나거나
유효하지 않은 좌표는 prepare에서 invalid로 남기며 자동 보정하지 않는다.
점 정답에 대한 교사 클릭 검증은 기존 정규화 거리 허용치 0.002를 사용한다.
검수 화면에서도 점으로 표시하며 사람 검수 완료로 자동 승격하지 않는다.

이 연결은 8개 유형 총 698,626개 원본 레코드를 대상으로 확장 가능한 변환 규칙이다.
현재 fetch는 최대 100개의 서로 다른 화면을 받는 소량 샘플용이며, 전체 20분할
배포와 대량 다운로드가 완료됐다는 의미는 아니다. Remaining의 449,846개 레코드는
후보 지시문 전개 규칙을 별도로 확정해야 한다.

## 2. 샘플 생성

```bash
./pipeline doctor --provider codex
./pipeline generate --manifest data/groundcua-pilot6.jsonl --provider codex \
  --output runs/groundcua-pilot6-codex-20261202 --limit 6 --retries 0 --dry-run
./pipeline generate --manifest data/groundcua-pilot6.jsonl --provider codex \
  --output runs/groundcua-pilot6-codex-20261202 --limit 6 --retries 0
```

실제 generate만 기존 ChatGPT 구독 CLI를 순차 호출한다. 모델은 CLI 기본값을 사용한다.
이 파일럿은 6개 입력의 영어 trajectory 생성까지만 실행하며 학생 SFT나 GPU 추론은 하지 않는다.
기존 공통 교사 프롬프트를 유지해 데이터 원본을 바꿨을 때의 품질을 확인한다.
다른 교사나 프롬프트를 비교하려면 별도 run 폴더를 사용한다.

### GPT-6.2 Sol, medium으로 동일 표본 재생성

2026-12-02 사용자 지정으로 같은 manifest의 6개 입력을 다음 설정으로 재생성한다.
새로 표본을 뽑지 않으며 기존 cli_default 결과와 분리한다.

```bash
./pipeline generate --manifest data/groundcua-pilot6.jsonl --provider codex \
  --model gpt-6.2-sol --reasoning-effort medium \
  --output runs/groundcua-pilot6-gpt62-sol-medium-20261202 --limit 6 --retries 0
./pipeline review --run runs/groundcua-pilot6-gpt62-sol-medium-20261202 \
  --output runs/groundcua-pilot6-gpt62-sol-medium-20261202/review
```

모델과 depth는 CLI에 명시적으로 전달하고 결과 config에도 보존한다.
`reasoning_effort`가 달라지면 같은 run 폴더를 재사용하지 않는다.

이번 재실행에서는 현재 ChatGPT 인증 계정이 `gpt-6.2-sol` 요청을 HTTP 400,
`model_not_found` / `model_not_in_accessible_catalog`로 거부하여 새 응답은 생성되지 않았다.
상세 원인은 해당 run의 `diagnostic.json`과 `REPORT.md`에 기록한다.
모델 카탈로그에 이름이 표시되는 것과 현재 계정 서버의 사용 권한은 구분한다.
모델 접근 거부는 setup 오류로 처리해 나머지 입력 호출을 중단한다.

### GPT-6.1 Sol, medium 진단 재시도 결과

앞선 6.1 호출은 첫 입력에서 300초 제한을 초과했다. 진단 기록을 보완한 재시도에서는
같은 입력과 모델, medium 설정으로 6개 모두 7.14-9.83초에 정상 완료했다.
결과는 `runs/groundcua-gpt61-sol-medium-diagnostic-20261202`에 보존한다.
첫 1건의 성공을 확인한 뒤 `--limit 5`로 남은 입력을 처리했으며 모두 자동 검증을 통과했다.
후속 5건의 진단 요약에는 HTTP 오류나 연결 재시도 표식이 없었다.
과거 타임아웃은 재현되지 않았으며 당시 중간 로그가 없어 정확한 원인은 확인하지 못했다.
`REPORT.md`, `diagnostic-report.json`, `review/review.html`에서 진단과 응답을 확인한다.

## 3. 품질 확인

```bash
./pipeline summary --run runs/groundcua-pilot6-codex-20261202
./pipeline review --run runs/groundcua-pilot6-codex-20261202 \
  --output runs/groundcua-pilot6-codex-20261202/review
./pipeline bundle-run --run runs/groundcua-pilot6-codex-20261202 \
  --output dist/groundcua-pilot6-codex-20261202-results.zip
```

`review/review.html`에서 원본 화면과 빨간 정답 box, 원문 instruction,
교사의 설명과 마지막 클릭을 대조한다. 사람이 작성할 `scores.csv`는 비워 둔다.
에이전트의 화면 대조 메모는 사람 채택과 구분한다.

특히 다음을 확인한다.

1. 화면의 label, icon, 주변 관계가 설명과 일치하는가.
2. 기능형 지시문이 실제로 한 요소를 식별하는가.
3. 원본 지시문의 긴 설명을 그대로 반복하거나 bbox 자체로 설명을 대신하지 않는가.
4. 클릭을 실행하지 않고 현재 화면의 관찰만 서술하는가.
5. 모호한 대상은 needs_review로 남기는가.

정답을 교사에게 제공하므로 bbox 안 클릭 비율을 독립적인 grounding 정확도로 해석하지 않는다.
이 단계의 표본을 자동으로 사람 검수 완료나 최종 학습 승인 상태로 바꾸지 않는다.
실제 데이터, 생성 결과와 검수 자료는 Git에서 제외한다.
