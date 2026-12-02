# ScreenSpot-Pro 20분할 팀 실행 안내

`codex/screenspot-pro-adaptation` 브랜치를 받아 기존처럼
`join → acquire → run → submit`으로 작업한다. 입력 ZIP을 개별 배정하지 않는다.
담당자가 공유 시트에 20개 작업을 등록하고, 팀원은 하나씩 가져가 완료 후 다음 작업을 받는다.

## 실행 설정

| 항목 | 값 |
| --- | --- |
| 원본 | likaixin/ScreenSpot-Pro |
| 고정 revision | `210e78d3844251110bff86c95835ebd37a6930fa` |
| 원본 주석 | 26개 JSON, 1,581건 |
| 검증 결과 | valid 1,580건, invalid 1건 |
| 작업별 유효 입력 | 20개 모두 79건 |
| 이미지 | 참조 화면 1,581개, 약 3.13GiB |
| 변환 | 픽셀 xyxy, 원본 img_size와 실제 크기 대조 |
| 역할 | `test`, 평가용 유지 |
| 작업 분할 | seed 42, 20개, 동일 화면과 픽셀 중복 그룹 보존 |
| 캠페인 | `screenspot-pro-team20-v1` |
| 교사 | Codex, `gpt-6.1-sol`, `medium`, 순차 생성 |
| 기본 manifest | `data/screenspot-pro/manifest.jsonl` |
| 기본 catalog | `data/screenspot-pro/campaign-team20.json` |
| 브랜치 고정 설정 | `configs/screenspot-pro-team20.json` |

이미지와 생성 결과, 개인 인증은 Git에 넣지 않는다. 모든 팀원이 동일한 원본을 준비하고
공통 catalog를 재현한다. 이 데이터는 평가용이며 학습용 데이터셋으로 합치지 않는다.
교사는 정답을 조건으로 설명을 생성하므로 교사 클릭 통과율은 독립적인 grounding 정확도가 아니다.

## 1. 담당자와 팀원 공통 준비

```bash
git clone --branch codex/screenspot-pro-adaptation https://github.com/Sucrose122211/GUI-task-trajectory-generator.git
cd GUI-task-trajectory-generator
./team setup --backend local
./pipeline screenspot-pro-setup
```

기존 clone은 생성 중인 작업을 중단한 뒤 해당 브랜치로 전환하고 `git pull --ff-only`한다.
Docker를 사용하려면 첫 준비를 `./team setup --backend docker`로 바꾼다.
local은 프로젝트 `.venv`에만 고정 의존성을 설치하며 시스템 패키지를 설치하지 않는다.
Codex CLI는 각자의 구독으로 로그인해 둔다. 인증 파일이나 토큰을 공유하지 않는다.

`screenspot-pro-setup`은 원본 주석과 이미지 약 3.13GiB를 받고 다운로드 hash를 검증한다.
이미지는 네 개 연결로 다운로드하지만 GPT 생성은 순차 실행한다. 내려받다 중단되면 같은
명령으로 재개하며 검증한 파일은 재사용한다. 준비 파일과 제출 ZIP을 포함해 6GiB 이상의
여유 공간을 권장한다. 기존 샘플 폴더와 결과는 덮어쓰지 않는다.

원본 bbox, 원문 지시문과 출처를 보존하고 정규화한 box 및 중심점을 함께 저장한다.
잘못된 좌표나 이미지 크기 불일치는 `manifest.prepare.json`에 기록하며 수정하거나 지우지 않는다.
원본의 모든 행을 처리한 뒤 유효한 행만 20개 작업으로 나눈다. `valid`, `invalid`를 구분해서 확인한다.

프로그램은 생성한 catalog를 브랜치 고정 fingerprint와 대조한다. 다른 데이터, 분할, 프롬프트나
모델 설정이면 중단한다. 이미 준비한 원본과 catalog는 검증 후 재사용하므로 같은 setup을 다시
실행할 수 있다. fingerprint와 검증 건수는 고정 설정 파일 및 명령 출력에 기록한다.

## 2. 담당자만, 공유 시트 등록

```bash
./team register --campaign data/screenspot-pro/campaign-team20.json
```

기존 저장소 공용 `.env`를 내부에서 읽는다. 주소와 키를 팀원에게 따로 입력시키지 않는다.
기존 Apps Script 배포를 그대로 사용하며 재배포하지 않는다. 같은 catalog의 재등록은 중복 작업을
만들지 않는다. ScreenSpot-v2 및 GroundCUA 캠페인과 상태는 별개로 유지한다.

담당자는 저장소 URL, 브랜치와 공통 커밋, 이 안내서, 서로 다른 팀원 ID와 결과 ZIP 전달 위치를 안내한다.
분할 번호나 사람별 작업 수를 고정하지 않는다. 작업이 끝난 팀원이 다음 미배정 작업을 가져간다.

## 3. 팀원 참여 및 작업 받기

이전 캠페인과 구분하기 위해 아래 별도 config를 사용한다. member-a만 본인 ID로 바꾼다.
이후 모든 명령에도 동일한 config를 붙인다.

```bash
./team --config jobs/screenspot-pro.json join --worker member-a --provider codex
./team --config jobs/screenspot-pro.json acquire
./team --config jobs/screenspot-pro.json doctor
./team --config jobs/screenspot-pro.json plan
```

이 브랜치에서는 join의 기본 입력과 catalog가 ScreenSpot-Pro다. 모델과 medium 설정은 배정에서
자동 적용한다. 팀원이 시트 행, 좌표, 모델 설정이나 점수 CSV를 편집하지 않는다.
여기까지 GPT 호출은 없다. 이전 샘플 6개의 결과를 새 작업에 자동 복사하지 않는다.

## 4. 생성, 재개와 제출

```bash
./team --config jobs/screenspot-pro.json run --limit 1
./team --config jobs/screenspot-pro.json status
./team --config jobs/screenspot-pro.json run
./team --config jobs/screenspot-pro.json status
./team --config jobs/screenspot-pro.json submit
./team --config jobs/screenspot-pro.json acquire
```

run부터 실제 구독 사용량을 소비한다. 구독 한도 또는 중단 후에는 같은 run 명령으로 재개한다.
완료 행을 다시 생성하지 않는다. 모델, effort, 프롬프트, 입력 또는 CLI 버전이 바뀌면 새 run이 필요하다.
샘플은 7.522-9.299초/건으로 완료됐으나 실제 처리 시간에는 구독 대기와 재시도도 영향을 준다.

생성 시작, 약 30초 간격, 종료와 submit 시 공유 시트에 진행을 자동 기록한다.
연결 실패 시 결과와 보류된 동기화를 유지하며 `sync`로 재전송할 수 있다.
새 작업 배정은 온라인에서만 받는다. 생성 전 작업 반납은 `return`을 사용한다.

submit은 원본 이미지, test 입력과 정답, 교사 응답, 설정을 포함한 로컬 ZIP을 만들고 이름과 hash를
시트에 기록한다. 해당 ZIP을 정해진 위치로 전달한다. ZIP 생성은 업로드나 사람 검수 채택을 뜻하지 않는다.
일부만 생성한 ZIP을 제출해도 다음 작업으로 넘어가지 않는다. 사람 점수를 자동으로 채우지 않는다.

필요하면 첫 한 건 생성 직후 `review`를 실행해 화면을 확인한다. 모든 원본 이미지를 내장한 전체
검수 HTML은 커질 수 있으므로 생성 및 제출의 필수 단계로 두지 않는다.

고정 campaign fingerprint:
`7d0bbb3e5b89b4092788a151b12b24e0987b88b434c99b9e21a2df40023c9deb`.

원본 1건 제외: `annotations/inventor_windows.json:inventor_windows_60`.
bbox `[135, -1, 151, 19]`의 y1=-1이 원본 화면 범위를 벗어나 제외했다.
원본은 selected.jsonl과 annotations/에 보존하며 보고서에서 사유를 확인한다.
좌표를 clip하거나 유효 행으로 바꾸지 않았다.

## 5. 원본 메타데이터 주의

이전 6건 샘플의 MATLAB 화면은 원본 platform=macos와 matlab_mac 경로이지만 실제로는 Windows UI가
보였다. 원본 라벨은 그대로 보존한다. 플랫폼별 분석 시 이 문제를 구분하고 자동 교정하지 않는다.
[샘플 확인 기록](screenspot-pro-pilot.md)과 Notion 보고서를 참고한다.

## 6. 개발 및 배포 검증

`make build`, `make check`로 컨테이너 빌드, Ruff lint/format, 단위/통합 테스트와 wheel 빌드를 검사한다.
가짜 HTTP와 CLI로 전체 준비 재현, 오프라인 원본 재사용, 기본 Pro 경로, 모델/effort 고정,
부분 생성, 재개와 동기화, 원본 이미지 및 test 역할 포함 제출을 검증한다.
배포 준비에서는 실제 교사 대량 생성을 하지 않는다.

## 배포 준비 검증 결과

- 전체 원본 1,581건과 이미지 1,581개를 준비하고 실제 크기와 좌표를 검증했다.
- 유효 1,580건을 79건씩 20개 작업으로 배정했고 원본 1건의 오류를 보고서에 보존했다.
- 전체 원본 정답, 평가 역할과 그룹 보존 및 작업별 누락/중복 없음을 대조했다.
- 실제 screenspot-pro-setup 재실행에서 동일한 고정 fingerprint를 확인했다.
- Docker build와 make check의 Ruff lint/format, Python 83개, Apps Script 4개 및 wheel build를 통과했다.
- 배포 준비 시 실제 서비스에 작업 20개를 등록하고 available=20을 확인했다.
- 배포 준비에서는 팀원 선점이나 실제 GPT 추가 생성을 시작하지 않았다.
