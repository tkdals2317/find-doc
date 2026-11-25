#!/usr/bin/env python3
"""find-doc helper: Figma 로컬 인덱스 + Atlassian 대체 검색.

stdlib 만 쓴다. 모든 출력은 JSON(stdout). 사람용 메시지는 stderr.

  doctor                         설치·로그인·인덱스 상태 점검
  status [--online]              무엇이 언제 기준으로 인덱싱됐는지 (--online: 인덱싱 뒤 수정된 파일)
  figma-orgs                     Aside 세션으로 내 Figma 조직 목록
  figma-setup --org ID           조직 저장 + 팀 이름표(teams.json) 갱신
  reindex [--max-queries N]      키워드 순회로 Figma 인덱스 갱신 (중단 시 이어하기)
  figma-query KW... [--live] [--limit N] [--must KW...]
                                 로컬 인덱스 1차 점수 (+실시간 검색 보완, --must 는 필수 맥락)
  atl-search QUERY --kw KW... [--in jira,conf] [--jira P,..] [--conf S,..]
                                 Jira·Confluence JQL/CQL 검색
  add URL [NOTE...]              Figma 링크 직접 등록 (파일 단위)
  focus add URL... | focus add-team TEAM_OR_PROJECT_URL... | focus include KEY... | focus remove KEY... | focus list
                                 레이어까지 깊게 인덱싱할 '지정 파일' 관리
  crawl [--key KEY...] [--force] [--tab ID]
                                 지정 파일의 .fig 사본을 받아 페이지·프레임·레이어 인덱싱 (파일당 수 분)
  export [--out PATH]            인덱스를 zip 하나로 내보내기 (기본 ~/Downloads/find-doc-index-날짜.zip)
  import PATH [--force]          다른 사람이 내보낸 zip 불러오기 (내 것보다 새로 인덱싱된 파일만 교체, --force 는 전부)
  config show | config set KEY VALUE
  cred status                    Atlassian 자격증명 확인 (값은 출력하지 않음)
  cred set                       터미널에서 직접 입력 (Claude 에게 토큰을 넘기지 않는다)
"""
import argparse
import base64
import datetime as dt
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~/.config/find-doc")
CONFIG = os.path.join(HOME, "config.json")
CRED = os.path.join(HOME, "credentials")
IDX_DIR = os.path.join(HOME, "index")
IDX = os.path.join(IDX_DIR, "figma.jsonl")
META = os.path.join(IDX_DIR, "meta.json")
TEAMS = os.path.join(IDX_DIR, "teams.json")
PROGRESS = os.path.join(IDX_DIR, "progress.json")
HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(HERE)

DEFAULT_CONFIG = {
    "atlassian": {
        "jira_base": "",   # 예: https://<site>.atlassian.net  (setup 에서 입력)
        "conf_base": "",   # 예: https://<site>.atlassian.net/wiki
        "jira_projects": [],
        "conf_spaces": [],
    },
    "figma": {"enabled": False, "org_id": "", "org_name": "", "account": "", "focus_files": []},
    "extra_keywords": [],
    "default_scope": ["figma", "jira", "conf"],
}

BATCH = 40            # aside repl 1회 실행(120초 제한) 당 키워드 수
DELAY_MS = 1000       # 키워드 사이 간격
STALE_DAYS = 30       # 이 기간 안 보이면 stale
DROP_DAYS = 60        # 이 기간 안 보이면 인덱스에서 삭제
MAX_QUERIES = 400     # reindex 1회 검색 상한
MARK = "@@FD@@"
FIGMA_URL_RE = re.compile(
    r"https?://(?:www\.)?figma\.com/(design|file|proto|board|slides|deck|make)/([A-Za-z0-9]{10,})(?:/([^\s?#\"'<>)\]]*))?(?:\?[^\s\"'<>)\]]*)?")
STOP = {"copy", "untitled", "design", "file", "page", "new", "ver", "final", "draft", "test",
        "사본", "복사본", "최종", "수정", "작업", "작업공간", "공유", "모음", "and", "the", "for"}


# ---------- 공통 ----------

def out(obj):
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


def die(msg, code=1, **extra):
    out({"ok": False, "error": msg, **extra})
    sys.exit(code)


def now():
    return dt.datetime.now(dt.timezone.utc)


def today():
    return now().date().isoformat()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    if mode:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    user = load_json(CONFIG, {})
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def load_index():
    rows = {}
    try:
        with open(IDX, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    r = json.loads(line)
                    rows[r["key"]] = r
    except FileNotFoundError:
        pass
    return rows


def save_index(rows):
    os.makedirs(IDX_DIR, exist_ok=True)
    tmp = IDX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in sorted(rows.values(), key=lambda r: r.get("updated_at") or "", reverse=True):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, IDX)


def days_since(iso):
    if not iso:
        return 9999
    try:
        d = dt.date.fromisoformat(iso[:10])
    except ValueError:
        return 9999
    return (now().date() - d).days


def read_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [l.strip() for l in f if l.strip() and not l.startswith("#")]
    except FileNotFoundError:
        return []


def synonym_terms():
    """synonyms.md 의 '- 대표어: 동의어, 동의어' 줄에서 모든 단어."""
    terms = []
    for line in read_lines(os.path.join(SKILL_DIR, "synonyms.md")):
        m = re.match(r"^[-*]\s*(.+?)\s*:\s*(.+)$", line)
        if m:
            terms.append(m.group(1))
            terms += [t.strip() for t in m.group(2).split(",") if t.strip()]
    return terms


def uniq(seq):
    seen, res = set(), []
    for s in seq:
        k = s.strip().lower()
        if k and k not in seen:
            seen.add(k)
            res.append(s.strip())
    return res


# ---------- Aside / Figma ----------

def have_aside():
    return shutil.which("aside") is not None


def aside_js(js, timeout=170):
    """aside repl 에 JS 를 넣고 MARK 줄만 JSON 으로 돌려준다."""
    if not have_aside():
        die("aside CLI 가 없습니다. https://aside.com 에서 설치하면 Figma 인덱스를 쓸 수 있습니다.", code=3)
    try:
        p = subprocess.run([shutil.which("aside"), "repl"], input=js, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], "timeout"
    rows = []
    for line in (p.stdout or "").splitlines():
        i = line.find(MARK)
        if i >= 0:
            try:
                rows.append(json.loads(line[i + len(MARK):]))
            except json.JSONDecodeError:
                pass
    tail = "\n".join((p.stdout or "").splitlines()[-3:] + (p.stderr or "").splitlines()[-3:])
    return rows, tail


def js_prelude(tag):
    # 변수 이름은 REPL 세션 간 충돌을 피하려고 tag 를 붙인다
    return f"const fdTab{tag} = await openTab('https://www.figma.com/files/');\n"


def js_fetch(tag, expr_var, path_expr):
    return (f"const {expr_var} = await fdTab{tag}.evaluate(async (p) => {{\n"
            f"  try {{ const r = await fetch(p); const t = await r.text();\n"
            f"    let j = null; try {{ j = JSON.parse(t); }} catch (e) {{}}\n"
            f"    return {{ status: r.status, json: j, head: j ? null : t.slice(0, 120) }}; }}\n"
            f"  catch (e) {{ return {{ status: -1, err: String(e) }}; }}\n"
            f"}}, {path_expr});\n")


def figma_get(paths):
    """같은 탭에서 여러 경로를 GET. [{path,status,json}]"""
    tag = "G" + str(os.getpid())
    js = js_prelude(tag)
    for i, p in enumerate(paths):
        v = f"fdR{tag}_{i}"
        js += js_fetch(tag, v, json.dumps(p))
        js += f"console.log({json.dumps(MARK)} + JSON.stringify({{ path: {json.dumps(p)}, ...{v} }}));\n"
    js += f"await closeTab(fdTab{tag});\n"
    rows, tail = aside_js(js)
    if not rows:
        raise RuntimeError("Aside 로 Figma 를 열지 못했습니다. " + tail[-300:])
    return rows


def search_path(org, kw):
    q = urllib.parse.urlencode({
        "query": kw, "sort": "relevancy", "desc": "false", "is_global": "false",
        "org_id": org, "workspace_id": "", "current_org_id": org, "search_model_type": "files"})
    return "/api/search/full_results?" + q


def figma_search(org, keywords, on_result):
    """키워드 목록을 BATCH 단위로 검색. on_result(kw, status, items) 호출. 중단 사유 반환."""
    for b in range(0, len(keywords), BATCH):
        chunk = keywords[b:b + BATCH]
        tag = f"S{os.getpid()}_{b}"
        js = js_prelude(tag)
        js += f"const fdKws{tag} = {json.dumps(chunk, ensure_ascii=False)};\n"
        js += f"const fdOrg{tag} = {json.dumps(org)};\n"
        js += (
            f"for (const kw of fdKws{tag}) {{\n"
            f"  const qs = new URLSearchParams({{ query: kw, sort: 'relevancy', desc: 'false', is_global: 'false',"
            f" org_id: fdOrg{tag}, workspace_id: '', current_org_id: fdOrg{tag}, search_model_type: 'files' }});\n"
            f"  const r = await fdTab{tag}.evaluate(async (u) => {{\n"
            f"    try {{ const r = await fetch(u); if (r.status !== 200) return {{ status: r.status }};\n"
            f"      const j = await r.json(); const res = j && j.meta && j.meta.results;\n"
            f"      if (!Array.isArray(res)) return {{ status: 200, shape: false }};\n"
            f"      return {{ status: 200, items: res.map(x => {{ const m = x.model || {{}}; return {{\n"
            f"        key: m.key, name: m.name, url: m.url, editor_type: m.editor_type, team_id: m.team_id,\n"
            f"        folder_id: m.folder_id, updated_at: m.updated_at, created_at: m.created_at,\n"
            f"        trashed: !!(m.trashed_at || m.deleted_at), mq: x.matched_queries || [] }}; }}) }};\n"
            f"    }} catch (e) {{ return {{ status: -1, err: String(e) }}; }}\n"
            f"  }}, '/api/search/full_results?' + qs.toString());\n"
            f"  console.log({json.dumps(MARK)} + JSON.stringify({{ kw, ...r }}));\n"
            f"  if (r.status === 429) await sleep(30000); else if (r.status !== 200 || r.shape === false) break;\n"
            f"  else await sleep({DELAY_MS});\n"
            f"}}\n"
            f"await closeTab(fdTab{tag});\n")
        rows, tail = aside_js(js)
        if not rows:
            return f"aside 실행 실패: {tail}"
        for r in rows:
            st = r.get("status")
            if st in (401, 403):
                return "Figma 로그인이 필요합니다. Aside 브라우저에서 figma.com 에 로그인해 주세요."
            if st == 200 and r.get("shape") is False:
                return "Figma 내부 검색 API 응답 모양이 바뀌었습니다. figma-search 부분 수정이 필요합니다."
            if st != 200:
                continue
            on_result(r["kw"], r.get("items") or [])
    return None


def hit_kinds(mq):
    """matched_queries(예: page-name, frame-name, deep-search-text, fuzzy-name) → name/page/frame/text"""
    kinds = []
    for q in mq:
        kind = ("page" if q.startswith("page") else "frame" if q.startswith("frame")
                else "text" if q.startswith("deep-search") else "name" if "name" in q else "text")
        if kind not in kinds:
            kinds.append(kind)
    return kinds or ["text"]


def merge_item(rows, it, kw, teams, seen_day):
    key = it.get("key")
    if not key or it.get("trashed"):
        return False
    r = rows.get(key)
    is_new = r is None
    if is_new:
        r = {"key": key, "first_seen": seen_day, "source": "search", "hits": {}, "note": None}
        rows[key] = r
    r.update({
        "name": it.get("name") or r.get("name"),
        "url": it.get("url") or f"https://www.figma.com/design/{key}",
        "editor_type": it.get("editor_type") or r.get("editor_type"),
        "team_id": it.get("team_id") or r.get("team_id"),
        "team": teams.get(str(it.get("team_id")), r.get("team")),
        "folder_id": it.get("folder_id") or r.get("folder_id"),
        "updated_at": (it.get("updated_at") or r.get("updated_at") or "")[:10],
        "created_at": (it.get("created_at") or r.get("created_at") or "")[:10],
        "last_seen": seen_day,
    })
    r.setdefault("hits", {})[kw] = hit_kinds(it.get("mq") or [])
    return is_new


def name_tokens(name):
    toks = re.split(r"[^0-9A-Za-z가-힣]+", name or "")
    return [t for t in toks if len(t) >= 2 and not t.isdigit() and t.lower() not in STOP]


# ---------- 명령: doctor / config / cred ----------

def cred_load():
    e, t = os.environ.get("FIND_DOC_ATL_EMAIL"), os.environ.get("FIND_DOC_ATL_TOKEN")
    if e and t:
        return e, t
    c = load_json(CRED, {})
    return c.get("email"), c.get("token")


def cmd_cred(a):
    if a.action == "set":
        if not sys.stdin.isatty():
            die("터미널에서 직접 실행해 주세요: python3 " + os.path.abspath(__file__) + " cred set")
        email = input("Atlassian 이메일: ").strip()
        token = getpass.getpass("Atlassian API 토큰 (입력 내용은 안 보임): ").strip()
        if not email or not token:
            die("이메일과 토큰이 모두 필요합니다.")
        save_json(CRED, {"email": email, "token": token}, mode=0o600)
        print("저장했습니다:", CRED, file=sys.stderr)
    e, t = cred_load()
    out({"ok": bool(e and t), "credentials": bool(e and t), "path": CRED})


def cmd_config(a):
    cfg = load_config()
    if a.action == "set":
        try:
            val = json.loads(a.value)
        except (json.JSONDecodeError, TypeError):
            val = a.value
        node = cfg
        parts = a.key.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
        save_json(CONFIG, cfg)
    out({"ok": True, "config": cfg, "path": CONFIG})


def atl_request(base, path, params):
    if not base:
        raise RuntimeError("Atlassian 주소가 설정되지 않았습니다. /find-doc:setup 을 실행하세요.")
    e, t = cred_load()
    if not (e and t):
        raise RuntimeError("Atlassian 자격증명이 없습니다. 터미널에서 'finddoc.py cred set' 을 실행하세요.")
    url = base.rstrip("/") + path + "?" + urllib.parse.urlencode(params)
    auth = base64.b64encode(f"{e}:{t}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": "Basic " + auth, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def cmd_doctor(a):
    cfg = load_config()
    meta = load_json(META, {})
    zstd_ok = sys.version_info >= (3, 14) or shutil.which("zstd") is not None
    if not zstd_ok:
        try:
            import zstandard  # noqa: F401
            zstd_ok = True
        except ImportError:
            pass
    rep = {"ok": True, "config_path": CONFIG, "aside": have_aside(),
           "python": sys.version.split()[0], "zstd": zstd_ok,
           "figma": {"enabled": cfg["figma"]["enabled"], "org_id": cfg["figma"]["org_id"],
                     "org_name": cfg["figma"]["org_name"]},
           "index": {"files": len(load_index()), "indexed_at": meta.get("indexed_at"),
                     "age_days": days_since(meta.get("indexed_at")) if meta.get("indexed_at") else None,
                     "resumable": os.path.exists(PROGRESS)},
           "atlassian": {"credentials": all(cred_load()),
                         "jira_projects": cfg["atlassian"]["jira_projects"],
                         "conf_spaces": cfg["atlassian"]["conf_spaces"]}}
    if a.online:
        if rep["aside"]:
            try:
                r = figma_get(["/api/user/plans"])[0]
                rep["figma"]["login"] = r.get("status") == 200
            except RuntimeError as ex:
                rep["figma"]["login"] = False
                rep["figma"]["error"] = str(ex)[:300]
        if rep["atlassian"]["credentials"]:
            for svc, base, path in (("jira", cfg["atlassian"]["jira_base"], "/rest/api/3/myself"),
                                    ("conf", cfg["atlassian"]["conf_base"], "/rest/api/space")):
                try:
                    atl_request(base, path, {"limit": 1} if svc == "conf" else {})
                    rep["atlassian"][svc + "_ok"] = True
                except Exception as ex:  # noqa: BLE001
                    rep["atlassian"][svc + "_ok"] = False
                    rep["atlassian"][svc + "_error"] = str(ex)[:200]
    out(rep)


# ---------- 명령: Figma 설정 ----------

def cmd_figma_orgs(a):
    try:
        r = figma_get(["/api/user/plans"])[0]
    except RuntimeError as ex:
        die(str(ex))
    if r.get("status") != 200:
        die("Figma 로그인이 필요합니다. Aside 브라우저에서 figma.com 에 로그인해 주세요.", status=r.get("status"))
    plans = ((r.get("json") or {}).get("meta") or {}).get("plans") or []
    orgs = [{"org_id": p.get("plan_id"), "name": p.get("plan_name")} for p in plans if p.get("plan_type") == "org"]
    out({"ok": True, "orgs": orgs})


def cmd_figma_setup(a):
    try:
        r = figma_get([f"/api/orgs/{a.org}/teams"])[0]
    except RuntimeError as ex:
        die(str(ex))
    teams = {}
    if r.get("status") == 200:
        for t in (r.get("json") or {}).get("meta") or []:
            teams[str(t.get("id"))] = t.get("name")
    cfg = load_config()
    cfg["figma"].update({"enabled": True, "org_id": a.org, "org_name": a.name or cfg["figma"].get("org_name", "")})
    save_json(CONFIG, cfg)
    save_json(TEAMS, teams)
    out({"ok": True, "org_id": a.org, "teams": len(teams), "teams_status": r.get("status")})


# ---------- 명령: reindex ----------

def cmd_reindex(a):
    cfg = load_config()
    org = cfg["figma"]["org_id"]
    if not cfg["figma"]["enabled"] or not org:
        die("Figma 설정이 없습니다. /find-doc:setup 을 먼저 실행하세요.")
    teams = load_json(TEAMS, {})
    meta = load_json(META, {})
    rows = load_index()
    day = today()

    prog = load_json(PROGRESS, None)
    if prog and days_since(prog.get("started")) <= 1 and not a.restart:
        queue, done, run_id = prog["queue"], prog["done"], prog["started"]
        print(f"이전 인덱싱을 이어서 진행합니다 ({len(done)}개 완료).", file=sys.stderr)
    else:
        base = (read_lines(os.path.join(SKILL_DIR, "seed-keywords.txt")) + synonym_terms()
                + cfg.get("extra_keywords", []) + meta.get("keywords", []))
        queue, done, run_id = uniq(base), [], day
    cap = a.max_queries
    new_files = 0
    rounds = prog.get("rounds", 0) if prog else 0

    def on_result(kw, items):
        nonlocal new_files
        for it in items:
            if merge_item(rows, it, kw, teams, day):
                new_files += 1

    while True:
        todo = [k for k in queue if k not in done][: max(0, cap - len(done))]
        if not todo:
            break
        before = len(rows)
        for b in range(0, len(todo), BATCH):
            chunk = todo[b:b + BATCH]
            err = figma_search(org, chunk, on_result)
            done += chunk if not err else []
            save_index(rows)
            save_json(PROGRESS, {"started": run_id, "queue": queue, "done": done, "rounds": rounds})
            print(f"  {len(done)}/{min(len(queue), cap)} 키워드, 파일 {len(rows)}개", file=sys.stderr)
            if err:
                die(err, progress=PROGRESS, done=len(done), files=len(rows))
        rounds += 1
        grown = len(rows) - before
        # 파일명에서 새 키워드를 뽑아 다음 바퀴 (최대 2바퀴 추가, 새 파일 2% 미만이면 종료)
        if rounds > 2 or len(done) >= cap or grown < max(1, int(len(rows) * 0.02)):
            break
        known = {k.lower() for k in queue}
        extra = []
        for r in rows.values():
            for t in name_tokens(r.get("name")):
                if t.lower() not in known:
                    known.add(t.lower())
                    extra.append(t)
        if not extra:
            break
        queue += extra[:150]

    # 오래 안 보인 검색 출처 파일 정리
    for k in [k for k, r in rows.items() if r.get("source") == "search" and days_since(r.get("last_seen")) > DROP_DAYS]:
        del rows[k]
    save_index(rows)
    meta.update({"indexed_at": now().isoformat(timespec="seconds"), "files": len(rows),
                 "keywords": uniq(meta.get("keywords", []) + done), "org_id": org})
    save_json(META, meta)
    if os.path.exists(PROGRESS):
        os.remove(PROGRESS)
    out({"ok": True, "files": len(rows), "new_files": new_files, "queries": len(done), "index": IDX})


# ---------- 명령: figma-query ----------

_ASCII = re.compile(r"^[0-9a-z ._-]+$")


def has(k, text):
    """k(소문자)가 text(소문자)에 있는가. 영문·숫자 키워드는 단어 경계로 (MB 가 combo 에 걸리지 않게)."""
    if _ASCII.match(k):
        return re.search(r"(?<![0-9a-z])" + re.escape(k) + r"(?![0-9a-z])", text) is not None
    return k in text


def score_row(r, kws):
    name = (r.get("name") or "").lower()
    hits = {k.lower(): v for k, v in (r.get("hits") or {}).items()}
    s, why = 0.0, []
    for kw in kws:
        k = kw.lower()
        got = False
        if has(k, name):
            s += 3
            got = True
        kinds = hits.get(k, [])
        if "name" in kinds and not has(k, name):
            s += 2
            got = True
        if "page" in kinds or "frame" in kinds:
            s += 1.5
            got = True
        elif "text" in kinds:
            s += 0.7
            got = True
        if r.get("note") and has(k, r["note"].lower()):
            s += 2
            got = True
        if got:
            why.append(kw)
    if not why:
        return 0, why
    if re.search(r"기획|spec|정책", name):
        s += 1
    age = days_since(r.get("updated_at"))
    s += 1 if age <= 90 else 0.5 if age <= 365 else 0
    if r.get("source") == "manual":
        s += 1
    if days_since(r.get("last_seen")) > STALE_DAYS and r.get("source") == "search":
        s -= 2
    return round(s, 2), why


def compact(r, score=None, why=None):
    return {"key": r["key"], "name": r.get("name"), "url": r.get("url"), "type": r.get("editor_type"),
            "team": r.get("team"), "updated_at": r.get("updated_at"),
            "hit_keywords": list((r.get("hits") or {}).keys())[:12], "note": r.get("note"),
            "stale": days_since(r.get("last_seen")) > STALE_DAYS and r.get("source") == "search",
            "score": score, "matched": why}


def cmd_figma_query(a):
    cfg = load_config()
    rows = load_index()
    kws = uniq(a.keywords)
    live = {"used": False}
    meta = load_json(META, {})
    if a.live and cfg["figma"]["enabled"] and have_aside():
        teams = load_json(TEAMS, {})
        day = today()
        added = []
        # 인덱스가 한 번도 돌리지 않은 질문 단어를 우선 실시간 검색 (없으면 앞 2개로 새 파일 확인)
        known = {k.lower() for k in meta.get("keywords", [])}
        unknown = [k for k in uniq((a.must or []) + kws) if k.lower() not in known]  # 필수 맥락 단어 우선
        live_kws = unknown[:4] or kws[:2]

        def on_result(kw, items):
            for it in items:
                if merge_item(rows, it, kw, teams, day):
                    added.append(it.get("name"))
        err = figma_search(cfg["figma"]["org_id"], live_kws, on_result)
        save_index(rows)
        if not err and unknown:
            # 다음 reindex 부터 이 단어도 같이 돌린다
            meta["keywords"] = uniq(meta.get("keywords", []) + live_kws)
            save_json(META, meta)
        live = {"used": True, "keywords": live_kws, "error": err, "new_files": added}
    must = [m.lower() for m in (a.must or [])]
    scored = []
    for r in rows.values():
        if must:
            # 필수 맥락: 파일 이름에 있거나, 그 단어로 검색했을 때 이 파일이 걸렸어야 한다
            hk = {k.lower() for k in (r.get("hits") or {})}
            if not all(has(m, (r.get("name") or "").lower()) or m in hk for m in must):
                continue
        s, why = score_row(r, kws)
        if s > 0:
            scored.append((s, r, why))
    focus = {f["key"] for f in cfg["figma"].get("focus_files", [])}
    for i, (s, r, why) in enumerate(scored):
        if r["key"] in focus:
            scored[i] = (s + 2, r, why)
    scored.sort(key=lambda x: (-x[0], x[1].get("updated_at") or ""))
    layers = layer_query(kws, a.layer_limit, must)
    out({"ok": True, "keywords": kws, "must": must, "index_files": len(rows),
         "index_age_days": days_since(meta.get("indexed_at")) if meta.get("indexed_at") else None,
         "file_index_at": meta.get("indexed_at"),
         "live": live, "candidates": [dict(compact(r, s, w), focus=r["key"] in focus,
                                           layer_indexed_at=(meta.get("layers", {}).get(r["key"]) or {}).get("crawled_at"))
                                      for s, r, w in scored[: a.limit]],
         "layer_index": {"files": len(meta.get("layers", {}))}, "layer_candidates": layers})


# ---------- 지정 파일 (focus) + 레이어 인덱스 ----------

LAYER_DIR = os.path.join(IDX_DIR, "layers")
KEEP_TYPES = {"FRAME", "SECTION", "TEXT", "COMPONENT", "COMPONENT_SET", "GROUP", "SHAPE_WITH_TEXT", "STICKY"}
SAVE_BUDGET_MS = 100000     # aside repl 1회(120초 제한) 안에서 저장을 기다리는 시간


def node_url(key, node):
    return f"https://www.figma.com/design/{key}?node-id={node.replace(':', '-')}"


TEAM_RE = re.compile(r"figma\.com/files/(?:[^/]+/)?team/(\d+)")
FOLDER_RE = re.compile(r"figma\.com/files/(?:[^/]+/)?project/(\d+)")
CRAWL_TYPES = {"design"}  # .fig 로 저장·해석되는 종류 (FigJam·Slides 는 형식이 달라 제외)


def team_files(url):
    """팀 또는 프로젝트(폴더) 링크 → (출처 설명, 파일 목록). 팀 멤버여야 목록을 볼 수 있다."""
    m_team, m_folder = TEAM_RE.search(url), FOLDER_RE.search(url)
    if not (m_team or m_folder):
        raise RuntimeError("팀(…/files/…/team/<id>/…) 또는 프로젝트(…/project/<id>/…) 링크가 아닙니다.")
    if m_team:
        tid = m_team.group(1)
        r = figma_get([f"/api/teams/{tid}", f"/api/teams/{tid}/folders"])
        if r[1].get("status") != 200:
            raise RuntimeError(f"팀 폴더 목록을 볼 수 없습니다 (HTTP {r[1].get('status')}). 이 팀의 멤버인지 확인하세요.")
        tname = ((r[0].get("json") or {}).get("meta") or {}).get("name") or tid
        rows = ((r[1].get("json") or {}).get("meta") or {}).get("folder_rows") or []
        folders = [(f["id"], f.get("name") or f.get("path") or f["id"]) for f in rows
                   if not f.get("trashed_at") and not f.get("deleted_at")]
        src = {"kind": "team", "id": tid, "name": tname, "url": url}
    else:
        fid = m_folder.group(1)
        folders = [(fid, None)]
        src = {"kind": "project", "id": fid, "name": None, "url": url}
    files = []
    if folders:
        r = figma_get([f"/api/folders/{fid}/files" for fid, _ in folders])
        for (fid, fname), resp in zip(folders, r):
            if resp.get("status") != 200:
                print(f"  프로젝트 {fname or fid}: 볼 수 없음 (HTTP {resp.get('status')})", file=sys.stderr)
                continue
            meta = (resp.get("json") or {}).get("meta") or {}
            fname = fname or (meta.get("folder") or {}).get("name") or (meta.get("folder") or {}).get("path") or fid
            if src["kind"] == "project" and not src["name"]:
                src["name"] = fname
            for f in meta.get("files") or []:
                if f.get("trashed_at") or f.get("deleted_at") or f.get("source_file_key"):
                    continue  # 휴지통·삭제·브랜치 제외
                files.append({"key": f["key"], "name": f.get("name") or f["key"], "editor_type": f.get("editor_type"),
                              "updated_at": (f.get("updated_at") or "")[:10], "folder": fname,
                              "url": f"https://www.figma.com/design/{f['key']}"})
    return src, files


LOW_VALUE = [
    (re.compile(r"^untitled(\s*\(\d+\)|\s+\d+)?$", re.I), "제목 없음(Untitled)"),
    (re.compile(r"\(community\)", re.I), "커뮤니티 복사본"),
    (re.compile(r"\(copy\)|\bcopy\b|사본|복사본", re.I), "복사본"),
    (re.compile(r"백업|backup|보관함|archive", re.I), "백업·보관용"),
    (re.compile(r"^(test|테스트|연습|playground|sandbox)\b|\b(test|테스트)$", re.I), "테스트용"),
]


def low_value_reason(name):
    """이름만 봐서 검색에 쓸모없어 보이는 파일이면 그 이유, 아니면 None."""
    n = (name or "").strip()
    for rx, why in LOW_VALUE:
        if rx.search(n):
            return why
    return None


def sync_focus_teams(cfg, verbose=True):
    """등록된 팀·프로젝트의 파일 목록을 다시 받아 지정 파일에 반영한다 (새 파일 추가, 수정일 갱신)."""
    files = cfg["figma"].setdefault("focus_files", [])
    by_key = {f["key"]: f for f in files}
    added, skipped_types = [], 0
    for t in cfg["figma"].get("focus_teams", []):
        try:
            src, tf = team_files(t["url"])
        except RuntimeError as ex:
            print(f"  팀 {t.get('name')}: {ex}", file=sys.stderr)
            continue
        include = set(cfg["figma"].get("include_keys", []))
        excluded = {x["key"]: x for x in cfg["figma"].setdefault("excluded", [])}
        for f in tf:
            if f["editor_type"] not in CRAWL_TYPES:
                skipped_types += 1
                continue
            why = None if f["key"] in include else low_value_reason(f["name"])
            if why:
                excluded[f["key"]] = {"key": f["key"], "name": f["name"], "reason": why, "team": src["name"]}
                if f["key"] in by_key and by_key[f["key"]].get("team"):  # 팀에서 들어온 것만 뺀다 (직접 추가한 건 유지)
                    files.remove(by_key.pop(f["key"]))
                continue
            excluded.pop(f["key"], None)
            cur = by_key.get(f["key"])
            if cur:
                cur.update({"name": f["name"], "updated_at": f["updated_at"], "folder": f["folder"]})
            else:
                e = {"key": f["key"], "name": f["name"], "url": f["url"], "updated_at": f["updated_at"],
                     "folder": f["folder"], "team": src["name"]}
                files.append(e)
                by_key[f["key"]] = e
                added.append(f["name"])
        cfg["figma"]["excluded"] = list(excluded.values())
    save_json(CONFIG, cfg)
    if verbose and added:
        print(f"  팀에서 새 파일 {len(added)}개 추가", file=sys.stderr)
    if verbose and cfg["figma"].get("excluded"):
        print(f"  의미 없어 보이는 파일 {len(cfg['figma']['excluded'])}개는 제외 (focus list 로 확인, focus include <key> 로 되돌리기)",
              file=sys.stderr)
    return added, skipped_types


def cmd_focus(a):
    cfg = load_config()
    files = cfg["figma"].setdefault("focus_files", [])
    if a.action == "add":
        rows = load_index()
        added = []
        for u in a.urls:
            f = parse_figma_url(u)
            if not f:
                print(f"Figma 링크가 아니라서 건너뜀: {u}", file=sys.stderr)
                continue
            if any(x["key"] == f["key"] for x in files):
                continue
            name = (rows.get(f["key"]) or {}).get("name") or f["name"] or f["key"]
            files.append({"key": f["key"], "name": name, "url": f"https://www.figma.com/design/{f['key']}"})
            added.append(name)
        save_json(CONFIG, cfg)
        out({"ok": True, "added": added, "focus_files": files})
    elif a.action == "add-team":
        if not a.urls:
            die("팀 또는 프로젝트 링크가 필요합니다.")
        teams = cfg["figma"].setdefault("focus_teams", [])
        srcs = []
        for u in a.urls:
            try:
                src, tf = team_files(u)
            except RuntimeError as ex:
                die(str(ex), url=u)
            if not any(t["kind"] == src["kind"] and t["id"] == src["id"] for t in teams):
                teams.append(src)
            srcs.append({**src, "files": len(tf), "design_files": sum(f["editor_type"] in CRAWL_TYPES for f in tf)})
        added, skipped = sync_focus_teams(cfg, verbose=False)
        todo = len(added)  # noqa: F841
        ex = cfg["figma"].get("excluded", [])
        out({"ok": True, "sources": srcs, "added": len(added), "added_names": added[:30],
             "skipped_non_design": skipped, "focus_files": len(cfg["figma"]["focus_files"]),
             "excluded": len(ex), "excluded_files": [f"{x['name']} ({x['reason']})" for x in ex][:40],
             "excluded_hint": "필요한 파일이 빠졌으면 'focus include <file key>' 로 다시 넣을 수 있습니다.",
             "estimate_minutes": [todo * 1, todo * 3],
             "next": "crawl 을 실행하면 새로 추가된 파일을 하나씩 인덱싱합니다 (파일당 1~3분, 중간에 멈춰도 다시 실행하면 이어서)."})
    elif a.action == "include":
        inc = cfg["figma"].setdefault("include_keys", [])
        back = [x for x in cfg["figma"].get("excluded", []) if x["key"] in a.urls]
        for x in back:
            if x["key"] not in inc:
                inc.append(x["key"])
            if not any(f["key"] == x["key"] for f in files):
                files.append({"key": x["key"], "name": x["name"], "url": f"https://www.figma.com/design/{x['key']}",
                              "team": x.get("team")})
        cfg["figma"]["excluded"] = [x for x in cfg["figma"].get("excluded", []) if x["key"] not in a.urls]
        save_json(CONFIG, cfg)
        out({"ok": True, "included": [x["name"] for x in back]})
    elif a.action == "remove":
        cfg["figma"]["focus_files"] = [x for x in files if x["key"] not in a.urls]
        cfg["figma"]["focus_teams"] = [t for t in cfg["figma"].get("focus_teams", []) if t["id"] not in a.urls]
        save_json(CONFIG, cfg)
        out({"ok": True, "focus_files": cfg["figma"]["focus_files"]})
    else:
        lm = load_json(META, {}).get("layers", {})
        out({"ok": True, "focus_teams": cfg["figma"].get("focus_teams", []),
             "excluded": cfg["figma"].get("excluded", []),
             "focus_files": [dict(x, layers=(lm.get(x["key"]) or {}).get("layers")) for x in files]})


# Figma 가 자동으로 붙인 이름 (Frame 427320828, Group 3472520 …) — 검색에 쓸모없어 저장·표시에서 뺀다
AUTO_NAME = re.compile(r"^(Frame|Group|Auto layout|Section|Rectangle|Vector|Ellipse|Line|Polygon|Component|"
                       r"Instance|Image|Mask|Union|Subtract|Text|Container|Slice)\s*\d+$", re.I)


def clean_path(path):
    return " › ".join(p for p in path.split(" › ") if not AUTO_NAME.match(p))


def downloads_dir():
    return os.path.join(os.path.expanduser("~"), "Downloads")


_LOCK = threading.Lock()          # meta.json·config 쓰기, 다운로드 파일 선점
_PARSE_LOCK = threading.Lock()    # .fig 해석은 메모리를 많이 써서 한 번에 하나
_NAME_LOCKS = {}                  # 같은 이름 파일은 동시에 저장하지 않는다 (다운로드 이름이 겹침)
_CLAIMED = set()


def _norm(n):
    return re.sub(r"[^0-9a-z가-힣]+", "", (n or "").lower())


def find_saved_fig(after_ts, name):
    """다운로드 폴더에서 방금 저장된 '<파일명>( - Partial file saved …).fig' 를 이름으로 찾아 선점한다."""
    d = downloads_dir()
    want = _norm(name)
    best = None
    with _LOCK:
        for fn in os.listdir(d) if os.path.isdir(d) else []:
            if not fn.lower().endswith(".fig"):
                continue
            p = os.path.join(d, fn)
            if p in _CLAIMED or os.path.getmtime(p) < after_ts - 2:
                continue
            if want and not _norm(fn).startswith(want[:60]):
                continue
            mt = os.path.getmtime(p)
            if best is None or mt > best[0]:
                best = (mt, p)
        if best:
            _CLAIMED.add(best[1])
    return best[1] if best else None


def save_fig(f, tab_id=None):
    """Aside 로 .fig 로컬 사본을 저장하고 경로를 돌려준다. 같은 이름 파일은 동시에 저장하지 않는다."""
    with _LOCK:
        lk = _NAME_LOCKS.setdefault(_norm(f["name"]), threading.Lock())
    with lk:
        return _save_fig(f, tab_id)


class AsideMCP:
    """`aside mcp` 세션 하나. 같은 세션 안에서는 탭과 변수가 repl 호출 사이에 유지된다 (repl 한 번은 120초 제한)."""

    def __init__(self):
        if not have_aside():
            raise RuntimeError("aside CLI 가 없습니다.")
        self.p = subprocess.Popen([shutil.which("aside"), "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        self.n = 0
        self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                 "clientInfo": {"name": "find-doc", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _send(self, msg):
        self.p.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def _rpc(self, method, params):
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("aside mcp 연결이 끊겼습니다.")
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("id") == self.n:
                if "error" in r:
                    raise RuntimeError(str(r["error"])[:200])
                return r["result"]

    def repl(self, code):
        res = self._rpc("tools/call", {"name": "repl", "arguments": {"title": "find-doc", "code": code}})
        text = "\n".join(c.get("text", "") for c in res.get("content", []))
        rows = []
        for line in text.splitlines():
            i = line.find(MARK)
            if i >= 0:
                try:
                    rows.append(json.loads(line[i + len(MARK):]))
                except json.JSONDecodeError:
                    pass
        return rows, text[-300:]

    def alive(self):
        return self.p.poll() is None

    def close(self):
        try:
            self.p.stdin.close()
            self.p.terminate()
        except Exception:  # noqa: BLE001
            pass


_TLS = threading.local()
_MCPS = []
SAVE_TOTAL_S = 900   # 큰 파일 하나를 저장하는 데 기다리는 최대 시간 (repl 여러 번에 걸쳐)


def _mcp():
    m = getattr(_TLS, "m", None)
    if m is None or not m.alive():
        m = _TLS.m = AsideMCP()
        with _LOCK:
            _MCPS.append(m)
    return m


def close_mcps():
    for m in _MCPS:
        m.close()
    _MCPS.clear()


def _save_fig(f, tab_id=None):
    tpl = open(os.path.join(HERE, "save-fig.js"), encoding="utf-8").read()
    base = {"key": f["key"], "tabId": tab_id, "budgetMs": SAVE_BUDGET_MS, "mac": sys.platform == "darwin",
            "account": load_config()["figma"].get("account", "")}
    t0 = now().timestamp()

    def run(mode):
        js = tpl.replace("__FD_PARAMS__", json.dumps({**base, "mode": mode}, ensure_ascii=False))
        try:
            rows, tail = _mcp().repl(js)
        except RuntimeError as ex:
            return {"kind": "error", "error": f"aside 실행 실패: {ex}"}
        return next((r for r in rows if r.get("kind") in ("done", "error")), None) or \
            {"kind": "error", "error": f"aside 실행 실패: {tail}"}

    done = run("start")
    while done.get("kind") == "done" and done.get("state") == "pending":
        if now().timestamp() - t0 > SAVE_TOTAL_S:
            run("close")
            return None, f"{SAVE_TOTAL_S // 60}분 안에 저장이 끝나지 않았습니다."
        done = run("poll")
    if done["kind"] == "error":
        hint = ""
        if done.get("error") == "no-save-action":
            hint = (" — 자동으로 'Save local copy' 를 열지 못했습니다. Figma 에서 직접 메인 메뉴 › File › Save local copy 로 "
                    "받은 뒤 'crawl --key <file key> --fig <받은 .fig 경로>' 로 인덱싱하세요.")
        return None, f"Figma 저장 실패: {done.get('error')}{hint}"
    for _ in range(30):  # 다운로드 마무리 대기
        p = find_saved_fig(t0, f["name"])
        if p and not os.path.exists(p + ".crdownload"):
            return p, None
        import time as _t
        _t.sleep(1)
    return None, "다운로드 폴더에서 .fig 를 찾지 못했습니다."


CANVAS_FV = 106   # canvas 형식 버전 (.fig 머리의 fig-kiwi 버전과 같다)


def _iso(t):
    """'2026-11-16T05:13:30Z' / isoformat 문자열 → aware datetime (Python 3.9 호환)."""
    if not t:
        return None
    try:
        return dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None


def file_versions(keys):
    """Aside 세션으로 파일별 최신 버전(id, 실제 편집 시각)을 받는다. {key: {vid, edited_at} | {error}}"""
    res = {}
    keys = list(keys)
    for b in range(0, len(keys), 40):
        chunk = keys[b:b + 40]
        js = (f"const fdV = await openTab('https://www.figma.com/files/');\n"
              f"for (const key of {json.dumps(chunk)}) {{\n"
              f"  const r = await fdV.evaluate(async (k) => {{ try {{ const r = await fetch('/api/versions/' + k);\n"
              f"    if (r.status !== 200) return {{ status: r.status }};\n"
              f"    const v = ((await r.json()).meta || {{}}).versions || [];\n"
              f"    return v.length ? {{ status: 200, vid: v[0].id, edited_at: v[0].created_at }} : {{ status: 200, none: true }};\n"
              f"  }} catch (e) {{ return {{ status: -1, err: String(e) }}; }} }}, key);\n"
              f"  console.log({json.dumps(MARK)} + JSON.stringify({{ key, ...r }}));\n"
              f"}}\n"
              f"try {{ await closeTab(fdV); }} catch (e) {{}}\n")
        rows, tail = aside_js(js)
        for r in rows:
            if r.get("status") == 200 and r.get("vid"):
                res[r["key"]] = {"vid": r["vid"], "edited_at": r["edited_at"]}
            else:
                res[r["key"]] = {"error": f"버전 정보를 못 받음 (HTTP {r.get('status')})"}
    return res


def canvas_urls(pairs):
    """(key, vid) 여러 개의 canvas 서명 링크를 탭 하나로 받는다. {key: (url, error)}"""
    res = {}
    pairs = list(pairs)
    for b in range(0, len(pairs), 30):
        chunk = pairs[b:b + 30]
        js = (f"const fdC = await openTab('https://www.figma.com/files/');\n"
              f"for (const [k, v] of {json.dumps(chunk)}) {{\n"
              f"  const r = await fdC.evaluate(async ([k, v, fv]) => {{ try {{\n"
              # Range 를 붙이면 일부 파일은 저장소로 넘기지 않고 figma.com 이 직접 준다(쿠키 필요 → Python 에서 403).
              # 그래서 Range 없이 요청하고, 응답 머리(최종 주소)만 확인한 뒤 본문은 받지 않고 끊는다.
              f"    const ac = new AbortController();\n"
              f"    const r = await fetch(`/version/${{v}}/canvas?fk=${{k}}&fv=${{fv}}`, {{ signal: ac.signal }});\n"
              f"    const out = {{ status: r.status, url: r.url, redirected: r.redirected }};\n"
              f"    ac.abort();\n"
              f"    return out;\n"
              f"  }} catch (e) {{ return {{ status: -1, err: String(e) }}; }} }}, [k, v, {CANVAS_FV}]);\n"
              f"  console.log({json.dumps(MARK)} + JSON.stringify({{ key: k, ...r }}));\n"
              f"}}\n"
              f"try {{ await closeTab(fdC); }} catch (e) {{}}\n")
        rows, tail = aside_js(js)
        for r in rows:
            u = r.get("url") or ""
            if r.get("status") in (200, 206) and r.get("redirected") and "figma.com" not in u:
                res[r["key"]] = (u, None)  # 저장소(S3) 서명 링크: 쿠키 없이 받을 수 있다
            elif r.get("status") in (200, 202, 206):
                res[r["key"]] = (None, "via-browser")  # 오래된 파일은 Figma 가 직접 준다 → 브라우저에서 받아야 함
            else:
                res[r["key"]] = (None, f"canvas 링크를 못 받음 (HTTP {r.get('status')})")
        for k, _ in chunk:
            res.setdefault(k, (None, f"canvas 링크를 못 받음 ({tail[-80:]})"))
    return res


def canvas_url(key, vid):
    return canvas_urls([(key, vid)])[key]


def browser_canvas(key, vid, work):
    """로그인된 Aside 탭 안에서 canvas 를 받아 다운로드 폴더에 '<key>.canvas.fig' 로 저장시키고, 그 파일을 work 로 옮긴다."""
    name = f"{key}.canvas.fig"
    target = os.path.join(downloads_dir(), name)
    if os.path.exists(target):
        os.remove(target)
    js = (f"const fdB = await openTab('https://www.figma.com/files/');\n"
          f"const r = await fdB.evaluate(async ([k, v, fv, name]) => {{ try {{\n"
          f"  const r = await fetch(`/version/${{v}}/canvas?fk=${{k}}&fv=${{fv}}`, {{ headers: {{ Range: 'bytes=0-' }} }});\n"
          f"  if (!r.ok) return {{ status: r.status }};\n"
          f"  const b = await r.blob();\n"
          f"  const head = String.fromCharCode(...new Uint8Array(await b.slice(0, 8).arrayBuffer()));\n"
          f"  const a = document.createElement('a'); a.href = URL.createObjectURL(b); a.download = name; a.id = 'fdDl';\n"
          f"  a.textContent = '.'; a.style.cssText = 'position:fixed;left:0;top:0;z-index:2147483647';\n"
          f"  document.body.appendChild(a);\n"
          f"  return {{ status: r.status, size: b.size, head }};\n"
          f"}} catch (e) {{ return {{ status: -1, err: String(e) }}; }} }}, [{json.dumps(key)}, {json.dumps(vid)}, {CANVAS_FV}, {json.dumps(name)}]);\n"
          f"if (r.head === 'fig-kiwi') {{ await fdB.locator('#fdDl').click(); await sleep(4000); }}\n"
          f"console.log({json.dumps(MARK)} + JSON.stringify(r));\n"
          f"try {{ await closeTab(fdB); }} catch (e) {{}}\n")
    rows, tail = aside_js(js)
    r = rows[0] if rows else {}
    if r.get("head") != "fig-kiwi":
        return f"브라우저에서도 받지 못함 (HTTP {r.get('status')}, {r.get('err') or tail[-80:]})"
    for _ in range(60):
        if os.path.exists(target) and not os.path.exists(target + ".crdownload") and os.path.getsize(target) == r["size"]:
            shutil.move(target, work)
            return None
        import time as _t
        _t.sleep(1)
    return "브라우저 다운로드가 다운로드 폴더에 나타나지 않음"


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "find-doc"})
    with urllib.request.urlopen(req, timeout=600) as r, open(path + ".part", "wb") as fh:
        shutil.copyfileobj(r, fh, 1 << 20)
    os.replace(path + ".part", path)


def is_up_to_date(f, info, layers_meta=None):
    """마지막 인덱싱 뒤로 파일이 바뀌지 않았으면 True. 버전 기록의 실제 편집 시각을 시각 단위로 비교한다."""
    prev = (layers_meta if layers_meta is not None else load_json(META, {}).get("layers", {})).get(f["key"], {})
    crawled = _iso(prev.get("crawled_at"))
    if not prev.get("complete") or not crawled:
        return False
    edited = _iso((info or {}).get("edited_at"))
    if edited:
        return edited <= crawled
    return days_since(prev.get("crawled_at")) < 30  # 편집 시각을 모르면 30일마다 다시


def crawl_file(f, force, tab_id=None, fig_path=None, parse_pool=None, info=None):
    key = f["key"]
    if not force and is_up_to_date(f, info):
        return {"key": key, "name": f["name"], "skipped": "최근에 인덱싱했고 파일 수정이 없음"}
    t0 = now()
    os.makedirs(LAYER_DIR, exist_ok=True)
    work = os.path.join(LAYER_DIR, key + ".fig")
    if fig_path:  # 사용자가 직접 받은 .fig (아주 큰 파일용)
        shutil.copyfile(fig_path, work)
    else:
        err = "버전 정보 없음"
        if info and info.get("vid"):
            url, err = (info["url"], None) if info.get("url") else \
                ((None, info["url_error"]) if info.get("url_error") == "via-browser" else canvas_url(key, info["vid"]))
            for attempt in range(2):
                if not url:
                    break
                try:
                    download(url, work)
                    err = None
                    break
                except urllib.error.HTTPError as ex:
                    err = f"canvas 다운로드 실패: HTTP {ex.code}"
                    if ex.code == 403 and attempt == 0:
                        url, _ = canvas_url(key, info["vid"])  # 링크가 만료됐을 수 있어 한 번 새로 받는다
                        continue
                    break
                except Exception as ex:  # noqa: BLE001
                    err = f"canvas 다운로드 실패: {ex}"
                    break
            if err == "via-browser" or (err and ("403" in err or "202" in err)):
                err = browser_canvas(key, info["vid"], work)
                if err:
                    return {"key": key, "name": f["name"], "error": err}
        if err:
            # 대체 수단: 브라우저에서 Save local copy
            path, err2 = save_fig(f, tab_id)
            if err2:
                return {"key": key, "name": f["name"], "error": f"{err} / .fig 저장도 실패: {err2}"}
            shutil.move(path, work)  # 다운로드 폴더에 남기지 않는다
    size_mb = round(os.path.getsize(work) / 1e6, 1)
    dl_s = int((now() - t0).total_seconds())
    if parse_pool is not None:
        # 해석은 별도 프로세스에 맡기고 이 스레드는 바로 다음 파일을 받으러 간다
        return {"key": key, "name": f["name"], "fig_mb": size_mb, "download_seconds": dl_s,
                "pending": parse_pool.submit(parse_fig_to_index, key, f["name"], work)}
    with _PARSE_LOCK:
        r = parse_fig_to_index(key, f["name"], work)
    return finish_parse(r, size_mb, dl_s)


def parse_fig_to_index(key, name, work):
    """(별도 프로세스에서도 실행) .fig → 레이어 인덱스 jsonl. 결과 요약을 돌려준다."""
    import figfile
    t1 = now()
    try:
        rows = figfile.layers(work)
    except Exception as ex:  # noqa: BLE001
        bad = work + ".failed"
        os.replace(work, bad)  # 해석기 수정용으로 남긴다 (다음 성공 시 지움)
        return {"key": key, "name": name, "error": f".fig 해석 실패: {type(ex).__name__}: {str(ex)[:120]}",
                "kept_for_debug": bad}
    os.remove(work)
    if os.path.exists(work + ".failed"):
        os.remove(work + ".failed")
    tmp = os.path.join(LAYER_DIR, key + ".jsonl.tmp")
    kept = 0
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in rows:
            if r["type"] not in KEEP_TYPES or not r["name"] or AUTO_NAME.match(r["name"]):
                continue
            if r["type"] == "TEXT" and r["level"] > 12:
                continue
            fh.write(json.dumps({"key": key, "file": name, **r, "path": clean_path(r["path"])},
                                ensure_ascii=False) + "\n")
            kept += 1
    os.replace(tmp, os.path.join(LAYER_DIR, key + ".jsonl"))
    return {"key": key, "name": name, "nodes": len(rows), "pages": len({r["page_id"] for r in rows}),
            "layers": kept, "parse_seconds": int((now() - t1).total_seconds())}


def finish_parse(r, size_mb=None, dl_s=0):
    """해석 결과를 meta 에 기록하고 최종 결과 dict 로 만든다 (메인 프로세스에서만)."""
    if "error" in r:
        return r
    with _LOCK:
        import_layers(r["key"])
        _save_layer_meta(r["key"], r["name"], r["pages"], r["nodes"], r["layers"])
    r.update({"fig_mb": size_mb, "seconds": dl_s + r["parse_seconds"]})
    return r


def _save_layer_meta(key, name, pages, nodes, kept):
    meta = load_json(META, {})
    meta.setdefault("layers", {})[key] = {"name": name, "crawled_at": now().isoformat(timespec="seconds"),
                                          "pages": pages, "nodes": nodes,
                                          "layers": kept, "complete": True}
    save_json(META, meta)


class _Tee:
    """crawl 진행 상황을 stderr 와 ~/.config/find-doc/index/crawl.log 에 함께 쓴다 (진행 패널이 읽음)."""
    def __init__(self, stream, path):
        self.stream, self.fh = stream, open(path, "w", encoding="utf-8")

    def write(self, t):
        self.stream.write(t)
        self.fh.write(t)
        self.fh.flush()

    def flush(self):
        self.stream.flush()
        self.fh.flush()


def sweep_downloads(files, verbose=True):
    """시간 초과로 실패했지만 나중에 다운로드 폴더에 저장된 .fig 를 지정 파일과 이름으로 짝지어 인덱싱하고 지운다."""
    d = downloads_dir()
    if not os.path.isdir(d):
        return []
    lm = load_json(META, {}).get("layers", {})
    figs = [fn for fn in os.listdir(d) if fn.lower().endswith(".fig")]
    out_ = []
    for f in files:
        if (lm.get(f["key"]) or {}).get("complete") and not f.get("_force"):
            continue
        want = _norm(f["name"])
        if not want:
            continue
        hit = [fn for fn in figs if _norm(fn).startswith(want[:60])]
        if len(hit) != 1:  # 같은 이름이 여럿이면 어느 파일인지 몰라 건너뜀
            continue
        path = os.path.join(d, hit[0])
        r = crawl_file(f, True, None, path)
        if "layers" in r:
            os.remove(path)
            figs.remove(hit[0])
        if verbose:
            print(f"  [늦게 저장된 파일] {f['name']}: {r.get('error') or str(r.get('layers')) + '개 레이어'}",
                  file=sys.stderr, flush=True)
        out_.append(r)
    return out_


def cmd_crawl(a):
    os.makedirs(IDX_DIR, exist_ok=True)
    sys.stderr = _Tee(sys.stderr, os.path.join(IDX_DIR, "crawl.log"))
    cfg = load_config()
    if cfg["figma"].get("focus_teams") and not a.key and not a.fig:
        sync_focus_teams(cfg)
    files = cfg["figma"].get("focus_files", [])
    if a.key:
        files = [f for f in files if f["key"] in a.key]
    if not files:
        die("지정 파일이 없습니다. 'focus add <figma URL...>' 로 먼저 등록하세요.")
    if a.sweep:
        r = sweep_downloads(files)
        out({"ok": True, "picked_up": sum("layers" in x for x in r), "results": r})
        return
    if a.limit:
        files = files[: a.limit]
    infos = {}
    if not (a.fig or a.tab):
        print(f"  {len(files)}개 파일의 최신 편집 시각을 확인합니다…", file=sys.stderr, flush=True)
        infos = file_versions([f["key"] for f in files])
        lm = load_json(META, {}).get("layers", {})
        todo = [f for f in files if (a.force or not is_up_to_date(f, infos.get(f["key"]), lm))
                and infos.get(f["key"], {}).get("vid")]
        if todo:
            print(f"  바뀌었거나 아직 안 된 파일 {len(todo)}개의 내용 링크를 받습니다…", file=sys.stderr, flush=True)
            for k, (url, err) in canvas_urls([(f["key"], infos[f["key"]]["vid"]) for f in todo]).items():
                infos[k]["url"] = url
                infos[k]["url_error"] = err
    res, cnt = [], [0]
    workers = max(1, min(a.workers, 6)) if not (a.fig or a.tab) else 1
    pworkers = max(1, min(a.parse_workers, 6))

    def report(f, r):
        with _LOCK:
            cnt[0] += 1
            msg = r.get("error") or r.get("skipped") or f"{r.get('layers')}개 레이어 ({r.get('seconds')}초)"
            print(f"  [{cnt[0]}/{len(files)}] {f['name']}: {msg}", file=sys.stderr, flush=True)

    if workers == 1:
        for f in files:
            r = crawl_file(f, a.force, a.tab, a.fig, info=infos.get(f["key"]))
            report(f, r)
            res.append(r)
    else:
        from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
        print(f"  {len(files)}개 파일: 다운로드 탭 {workers}개 + 해석 프로세스 {pworkers}개", file=sys.stderr, flush=True)
        pending = []
        with ProcessPoolExecutor(pworkers) as pp:
            def dl(f):
                r = crawl_file(f, a.force, None, None, pp, info=infos.get(f["key"]))
                if "pending" in r:
                    fut, size_mb, dl_s = r.pop("pending"), r["fig_mb"], r["download_seconds"]
                    with _LOCK:
                        pending.append((f, fut, size_mb, dl_s))
                    print(f"    ↳ {f['name']}: 저장 완료 ({dl_s}초, {size_mb}MB) → 해석 대기열", file=sys.stderr, flush=True)
                    return None
                report(f, r)
                return r
            with ThreadPoolExecutor(workers) as ex:
                futs = [ex.submit(dl, f) for f in files]
                # 다운로드가 도는 동안 끝난 해석부터 바로 기록
                while True:
                    with _LOCK:
                        ready = [p for p in pending if p[1].done()]
                        for p in ready:
                            pending.remove(p)
                    for f, fut, size_mb, dl_s in ready:
                        try:
                            r = finish_parse(fut.result(), size_mb, dl_s)
                        except Exception as ex2:  # noqa: BLE001
                            r = {"key": f["key"], "name": f["name"], "error": f"해석 프로세스 오류: {ex2}"}
                        report(f, r)
                        res.append(r)
                    if all(x.done() for x in futs) and not pending:
                        break
                    import time as _t
                    _t.sleep(1)
                res += [x.result() for x in futs if x.result()]
    # 일시적인 이유(부하로 Aside 연결 끊김·시간 초과·화면 오류)로 실패한 파일은 한 번, 하나씩 다시 시도
    transient = re.compile(r"aside 실행 실패|120초|분 안에|detached|stale|timeout|다운로드 폴더에서|canvas 링크를 못 받음", re.I)
    retry = [r for r in res if "error" in r and transient.search(r["error"])]
    if retry and not (a.fig or a.tab):
        by_key = {f["key"]: f for f in files}
        print(f"  일시적 오류 {len(retry)}개를 하나씩 다시 시도합니다", file=sys.stderr, flush=True)
        for r in retry:
            f = by_key.get(r["key"])
            if not f:
                continue
            r2 = crawl_file(f, a.force, info=infos.get(f["key"]))
            print(f"  [재시도] {f['name']}: {r2.get('error') or r2.get('skipped') or str(r2.get('layers')) + '개 레이어'}",
                  file=sys.stderr, flush=True)
            res[res.index(r)] = r2
    if not (a.fig or a.tab):
        import time as _t
        _t.sleep(20)  # 시간 초과 뒤 늦게 끝나는 저장을 조금 기다린다
        late = {x["key"]: x for x in sweep_downloads([f for f in files if any(
            r.get("key") == f["key"] and "error" in r for r in res)])}
        res = [late.get(r.get("key"), r) if "error" in r and "layers" in late.get(r.get("key"), {}) else r for r in res]
    close_mcps()
    done = [r for r in res if "layers" in r]
    with _LOCK:
        meta = load_json(META, {})
        meta["last_crawl"] = {"at": now().isoformat(timespec="seconds"), "indexed": len(done),
                              "skipped": sum("skipped" in r for r in res),
                              "errors": [{"key": r.get("key"), "name": r.get("name"), "error": r["error"][:160]}
                                         for r in res if "error" in r]}
        save_json(META, meta)
    out({"ok": all("error" not in r for r in res), "indexed": len(done),
         "skipped": sum("skipped" in r for r in res), "errors": [r for r in res if "error" in r],
         "layers_total": sum(r["layers"] for r in done), "files": res if len(res) <= 10 else done[:10]})


LAYER_DB = os.path.join(IDX_DIR, "layers.db")


def _db():
    import sqlite3
    os.makedirs(IDX_DIR, exist_ok=True)
    con = sqlite3.connect(LAYER_DB, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS layers (key TEXT, file TEXT, page TEXT, page_id TEXT, node TEXT,
                   name TEXT, type TEXT, level INTEGER, path TEXT, text TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS layers_key ON layers(key)")
    # 검색 전용 좁은 테이블: 이름+텍스트만 (긴 경로·본문을 같이 훑지 않게). id = layers.rowid
    con.execute("CREATE TABLE IF NOT EXISTS lsearch (id INTEGER PRIMARY KEY, nt TEXT)")
    con.execute("PRAGMA mmap_size=4000000000")
    con.execute("PRAGMA cache_size=-200000")
    con.execute("CREATE TABLE IF NOT EXISTS pages (key TEXT, file TEXT, page TEXT, page_id TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS pages_key ON pages(key)")
    return con


def import_layers(key):
    """해석 결과 <key>.jsonl 을 SQLite 로 옮기고 jsonl 은 지운다 (같은 파일의 이전 행은 교체)."""
    path = os.path.join(LAYER_DIR, key + ".jsonl")
    if not os.path.exists(path):
        return 0
    con = _db()
    n = 0
    with con:
        con.execute("DELETE FROM lsearch WHERE id IN (SELECT rowid FROM layers WHERE key = ?)", (key,))
        con.execute("DELETE FROM layers WHERE key = ?", (key,))
        con.execute("DELETE FROM pages WHERE key = ?", (key,))
        pages = {}
        batch = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                pages.setdefault(r["page_id"], (r["key"], r["file"], r["page"], r["page_id"]))
                batch.append((r["key"], r["file"], r["page"], r["page_id"], r["node"], r["name"], r.get("type"),
                              r.get("level", 0), r["path"], r.get("text") or ""))
                if len(batch) >= 20000:
                    con.executemany("INSERT INTO layers VALUES (?,?,?,?,?,?,?,?,?,?)", batch)
                    n += len(batch)
                    batch = []
        if batch:
            con.executemany("INSERT INTO layers VALUES (?,?,?,?,?,?,?,?,?,?)", batch)
            n += len(batch)
        con.executemany("INSERT INTO pages VALUES (?,?,?,?)", list(pages.values()))
        con.execute("INSERT INTO lsearch (id, nt) SELECT rowid, lower(substr(name || ' ' || text, 1, 300)) "
                    "FROM layers WHERE key = ?", (key,))
    con.close()
    os.remove(path)
    return n


def migrate_layer_jsonl():
    """예전 버전이 남긴 layers/*.jsonl 을 한 번 SQLite 로 옮기고, 검색 테이블이 없던 DB 는 채운다."""
    if os.path.exists(LAYER_DB):
        con = _db()
        if con.execute("SELECT 1 FROM lsearch LIMIT 1").fetchone() is None and \
                con.execute("SELECT 1 FROM layers LIMIT 1").fetchone() is not None:
            print("  검색 테이블을 만드는 중… (한 번만)", file=sys.stderr, flush=True)
            with con:
                con.execute("INSERT INTO lsearch (id, nt) SELECT rowid, lower(substr(name || ' ' || text, 1, 300)) "
                            "FROM layers")
        con.close()
    if not os.path.isdir(LAYER_DIR):
        return
    for fn in sorted(os.listdir(LAYER_DIR)):
        if fn.endswith(".jsonl"):
            print(f"  레이어 인덱스 변환 중: {fn}", file=sys.stderr, flush=True)
            import_layers(fn[: -len(".jsonl")])


def _like(k):
    return "%" + k.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def layer_query(kws, limit, must=None):
    migrate_layer_jsonl()
    if not os.path.exists(LAYER_DB):
        return []
    ks = [k.lower() for k in kws]
    must = [m.lower() for m in (must or [])]
    con = _db()
    hits = []
    # 페이지 자체도 후보
    q = "SELECT key, file, page, page_id FROM pages WHERE " + " OR ".join(["page LIKE ? ESCAPE '\\'"] * len(ks))
    for key, file, page, pid in con.execute(q, [_like(k) for k in ks]):
        pn = page.lower()
        pw = [k for k in ks if has(k, pn)]
        if pw and all(has(m, pn) for m in must):
            s = 3 * len(pw) + (3 if len(pw) == len(ks) and len(ks) > 1 else 0) + 1.5
            hits.append((round(s, 2), {"key": key, "file": file, "page": page, "page_id": pid, "node": pid,
                                       "name": page, "type": "Page", "level": -1, "path": page}, pw))
    # 레이어: 이름·텍스트에 키워드가 하나라도 있는 행만 (경로 전체를 훑지 않는다)
    # 1단계: 좁은 검색 테이블에서 "몇 개의 질문 단어를 담았나" 로 점수 매겨 상위만 (상세 조회를 줄인다)
    hit = " + ".join(["(s.nt LIKE ? ESCAPE '\\')"] * len(ks))
    pre = (f"SELECT s.id, ({hit}) AS c FROM lsearch s WHERE c > 0 "
           f"ORDER BY c DESC, length(s.nt) ASC LIMIT 5000")
    ids = [r[0] for r in con.execute(pre, [_like(k) for k in ks])]
    cols = "key, file, page, page_id, node, name, type, level, path, text"
    if not ids:
        ids = [-1]
    sql = f"SELECT {cols} FROM layers WHERE rowid IN ({','.join('?' * len(ids))})"
    args = ids
    for row in con.execute(sql, args):
        r = dict(zip(cols.split(", "), row))
        if AUTO_NAME.match(r["name"]):
            continue
        name = (r["name"] + " " + (r.get("text") or "")).lower()
        path = r["path"].lower()
        if must and not all(has(m, path) or has(m, name) for m in must):
            continue  # 필수 맥락(페이지·상위 프레임·이름)에 없는 레이어는 제외
        s, in_name, in_path = 0.0, [], []
        for k in ks:
            if has(k, name):
                s += 3
                in_name.append(k)
            elif has(k, path):
                s += 1.5  # 상위 페이지·프레임이 맥락을 준다
                in_path.append(k)
        why = in_name + in_path
        if not in_name:
            continue
        if len(why) == len(ks) and len(ks) > 1:
            s += 3  # 질문 단어를 모두 덮음
        if len(ks) > 1 and has(" ".join(ks), name):
            s += 3  # 질문 구절이 이름에 그대로
        if r.get("type") in ("FRAME", "SECTION", "COMPONENT", "COMPONENT_SET"):
            s += 1
        elif r.get("type") == "TEXT" and len(r["name"]) > 60:
            s -= 1.5  # 긴 본문 텍스트보다 제목·프레임을 우선
        s -= 0.15 * min(r.get("level") or 0, 10)  # 얕은(대표) 노드 우선
        hits.append((round(s, 2), r, why))
    con.close()
    hits.sort(key=lambda x: (-x[0], x[1].get("level") or 0))
    lm = load_json(META, {}).get("layers", {})
    kept, res, same = [], [], set()
    for s, r, why in hits:
        cp = (r["key"], clean_path(r["path"]))
        if cp in same:
            continue  # 같은 경로의 사본 프레임은 하나만
        same.add(cp)
        if any(r["key"] == k["key"] and r["path"].startswith(k["path"] + " › ") and set(why) <= set(k["why"])
               for k in kept if k["type"] != "Page"):
            continue
        kept.append({"key": r["key"], "path": r["path"], "why": why, "type": r.get("type")})
        res.append({"file": r["file"], "key": r["key"], "page": r["page"], "name": r["name"], "type": r["type"],
                    "path": clean_path(r["path"])[:200], "url": node_url(r["key"], r["node"]), "score": s,
                    "matched": why, "indexed_at": (lm.get(r["key"]) or {}).get("crawled_at")})
        if len(res) >= limit:
            break
    return res


# ---------- 명령: status ----------

def cmd_status(a):
    """무엇이, 언제 기준으로 인덱싱돼 있는지."""
    cfg = load_config()
    meta = load_json(META, {})
    lm = meta.get("layers", {})
    focus = cfg["figma"].get("focus_files", [])
    rows = load_index()
    files = []
    for f in focus:
        m = lm.get(f["key"]) or {}
        files.append({"key": f["key"], "name": f["name"], "team": f.get("team"), "folder": f.get("folder"),
                      "indexed_at": m.get("crawled_at"), "layers": m.get("layers"), "pages": m.get("pages")})
    stale = None
    if a.online and focus:
        vers = file_versions([f["key"] for f in focus])
        stale = []
        for f in files:
            v = vers.get(f["key"]) or {}
            f["edited_at"] = v.get("edited_at")
            e, c = _iso(v.get("edited_at")), _iso(f["indexed_at"])
            if not c or (e and e > c):
                stale.append({"name": f["name"], "edited_at": v.get("edited_at"), "indexed_at": f["indexed_at"]})
    done = [f for f in files if f["indexed_at"]]
    times = sorted(f["indexed_at"] for f in done)
    db_mb = round(os.path.getsize(LAYER_DB) / 1e6) if os.path.exists(LAYER_DB) else 0
    out({
        "ok": True,
        "file_index": {"files": len(rows), "indexed_at": meta.get("indexed_at"),
                       "age_days": days_since(meta.get("indexed_at")) if meta.get("indexed_at") else None,
                       "keywords": len(meta.get("keywords", []))},
        "layer_index": {"focus_files": len(focus), "indexed_files": len(done),
                        "not_indexed": [f["name"] for f in files if not f["indexed_at"]][:30],
                        "layers_total": sum(f["layers"] or 0 for f in done),
                        "oldest": times[0] if times else None, "newest": times[-1] if times else None,
                        "db_mb": db_mb},
        "teams": [{"name": t.get("name"), "kind": t.get("kind"), "url": t.get("url")}
                  for t in cfg["figma"].get("focus_teams", [])],
        "excluded": [f"{x['name']} ({x['reason']})" for x in cfg["figma"].get("excluded", [])],
        "last_crawl": meta.get("last_crawl"),
        "stale": stale,
        "files": sorted(files, key=lambda f: f["indexed_at"] or "")[: a.limit],
        "atlassian": {"jira_projects": cfg["atlassian"]["jira_projects"], "conf_spaces": cfg["atlassian"]["conf_spaces"],
                      "note": "Jira·Confluence 는 인덱스 없이 검색할 때마다 실시간으로 조회"},
    })


# ---------- 명령: export / import ----------
# 한 사람이 인덱싱한 결과를 zip 하나로 넘겨, 다른 사람은 Figma 를 다시 받지 않고 그대로 쓴다.
# 담는 것: 파일 목록(figma.jsonl), 레이어 DB(검색 테이블 lsearch 는 받는 쪽에서 다시 만든다), 지정 파일·팀, 팀 이름표.
# 담지 않는 것: Atlassian 주소·자격증명, 개인 설정.

EXPORT_FORMAT = 1
LAYER_COLS = "key, file, page, page_id, node, name, type, level, path, text"


def cmd_export(a):
    import sqlite3
    import zipfile
    migrate_layer_jsonl()
    cfg, meta = load_config(), load_json(META, {})
    lm = {k: v for k, v in meta.get("layers", {}).items() if v.get("complete")}
    path = os.path.abspath(os.path.expanduser(a.out or os.path.join(downloads_dir(), f"find-doc-index-{today()}.zip")))
    tmp_db = os.path.join(IDX_DIR, "export.tmp.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    if lm and os.path.exists(LAYER_DB):
        print("  레이어 DB 를 복사하는 중…", file=sys.stderr, flush=True)
        con = sqlite3.connect(tmp_db)
        con.execute("ATTACH ? AS s", (LAYER_DB,))
        con.execute(f"CREATE TABLE layers AS SELECT {LAYER_COLS} FROM s.layers")
        con.execute("CREATE TABLE pages AS SELECT key, file, page, page_id FROM s.pages")
        con.commit()
        con.close()
    manifest = {"format": EXPORT_FORMAT, "exported_at": now().isoformat(timespec="seconds"),
                "org_id": cfg["figma"].get("org_id"), "org_name": cfg["figma"].get("org_name"),
                "indexed_at": meta.get("indexed_at"), "layers": lm,
                "focus_files": cfg["figma"].get("focus_files", []),
                "focus_teams": cfg["figma"].get("focus_teams", []),
                "teams": load_json(TEAMS, None)}
    print("  압축하는 중… (레이어 DB 가 크면 몇 분 걸려요)", file=sys.stderr, flush=True)
    part = path + ".part"
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        if os.path.exists(IDX):
            z.write(IDX, "figma.jsonl")
        if os.path.exists(tmp_db):
            z.write(tmp_db, "layers.db")
    os.replace(part, path)
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    out({"ok": True, "path": path, "size_mb": round(os.path.getsize(path) / 1e6),
         "files": len(load_index()), "layer_files": len(lm),
         "layers": sum(v.get("layers") or 0 for v in lm.values())})


def cmd_import(a):
    import sqlite3
    import zipfile
    src = os.path.abspath(os.path.expanduser(a.path))
    if not os.path.isfile(src) or not zipfile.is_zipfile(src):
        die(f"zip 파일이 아닙니다: {src}")
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        if "manifest.json" not in names:
            die("find-doc export 로 만든 파일이 아닙니다 (manifest.json 없음)")
        man = json.loads(z.read("manifest.json"))
        if man.get("format") != EXPORT_FORMAT:
            die(f"지원하지 않는 형식입니다 (format={man.get('format')}). find-doc 을 업데이트하세요")
        cfg = load_config()
        warn = None
        if cfg["figma"].get("org_id") and man.get("org_id") and cfg["figma"]["org_id"] != man["org_id"]:
            warn = f"내 Figma 조직({cfg['figma'].get('org_name')})과 다른 조직({man.get('org_name')})의 인덱스예요"

        # 1) 파일 목록: 처음 보는 파일은 추가, 겹치면 더 최근에 확인된 쪽 (내 메모·수동 등록은 유지)
        rows, added, updated = load_index(), 0, 0
        if "figma.jsonl" in names:
            for line in z.read("figma.jsonl").decode("utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                old = rows.get(r["key"])
                if old is None:
                    rows[r["key"]] = r
                    added += 1
                elif (r.get("last_seen") or "") > (old.get("last_seen") or ""):
                    if old.get("note") and not r.get("note"):
                        r["note"] = old["note"]
                    if old.get("source") == "manual":
                        r["source"] = "manual"
                    rows[r["key"]] = r
                    updated += 1
            save_index(rows)

        # 2) 레이어: 내 것보다 나중에 인덱싱된 파일만 통째로 교체 (--force 면 전부)
        meta = load_json(META, {})
        lm = meta.setdefault("layers", {})
        take = [k for k, v in man.get("layers", {}).items()
                if a.force or (v.get("crawled_at") or "") > ((lm.get(k) or {}).get("crawled_at") or "")]
        n_layers = 0
        if take and "layers.db" in names:
            migrate_layer_jsonl()
            tmp_db = os.path.join(IDX_DIR, "import.tmp.db")
            print(f"  레이어 DB 를 푸는 중… ({len(take)}개 파일)", file=sys.stderr, flush=True)
            with z.open("layers.db") as fi, open(tmp_db, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
            try:
                con = _db()
                con.execute("ATTACH ? AS b", (tmp_db,))
                con.execute("CREATE TEMP TABLE t (key TEXT PRIMARY KEY)")
                con.executemany("INSERT INTO t VALUES (?)", [(k,) for k in take])
                sel = "key IN (SELECT key FROM t)"
                with con:
                    con.execute(f"DELETE FROM lsearch WHERE id IN (SELECT rowid FROM layers WHERE {sel})")
                    con.execute(f"DELETE FROM layers WHERE {sel}")
                    con.execute(f"DELETE FROM pages WHERE {sel}")
                    n_layers = con.execute(f"INSERT INTO layers ({LAYER_COLS}) SELECT {LAYER_COLS} FROM b.layers "
                                           f"WHERE {sel}").rowcount
                    con.execute(f"INSERT INTO pages SELECT key, file, page, page_id FROM b.pages WHERE {sel}")
                    con.execute("INSERT INTO lsearch (id, nt) SELECT rowid, lower(substr(name || ' ' || text, 1, 300)) "
                                f"FROM layers WHERE {sel}")
                con.execute("DETACH b")
                con.close()
            finally:
                os.remove(tmp_db)
            for k in take:
                lm[k] = man["layers"][k]
        if (man.get("indexed_at") or "") > (meta.get("indexed_at") or ""):
            meta["indexed_at"] = man["indexed_at"]
        save_json(META, meta)

    # 3) 지정 파일·팀: 없는 것만 보탠다 (내가 제외한 파일은 다시 넣지 않는다)
    user = load_json(CONFIG, {})
    fig = user.setdefault("figma", {})
    ff = fig.setdefault("focus_files", [])
    skip = {f["key"] for f in ff} | {x["key"] for x in fig.get("excluded", [])}
    new_focus = [f for f in man.get("focus_files", []) if f["key"] not in skip]
    ff.extend(new_focus)
    ft = fig.setdefault("focus_teams", [])
    have = {t.get("url") for t in ft}
    ft.extend(t for t in man.get("focus_teams", []) if t.get("url") not in have)
    save_json(CONFIG, user)
    if man.get("teams") and not os.path.exists(TEAMS):
        save_json(TEAMS, man["teams"])

    out({"ok": True, "from": {"exported_at": man.get("exported_at"), "org_name": man.get("org_name")},
         "file_index": {"added": added, "updated": updated, "total": len(rows)},
         "layer_index": {"replaced_files": len(take), "kept_mine": len(man.get("layers", {})) - len(take),
                         "layers": n_layers},
         "focus_files_added": len(new_focus), "warning": warn})


# ---------- 명령: add ----------

def parse_figma_url(u):
    m = FIGMA_URL_RE.search(u)
    if not m:
        return None
    slug = urllib.parse.unquote(m.group(3) or "").replace("-", " ").strip()
    node = urllib.parse.parse_qs(urllib.parse.urlparse(m.group(0)).query).get("node-id", [None])[0]
    return {"kind": m.group(1), "key": m.group(2), "name": slug or None, "node": node, "url": m.group(0)}


def cmd_add(a):
    f = parse_figma_url(a.url)
    if not f:
        die("Figma 링크 형식이 아닙니다.")
    rows = load_index()
    r = rows.get(f["key"]) or {"key": f["key"], "first_seen": today(), "hits": {}, "source": "manual"}
    r.update({"name": r.get("name") or f["name"] or f["key"], "url": r.get("url") or f["url"].split("?")[0],
              "note": " ".join(a.note) or r.get("note"), "last_seen": today()})
    if r.get("source") != "search":
        r["source"] = "manual"
    rows[f["key"]] = r
    save_index(rows)
    out({"ok": True, "entry": compact(r)})


# ---------- 명령: atl-search (Jira·Confluence) ----------

def adf_text(node, acc, urls):
    if isinstance(node, dict):
        if node.get("type") == "text":
            acc.append(node.get("text", ""))
            for mk in node.get("marks") or []:
                href = (mk.get("attrs") or {}).get("href")
                if href:
                    urls.append(href)
        url = (node.get("attrs") or {}).get("url")
        if url:
            urls.append(url)
        for c in node.get("content") or []:
            adf_text(c, acc, urls)
    elif isinstance(node, list):
        for c in node:
            adf_text(c, acc, urls)


def snippet(text, kws, width=160):
    text = re.sub(r"\s+", " ", text or "").strip()
    low = text.lower()
    for kw in kws:
        i = low.find(kw.lower())
        if i >= 0:
            s = max(0, i - width // 2)
            return ("…" if s else "") + text[s:s + width] + ("…" if s + width < len(text) else "")
    return text[:width]


def figma_links(urls_or_text):
    found = {}
    for u in urls_or_text:
        for m in FIGMA_URL_RE.finditer(u or ""):
            f = parse_figma_url(m.group(0))
            if f:
                found.setdefault(f["key"], f)
    return list(found.values())


def jql_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def cmd_atl_search(a):
    cfg = load_config()
    at = cfg["atlassian"]
    scope = [s.strip() for s in a.scope.split(",")]
    kws = uniq(a.kw or [a.query])
    res = {"ok": True, "query": a.query, "keywords": kws, "jira": [], "confluence": [], "errors": []}

    index = load_index()

    def name_links(links):
        for f in links:
            r = index.get(f["key"])
            if r:
                f["name"] = r.get("name")
                f["team"] = r.get("team")
        return links

    if "jira" in scope:
        projects = [p for p in (a.jira or ",".join(at["jira_projects"])).split(",") if p]
        pre = f"project in ({','.join(projects)}) AND " if projects else ""
        wild = lambda kw: jql_quote(kw + "*") if " " not in kw else jql_quote(kw)  # noqa: E731
        # 제목에 걸린 이슈를 먼저, 본문·댓글에 걸린 이슈로 나머지를 채운다 (최신순에 묻히지 않게)
        jqls = [pre + "(" + " OR ".join(f"summary ~ {wild(k)}" for k in kws[:6]) + ") ORDER BY updated DESC",
                pre + "(" + " OR ".join(f"text ~ {wild(k)}" for k in kws[:6]) + ") ORDER BY updated DESC"]
        try:
            issues, seen = [], set()
            for jql in jqls:
                j = atl_request(at["jira_base"], "/rest/api/3/search/jql",
                                {"jql": jql, "maxResults": a.limit,
                                 "fields": "summary,status,updated,description,issuetype"})
                for it in j.get("issues", []):
                    if it["key"] not in seen and len(issues) < a.limit:
                        seen.add(it["key"])
                        issues.append(it)
            for it in issues:
                fl = it.get("fields") or {}
                acc, urls = [], []
                adf_text(fl.get("description"), acc, urls)
                body = " ".join(acc)
                res["jira"].append({
                    "id": it["key"], "type": "jira", "title": fl.get("summary"),
                    "url": at["jira_base"].rstrip("/") + "/browse/" + it["key"],
                    "status": (fl.get("status") or {}).get("name"),
                    "issuetype": (fl.get("issuetype") or {}).get("name"),
                    "updated": (fl.get("updated") or "")[:10],
                    "title_hit": any(k.lower() in (fl.get("summary") or "").lower() for k in kws),
                    "snippet": snippet(body, kws), "figma_links": name_links(figma_links(urls + [body]))})
        except Exception as ex:  # noqa: BLE001
            res["errors"].append({"source": "jira", "error": str(ex)[:300], "jql": jqls})

    if "conf" in scope:
        spaces = [s for s in (a.conf or ",".join(at["conf_spaces"])).split(",") if s]
        pre = ("space in (" + ",".join(jql_quote(x) for x in spaces) + ") AND ") if spaces else ""
        # 제목에 걸린 페이지를 먼저, 본문에 걸린 페이지로 나머지를 채운다 (최신순에 묻히지 않게)
        cqls = [pre + "type = page AND (" + " AND ".join(f"title ~ {jql_quote(k)}" for k in kws[:4]) + ") ORDER BY lastmodified DESC",
                pre + "type = page AND (" + " OR ".join(f"title ~ {jql_quote(k)}" for k in kws[:6]) + ") ORDER BY lastmodified DESC",
                pre + "type = page AND (" + " AND ".join(f"text ~ {jql_quote(k)}" for k in kws[:4]) + ") ORDER BY lastmodified DESC",
                pre + "type = page AND (" + " OR ".join(f"text ~ {jql_quote(k)}" for k in kws[:6]) + ") ORDER BY lastmodified DESC"]
        cql = cqls
        try:
            results, seen = [], set()
            for q in cqls:
                if len(results) >= a.limit:
                    break
                j = atl_request(at["conf_base"], "/rest/api/content/search",
                                {"cql": q, "limit": a.limit, "expand": "body.storage,version,space"})
                for it in j.get("results", []):
                    if it.get("id") not in seen and len(results) < a.limit:
                        seen.add(it.get("id"))
                        results.append(it)
            j = {"results": results}
            for it in j.get("results", []):
                html = ((it.get("body") or {}).get("storage") or {}).get("value", "")
                text = re.sub(r"<[^>]+>", " ", html)
                res["confluence"].append({
                    "id": it.get("id"), "type": "confluence", "title": it.get("title"),
                    "url": at["conf_base"].rstrip("/") + ((it.get("_links") or {}).get("webui") or ""),
                    "space": (it.get("space") or {}).get("key"),
                    "updated": ((it.get("version") or {}).get("when") or "")[:10],
                    "title_hit": any(k.lower() in (it.get("title") or "").lower() for k in kws),
                    "snippet": snippet(text, kws), "figma_links": name_links(figma_links([html]))})
        except Exception as ex:  # noqa: BLE001
            res["errors"].append({"source": "confluence", "error": str(ex)[:300], "cql": cql})
    out(res)


def cmd_atl_list(a):
    """setup 용: 접근 가능한 Jira 프로젝트 / Confluence 스페이스 목록 (최근 활동 순)"""
    at = load_config()["atlassian"]
    try:
        if a.what == "jira":
            j = atl_request(at["jira_base"], "/rest/api/3/project/search",
                            {"maxResults": 100, "orderBy": "-lastIssueUpdatedTime", "expand": "insight"})
            items = [{"key": p["key"], "name": p["name"],
                      "last_update": ((p.get("insight") or {}).get("lastIssueUpdateTime") or "")[:10]}
                     for p in j.get("values", [])]
        else:
            j = atl_request(at["conf_base"], "/api/v2/spaces", {"limit": 250, "type": "global", "status": "current"})
            items = [{"key": s["key"], "name": s["name"]} for s in j.get("results", [])]
    except Exception as ex:  # noqa: BLE001
        die(f"{a.what} 목록 조회 실패: {str(ex)[:200]}")
    out({"ok": True, "what": a.what, "items": items})


# ---------- main ----------

def main():
    # Windows 콘솔(cp949)에서 한글·이모지 출력이 깨지거나 오류 나지 않게
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    p = sp.add_parser("doctor"); p.add_argument("--online", action="store_true"); p.set_defaults(fn=cmd_doctor)
    p = sp.add_parser("status"); p.add_argument("--online", action="store_true", help="파일별 실제 편집 시각을 조회해 인덱싱 뒤에 바뀐 파일을 찾는다")
    p.add_argument("--limit", type=int, default=200); p.set_defaults(fn=cmd_status)
    p = sp.add_parser("figma-orgs"); p.set_defaults(fn=cmd_figma_orgs)
    p = sp.add_parser("figma-setup"); p.add_argument("--org", required=True); p.add_argument("--name", default="")
    p.set_defaults(fn=cmd_figma_setup)
    p = sp.add_parser("reindex"); p.add_argument("--max-queries", type=int, default=MAX_QUERIES)
    p.add_argument("--restart", action="store_true"); p.set_defaults(fn=cmd_reindex)
    p = sp.add_parser("figma-query"); p.add_argument("keywords", nargs="+"); p.add_argument("--live", action="store_true")
    p.add_argument("--limit", type=int, default=30); p.add_argument("--layer-limit", type=int, default=20)
    p.add_argument("--must", nargs="*", help="필수 맥락 단어: 페이지·상위 프레임·이름에 반드시 있어야 하는 단어 (예: 파싱)")
    p.set_defaults(fn=cmd_figma_query)
    p = sp.add_parser("focus"); p.add_argument("action", choices=["add", "add-team", "include", "remove", "list"]); p.add_argument("urls", nargs="*")
    p.set_defaults(fn=cmd_focus)
    p = sp.add_parser("crawl"); p.add_argument("--key", nargs="*"); p.add_argument("--force", action="store_true")
    p.add_argument("--tab", help="Aside 에 직접 열어 둔 Figma 탭 id (큰 파일용)")
    p.add_argument("--fig", help="직접 받은 .fig 파일 경로 (--key 하나와 함께)")
    p.add_argument("--limit", type=int, help="이번에 처리할 최대 파일 수 (나머지는 다음 실행 때)")
    p.add_argument("--workers", type=int, default=4, help="동시에 받는 파일 수 (기본 4, 최대 6)")
    p.add_argument("--sweep", action="store_true", help="다운로드 폴더에 늦게 저장된 .fig 만 찾아 인덱싱")
    p.add_argument("--parse-workers", type=int, default=max(1, min(6, (os.cpu_count() or 2) - 2)),
                   help=".fig 해석 프로세스 수 (기본: CPU 코어 수 - 2, 최대 6, 큰 파일은 하나에 메모리 1~3GB)")
    p.set_defaults(fn=cmd_crawl)
    p = sp.add_parser("atl-search"); p.add_argument("query"); p.add_argument("--kw", nargs="*")
    p.add_argument("--in", dest="scope", default="jira,conf"); p.add_argument("--jira"); p.add_argument("--conf")
    p.add_argument("--limit", type=int, default=25); p.set_defaults(fn=cmd_atl_search)
    p = sp.add_parser("atl-list"); p.add_argument("what", choices=["jira", "conf"]); p.set_defaults(fn=cmd_atl_list)
    p = sp.add_parser("add"); p.add_argument("url"); p.add_argument("note", nargs="*"); p.set_defaults(fn=cmd_add)
    p = sp.add_parser("config"); p.add_argument("action", choices=["show", "set"]); p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?"); p.set_defaults(fn=cmd_config)
    p = sp.add_parser("cred"); p.add_argument("action", choices=["status", "set"]); p.set_defaults(fn=cmd_cred)
    p = sp.add_parser("export"); p.add_argument("--out"); p.set_defaults(fn=cmd_export)
    p = sp.add_parser("import"); p.add_argument("path"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_import)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
