# 다른 PC에 세컨브레인 세팅하기

이 키트는 **기록이 아니라 파이프라인**만 옮긴다. 새 PC는 빈 기억에서 시작해, 그 PC에서 하는 Claude Code·Codex 작업이 쌓이면서 기억이 자란다.

소요 시간: 약 10~20분 (모델 다운로드 1.2GB 포함)

> 에이전트(Claude Code·Codex)에게 맡기려면: "https://github.com/fivetaku/secondbrain-kit 의 docs/AGENT-CHECKLIST.md 대로 이 PC에 세팅해줘"

---

## 0단계. 준비물 확인

새 PC에 아래가 있어야 한다. 없으면 먼저 설치한다.

| 필요한 것 | 맥 | 윈도우 |
|---|---|---|
| Claude Code 또는 Codex (로그인까지) | https://claude.com/claude-code · `npm i -g @openai/codex` | 같음 |
| Node.js 20.12 이상 | `brew install node` | `winget install OpenJS.NodeJS.LTS` |
| git | `brew install git` (보통 이미 있음) | `winget install Git.Git` (**필수** — Claude Code가 Git Bash를 쓴다) |

- Homebrew가 없는 맥: https://brew.sh 의 한 줄 명령으로 먼저 설치.
- uv(파이썬 도구), Ollama(한국어 임베딩), bun은 **설치기가 알아서 깐다.**
- 관측 요약은 기본으로 **Claude 구독**을 쓴다. Claude 없이 Codex만 쓰는 PC라면 4단계의 `--provider` 참고.

## 1단계. 한 줄 설치

```sh
# 맥 (터미널)
curl -fsSL https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.sh | sh
```
```powershell
# 윈도우 (PowerShell)
irm https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.ps1 | iex
```

키트를 `~/secondbrain-kit`에 받은 뒤 설치까지 이어서 한다. 화면에 [1]~[12] 단계가 지나가고 `완료.`가 나오면 끝.
**이 폴더는 설치 후에도 지우지 말 것**(훅이 여기 스크립트를 직접 부른다).

## 2단계. (필요할 때) 옵션 주기

```sh
# 맥: sh -s -- 뒤에 옵션
curl -fsSL https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.sh | sh -s -- --no-codex
```
```powershell
# 윈도우: 환경변수로
$env:SBKIT_ARGS='--no-codex'; irm https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.ps1 | iex
```

- `--no-codex` : Codex는 연결하지 않음
- `--no-embed` : 한국어 임베딩 생략(디스크 절약, 대신 한국어 의미 검색이 약함)
- `--with-consolidate` : 매주 일요일 LLM으로 주간 요약 기억 생성(구독 사용량 소모)
- `--dry-run` : 실제로 바꾸지 않고 무엇을 할지만 보여줌

git 없이 받고 싶으면 GitHub 페이지의 Code → Download ZIP 으로 받아 홈에 풀고 `./install.sh`(윈도우 `.\install.ps1`)를 실행해도 된다.

## 3단계. 점검

```sh
~/secondbrain-kit/install.sh --doctor          # 윈도우: ~\secondbrain-kit\install.ps1 --doctor
```

`❌`가 없으면 된 것이다. 설치 직후엔 아래가 `⚠`인 게 정상이다:
- `캡처 — 아직 없음` → 4단계를 하면 사라진다
- `sb 명령 — PATH 에 없음` → 새 터미널을 열면 사라진다
- `회수 상주 서버(sb_recalld) — 꺼짐` → 새 세션을 열면 뜬다
- `sb 실행 방식 — 옛 실행 파일`(윈도우 Git Bash) → 설치기를 다시 실행한다. 가리킨 파일이 `~\.secondbrain\bin` 밖(예: `~\.local\bin`)이면 손으로 둔 사본이 먼저 잡히는 것이라 재설치로 바뀌지 않는다 — 그 사본을 지우거나 새것으로 덮어쓴다
- `chroma-mcp 기동 — 5분 안에 안 뜸` → 첫 실행은 패키지를 내려받느라 오래 걸린다. 잠시 뒤 다시 확인

`Claude 훅`은 Claude Code 2.1.119 이상이면 `6종 등록`, 그보다 낮으면 `5종 등록`이 정상이다(오류 시점 회수 훅 PostToolUseFailure는 2.1.119부터).
윈도우에서 `Claude 훅 실행 파일 ⚠ 옛 셸 형식`이면 설치기를 다시 돌린다 — 훅마다 뜨는 프로세스가 4개에서 1개로 준다(Claude Code 2.1.139부터).

## 4단계. 첫 사용 확인

1. **새 터미널**을 열고, 아무 프로젝트 폴더에서 Claude Code(또는 Codex)를 켠다.
2. 파일 하나 읽게 하는 정도의 작업을 시킨다.
3. 다시 `--doctor` → `캡처 claude` 또는 `캡처 codex`가 `✅`로 바뀌면 파이프라인이 도는 것이다.
4. 다음 날 같은 폴더에서 "어제 뭐 했었지?"를 물어보면, 에이전트가 `sb search`로 찾아 답한다.

Codex만 쓰는 PC(Claude 구독 없음)라면 설치 전에 관측 요약 LLM을 정한다:
```sh
./install.sh --provider gemini       # Gemini 키 필요(무료 등급 가능)
./install.sh --provider openrouter   # OpenRouter 키 필요
```
키는 `~/.claude-mem/settings.json`에 넣는다(`CLAUDE_MEM_GEMINI_API_KEY` 또는 `CLAUDE_MEM_OPENROUTER_API_KEY`).

---

## 5단계. 볼트 구성 확인

설치 끝에 `[11] 볼트 온보딩`이 나온다.
- 기록이 아직 적으면 "기본 볼트로 시작"이 뜬다. 그대로 쓰면 되고, 기록이 쌓이면 세션 시작 때 `sb vault` 안내가 한 번 뜬다.
- 기존 claude-mem 사용자처럼 기록이 이미 많으면 구성안 요약(프로젝트 목록·새 별칭·충돌)이 나온다. 내용을 보고 `sb vault apply`로 적용하거나, 에이전트에게 "볼트 구성안 적용해 줘"라고 말한다. 마음에 들지 않으면 `sb vault rollback`으로 되돌린다.

## 6단계. 단계 셋업 (`sb setup`)

설치 끝의 `[12] 셋업`이 다섯 단계를 차례로 돈다. 사람마다 같은 순서·같은 판정으로 세팅되게 하려는 장치다. 터미널에서 직접 돌려도 되고, 에이전트에게 `/secondbrain-setup`으로 맡겨도 같은 엔진·같은 기록(`~/.secondbrain/setup.json`)을 쓴다.

| 단계 | 하는 일 | 통과 조건 | 멈추면 |
|---|---|---|---|
| 1 설치 점검 | `--doctor`와 같은 점검 | ❌ 0 | 표시된 고칠 명령을 실행한 뒤 `sb setup` |
| 2 자료 등록 | 과거 세션(Claude·Codex·Gemini·OMO)의 작업 폴더·시각·건수만 읽어 등록. 사용자가 준 폴더·회의록 폴더·링크 등록 | 등록 기록이 남음. 대화 본문은 읽지 않음 | 경로 오류를 고치고 다시 |
| 3 분류·필터 | 등록한 자료를 본인 산출물·민감·잡동사니·모름으로 나누고, 같은 seed로 50건 표본을 뽑아 판정 | 소음+중복 ≤20%, scope 불일치 ≤5%, 민감 신호 파일 색인 0 | 표본 판정(`sb setup judge`)을 넣거나 필터를 고친다 |
| 4 레이어 구성 | 볼트 구성안(프로젝트·별칭·충돌)을 만들고 승인을 받아 적용 | 승인한 해시와 적용 결과가 같음 | `sb setup approve <해시 앞 12자>` |
| 5 검증 | 세션을 쓴 뒤 회수 기록으로 판정 | 다른 프로젝트 주입 ≤20%, 자동화 주입 0, p95 ≤3초 | 세션 몇 번 뒤 `sb setup --stage 5` |

- 판정은 `pass`(통과), `stop`(문턱 미달), `pending`(사람 승인·판정 필요), `accepted`(이유를 적고 넘김) 넷이다. `stop`·`pending`이면 그 단계에서 멈추고 다음 단계로 가지 않는다.
- 넘기려면 이유가 있어야 한다: `sb setup accept 3 --reason "회의록만 쓸 거라 세션 분류는 나중에"`. 이유는 기록에 그대로 남는다.
- 지금 어디까지 왔는지: `sb setup status`.
- 민감도 표기가 없는 회의록은 색인하지 않는다. 회의록 머리에 `sensitivity: public`이 있어야 들어간다. 사이드카(`.meta.json`)와 머리 표기가 다르면 더 엄격한 쪽을 따른다.
- 회의록 회수는 한국어 임베딩(Ollama)이 있을 때 기준선 수준(27문항 중 24)이다. `--no-embed`로 설치했거나 Ollama가 없으면 키워드 색인만 쓰고 적중이 낮다(27문항 중 21).
- 회의록 키워드 색인에는 낱말을 해시로 바꿔 저장한다. 암호화가 아니라서 같은 파일의 키로 흔한 낱말은 되돌릴 수 있다. 회의 제목은 그대로 저장된다.
- 에이전트·CI·백그라운드 설치에서는 질문을 기다리지 않고 기본값을 기록한 뒤 멈출 단계에서 멈춘다. 사람 판단이 필요한 단계(4 승인, 3 표본 판정)는 나중에 `/secondbrain-setup`이나 `sb setup`으로 이어 간다.
- 설치 때 건너뛰려면 `--no-setup`. 나중에 `sb setup`으로 언제든 시작할 수 있다.

## 설치되면 이 PC에 생기는 것

| 위치 | 내용 |
|---|---|
| `~/.claude-mem/` | 세션 기록 DB·벡터 (claude-mem) |
| `~/.secondbrain/` | 한국어 색인, 확정 사실(state.db), 미결, 로그, 파이썬 환경 |
| `~/.claude/settings.json` | 훅 6종 추가 — SessionStart · UserPromptSubmit · PreToolUse(AskUserQuestion) · Stop · SubagentStart · PostToolUseFailure(Claude Code 2.1.119 이상만, 그보다 낮으면 5종). 기존 훅은 그대로 |
| `~/.codex/hooks.json`, `config.toml` | Codex 캡처·주입 훅 + 신뢰 등록 |
| `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md` | "세컨브레인 기억 규칙" 블록 추가 (기존 내용은 그대로) |
| uv 도구 `chroma-mcp` | 설치된 claude-mem 워커와 같은 요구에 pydantic 2.14 미만 고정을 더한 chroma-mcp(버전은 워커가 정한다). claude-mem 워커가 이것을 다시 써서 벡터 동기화가 pydantic 비호환으로 멈추지 않는다 |
| 자동 작업 | 한국어 색인 매시간, 야간 정리 05:07 (맥 launchd / 윈도우 작업 스케줄러) |
| 상주 회수 서버 | `sb_recalld`(127.0.0.1:37791). 스케줄이 아니라 세션을 열 때 뜨고, 6시간 쓰지 않으면 스스로 꺼진다. 회상 게이트 훅(Stop·SubagentStart·AskUserQuestion)도 이 서버가 답한다 |

바뀐 설정 파일은 모두 `<파일>.sbkit-bak-<시각>`으로 백업된다.

## 문제가 생기면

| 증상 | 해결 |
|---|---|
| `--doctor`에 `Codex 훅 신뢰 ❌` | `~/.secondbrain/.venv/bin/python installer/codex_trust.py trust --match "<키트 폴더 경로>"` (윈도우는 `.venv\Scripts\python.exe`) |
| `Ollama ❌` | Ollama 앱을 실행(맥: `brew services start ollama`), 설치기 재실행(4단계가 bge-m3-ko 준비) |
| `벡터 임베딩 ⚠ default` | 원래 claude-mem을 쓰던 PC다. `docs/embedding.md` 절차로 교체 |
| `chroma-mcp 기동 ❌` (pydantic·ImportError) | 벡터 동기화가 멈춘 상태다. `./install.sh`를 다시 실행해 고정 도구를 깔고 `--doctor`로 확인. 밀린 벡터는 claude-mem 워커가 다시 뜰 때 채워진다 |
| `Chroma 잠금 ⚠` (로그에 `already owned by PID`·`connection in backoff`가 많음) | claude-mem 워커와 다른 프로세스가 같은 Chroma 폴더를 잡고 있어 벡터 동기화가 밀리는 상태다(윈도우에서 자주 보였다). Claude·Codex 세션을 모두 닫고 남은 chroma-mcp·uvx 프로세스를 끈 뒤(맥 `ps ax \| grep -i chroma-mcp`, 윈도우 `tasklist \| findstr /i "uvx chroma"`) `sb health --fix`나 새 세션으로 워커를 다시 띄운다. 원인 조사 상태는 `docs/windows-chroma-lock.md` |
| `디스크 사용 ⚠` | 키트가 쌓는 실험 사본(`~/.secondbrain/local`)·벡터 스냅샷(`index/chroma-snapshot`·`chroma-recalld`)·claude-mem 백업 DB 합계가 5GB를 넘었다. 자동으로 지우지 않는다. 실험 사본과 오래된 백업은 확인 뒤 지우거나 옮기고, 스냅샷은 회수 서버를 끈 뒤 지우면 다음 검색 때 다시 만들어진다. 경고선은 `SB_DOCTOR_DISK_WARN_GB` |
| `claude-mem 버전 ⚠` (15.x 등 검증 범위 밖) | 막지는 않는다. 키트는 13.24.23~13.34.2에서 캡처까지 확인했고, 그 밖의 판은 `docs/windows-chroma-lock.md`의 '15.x 확인 범위'를 본다. 문제가 생기면 권장판(`python bin/sb_claude_mem.py`의 `recommended`)으로 맞춘다. 세션 시작 브리핑은 판이 바뀐 뒤 첫 세션에만 이 경고를 띄우고, doctor·`sb health`는 계속 보여 준다 |
| 세션마다 `claude-mem: its classic.SessionStart hook was skipped. "cc-plugin-sec-default" runs first ...` 알림 (Team·Enterprise 계정) | 동작에는 문제가 없다. claude-mem 17.x는 세션 시작 때 로고 카드를 그리는 모듈 훅(`classic.SessionStart`·`session.append`)을 둔다. 조직 계정에서는 Claude Code 내장 보안 플러그인 `cc-plugin-sec-default`가 이 이벤트를 개인이 설치한 플러그인에게 넘기지 않아 카드만 안 뜨는 것이다. 기록 캡처는 claude-mem의 일반 훅(hooks.json)이, 키트 브리핑·회수는 `settings.json` 훅이 맡아 영향을 받지 않는다. 알림을 끄는 claude-mem 설정은 없다. 캡처가 의심되면 doctor의 캡처 점검을 본다 |
| 윈도우 자동 작업(koindex·nightly) 결과 | 출력은 `~/.secondbrain/logs/<작업>.task.log`에 남는다. 예전 판으로 등록해 매시간 콘솔 창이 뜨면 설치기를 다시 돌린다(창 없는 `pythonw.exe` 실행기로 다시 등록한다) |
| `캡처 codex ℹ` | 셋업에서 쓰지 않는다고 답한 에이전트의 캡처가 오래 끊긴 것은 정보로만 보여 준다. 쓰기 시작하면 `sb setup answer --agents ...`로 답을 고친다 |
| 세션 시작 브리핑이 안 뜸 | 정상일 수 있다 — 확정 사실·미결이 하나도 없으면 아무것도 넣지 않는다 |
| 전부 되돌리고 싶음 | `./install.sh --uninstall` (기록 데이터는 남김) |

## 업데이트

1단계의 한 줄 명령을 다시 실행하면 최신 키트로 갱신(git pull)하고 재설치한다. 여러 번 돌려도 중복되지 않는다.

키트를 기본 위치(`~/secondbrain-kit`)가 아닌 곳에 받아 두었다면, 한 줄 명령에 그 위치를 알려 준다. 그러지 않으면 기본 위치에 키트를 하나 더 받는다.

```bash
# 맥
curl -fsSL https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.sh | SBKIT_DIR="$HOME/Workspace/secondbrain-kit" sh
# 윈도우 (PowerShell)
$env:SBKIT_DIR="$HOME\Workspace\secondbrain-kit"; irm https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.ps1 | iex
```

볼트(`sb vault`)가 없던 예전 판에서 올라왔다면, 갱신한 뒤 `sb setup`을 한 번 실행한다. 볼트 설정 파일(`~/.secondbrain/config/vault.json`)이 없으면 기본 볼트로 시작하고, 4단계에서 구성안을 보여 준다.
