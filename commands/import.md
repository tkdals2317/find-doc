---
description: 인덱스 불러오기 — 팀원이 export 한 zip 을 불러와 Figma 를 다시 인덱싱하지 않고 바로 검색한다
argument-hint: "<find-doc-index-…zip 경로> [--force]"
---

`FD = python3 ${CLAUDE_PLUGIN_ROOT}/skills/find-doc/scripts/finddoc.py`

> Windows 에서 `python3` 가 없으면 `py -3` 으로 바꿔 실행한다. 경로의 `${CLAUDE_PLUGIN_ROOT}` 는 그대로 둔다.

경로가 없으면 "팀원에게 받은 `find-doc-index-날짜.zip` 경로를 알려 주세요 (보통 ~/Downloads)" 라고 묻는다.

`FD import $ARGUMENTS` 를 Bash `run_in_background` 로 실행해 (zip 을 풀어 합치는 데 몇 분 걸릴 수 있다). 끝나면 한국어로 알려줘:

- 누가 언제 만든 인덱스인지 (`from.exported_at` 을 한국 시간으로, `from.org_name`)
- 파일 목록: 새로 추가 `file_index.added`개 · 갱신 `updated`개 · 전체 `total`개
- 레이어: 교체한 파일 `layer_index.replaced_files`개(레이어 `layers`개), 내 인덱스가 더 최신이라 둔 파일 `kept_mine`개
- 새로 등록된 지정 파일 `focus_files_added`개
- `warning` 이 있으면 그대로 보여준다.

규칙: 같은 파일이 양쪽에 있으면 **더 나중에 인덱싱한 쪽**을 쓴다. 받은 걸로 전부 덮어쓰려면 `--force`.
Atlassian 설정이 아직 없으면 (`FD config show` 의 `atlassian.jira_base` 가 비어 있으면) Jira·Confluence 검색을 위해 `/find-doc:setup` 을 안내한다. 이때 setup 의 첫 인덱싱 단계는 건너뛰어도 된다고 말해 준다.
