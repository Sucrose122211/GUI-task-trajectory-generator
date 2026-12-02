# GroundCUA, GitHub 브랜치에서 20개 작업 공동 생성

이번 작업은 GitHub의 `codex/groundcua-adaptation` 브랜치를 받아 이전과 동일하게
`join → acquire → run → submit`으로 진행한다. 입력 ZIP을 따로 나눠주지 않는다.
공유 시트가 미배정 작업을 하나씩 할당하고, 팀원은 맡은 이미지 약 1GiB만 받는다.

## 확정 설정

| 항목 | 값 |
| --- | --- |
| 원본 | ServiceNow/GroundCUA |
| revision | `5d6845b0116029d46ec762e734701c5b8ce207c3` |
| 범위 | bbox 기반 6개 유형과 Functional extra, Spatial의 총 8개 유형 |
| 원본 레코드 | 698,626건, Remaining 제외 |
| 분할 | seed 42, 20개, 번호 0000-0019 |
| 분할별 원본 수 | 0000-0005 각 34,932건, 나머지 각 34,931건 |
| 캠페인 이름 | `groundcua-team20-v1` |
| 교사 | Codex, `gpt-6.1-sol`, `medium`, 순차 생성 |
| 작업 목록 | `configs/groundcua-team20-campaign.json` (Git 포함) |
| 준비 계획 | `data/groundcua-team20-v1/plan.json` (각자 재생성, Git 제외) |
| 역할 | `pilot_dev` 유지, 최종 학습 편입은 별도 통합 단계 |

원문과 원본 정답 bbox/point를 보존한다. 점형에 없는 박스를 만들지 않는다.
같은 screenshot ID와 동일 원본 이미지 SHA256 그룹은 한 분할에 배치한다.
전체 이미지를 디코딩한 픽셀 중복 검사나 train/validation/test 분할은 수행하지 않는다.
원본 수는 이미지 기반 prepare 검증 전 건수다. 잘못된 주석은 원문과 사유를 보존하고 격리한다.

## 1. 담당자와 팀원 공통 준비

```bash
git clone --branch codex/groundcua-adaptation https://github.com/Sucrose122211/GUI-task-trajectory-generator.git
cd GUI-task-trajectory-generator
./team setup --backend local
./pipeline groundcua-setup
```

기존 clone은 진행 중인 생성을 중단한 뒤 해당 브랜치로 전환하고 `git pull --ff-only`한다.
Docker를 사용하는 사람은 `./team setup --backend docker`로 준비한다.
local 모드는 프로젝트 `.venv`만 사용하며 시스템 패키지를 설치하지 않는다.

`groundcua-setup`은 공식 지시문 아카이브 약 202MB와 이미지 목록을 받은 뒤
같은 20분할 계획을 재생성한다. 이미지 본문은 받지 않는다. 전체 준비 파일은 약 1GiB다.
준비 결과는 브랜치의 고정 작업 목록과 비교하며 다른 revision, 분할 또는 교사 설정이면 중단한다.
이미 준비한 계획은 검증 후 재사용하므로 같은 명령을 다시 실행해도 된다.

코드만 Git으로 공유한다. 원본 데이터, 이미지, 생성 결과, CLI 인증과 `.team/`은 Git에 넣지 않는다.
루트 `.env`의 공용 배정 연결만 기존 저장소 한정 공유 결정을 유지하며 팀원은 이를 수정하지 않는다.

## 2. 담당자만, 작업 목록 등록

기존 Apps Script 배포를 그대로 사용한다. 새 스크립트 배포는 필요하지 않다.

```bash
./team register --campaign configs/groundcua-team20-campaign.json
```

이번 캠페인에 Codex 작업 20개를 등록한다. 같은 catalog의 재등록은 중복 행을 만들지 않는다.
기존 ScreenSpot 캠페인과 작업은 유지한다. 이 문서를 작성하며 실제 생성은 실행하지 않는다.

공통 캠페인 fingerprint:
`71ad084656f836a07cb26e47f5f9734118fe0b7f70bba525cf1d4737fe062769`.

담당자는 저장소 URL, 브랜치와 공통 커밋, 이 가이드, 서로 다른 팀원 ID와 결과 ZIP 전달 위치만 안내한다.
분할 번호와 사람별 작업 수를 미리 정하지 않는다. 먼저 끝낸 사람이 다음 미배정 작업을 가져간다.

## 3. 팀원, 참여하고 작업 가져오기

이전 ScreenSpot의 설정과 혼동하지 않도록 이번 작업은 별도 config를 사용한다.
아래 member-a만 본인의 팀원 ID로 바꾸고, 이후 모든 명령에도 같은 config를 붙인다.

```bash
./team --config jobs/groundcua.json join --worker member-a --provider codex
./team --config jobs/groundcua.json acquire
./team --config jobs/groundcua.json doctor
./team --config jobs/groundcua.json plan
```

이 브랜치에서 join의 기본 캠페인은 GroundCUA다. 경로나 모델 값을 팀원이 직접 설정하지 않는다.
Codex는 각자의 기존 구독으로 로그인해 둔다. API 키나 개인 인증 파일을 공유하지 않는다.

`acquire`가 시트에서 작업을 선점한 뒤 해당 분할의 이미지 2,534-2,551개,
약 0.95-1.03GiB를 내려받아 hash를 검증하고 입력을 변환한다. 전체 이미지 19.72GiB를 받지 않는다.
다운로드가 끊기면 같은 acquire를 실행한다. 같은 선점을 복구하고 검증된 파일을 재사용한다.
준비 중인 배정은 `ready=false`로 보존해 중복 선점과 조기 생성을 막는다.
아직 생성하지 않은 준비 실패 작업은 `return`으로 반납할 수도 있다.

prepare에서 이미지 범위 밖 좌표 등의 원본 오류는 `manifest.prepare.json`에 사유를 기록한다.
정상 입력과 제외 수가 원본 수와 일치하는지 확인한다. 좌표를 자동 보정하거나 원본을 삭제하지 않는다.
`plan`은 `gpt-6.1-sol`, `reasoning_effort=medium` 설정과 입력을 확인하며 모델을 호출하지 않는다.

## 4. 생성, 제출, 다음 작업

```bash
./team --config jobs/groundcua.json run --limit 1
./team --config jobs/groundcua.json status
./team --config jobs/groundcua.json run
./team --config jobs/groundcua.json status
./team --config jobs/groundcua.json submit
./team --config jobs/groundcua.json acquire
```

run부터 실제 구독을 사용한다. 중단과 한도 도달 후에는 같은 명령으로 재개한다.
완료한 입력은 다시 생성하지 않는다. 모델, effort, 입력과 CLI 버전을 중간에 바꾸지 않는다.
첫 파일럿의 7-10초/건을 단순 적용하면 한 분할은 약 68-97시간의 순차 호출량이다.
실제 한도, 대기와 재시도는 별도이며 `run --limit N`으로 실행량을 나눌 수 있다.

진행은 시작, 약 30초 간격, 종료와 submit 시 자동 동기화한다. 팀원이 시트나 점수 CSV를 편집하지 않는다.
새 배정은 온라인에서만 받으며, 일시적인 통신 실패 시 기존 결과와 보류된 동기화를 보존한다.
`sync`로 다시 동기화할 수 있다. 전체 입력 처리가 끝나고 submit해야 다음 작업을 가져갈 수 있다.

원본 주석 오류로 제외된 행은 실제 GPT 호출 수에 포함하지 않는다.
기존 시트 프로토콜과 호환하기 위해 완료 수는 생성 완료와 원본 제외를 합친 처리 완료 수로 기록한다.
로컬 진행 응답의 `generated`, `source_excluded`와 제출 ZIP의 준비 보고서로 둘을 구분한다.
자동 검증 통과 수 `valid`에는 정상 교사 응답만 포함한다. 이 상태를 사람 검수 채택으로 바꾸지 않는다.

submit은 원본 이미지, 정상 입력, 교사 응답을 포함한 로컬 ZIP을 만들고 시트에 파일명과 hash를 기록한다.
`preparation/`에는 원본 annotations.jsonl, manifest.prepare.json, batch-source.json도 포함한다.
출력된 ZIP을 담당자가 정한 위치에 전달한다. 업로드는 자동이 아니다.
부분 생성 ZIP을 제출해도 작업 완료로 처리하거나 다음 작업으로 넘기지 않는다.

대량 `team review`는 각 응답마다 이미지를 내장하는 단일 HTML이라 매우 커질 수 있다.
이번 생성/제출의 필수 단계로 실행하지 않으며, 샘플 검수와 결과 통합은 별도로 진행한다.

## 5. 준비 및 개발 검증

이번 변경은 기존 공유 시트 프로토콜을 유지하는 partition_version 3 catalog를 추가한다.
공통 계획 fingerprint는
`e93daacdebd86749317a031b76909e20c05bfd33749efa108990e2e71d8e53ba`다.

전체 원본 698,626건을 20개 입력과 다시 대조해 누락, 중복, 원문 변경과 동일 화면 분리가 없음을 확인했다.
개발 검사는 `make build`, `make check`를 사용한다. 가짜 CLI와 가짜 배정 서비스로
clone에 해당하는 깨끗한 폴더에서 기본 GroundCUA join, 예약 후 준비 실패와 재개,
배정한 화면만 준비, 고정 모델/effort, 부분 제출, 전체 제출과 다음 배정을 검증한다.
기존 ScreenSpot catalog와 공유 배정 테스트도 유지한다.
