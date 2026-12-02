# GUI trajectory 생성, 팀원용 빠른 시작

현재 `codex/screenspot-pro-adaptation` 브랜치는 [ScreenSpot-Pro 20분할 팀 실행](docs/screenspot-pro-team-run.md)을 따른다.
평가용 test 역할과 GPT-6.1 Sol medium을 유지한다.

```bash
git clone --branch codex/screenspot-pro-adaptation https://github.com/Sucrose122211/GUI-task-trajectory-generator.git
cd GUI-task-trajectory-generator
./team setup --backend local
./pipeline screenspot-pro-setup
./team --config jobs/screenspot-pro.json join --worker member-a --provider codex
./team --config jobs/screenspot-pro.json acquire
./team --config jobs/screenspot-pro.json doctor
./team --config jobs/screenspot-pro.json plan
./team --config jobs/screenspot-pro.json run
./team --config jobs/screenspot-pro.json submit
```

member-a만 본인 ID로 바꾼다. 담당자는 참여 전에 한 번
`./team register --campaign data/screenspot-pro/campaign-team20.json`을 실행한다.
작업을 완료한 뒤 같은 config로 acquire를 실행해 다음 작업을 가져온다.
아래 GroundCUA 안내는 이전 브랜치 작업용이다.

GroundCUA 8개 유형, 전체 20분할 작업은 [GroundCUA 팀 전달 안내](docs/groundcua-team-run.md)를 따른다.
이 브랜치를 GitHub에서 받아 기존 join/acquire/run/submit 흐름으로 작업한다.

## 이 브랜치의 GroundCUA 시작 명령

```bash
git clone --branch codex/groundcua-adaptation https://github.com/Sucrose122211/GUI-task-trajectory-generator.git
cd GUI-task-trajectory-generator
./team setup --backend local
./pipeline groundcua-setup
./team --config jobs/groundcua.json join --worker member-a --provider codex
./team --config jobs/groundcua.json acquire
./team --config jobs/groundcua.json doctor
./team --config jobs/groundcua.json plan
./team --config jobs/groundcua.json run --limit 1
./team --config jobs/groundcua.json run
./team --config jobs/groundcua.json submit
```

member-a만 본인 ID로 바꾼다. 모델은 GPT-6.1 Sol medium으로 자동 적용된다.
담당자는 참여 전에 한 번 `./team register --campaign configs/groundcua-team20-campaign.json`을 실행한다.
작업이 끝나면 같은 config로 acquire를 실행해 다음 묶음을 받는다.
전체 지시문 준비는 공통으로 하고, 이미지는 acquire 후 맡은 분할만 받는다.
자세한 재개, 부분 제출과 한도 대응은 위 GroundCUA 안내서를 따른다.

## 기존 ScreenSpot 실행 참고

아래 내용은 이전 ScreenSpot 작업의 참고 자료다. 이번 GroundCUA 작업에는 위 명령과 안내서를 사용한다.
이 브랜치에서 기존 ScreenSpot join을 사용하려면 --campaign과 --manifest를 명시해야 한다.

이번 임시 운영에 한해 사용자 요청으로 루트 `.env`의 공용 팀 키와 주소를 커밋합니다. 다른 프로젝트에 적용할 일반 규칙이 아닙니다. Codex/Claude 개인 인증은 계속 제외합니다. [저장소 한정 설정 설명](docs/repository-only-settings.md)에 범위와 우선순위를 기록했습니다.

GUI 화면, 지시문과 정답을 받아 영어 관찰 설명을 생성합니다. Codex 또는 Claude 구독 중 하나를 선택합니다. 모델 이름은 지정하지 않아도 됩니다.

에이전트에게 순서대로 설명받으려면 `/사용법 팀원`을 입력합니다. 담당자는 `/사용법 담당자`를 사용합니다. Codex가 한글 slash 명령을 거절하면 `$gui-trajectory-usage 팀원` 또는 `$gui-trajectory-usage 담당자`를 사용하세요. 불러오기 방법과 역할별 전체 절차는 [사용법 스킬](docs/usage-skill.md)에 있습니다.

## 1. 준비

Linux 또는 WSL에서 실행합니다. Python 3.10 이상과 사용할 교사의 CLI가 필요합니다. Docker 없이 실행할 수 있습니다. WSL에서는 CLI 설치와 로그인도 WSL 안에서 진행하세요.

- Codex 사용: `codex login`으로 ChatGPT 구독 로그인.
- Claude 사용: `claude`를 실행해 구독 계정으로 로그인.

GitHub 저장소를 내려받습니다. 비공개 저장소라면 GitHub 계정에 접근 권한이 있어야 합니다. 아래 명령은 모두 내려받은 폴더에서 실행합니다. 로컬 실행은 저장소의 `.venv`에만 라이브러리를 설치합니다. 시스템 Python 패키지를 변경하지 않습니다.

```bash
git clone https://github.com/Sucrose122211/GUI-task-trajectory-generator.git
cd GUI-task-trajectory-generator
./team setup --backend local
```

Python의 `venv`와 `pip`가 필요하며, 처음에는 Pillow를 다운로드할 인터넷 연결이 필요합니다. `.venv`를 직접 활성화할 필요는 없습니다. Docker를 쓰려면 실행 중인 Docker를 준비하고 `./team setup --backend docker`를 실행하세요. 선택은 `.pipeline-backend`에 저장되며 이후 `./team setup`도 같은 방식을 사용합니다. 이 설정과 `.venv`는 Git이나 제출 ZIP에 포함되지 않습니다.

CLI 설치가 필요한 경우 [Codex 공식 안내](https://developers.openai.com/codex/cli), [Claude Code 공식 안내](https://code.claude.com/docs/en/overview)를 참고하세요. 프로그램은 필요한 CLI 옵션이 없는 버전을 진단 단계에서 알려줍니다.

## 2. 전체 데이터 준비와 참여

이번 실행은 ScreenSpot-v2 전체 유효 입력 1,271건, seed 42, 8묶음입니다. 약 4명이 하나씩 가져가며, Codex와 Claude를 모두 수집하므로 총 16작업입니다. 담당자에게 서로 다른 팀원 ID와 사용할 교사를 받습니다. 배정 주소와 공용 코드는 저장소의 `.env`에서 자동으로 읽습니다. 데이터셋과 revision 및 변환 설정은 모두 같아야 합니다. 담당자 최초 준비는 [공유 배정 안내](docs/shared-assignment.md)에 있습니다. 팀원은 시트를 열거나 편집하지 않습니다.

전체 데이터와 작업 목록은 각자 다음과 같이 준비합니다. 기존에 같은 파일이 있으면 재사용합니다. campaign 파일은 이미 있으면 다시 만들지 않습니다. 기존 연결 확인용 합성 예제와 이전 30건 표본을 사용하지 않습니다.

```bash
./pipeline fetch-screenspot \
  --revision 5efbb1f1b5463a575f2eb7bc30fe29e49c15f93c --output data/screenspot-v2
./pipeline prepare --adapter screenspot_v2 \
  --annotations data/screenspot-v2 --image-root data/screenspot-v2/images \
  --dataset OS-Copilot/ScreenSpot-v2 --source-info data/screenspot-v2/source.json \
  --role pilot_dev --output data/screenspot-v2/manifest.jsonl
./pipeline campaign --manifest data/screenspot-v2/manifest.jsonl \
  --name screenspot-v2-team8-v1 --seed 42 --batch-count 8 \
  --providers codex claude --output data/screenspot-v2/campaign-team8.json
```

변환은 valid 1,271건과 invalid 1건, 분할은 159건 7묶음과 158건 1묶음입니다. 담당자는 같은 catalog를 시트에 한 번 register해야 합니다. [전체 팀 가이드](docs/screenspot-team-run.md)에 등록, 4명 교사 구성 예시와 취합까지 설명했습니다. 아래 팀원 ID와 교사는 실제 정한 값으로 바꿉니다. URL이나 키 설정은 필요 없습니다.

```bash
./team join --worker member-a --provider codex
./team acquire
./team doctor
./team plan
```

join은 제공된 `.env`를 자동으로 읽습니다. 참여 코드 입력, `.env` 편집과 export는 필요 없습니다. 개인 작업 연결은 `.team/`에 저장합니다. Claude는 `--provider claude`를 사용합니다. `acquire`는 빈 작업을 가져와 `job.json`을 만듭니다. 이미 진행 중인 작업은 같은 배정을 반환합니다. `doctor`와 `plan`까지는 모델을 호출하지 않습니다.

## 3. 생성과 재개

```bash
./team run --limit 1
./team run
```

첫 명령으로 한 개를 시험한 뒤 전체를 생성합니다. 구독 사용량을 소비합니다. `./team review`로 첫 결과를 확인할 수 있습니다. 중단되거나 한도에 걸리면 나중에 같은 `./team run`으로 이어갑니다. 진행 건수는 시작, 실행 중 약 30초 간격과 종료 시 자동 기록합니다. 시트 연결이 끊겨도 이미 받은 작업은 로컬에서 계속 생성할 수 있습니다.

## 4. ZIP 생성과 다음 작업

```bash
./team status
./team submit
./team acquire
```

`submit`은 로컬 ZIP을 만들고 시트에 완료 건수, 파일명과 SHA-256을 자동 기록합니다. 전량 생성한 작업만 시트에서 `submitted`로 기록하고 다음 작업을 받을 수 있습니다. 부분 생성은 계속 같은 작업을 유지합니다. 자동 검사를 통과하지 않은 응답은 사람 검수 대상으로 보존합니다.

출력된 ZIP을 정해진 공유 Drive 등에 전달하세요. 파일 업로드 자체는 자동화하지 않습니다. 팀원은 시트의 완료 표시나 점수 CSV를 편집할 필요가 없습니다. 최종 검수는 담당자가 합니다. 파일 링크도 남기려면 `./team submit --result-url 'https://drive.google.com/...'`으로 자동 기록할 수 있습니다. 새 ZIP을 만들며 이전 파일은 덮어쓰지 않습니다.

연결 장애가 있었다면 `./team sync`로 다시 전송할 수 있습니다. 아직 생성하지 않은 배정은 `./team return`으로 반납합니다. 일부 결과가 있는 배정은 그대로 재개하거나 담당자에게 알려주세요. 결과 폴더와 `.team/`은 유지합니다.

공유 배정 없이 기존 입력 ZIP을 받았다면 `./team init --provider codex --manifest data/assignment-a/manifest.jsonl`로 설정한 뒤 같은 doctor, plan, run과 submit을 사용합니다. 이 경우 시트 기록은 없습니다.

## 자주 필요한 것

| 상황 | 할 일 |
| --- | --- |
| 예제만 확인하고 싶음 | [데이터 연결 안내의 예제](docs/dataset-adaptation.md#1-포함된-예제로-변환-확인)를 실행한 뒤 `plan`까지만 진행 |
| 다른 데이터셋 사용 | [데이터 연결 안내](docs/dataset-adaptation.md)에서 필드 매핑과 좌표 형식 지정 |
| 두 교사를 같은 입력에서 비교 | `./team --config codex-job.json join ... --provider codex`와 `./team --config claude-job.json join ... --provider claude`로 각각 참여. 이후 명령에도 `--config`를 앞에 붙임 |
| 작업 설정이나 CLI 버전 변경 후 재개 오류 | 기존 결과를 유지하고 담당자와 공통 코드 및 교사 CLI 버전을 확인. 임의로 입력이나 배정을 바꾸지 않음 |
| Docker가 없음 | `./team setup --backend local` 사용 |
| 로컬 설치 시 venv / ensurepip 오류 | Python의 venv와 pip가 제공되는 환경을 준비하거나 Docker 방식 선택. 프로그램이 시스템 패키지를 자동 설치하지는 않음 |
| 에이전트에게 실행 맡기기 | [에이전트 안내](docs/agent-manual.md)를 읽도록 지시 |

이번 ScreenSpot-v2 전체 생성도 `pilot_dev`로 유지하고 SFT 학습에서 제외합니다. 인원수와 관계없이 8묶음을 유지하며 같은 입력의 두 교사 작업을 모두 수집합니다. 이 프로그램은 교사 데이터 생성까지 제공하며 학생 모델 학습은 포함하지 않습니다.

## 코드 업데이트

진행 중인 생성을 먼저 중단한 뒤 `git pull --ff-only`, `./team setup`으로 선택했던 실행 환경도 갱신합니다. 공유 배정의 프롬프트나 입력이 달라지면 기존 작업을 유지하고 담당자에게 공통 버전을 확인합니다. 실험 변경은 새 campaign으로 진행합니다. 기존 수동 작업은 새 설정과 결과 폴더로 분리할 수 있습니다. 기존 데이터와 결과, 로그인 정보는 Git에 올리지 않습니다.

저장소 담당자의 생성과 업데이트 방법은 [GitHub 배포 운영 안내](docs/github-distribution.md)에 있습니다.
