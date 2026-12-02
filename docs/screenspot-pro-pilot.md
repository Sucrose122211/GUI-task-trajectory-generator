# ScreenSpot-Pro 파이프라인과 6건 샘플 확인

브랜치 `codex/screenspot-pro-adaptation`에서 공식 ScreenSpot-Pro의 원본 지시문과
정답을 기존 trajectory 파이프라인에 연결한다. 현재 범위는 소량 다운로드, 변환,
GPT-6.1 Sol medium 생성 및 화면 대조까지다. 이 문서는 초기 샘플 확인 기록이며, 이후 전체 배포는 [20분할 팀 안내](screenspot-pro-team-run.md)를 따른다.

## 원본과 평가 역할

- 공식 원본: [likaixin/ScreenSpot-Pro](https://huggingface.co/datasets/likaixin/ScreenSpot-Pro).
- 고정 revision: `210e78d3844251110bff86c95835ebd37a6930fa`.
- 원본 확인: `2026-12-02T19:31:16+09:00`.
- 공식 annotation의 bbox는 원본 픽셀 `xyxy`다. ScreenSpot-v2의 `xywh`와 구분한다.
- `img_filename`, `instruction`, `instruction_cn`, `id`, `application`, `platform`,
  `img_size`, `ui_type`, `group` 등 원본 필드를 selected.jsonl과 원본 JSON에 보존한다.
- 원본 화면을 resize/crop하거나 정답 박스를 그려서 교사에게 제공하지 않는다.
- role은 `test`다. 이 데이터셋을 `train`이나 `pilot_dev`로 변환하면 거절한다.
  기존 학습 데이터와 통합하지 않고 평가용으로 보존한다.
- 이번 교사는 정답을 조건으로 설명을 쓰므로 생성 통과율은 독립적인 grounding 평가 점수가 아니다.

## 준비와 변환

```bash
docker build -t gui-trajectory:0.1 .
./pipeline fetch-screenspot-pro --output data/screenspot-pro-pilot-source --count 6 --seed 42
./pipeline prepare --adapter mapped \
  --annotations data/screenspot-pro-pilot-source/selected.jsonl \
  --image-root data/screenspot-pro-pilot-source/images \
  --dataset likaixin/ScreenSpot-Pro \
  --source-info data/screenspot-pro-pilot-source/source.json \
  --mapping data/screenspot-pro-pilot-source/mapping.json \
  --role test --output data/screenspot-pro-pilot6.jsonl
./team --config jobs/screenspot-pro-pilot.json init --provider codex \
  --manifest data/screenspot-pro-pilot6.jsonl --model gpt-6.1-sol --reasoning-effort medium \
  --output runs/screenspot-pro-pilot6-gpt61-sol-medium
./team --config jobs/screenspot-pro-pilot.json plan
```

local backend 사용자는 기존 `./team setup --backend local` 설정을 유지할 수 있다.
개발 검사에는 컨테이너를 사용한다. 시스템 패키지나 GPU 학습 의존성을 설치하지 않는다.

fetch는 주석 JSON을 모두 읽고 플랫폼과 ui_type을 순회하며 서로 다른 화면을 선택한다.
기본 6건은 Linux/macOS/Windows의 icon/text 조합별 한 건이다. 앱 다양성도 우선한다.
전체 이미지 대신 선택한 6개 화면만 받는다. 이 표본은 전체 분포의 무작위 대표 표본이 아니다.

주석은 Hub Git blob checksum, 이미지는 LFS SHA256 또는 Git blob checksum을 확인한다.
source.json에 원본 revision, 전체 주석 건수와 분포, 표본 설정 및 다운로드 hash를 기록한다.
이미 완성한 source 폴더는 덮어쓰지 않는다. 다른 표본은 새로운 폴더에 받는다.

prepare는 실제 이미지 크기와 img_size를 대조하고 좌표 범위 및 box 면적을 검사한다.
오류는 prepare 보고서에 남기며 자동 보정하지 않는다. 정규화한 box와 중심점,
원본 픽셀 box를 공통 manifest에 함께 보존한다.

## 실제 생성과 검수

```bash
./pipeline doctor --provider codex
./pipeline generate --manifest data/screenspot-pro-pilot6.jsonl --provider codex \
  --model gpt-6.1-sol --reasoning-effort medium \
  --output runs/screenspot-pro-pilot6-gpt61-sol-medium --timeout 120 --retries 0 --limit 1
./pipeline generate --manifest data/screenspot-pro-pilot6.jsonl --provider codex \
  --model gpt-6.1-sol --reasoning-effort medium \
  --output runs/screenspot-pro-pilot6-gpt61-sol-medium --timeout 120 --retries 0 --limit 5
./pipeline review --run runs/screenspot-pro-pilot6-gpt61-sol-medium \
  --output runs/screenspot-pro-pilot6-gpt61-sol-medium/review
./pipeline bundle-run --run runs/screenspot-pro-pilot6-gpt61-sol-medium \
  --output dist/screenspot-pro-pilot6-gpt61-sol-medium-results.zip
```

첫 한 건을 확인한 뒤 같은 설정으로 나머지 5건을 순차 처리한다. CLI 기존 구독 인증을 사용하며
API fallback은 없다. 모델과 추론 설정, 원문과 원본 이미지, 정답과 교사 클릭을 분리 보존한다.
고해상도 화면에서 작은 아이콘, 전문 소프트웨어 용어와 주변 위치 설명의 일치를 확인한다.
검수 HTML의 빨간 박스는 확인용 overlay이며 원본 이미지와 교사 입력에는 포함되지 않는다.
에이전트 대조 메모와 사람 검수 채택을 구분하며 scores.csv를 자동 채우지 않는다.

이 초기 샘플 단계에서는 ScreenSpot-Pro 시트 등록이나 대량 생성을 수행하지 않았다.
현재 전체 배포 절차는 별도 팀 안내를 따른다.
GroundCUA의 이미 등록된 20개 작업과 상태는 유지한다. 기존 GroundCUA 기본 join 대신
이 문서의 명시적인 ScreenSpot-Pro config를 사용한다.

## 개발 검사

```bash
make check
```

가짜 HTTP로 공식 다운로드부터 변환을 검증하고 xyxy 해석, 원문/정답 보존,
플랫폼과 타입별 표본, checksum 실패, 이미지 크기 불일치와 평가 역할 제한을 확인한다.
실제 GPT 호출은 이 사용자 요청의 샘플 품질 확인에만 사용하며 회귀 테스트에서는 사용하지 않는다.

## 이번 실제 확인 결과

- 공식 원본 주석 26개 파일, 총 1,581건을 확인했다. 원본 platform 분포는 Windows 927,
  macOS 604, Linux 50이며 ui_type은 text 977, icon 604다.
- 선택한 원본 화면 6개 모두 prepare valid이며, GPT-6.1 Sol medium 생성도 completed/ok/valid
  각각 6건, 실패 0건이다. 소요 시간은 7.522-9.299초/건이다.
- Linux의 Firefox 다운로드 진행과 Dark Style, MATLAB Save, VMware Apply,
  Photoshop Direct Selection, Windows Accessibility 설명을 원본 화면과 대조했다.
  6건 모두 대상과 주변 위치 설명이 화면에 부합하는 것으로 관찰했다. 사람 채택 점수는 비워 두었다.
- MATLAB 원본 레코드는 platform=macos 및 matlab_mac 경로지만 실제 화면은 Windows UI다.
  원본은 그대로 보존하고 결과 보고서에 메타데이터 주의 사항으로 기록했다.
  따라서 표본의 플랫폼 균형은 원본 라벨 기준이며 실제 화면 OS의 균형과 구분한다.
- 결과 경로: runs/screenspot-pro-pilot6-gpt61-sol-medium의 REPORT.md,
  sample-report.json, review/review.html과 jobs/*/result.json.
- 원본 이미지 포함 ZIP: dist/screenspot-pro-pilot6-gpt61-sol-medium-results.zip.
  실제 원본 데이터, 결과와 ZIP은 Git 제외다.
