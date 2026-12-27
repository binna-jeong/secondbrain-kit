# 새 PC 세팅 체크리스트 (에이전트용)

사용자가 "이 PC에 세컨브레인 세팅해줘"라고 하면 이 순서대로 진행한다. 각 항목은 **명령으로 실측한 뒤** 체크한다. 추측으로 넘어가지 않는다.
끝나면 맨 아래 "보고 양식"으로 사용자에게 보고한다.

---

## A. 사전 점검 (설치 전, 읽기만)

- [ ] **OS 확인**: 맥 `sw_vers` / 윈도우 `[Environment]::OSVersion` → macOS 또는 Windows 10/11인가
- [ ] **하네스**: `claude --version`, `codex --version` 중 최소 하나. Codex는 0.128 이상
- [ ] **로그인**: Claude는 `claude` 실행 시 로그인 상태, Codex는 `codex login status`
- [ ] **Node 20.12+**: `node --version` — 없거나 낮으면 사용자에게 설치를 요청(맥 `brew install node`, 윈도우 `winget install OpenJS.NodeJS.LTS`)
- [ ] **git**: `git --version` — 윈도우는 Git for Windows 필수(Claude Code 훅이 Git Bash로 돈다)
- [ ] **관측 요약 LLM 결정**:
  - Claude 구독 있음 → 기본(`--provider claude`)
  - Codex만 있음 → 사용자에게 Gemini(무료 등급 가능) 또는 OpenRouter 키 중 선택을 물어본다. 키는 사용자가 `~/.claude-mem/settings.json`에 직접 넣게 한다(`CLAUDE_MEM_GEMINI_API_KEY` / `CLAUDE_MEM_OPENROUTER_API_KEY`). **키를 채팅으로 받지 않는다.**
- [ ] **기존 claude-mem 여부**: `~/.claude-mem/chroma` 가 이미 있으면 기존 사용자다 → 설치 후 D-4 확인 필수
- [ ] **AGENTS.override.md**: `~/.codex/AGENTS.override.md`가 있으면 규칙 블록이 무시된다 — 사용자에게 알린다
- [ ] **디스크**: 여유 3GB 이상

## B. 설치

- [ ] 한 줄 설치 실행
  - 맥: `curl -fsSL https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.sh | sh`
  - 윈도우: `irm https://raw.githubusercontent.com/fivetaku/secondbrain-kit/main/bootstrap.ps1 | iex`
  - 옵션(필요 시): 맥 `| sh -s -- --provider gemini`, 윈도우 `$env:SBKIT_ARGS='--provider gemini'` 먼저 설정
- [ ] 출력에 `[1]`~`[12]`가 모두 지나가고 `완료.`가 나왔는지
- [ ] `완료(경고 N건)`이면 경고 줄마다 처리(예: Codex 훅 신뢰 실패, `~/.local/bin/sb`가 다른 명령이라 덮어쓰지 않음)
- [ ] 설정 JSON이 깨져 있다며 중단되면 해당 파일을 사용자와 함께 고친 뒤 재실행(설치기는 깨진 설정을 덮어쓰지 않는다)
- [ ] 중간 실패 시: 실패한 단계 번호와 마지막 20줄을 확보 → "E. 실패 대응" 참고 → 고친 뒤 **같은 명령 재실행**(멱등)

## C. 설치 직후 점검

- [ ] `~/secondbrain-kit/install.sh --doctor` (윈도우 `~\secondbrain-kit\install.ps1 --doctor`)
- [ ] 아래가 모두 ✅인가
  - [ ] venv 패키지
  - [ ] claude-mem 설정 (mode=code--ko)
  - [ ] 벡터 임베딩 = `openai` (기존 사용자면 `ollama`도 정상)
  - [ ] Ollama bge-m3-ko(num_batch 8192), `~/.chroma_env`
  - [ ] **chroma-mcp 기동** — 워커와 같은 인자로 실제로 띄워 본 결과. ❌에 `eval_type_backport`가 보이면 pydantic 고정 도구가 빠진 것이다(설치기 재실행). 첫 실행은 내려받기로 오래 걸려 ⚠일 수 있다
  - [ ] Claude 훅 6종(SessionStart·UserPromptSubmit·PreToolUse(AskUserQuestion)·Stop·SubagentStart·PostToolUseFailure). PostToolUseFailure는 Claude Code 2.1.119 이상에서만 걸리므로 그보다 낮으면 `5종 등록`이 정상이다. 키트는 도구 호출마다 뜨는 PostToolUse 훅을 두지 않는다(claude-mem 플러그인의 캡처 훅은 별개). Claude claude-mem 플러그인도 확인 (Claude 쓰는 경우)
  - [ ] `Claude 게이트 훅(HTTP)` — HTTP 훅으로 건 PC에만 나온다. ⚠(서버 꺼짐)은 새 세션을 열면 사라지고, ❌(옛 코드의 서버)는 `sb_recalld.py stop` 뒤 새 세션
  - [ ] **회수 훅 실동작** — 한국어 프롬프트를 실제로 넣어 주입이 나오는지(등록 여부만으론 부족: 윈도우 cp949에서 조용히 전부 빗나간 사례)
  - [ ] 윈도우: `sb 명령(Git Bash)` — Claude Code 의 Bash 도구는 `sb.cmd` 를 `sb` 로 못 부른다
  - [ ] 윈도우: `Claude 훅 실행 파일` — ❌면 훅이 하나도 안 돈다(기본 파이썬이 없어짐, 또는 Claude Code 2.1.139 미만으로 내려감). 설치기 재실행
  - [ ] Codex 훅, **Codex 훅 신뢰 N개**, Codex claude-mem 플러그인 훅 = 꺼짐 (Codex 쓰는 경우)
  - [ ] 규칙 블록 (CLAUDE.md / AGENTS.md)
  - [ ] 상태층(state.db)
- [ ] 이 시점에 ⚠여도 되는 것: `claude-mem worker`(세션 열면 뜸), `회수 상주 서버(sb_recalld)`(세션 열거나 `sb recall` 한 번이면 뜸), `캡처 … 아직 없음`, `sb 명령 PATH`(새 터미널에서 해결)

## D. 실제 동작 확인 (새 터미널에서)

- [ ] **D-1 Claude 캡처**: 아무 프로젝트 폴더(`/tmp`·Downloads 제외)에서 Claude Code를 켜고 파일 하나를 읽게 한다 → 세션 종료 → `--doctor`의 `캡처 claude` ✅
- [ ] **D-2 Codex 캡처**: 같은 방식으로 Codex **대화형**(TUI)에서 한 번 → `캡처 codex` ✅
  - `codex exec`로 시험하면 **설계상 기록되지 않는다**. 시험용 강제 기록: `SB_CODEX_CAPTURE_EXEC=1 codex exec "..."`
- [ ] **D-3 회수**: 그 폴더에서 새 세션을 열고 "방금 전에 뭐 했지?" → 에이전트가 `sb search` 또는 claude-mem 검색으로 찾아 답하는지
  - Bash 도구와 PowerShell 도구 **양쪽에서** `sb scope`가 실행되는지 (세션을 설치 전에 열었으면 PATH가 안 잡혀 있다 → Claude Code 재시작)
  - 기간 질문("이번달에 한 것 정리해줘")에 `sb timeline`을 쓰는지. 소급 적재분은 created_at 이 적재일로 몰려 있어 claude-mem timeline 으로는 기간 조회가 안 된다
  - 답을 git·파일만 보고 끝내려 하면 Stop 게이트가 1회 되돌리는지
- [ ] **D-4 한국어 검색**: `sb search '<방금 작업 키워드(한국어)>' --global --limit 5` 에 결과가 나오는지. 기존 claude-mem 사용자인데 임베딩이 `default`면 `docs/embedding.md` 절차를 사용자에게 제안(자동 실행 금지 — 재색인 필요)
- [ ] **D-5 결정 기록**: 사용자에게 간단한 결정 하나(예: "이 프로젝트 기본 브랜치는 main")를 말하게 하고 → `sb prompt-id` → `sb state propose/verify/accept` → 새 세션에서 브리핑에 `user-confirmed`로 뜨는지
- [ ] **D-6 교정 감지(선택)**: 기본은 꺼져 있다(판정 LLM 설정이 없으면 아무것도 하지 않는다). 사용자가 원할 때만 README "교정 감지" 절차로 `~/.secondbrain/index/correction_llm.json`을 만들게 한다 — 키는 사용자가 직접 넣는다
- [ ] **D-7 스케줄**: 맥 `launchctl list | grep secondbrain-kit` (koindex·nightly), 윈도우 `schtasks /Query /TN "secondbrain-kit\nightly"`

## D+. 볼트 구성 (설치 직후, 사용자 확인 필요)

- [ ] **V-1 상태**: `sb vault status` → `볼트: 구성됨`, 또는 기본 볼트(`default`)인지
- [ ] **V-2 구성안**: 설치 로그에 구성안 요약이 나왔으면(기록 충분), 그 요약을 **그대로 사용자에게 보여 주고** 적용 여부를 묻는다. 요약 없이 적용하지 않는다
- [ ] **V-3 적용**: 사용자가 승인하면 `sb vault apply --plan <파일> --yes --hash <요약의 해시>` → `적용 완료`와 되돌리기 명령을 사용자에게 전달
- [ ] **V-4 충돌**: 요약의 `충돌` 줄은 기존 값을 유지한 것이다. 바꾸려면 사용자가 직접 정한다(에이전트가 덮어쓰지 않는다)
- [ ] **V-5 기록이 적을 때**: 기본 볼트로 두고 "기록이 쌓이면 다시 분석" 안내만 전한다

## D++. 단계 셋업 (`sb setup`, 설치 직후)

- [ ] `sb setup status --json` — `stages`에 1~5단계 판정이 있는지. 설치기 `[12]`가 돌았으면 1단계 `pass`가 있다
- [ ] 첫 실행 질문(쓰는 에이전트·자료 위치·요약 LLM·한국어 임베딩)을 사용자에게 묻고 받은 답만 `sb setup answer ... --json`으로 기록. 사용자가 "기본값으로"라고 하면 묻지 않는다
- [ ] `sb setup run --non-interactive --json` — 멈춘 단계·`hint`·`pass:false` 지표를 표로 보고
- [ ] 4단계 `pending`이면 구성안 요약을 보여 주고, **사용자가 승인한다고 말한 경우에만** `sb setup approve <해시 앞 12자>`
- [ ] 3단계 `pending`이면 표본 id별 판정을 사용자에게 받는다. 본문은 화면에 옮기지 않는다
- [ ] `stop`을 넘길 때는 사용자가 말한 이유를 그대로 `sb setup accept N --reason "..."`에 적는다. 이유가 없으면 넘기지 않는다
- [ ] 5단계는 세션이 쌓인 뒤 판정된다(`pending`이 정상). 사용자에게 "며칠 쓴 뒤 `sb setup --stage 5`"로 안내
- [ ] 회의록 폴더를 넣었다면: 머리에 `sensitivity: public`이 없는 회의록은 색인되지 않는 것이 정상이다. 사용자에게 표기 방법을 안내
- [ ] 보고: 단계별 판정과 `fingerprint` 앞 12자

하지 말 것(추가): 사용자 대신 `approve`·`judge`·`accept` 실행, 판정 수치를 고쳐 적기, 대화·관측 본문을 보고서에 옮기기.

## E. 실패 대응

| 실패 위치 | 흔한 원인 | 조치 |
|---|---|---|
| [1] 필수 도구 없음 | node/git 미설치, Node 20.12 미만 | 사용자에게 설치 명령 안내 후 재실행 |
| [2] venv | uv 설치 직후 PATH 미반영 | 새 터미널에서 재실행 |
| [3] claude-mem | npm 네트워크, 권한 | `npx -y claude-mem@<권장판> install --provider <p> --no-auto-start`(권장판: `python bin/sb_claude_mem.py`의 `recommended`)를 직접 실행해 오류 확인 |
| [3] `chroma-mcp 고정 설치 실패` 경고 | uv 네트워크, uv 없음 | 그대로 두면 벡터 동기화가 pydantic 2.14로 멈출 수 있다. 원인을 고친 뒤 설치기 재실행 → doctor `chroma-mcp 기동` ✅ 확인 |
| [4] 임베딩 | Ollama 서버 미기동, 모델 다운로드 실패 | Ollama 앱 실행 → 재실행(BGE-m3-ko GGUF 1.2GB를 받는다. 실패하면 bge-m3로 내려감). 급하면 `--no-embed` |
| [7] Codex | 신뢰 등록 실패 | venv 파이썬으로 `installer/codex_trust.py trust --match "<키트 경로>"` |
| 윈도우 전반 | PowerShell 실행 정책 | `powershell -ExecutionPolicy Bypass -File .\install.ps1` |
| 윈도우 훅 무반응 | Git Bash 없음, node가 시스템 PATH에 없음 | Git for Windows 설치, Node를 시스템 PATH로 재설치 후 새 창 |
| doctor `Chroma 잠금 ⚠` | 워커 말고 다른 프로세스가 Chroma 폴더를 잡음(윈도우에서 자주 보임) | 사용자에게 Claude·Codex 세션을 모두 닫게 한 뒤 남은 chroma-mcp·uvx 프로세스를 확인(`tasklist \| findstr /i "uvx chroma"`), `sb health --fix`. 잠금 파일·로그 값은 출력하지 않는다 |
| doctor `디스크 사용 ⚠` | 실험 사본·벡터 스냅샷·claude-mem 백업 DB 누적 | 지우지 말고 큰 폴더 목록과 크기만 보고, 지울지는 사용자가 정한다 |
| 키트가 기본 위치가 아님 | 사용자가 `~/Workspace/secondbrain-kit` 등에 받아 둠 | 업데이트·재설치 때 `SBKIT_DIR`에 실제 위치를 넣는다. 기본 위치에 두 번째 키트를 만들지 않는다 |
| 볼트 이전 판에서 업데이트 | `~/.secondbrain/config/vault.json` 없음, `sb vault` 없음 | 갱신 뒤 `sb setup` 한 번. 4단계 구성안을 사용자에게 보여 주고 승인받는다 |

되돌리기: `install.sh --uninstall` (데이터 보존). 각 설정 파일 옆 `*.sbkit-bak-<시각>`이 설치 전 원본이다.

## 하지 말 것

- 사용자 데이터(`~/.claude-mem`, `~/.secondbrain`) 삭제·덮어쓰기
- 기존 claude-mem 임베딩 컬렉션을 확인 없이 교체
- API 키를 채팅으로 받거나 명령에 평문으로 넣기
- Codex `hooks.json` 기존 항목 사이에 끼워 넣기(신뢰 키가 밀린다) — 설치기에 맡긴다

## 보고 양식

```
세팅 결과: 완료 / 일부 완료 / 실패
- 하네스: Claude Code <버전>, Codex <버전>
- 관측 요약 LLM: claude / gemini / openrouter
- doctor: ✅ N개, ⚠ N개(항목), ❌ N개(항목)
- 실동작: Claude 캡처 ✅/❌, Codex 캡처 ✅/❌, 한국어 검색 ✅/❌, 결정 기록 ✅/❌
- 남은 일: (사용자가 해야 할 것)
```
