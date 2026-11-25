---
description: 인덱스 내보내기 — 내 Figma 인덱스(파일 목록·레이어·지정 파일)를 zip 하나로 만들어 팀원에게 넘긴다
argument-hint: "[--out 저장 경로.zip]"
---

`FD = python3 ${CLAUDE_PLUGIN_ROOT}/skills/find-doc/scripts/finddoc.py`

> Windows 에서 `python3` 가 없으면 `py -3` 으로 바꿔 실행한다. 경로의 `${CLAUDE_PLUGIN_ROOT}` 는 그대로 둔다.

`FD export $ARGUMENTS` 를 Bash `run_in_background` 로 실행해 (레이어 DB 가 크면 압축에 몇 분 걸린다). 끝나면 한국어로 알려줘:

- 저장 경로(`path`)와 크기(`size_mb` MB)
- 담긴 것: 파일 목록 `files`개, 레이어 인덱싱 파일 `layer_files`개(레이어 `layers`개)
- "팀원은 이 파일을 받아 `/find-doc:import <경로>` 로 불러오면 다시 인덱싱하지 않아도 돼요. Atlassian 주소·토큰 같은 개인 설정은 들어 있지 않아요" 라고 안내
- 회사 기획서 내용이 들어 있으니 사내 채널로만 공유하라고 한 줄 덧붙인다.
