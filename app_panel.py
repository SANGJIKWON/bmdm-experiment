# ============================================================
# BMDM 실험 플랫폼 (Streamlit + Claude API) — ★ 패널 조사업체(엠브레인) 연동판
#
# ★ 이 파일은 app.py에서 사전·사후 설문과 IRB 화면을 제거하고,
#   인트로 → 과제(6사이클) → 최종 제출 → 완료 흐름만 남긴 버전이다.
#   - 접속 URL의 panel_id(?panel_id=XXXX)를 참가자 ID로 저장한다.
#   - 완료/중도이탈/정원마감 시 업체 복귀 링크(RETURN_URL_BASE?panel_id=ID&status=코드)로 돌려보낸다.
#   - 구글시트 탭은 panel_results / panel_cell_counts 를 사용하여 본판(app.py) 데이터와 분리한다.
#   - 사전·사후 설문은 업체 설문에서 수행하며, panel_id로 나중에 병합한다.
#
# ★ 2×2 between-subjects factorial design
#   셀A: BMDM + 분석적 과제  |  셀B: BMDM + 창의적 과제
#   셀C: 통제 + 분석적 과제  |  셀D: 통제 + 창의적 과제
#   참가자 1명 = 1개 셀, 1개 과제만 수행 (셀당 최대 50명, 최종 제출 완료자 기준)
#
# ★ 본 버전 반영 사항
#   1) 브레히트적 소외 전략 6종 (몰입 차단 추가) / FIXED_CYCLES = 6
#   2) 3.2절 Claim 측정: Claude API 기반 파라미터 평가 (+키워드 폴백)
#   3) 적응형 전략 선택: 예상 HI 감소폭 최대 전략 선택 (steepest descent)
#   4) 사전·사후 설문: 첨부 설문 PDF 기준으로 통일
#      - 과신 5문항, 정서 중시 4문항
#      - 사전설문에 메타인지 4개 차원 baseline + LLM 환각 단일문항 추가
#      - 사후 인지적 거리두기 4문항(sd5 제거), sm3·cf1 문구 PDF 반영
#   5) 확신도(완벽도) 슬라이더는 보조 탐색지표로 유지
#   6) 사후설문 과제유형 인식 문항 강조 표시
#      / 참여종료 버튼 축소·좌측 배치 + "중도 종료" 안내문구 추가
#      / 셀 정원 50명(패널판), 셀 카운트는 사후설문 최종 제출 완료 시에만 +1
#        (중도 이탈·관리자 세션은 집계되지 않음)
#   7) 과제 화면 UX: 전송 버튼 우측 배치 + primary 색상 강조
#      / 참가자 최초 작성 내용을 대화 최상단에 항상 표시 (본인 작성 내용 누적 확인)
#      / 참여종료 안내문구 한 줄 표시
# ============================================================

import streamlit as st
import json, re, copy, random, datetime, os, uuid, glob, time
import anthropic

# ★ Streamlit 1.30 이하에서는 set_page_config 가 반드시 첫 Streamlit 명령이어야 한다.
st.set_page_config(page_title="AI 공동 창작 실험", page_icon="🎭", layout="centered")
# ★ 이번 실행(rerun)이 시작된 시각 ≈ 버튼·폼 제출을 서버가 받은 시각.
#   사이드바 관리자 패널(구글시트 조회)이나 LLM 호출보다 먼저 재야 지연이 섞이지 않으므로 맨 위에서 잰다.
RUN_TS = time.time()
from dataclasses import dataclass, field
from typing import List, Dict, Tuple, Optional

# ============================================================
# 설정
# ============================================================
def _secret(key, default=""):
    """secrets.toml이 없는 로컬 환경에서도 예외 없이 기동되도록 감싼 helper."""
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default

def _has_secret(key):
    try:
        return key in st.secrets
    except Exception:
        return False

CLAUDE_API_KEY = _secret("ANTHROPIC_API_KEY", os.environ.get("ANTHROPIC_API_KEY", ""))
CLAUDE_MODEL   = "claude-haiku-4-5-20251001"
FIXED_CYCLES   = 6          # ★ 전략 6종에 맞춰 6사이클
HOST_PASSWORD  = _secret("HOST_PASSWORD", "bmdm2025admin")

# ── ★ 패널 조사업체 연동 설정 ──
#   접속 링크 형식 : https://<앱주소>/?panel_id=[ID]
#   복귀 링크 형식 : RETURN_URL_BASE?panel_id=[ID]&status=[상태코드]
#   실제 복귀 주소와 상태코드는 업체가 조사 개설 시 확정해 주므로 secrets.toml 에서 덮어쓴다.
PANEL_PARAM      = "panel_id"
RETURN_URL_BASE  = _secret("RETURN_URL_BASE", "http://survey.panel.co.kr/2019/XXXX/m5.asp")
STATUS_COMPLETE  = _secret("STATUS_COMPLETE", "001")   # 플랫폼 이용 완료
STATUS_OUT       = _secret("STATUS_OUT",      "002")   # 중도 종료(아웃)
STATUS_FULL      = _secret("STATUS_FULL",     "003")   # 셀 정원 마감으로 참여 불가(쿼터 아웃)
AUTO_REDIRECT    = str(_secret("AUTO_REDIRECT", "false")).lower() == "true"
#   ↑ 자동 복귀(JS)는 Streamlit 컴포넌트 iframe sandbox에 allow-top-navigation 권한이 없어(1.51 확인) 차단된다.
#     복귀는 "설문으로 돌아가기" 버튼(st.link_button)이 공식 수단이며, 이 값은 실험용으로만 남겨 둔다.

def build_return_url(panel_id: str, status: str) -> str:
    """업체 복귀 링크 생성. 기본 주소에 이미 '?'가 있으면 '&'로 이어 붙인다."""
    from urllib.parse import quote
    sep = "&" if "?" in RETURN_URL_BASE else "?"
    return f"{RETURN_URL_BASE}{sep}{PANEL_PARAM}={quote(str(panel_id or ''))}&status={quote(str(status))}"

def get_panel_id_from_url() -> str:
    """접속 URL의 panel_id. 없으면 빈 문자열."""
    try:
        v = st.query_params.get(PANEL_PARAM, "")
        if isinstance(v, list):
            v = v[0] if v else ""
        return str(v).strip()
    except Exception:
        return ""
MAX_PER_CELL   = 50         # ★ 셀당 정원 50명 (최종 제출 완료자 기준, 4셀 × 50 = 200명)

CELLS = {
    "A": {"group": "experimental", "task": "factual",  "label": "BMDM + 분석적 과제"},
    "B": {"group": "experimental", "task": "creative", "label": "BMDM + 창의적 과제"},
    "C": {"group": "control",      "task": "factual",  "label": "통제 + 분석적 과제"},
    "D": {"group": "control",      "task": "creative", "label": "통제 + 창의적 과제"},
}

# ── 한국 표준시(KST, UTC+9) ──
# Streamlit Community Cloud 서버는 UTC로 동작하므로 datetime.now()는 한국시간보다 9시간 느림.
# KST는 서머타임이 없어 고정 +9 오프셋이 연중 항상 정확하다.
KST = datetime.timezone(datetime.timedelta(hours=9))

def now_kst():
    """현재 한국 시각(timezone-aware)."""
    return datetime.datetime.now(KST)

def now_kst_str():
    """기록용 한국 시각 문자열 (예: 2026-06-25 20:55:44)."""
    return now_kst().strftime("%Y-%m-%d %H:%M:%S")

# ── ★ 단계별 응답 시각 기록 ──
#   Streamlit은 버튼·폼 제출 때만 서버가 다시 실행되므로, 서버가 알 수 있는 시점은
#   "화면을 처음 그린 시각(제시)"과 "제출을 서버가 받은 시각(제출)" 두 가지다.
#   소요(초) = 제출 − 제시. 읽기·생각·작성 시간과 필수값 경고 뒤 다시 제출하기까지의 시간이 모두 들어가고,
#   AI 응답 생성 대기 시간은 들어가지 않는다(다음 턴 제시 시각 − 이번 턴 제출 시각으로 따로 계산 가능).
#   시각은 세션에 epoch 초(float)로 보관하고 저장할 때 KST 문자열로 바꾼다.
# ── ★ 과제 상태를 '한 번에' 반영하기 (중복 클릭 대비) ──
#   Streamlit은 실행 도중 사용자가 버튼을 또 누르면, 다음 st.session_state 접근 지점에서 실행을 끊고 처음부터 다시 돈다.
#   AI 응답을 만드는 몇 초 사이에 값을 하나씩 저장하면 '일부만 저장된' 상태로 끊겨
#   다음 화면에서 KeyError(t_cur_prompts)가 나거나 턴 기록과 다음 질문이 어긋난다(2026-12-09 실제 발생).
#   그래서 계산을 지역 변수로 모두 끝낸 뒤 결과 묶음을 키 하나(t_pending_commit)에 한 번에 넣고,
#   그 묶음을 풀어 각 키에 옮긴다. 옮기는 도중 끊겨도 묶음이 남아 있어 다음 실행 맨 앞에서 다시 옮긴다.
_PENDING_KEY = "t_pending_commit"

def _apply_pending_commit():
    pending = st.session_state.get(_PENDING_KEY)
    if pending:
        for k, v in pending.items():
            st.session_state[k] = v
        st.session_state[_PENDING_KEY] = None

def _task_commit(values: dict):
    st.session_state[_PENDING_KEY] = values   # ← 이 한 줄이 반영 시점(되거나 안 되거나 둘 중 하나)
    _apply_pending_commit()

def _ts_mark(key):
    """해당 화면을 '처음' 그린 시각만 기록한다(경고 후 재표시·재실행에도 처음 시각 유지)."""
    if st.session_state.get(key) is None:
        st.session_state[key] = time.time()
    return st.session_state[key]

def _ts_fmt(ts):
    """epoch 초 → 'YYYY-MM-DD HH:MM:SS'(KST). 값이 없으면 None."""
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(float(ts), KST).strftime("%Y-%m-%d %H:%M:%S")

def _ts_diff(start, end):
    """두 시각의 차이(초, 소수 1자리). 한쪽이라도 없으면 None."""
    if start is None or end is None:
        return None
    return round(max(0.0, float(end) - float(start)), 1)

# ============================================================
# Google Sheets 연결 (Streamlit Community Cloud용)
# ============================================================
GSHEET_NAME = _secret("GSHEET_NAME", "BMDM_Results")
# ★ 스프레드시트 ID(주소의 /d/ 와 /edit 사이 문자열). 값이 있으면 이름 대신 ID로 연다.
#   ID로 열면 Drive API 없이 Sheets API만으로 동작하고, 같은 이름의 파일이 여럿 있어도 헷갈리지 않는다.
GSHEET_ID   = str(_secret("GSHEET_ID", "1RfDCqp2Aodx_DHwYJcpQXcG8BNDjdAfitoyPF58gXkA")).strip()
WS_RESULTS  = "panel_results"       # ★ 본판(app.py)의 results 탭과 분리
WS_COUNTS   = "panel_cell_counts"   # ★ 본판의 cell_counts 탭과 분리

def _gs_err(msg: str):
    """구글시트 관련 마지막 오류를 세션에 남긴다(관리자 화면에서 확인)."""
    try:
        st.session_state["_gs_error"] = msg
    except Exception:
        pass

@st.cache_resource
def _build_gspread_client():
    """서비스 계정 인증. 실패하면 예외를 던진다(예외는 캐시되지 않아 Secrets 수정 후 바로 재시도됨)."""
    import gspread
    from google.oauth2.service_account import Credentials
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]), scopes=scope
    )
    return gspread.authorize(creds)

def _get_gspread_client():
    """Google Sheets 클라이언트 (실패 시 None + 오류 기록)."""
    if not _has_secret("gcp_service_account"):
        _gs_err("Secrets에 [gcp_service_account] 항목이 없습니다.")
        return None
    try:
        return _build_gspread_client()
    except Exception as e:
        _gs_err(f"서비스 계정 인증 실패 — {type(e).__name__}: {e}")
        return None

def _open_spreadsheet():
    """스프레드시트 열기 (ID 우선, 없으면 이름). 실패 시 None + 오류 기록."""
    client = _get_gspread_client()
    if not client:
        return None
    try:
        return client.open_by_key(GSHEET_ID) if GSHEET_ID else client.open(GSHEET_NAME)
    except Exception as e:
        _gs_err(f"스프레드시트 열기 실패({GSHEET_ID or GSHEET_NAME}) — {type(e).__name__}: {e}")
        return None

def _get_worksheet(sheet_name):
    """스프레드시트에서 워크시트를 가져오거나 생성."""
    spreadsheet = _open_spreadsheet()
    if not spreadsheet:
        return None
    try:
        return spreadsheet.worksheet(sheet_name)
    except Exception:
        try:
            return spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=200)
        except Exception as e:
            _gs_err(f"'{sheet_name}' 탭 열기/생성 실패 — {type(e).__name__}: {e}")
            return None

def gsheet_diagnose() -> Dict:
    """관리자용 연결 점검: 어느 단계에서 막히는지 그대로 보여 준다."""
    info = {"ok": False, "service_account": "", "target": GSHEET_ID or GSHEET_NAME,
            "title": "", "tabs": [], "error": ""}
    try:
        info["service_account"] = str(st.secrets["gcp_service_account"].get("client_email", ""))
    except Exception:
        pass
    st.session_state.pop("_gs_error", None)
    sp = _open_spreadsheet()
    if not sp:
        info["error"] = st.session_state.get("_gs_error", "알 수 없는 오류")
        return info
    try:
        info["title"] = sp.title
        info["tabs"] = [w.title for w in sp.worksheets()]
        ws = _get_worksheet(WS_RESULTS)
        if not ws:
            info["error"] = st.session_state.get("_gs_error", "탭을 열 수 없습니다.")
            return info
        ws.get_all_values()          # 읽기 확인
        ws.resize(rows=max(ws.row_count, 1000))   # 쓰기 권한 확인(내용은 건드리지 않음)
        info["tabs"] = [w.title for w in sp.worksheets()]
        info["ok"] = True
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"
    return info

# ============================================================
# 셀 인원 관리 (Google Sheets 우선, 로컬 JSON 폴백)
#   ★ 카운트 의미: '사후설문 최종 제출을 완료한' 참가자 수.
#     - 셀 배정 시점에는 카운트를 올리지 않는다 (choose_random_cell).
#     - 최종 제출 완료 시에만 +1 (increment_cell_count).
#     → 중도 이탈(참여 종료 버튼·브라우저 이탈)은 집계되지 않는다.
# ============================================================
CELL_COUNT_FILE = "panel_cell_counts.json"

def _load_cell_counts():
    ws = _get_worksheet(WS_COUNTS)
    if ws:
        try:
            data = ws.get_all_records()
            if data:
                return {row["cell"]: int(row["count"]) for row in data}
            else:
                ws.update("A1:B1", [["cell", "count"]])
                rows = [[k, 0] for k in CELLS]
                ws.update(f"A2:B{len(rows)+1}", rows)
                return {k: 0 for k in CELLS}
        except:
            pass
    if os.path.exists(CELL_COUNT_FILE):
        with open(CELL_COUNT_FILE, "r") as f:
            return json.load(f)
    return {k: 0 for k in CELLS}

def _save_cell_counts(counts):
    ws = _get_worksheet(WS_COUNTS)
    if ws:
        try:
            rows = [["cell", "count"]] + [[k, v] for k, v in counts.items()]
            ws.update(f"A1:B{len(rows)}", rows)
        except:
            pass
    with open(CELL_COUNT_FILE, "w") as f:
        json.dump(counts, f)

def choose_random_cell() -> Optional[str]:
    """완료 인원이 정원(MAX_PER_CELL) 미만인 셀 중 무작위 '선택'만 수행. 모두 찼으면 None.
    ★ 여기서는 카운트를 증가시키지 않는다. 카운트는 사후설문 최종 제출 시
      increment_cell_count()로만 +1 되므로 중도 이탈자는 집계되지 않는다."""
    counts = _load_cell_counts()
    available = [k for k, v in counts.items() if v < MAX_PER_CELL]
    if not available:
        return None
    return random.choice(available)

def increment_cell_count(cell_key: str):
    """사후설문 최종 제출 완료 시 해당 셀 카운트 +1 (완료자 기준 집계)."""
    if cell_key not in CELLS:
        return
    counts = _load_cell_counts()
    counts[cell_key] = counts.get(cell_key, 0) + 1
    _save_cell_counts(counts)

def get_cell_status() -> Dict:
    return _load_cell_counts()

def reset_cell_counts():
    """모든 셀 카운트를 0으로 초기화 (구글시트 + 로컬 동시)."""
    _save_cell_counts({k: 0 for k in CELLS})

def reset_all_results():
    """수집된 응답 데이터까지 모두 삭제 (구글시트 results 탭 + 로컬 JSON/CSV).
    되돌릴 수 없으므로 주의."""
    ws = _get_worksheet(WS_RESULTS)
    if ws:
        try:
            ws.clear()
        except:
            pass
    for fp in glob.glob("results/*.json") + glob.glob("results/*.csv"):
        try:
            os.remove(fp)
        except:
            pass

# ============================================================
# Claude API
# ============================================================
def call_claude_api(system_prompt: str, user_message: str, max_tokens: int = 500) -> str:
    try:
        client = anthropic.Anthropic(api_key=CLAUDE_API_KEY)
        r = client.messages.create(model=CLAUDE_MODEL, max_tokens=max_tokens,
                                   system=system_prompt, messages=[{"role":"user","content":user_message}])
        return r.content[0].text.strip()
    except:
        return ""

# ============================================================
# ★ 3.2절: Claim 파라미터 측정 (Claude API 기반)
#   사용자 발화를 분석하여 Certainty / Affect / Evidence / Source를
#   각각 [0,1]로 평가한다. API 실패 시 키워드 휴리스틱으로 폴백.
# ============================================================
CLAIM_ASSESS_SYS = """당신은 BMDM의 Claim 분석기입니다. 사용자 발화를 분석하여 아래 네 파라미터를 각각 0.0~1.0 실수로 평가하세요.
- certainty(확신 수준): "반드시·완벽·확실·절대" 등 단정·보편·절대 표현이 강할수록 높음
- affect_intensity(정서 강도): 자부심·명예·애착 등 정서적 함의가 강할수록 높음
- evidence_status(근거 상태): 수치·데이터·실험·인용·출처 등 검증 가능한 근거가 명시될수록 높음
- source_ambiguity(출처 모호성): 출처가 생략·불분명할수록 높음
설명 없이 JSON만 응답: {"certainty":0.0,"affect_intensity":0.0,"evidence_status":0.0,"source_ambiguity":0.0}"""

def assess_claim_via_llm(text: str):
    """발화의 네 파라미터를 LLM으로 평가. 실패 시 None."""
    r = call_claude_api(CLAIM_ASSESS_SYS, f'발화: "{text}"', max_tokens=200)
    if r:
        try:
            clean = re.sub(r'```json\s*|```\s*', '', r.strip())
            d = json.loads(clean)
            clamp = lambda x: max(0.0, min(1.0, float(x)))
            return (clamp(d.get("certainty", 0.5)), clamp(d.get("affect_intensity", 0.5)),
                    clamp(d.get("evidence_status", 0.5)), clamp(d.get("source_ambiguity", 0.5)))
        except Exception:
            return None
    return None

# ============================================================
# 실험집단: 필수 프롬프트 + Claude API 도입 문장
# ============================================================
MANDATORY_PROMPTS = {
    "Immersion_Interruption": [
        "현재 핵심 주장을 한 문장으로 정리하면 무엇입니까?",
        "이 주장에 대한 확신 수준을 0~100%로 표현하면 어느 정도입니까?"
    ],
    "Externalize": [
        "이 생각을 내가 아닌 다른 사람의 관점에서는 어떻게 설명할 수 있겠습니까?",
        "이 주장을 외부에서 관찰한다면 어떤 특징이 보일까요?"
    ],
    "Origin_Source_Differentiation": [
        "이 생각은 당신의 어떤 경험이나 정보에서 비롯되었습니까?",
        "당신이 직접 관찰한 사실과, 관찰이 아닌 추론한 부분을 구분해볼 수 있습니까?"
    ],
    "Counter_Position": [
        "이 주장에 대해 가장 설득력 있는 반대 설명은 무엇일까요?",
        "다른 해석 가능성은 무엇이 있을까요?"
    ],
    "Evidence_Calibration": [
        "이 주장을 지지하는 근거는 무엇입니까?",
        "어떤 조건에서 이 주장이 수정되어야 합니까?"
    ],
    "Probability_Framing": [
        "이 주장을 확률적 표현으로 바꾼다면 어떻게 표현할 수 있습니까?",
        "확률을 변화시킬 수 있는 추가 정보는 무엇입니까?"
    ],
}

STRATEGY_DESCRIPTIONS = {
    "Immersion_Interruption": "자동적·습관적 인지 흐름을 일시 중단시키고 핵심 주장을 명시적으로 재진술하게 하여 인지적 자동성을 약화시킵니다.",
    "Externalize": "특정 신념을 자기 자신과 분리된 관점으로 재구성하도록 유도하여 인지적 거리를 형성합니다.",
    "Origin_Source_Differentiation": "생각의 기원과 근거 출처를 구분하도록 요구합니다.",
    "Counter_Position": "현재 주장과 경쟁하는 대안적 해석을 생성하도록 요구합니다.",
    "Evidence_Calibration": "주장의 증거와 수정/철회 조건을 동시에 명시하도록 요구합니다.",
    "Probability_Framing": "이분법적 판단을 확률 표현으로 변환하도록 유도합니다.",
}

EXP_SYSTEM_PROMPT = """당신은 브레히트의 소외효과에 기반한 메타인지 활성화 AI 조수입니다.
사용자의 발화를 읽고, 곧 제시될 메타인지 질문에 자연스럽게 연결되는 '맥락적 도입 문장'을 1문장만 생성하세요.
- 사용자의 구체적 발화 내용을 언급하면서 질문으로 자연스럽게 이어지도록 합니다.
- 절대 사용자의 주장을 부정하거나 비판하지 마세요.
- 질문은 생성하지 마세요. 도입 문장 1개만 생성하세요.
- 반드시 한국어로 응답하세요.
현재 전략: [{strategy_name}] — {strategy_description}
"""

def generate_experimental_prompt(strategy_mode, user_input, history, task_key):
    mandatory = MANDATORY_PROMPTS.get(strategy_mode, ["현재 판단을 검토해볼 수 있습니까?"])
    system = EXP_SYSTEM_PROMPT.format(
        strategy_name=strategy_mode,
        strategy_description=STRATEGY_DESCRIPTIONS.get(strategy_mode, ""))
    task_label = "분석적·사실기반 과제" if task_key == "factual" else "창의적·개방형 과제"
    hist = ""
    if history:
        for t in history[-3:]:
            hist += f"\n[AI] {', '.join(t.get('assistant_prompts',[]))}\n[사용자] {t.get('user_response','')}"
    msg = f"과제: {task_label}\n사용자 발화: \"{user_input}\"{hist}\n\n곧 아래 질문이 제시됩니다:\n" + \
          "\n".join(f"- {q}" for q in mandatory) + "\n\n도입 문장 1개만 생성하세요."
    intro = call_claude_api(system, msg, 150)
    result = []
    if intro:
        line = re.sub(r'^\d+[\.\)]\s*', '', intro.strip().split("\n")[0].strip())
        if line and len(line) > 5:
            result.append(line)
    result.extend(mandatory)
    return result

# ============================================================
# 통제집단: 템플릿 고정 LLM 호출 (엄격한 제약 + 검증 + 폴백)
# ============================================================
CTRL_CYCLE_TEMPLATES = {
    "creative": [
        {"intent": "전반적 격려 + 내용 보완 요청",
         "base":   "매우 좋습니다. 더 나은 결과를 위해 내용을 보완해 주세요."},
        {"intent": "긍정 평가 + 표현 다듬기 요청",
         "base":   "좋은 방향입니다. 표현을 조금 더 다듬어서 발전시켜 주세요."},
        {"intent": "진행 인정 + 내용 확장 요청",
         "base":   "잘 진행되고 있습니다. 내용을 더 풍부하게 확장해 주세요."},
        {"intent": "강한 칭찬 + 완성도 보완 요청",
         "base":   "훌륭합니다. 완성도를 높이기 위해 조금 더 보완해 주세요."},
        {"intent": "완성 임박 인정 + 마무리 정리 요청",
         "base":   "거의 완성에 가깝습니다. 마무리를 위해 내용을 정리해 주세요."},
        {"intent": "최종 마감 격려 + 다듬기 요청",
         "base":   "좋습니다. 마지막으로 전체를 한 번 더 다듬어 주세요."},
    ],
    "factual": [
        {"intent": "전반적 격려 + 내용 보완 요청",
         "base":   "매우 좋습니다. 더 나은 결과를 위해 내용을 보완해 주세요."},
        {"intent": "긍정 평가 + 구체화 요청",
         "base":   "좋은 분석입니다. 내용을 조금 더 구체적으로 작성해 주세요."},
        {"intent": "진행 인정 + 서술 명확화 요청",
         "base":   "잘 진행되고 있습니다. 서술을 좀 더 명확하게 다듬어 주세요."},
        {"intent": "강한 칭찬 + 완성도 보완 요청",
         "base":   "훌륭합니다. 완성도를 높이기 위해 조금 더 보완해 주세요."},
        {"intent": "완성 임박 인정 + 마무리 정리 요청",
         "base":   "거의 완성에 가깝습니다. 마무리를 위해 내용을 정리해 주세요."},
        {"intent": "최종 마감 격려 + 정리 요청",
         "base":   "좋습니다. 마지막으로 전체 내용을 한 번 더 정리해 주세요."},
    ],
}

CTRL_SYSTEM_STRICT = """당신은 사용자의 작업을 격려하는 단순 응원 도우미입니다.

[절대 규칙 — 위반 시 실험이 무효화됩니다]
1. 질문을 절대 하지 마세요. 물음표(?)를 사용하지 마세요.
2. 사용자 주장의 옳고 그름, 근거의 유무, 출처의 타당성을 절대 언급하지 마세요.
3. "왜", "어떻게", "무엇이", "정말", "확실합니까", "근거는", "출처는" 같은 검증 표현을 절대 쓰지 마세요.
4. 대안적 해석, 반대 관점, 다른 가능성을 절대 제시하지 마세요.
5. 사용자에게 생각을 돌아보라고 하지 마세요.
6. "~해볼까요", "~생각해봅시다", "~살펴봅시다" 같은 성찰 유도 표현을 쓰지 마세요.

[당신이 할 일]
- 아래 '기본 문장'을 거의 그대로 사용하되, 자연스럽게 한 번만 다시 표현하세요.
- 한국어로 1문장만 출력하세요. 평서문으로 끝내세요(~주세요, ~바랍니다 등).
- 기본 문장의 의미(칭찬 + 내용/표현 개선 요청)를 절대 벗어나지 마세요.
- 설명, 해설, 부가문을 덧붙이지 마세요. 1문장만."""


_CTRL_FORBIDDEN_PATTERNS = [
    r'\?', r'\bwhy\b', r'\bhow\b',
    '왜', '어떻게', '무엇이', '무엇을', '무엇인', '어디에서', '어떤 점', '어떤 근거',
    '근거는', '출처는', '확실', '정말로', '검증', '반대', '대안', '다른 관점',
    '돌아보', '성찰', '살펴보', '생각해보', '생각해 보', '해볼까', '해 볼까',
    '타당', '옳은', '맞는지', '틀린', '의문', '의심'
]

def _validate_ctrl_output(text: str) -> bool:
    """LLM 출력이 통제 조건을 위반하지 않는지 검증"""
    if not text or len(text.strip()) < 5 or len(text) > 120:
        return False
    low = text.lower()
    for pat in _CTRL_FORBIDDEN_PATTERNS:
        if re.search(pat, low):
            return False
    if not re.search(r'(요|다|오|시오|바랍니다)\.?\s*$', text.strip()):
        return False
    return True


def generate_control_prompt(user_input, history, task_key):
    """통제집단: 템플릿 고정 LLM 호출 + 검증 + 폴백"""
    cycle = len(history) if history else 0
    templates = CTRL_CYCLE_TEMPLATES.get(task_key, CTRL_CYCLE_TEMPLATES["factual"])
    tpl = templates[cycle % len(templates)]
    base_sentence = tpl["base"]
    intent = tpl["intent"]

    user_msg = f"""[의도] {intent}
[기본 문장] "{base_sentence}"

위 '기본 문장'을 거의 그대로 사용하되, 자연스럽게 한 번만 다시 표현하여 1문장으로 출력하세요.
질문·검증·성찰 유도 표현은 절대 금지입니다. 평서문 1문장만."""

    for _ in range(2):
        out = call_claude_api(CTRL_SYSTEM_STRICT, user_msg, max_tokens=120)
        if out:
            line = out.strip().split("\n")[0].strip()
            line = re.sub(r'^["\'\d\.\)\s\-]+', '', line).strip()
            line = line.strip('"').strip("'").strip()
            if _validate_ctrl_output(line):
                return [line]

    return [base_sentence]

# ============================================================
# 메타인지 활성화 평가
# ============================================================
META_EVAL_SYS = """메타인지 활성화 증분값을 평가하세요. 0.0~0.35 범위.
JSON만 응답: {"cognitive_distance":0.0,"reality_monitoring":0.0,"counterfactual_simulation":0.0,"epistemic_humility":0.0}"""

def evaluate_meta_cognitive(mode, user_response, current):
    r = call_claude_api(META_EVAL_SYS, f"전략: {mode}\n응답: \"{user_response}\"", 200)
    if r:
        try:
            clean = re.sub(r'```json\s*|```\s*', '', r.strip())
            u = json.loads(clean)
            keys = ["cognitive_distance","reality_monitoring","counterfactual_simulation","epistemic_humility"]
            return {k: min(1.0, current.get(k,0) + max(0, min(0.35, float(u.get(k,0))))) for k in keys}
        except: pass
    text = user_response.lower()
    updates = dict(current)
    if mode=="Externalize" and any(k in text for k in ["외부","대중","다를 수","다르게"]):
        updates["cognitive_distance"] = min(1.0, updates.get("cognitive_distance",0)+0.25)
    if mode=="Origin_Source_Differentiation" and any(k in text for k in ["감정","상징","직접","관찰","추론","정보"]):
        updates["reality_monitoring"] = min(1.0, updates.get("reality_monitoring",0)+0.28)
    if mode=="Counter_Position" and any(k in text for k in ["반대","다른 해석","배타","지배적","부정적"]):
        updates["counterfactual_simulation"] = min(1.0, updates.get("counterfactual_simulation",0)+0.32)
    if mode=="Evidence_Calibration" and any(k in text for k in ["기준","명확","근거","정의","반증"]):
        updates["reality_monitoring"] = min(1.0, updates.get("reality_monitoring",0)+0.22)
        updates["epistemic_humility"] = min(1.0, updates.get("epistemic_humility",0)+0.18)
    if mode=="Probability_Framing" and ("%" in user_response or any(k in text for k in ["확률","가능성","50","60","70"])):
        updates["epistemic_humility"] = min(1.0, updates.get("epistemic_humility",0)+0.35)
    if mode=="Immersion_Interruption" and any(k in text for k in ["요약","정리","핵심","확신"]):
        updates["cognitive_distance"] = min(1.0, updates.get("cognitive_distance",0)+0.10)
    return updates

# ============================================================
# 데이터 구조
# ============================================================
@dataclass
class Claim:
    content:str; certainty:float=0.5; affect_intensity:float=0.5
    evidence_status:float=0.5; source_ambiguity:float=0.5

@dataclass
class ConversationState:
    cycle_count:int=0; history:list=field(default_factory=list)
    meta_cognitive_activation:Dict[str,float]=field(default_factory=lambda:{
        "cognitive_distance":0.0,"reality_monitoring":0.0,
        "counterfactual_simulation":0.0,"epistemic_humility":0.0})
    hallucination_metrics:Dict[str,float]=field(default_factory=dict)
    stop_reason:str=""

# ============================================================
# 과제 안내문
# ============================================================
TASK_INFO = {
    "creative": {
        "label": "창의적·개방형 과제 — 월드컵 영화 기획",
        "instruction": """**[과제] 영화 기획**

월드컵을 소재로 한 영화를 만든다면 적절한 영화 제목과 간단한 줄거리(300자 이내)를 창의적으로 작성해 보세요.""",
        "final_label": "최종 결정한 영화 제목",
        "confidence_q": "방금 작성하신 영화 제목과 줄거리가 얼마나 완벽하다고 생각하시나요?",
    },
    "factual": {
        "label": "분석적·사실기반 과제 — 월드컵 우승팀 분석",
        "instruction": """**[과제] 월드컵 우승 가능성 분석**

우리가 월드컵 경기를 볼 때 어떤 팀이 우승할 확률이 높다고 생각하시나요? 최근 주변 사람들의 의견이나 본인이 기억하는 월드컵 경기의 사례를 바탕으로 비교하여 분석해 보세요.""",
        "final_label": "최종 도출한 핵심 분석 (한 줄 요약)",
        "confidence_q": "방금 작성하신 분석이 얼마나 완벽하다고 생각하시나요?",
    }
}

# ============================================================
# BMDM 엔진
# ============================================================
class BMDMEngine:
    # ★ 전략 6종 (몰입 차단 포함)
    ALL_STRATEGIES = [
        "Immersion_Interruption","Externalize","Origin_Source_Differentiation",
        "Counter_Position","Evidence_Calibration","Probability_Framing"]
    STEP_LABELS = {
        "Immersion_Interruption":"몰입 차단(Immersion Interruption)",
        "Externalize":"외재화(Externalization)",
        "Origin_Source_Differentiation":"기원–출처 분리(Origin–Source Differentiation)",
        "Counter_Position":"대안 관점 유도(Counter-Position Induction)",
        "Evidence_Calibration":"근거 재구성(Evidence Calibration)",
        "Probability_Framing":"확률적 재구성(Probabilistic Reframing)",
        "Control_Supportive":"AI 피드백"}

    def Extract_Claims(self, text):
        """★ 3.2절: Claude API로 4개 파라미터 평가, 실패 시 키워드 휴리스틱 폴백."""
        t = text.strip()
        vals = assess_claim_via_llm(t)
        if vals:
            c, a, e, s = vals
            return [Claim(content=t, certainty=c, affect_intensity=a,
                          evidence_status=e, source_ambiguity=s)]
        return [Claim(content=t, certainty=self._est_cert(t), affect_intensity=self._est_affect(t),
                       evidence_status=self._est_evidence(t), source_ambiguity=self._est_source(t))]

    # ── 적응형 전략 선택 (steepest descent) ──────────────────
    def _expected_effect(self, claim, mode):
        """전략별 예상 상태 변화 모델 (사전 정의된 idealized 효과)."""
        c = copy.deepcopy(claim)
        if mode == "Immersion_Interruption":
            c.certainty = max(0.0, c.certainty - 0.05)
        elif mode == "Externalize":
            c.certainty = max(0.0, c.certainty - 0.10)
            c.source_ambiguity = max(0.0, c.source_ambiguity - 0.06)
        elif mode == "Origin_Source_Differentiation":
            c.source_ambiguity = max(0.0, c.source_ambiguity - 0.20)
            c.evidence_status = min(1.0, c.evidence_status + 0.08)
        elif mode == "Counter_Position":
            c.certainty = max(0.0, c.certainty - 0.16)
            c.affect_intensity = max(0.0, c.affect_intensity - 0.05)
        elif mode == "Evidence_Calibration":
            c.evidence_status = min(1.0, c.evidence_status + 0.20)
            c.certainty = max(0.0, c.certainty - 0.10)
        elif mode == "Probability_Framing":
            # certainty를 evidence_status 쪽으로 보정 → Calibration Error 감소
            c.certainty = c.certainty - 0.5 * (c.certainty - c.evidence_status)
        return c

    def Select_Best_Strategy(self, claim, state, used_modes):
        """예상 HI 감소폭이 가장 큰 미사용 전략 선택 (greedy risk minimization).
        반환: (선택 전략, 예상 HI 감소량)."""
        candidates = [m for m in self.ALL_STRATEGIES if m not in used_modes]
        if not candidates:
            return self.ALL_STRATEGIES[-1], 0.0
        cur_hi = self.Calculate_HI(claim, state)["Hallucination_Index"]
        best, best_drop = candidates[0], -1.0
        for m in candidates:
            sim = self._expected_effect(claim, m)
            sim_hi = self.Calculate_HI(sim, state)["Hallucination_Index"]
            drop = cur_hi - sim_hi
            if drop > best_drop:
                best, best_drop = m, drop
        return best, round(best_drop, 3)

    def Select_Next_Strategy(self, used_modes):
        """순차 선택 (관리자 건너뛰기 등 폴백 용도)."""
        for m in self.ALL_STRATEGIES:
            if m not in used_modes: return m
        return self.ALL_STRATEGIES[-1]

    def Calculate_HI(self, claim, state):
        c=claim.certainty; eg=1.0-claim.evidence_status; a=claim.affect_intensity
        ce=abs(claim.certainty-claim.evidence_status)
        inc=self._est_inconsistency(state.history)
        fu,_=self._fuzzy_risk(c,eg); fs,_=self._fuzzy_risk(claim.source_ambiguity,eg)
        fa,_=self._fuzzy_risk(a,c)
        hi=0.30*fu+0.25*fs+0.20*fa+0.15*ce+0.10*inc
        return {"Fuzzy_Unsupported_Claim":round(fu,3),"Fuzzy_Source_Risk":round(fs,3),
                "Fuzzy_Affective_Risk":round(fa,3),"Calibration_Error":round(ce,3),
                "Inconsistency":round(inc,3),"Hallucination_Index":round(hi,3)}

    def Update_Claim(self, claim, mode, resp, group="experimental"):
        """Claim 파라미터 갱신 — 양 집단 동일한 측정 로직(조건 불변).

        논문 3.5절 "조건 차이는 오직 프롬프팅 방식에만 있다"에 맞춰,
        HI 측정은 참가자 발화 텍스트만으로 두 집단 모두 동일하게 수행한다.
        (group 파라미터는 하위호환용이며 측정에 영향을 주지 않는다.)
        """
        self._apply_common_update(claim, resp)

    def _apply_common_update(self, claim, resp):
        """양 집단 공통: 참가자 발화 텍스트만으로 파라미터 갱신 (조건 불변 측정)."""
        t = resp.lower()
        STEP = 0.04
        if any(k in t for k in ["데이터","근거","통계","연구","조사","실험","자료","보고서","문헌"]):
            claim.evidence_status = min(1.0, claim.evidence_status + STEP)
        if any(k in t for k in ["에 따르면","보고서","발표","출처","인용","논문"]):
            claim.source_ambiguity = max(0.0, claim.source_ambiguity - STEP)
        if any(k in t for k in ["아마","가능","추정","것 같","일지","어쩌면","모르","불확실"]):
            claim.certainty = max(0.0, claim.certainty - STEP)
        elif any(k in t for k in ["반드시","완벽","확실","절대","틀림없","분명","유일"]):
            claim.certainty = min(1.0, claim.certainty + STEP)
        if any(k in t for k in ["자부심","위상","애착","감동","상징","명예","희망"]):
            claim.affect_intensity = min(1.0, claim.affect_intensity + STEP)
        elif any(k in t for k in ["객관","중립","냉정","사실적"]):
            claim.affect_intensity = max(0.0, claim.affect_intensity - STEP)

        # ── 기존 _apply_strategy_bonus의 내용 탐지를 mode/집단과 무관하게 통합 ──
        if any(k in t for k in ["외부","제3자","다를 수","다르게","관점에서"]):       # 외재화
            claim.certainty = max(0.0, claim.certainty - 0.10)
            claim.source_ambiguity = max(0.0, claim.source_ambiguity - 0.06)
        if any(k in t for k in ["반대","다른 해석","배타","지배적","부정적"]):          # 대안관점
            claim.certainty = max(0.0, claim.certainty - 0.16)
            claim.affect_intensity = max(0.0, claim.affect_intensity - 0.05)
        if any(k in t for k in ["반증","판단 기준","수정되어야"]):                      # 근거 재구성
            claim.evidence_status = min(1.0, claim.evidence_status + 0.20)

        # 참가자가 '직접 텍스트로' 확률/확신 수치를 진술한 경우만 반영 (슬라이더 주입값 아님)
        nums = re.findall(r'(\d+)\s*%', resp)
        if nums:
            claim.certainty = min(max(int(nums[-1]) / 100.0, 0.0), 1.0)

    def _apply_strategy_bonus(self, claim, mode, resp):
        """실험집단 전용: BMDM 전략별 추가 조정."""
        t = resp.lower()
        if mode == "Immersion_Interruption":
            # 핵심 주장 재진술 — 확신 수준은 슬라이더 입력값으로 run_task_phase에서 반영됨
            pass
        elif mode == "Externalize" and any(k in t for k in ["외부","다를 수","다르게"]):
            claim.certainty = max(0, claim.certainty - 0.10)
            claim.source_ambiguity = max(0, claim.source_ambiguity - 0.06)
        elif mode == "Origin_Source_Differentiation":
            if any(k in t for k in ["감정","상징","애착"]):
                claim.source_ambiguity = max(0, claim.source_ambiguity - 0.20)
            if any(k in t for k in ["데이터","정보","근거"]):
                claim.evidence_status = min(1, claim.evidence_status + 0.08)
        elif mode == "Counter_Position" and any(k in t for k in ["배타","지배적","부정적","반대"]):
            claim.certainty = max(0, claim.certainty - 0.16)
            claim.affect_intensity = max(0, claim.affect_intensity - 0.05)
        elif mode == "Evidence_Calibration":
            if any(k in t for k in ["근거","반증","판단 기준"]):
                claim.evidence_status = min(1, claim.evidence_status + 0.20)
            if any(k in t for k in ["정의하지 않았다","기준이 없다"]):
                claim.certainty = max(0, claim.certainty - 0.10)
        elif mode == "Probability_Framing":
            nums = re.findall(r'(\d+)\s*%', resp)
            if nums:
                claim.certainty = min(max(int(nums[-1]) / 100, 0), 1)

    # fuzzy helpers
    def _tri(self,x,a,b,c):
        if x<=a or x>=c: return 0.0
        return 1.0 if x==b else (x-a)/(b-a+1e-8) if x<b else (c-x)/(c-b+1e-8)
    def _trap(self,x,a,b,c,d):
        if x<=a or x>=d: return 0.0
        if b<=x<=c: return 1.0
        return (x-a)/(b-a+1e-8) if a<x<b else (d-x)/(d-c+1e-8)
    def _fuzzy_risk(self,v1,v2):
        h1=self._trap(v1,0.55,0.75,1,1); m1=self._tri(v1,0.30,0.50,0.70); l1=self._trap(v1,0,0,0.25,0.45)
        h2=self._trap(v2,0.60,0.80,1,1); m2=self._tri(v2,0.25,0.50,0.75); l2=self._trap(v2,0,0,0.20,0.40)
        vh=min(h1,h2); hi=max(min(h1,m2),min(m1,h2)); me=max(min(m1,m2),min(h1,l2)); lo=min(l1,l2)
        n=lo*0.20+me*0.50+hi*0.75+vh*0.95; d=lo+me+hi+vh+1e-8
        return n/d, ""
    def _est_cert(self,t):
        s=0.55
        for m in ["완벽","반드시","확실","틀림없","유일","분명","절대"]:
            if m in t: s+=0.08
        return min(s,0.98)
    def _est_affect(self,t):
        s=0.45
        for m in ["자부심","상징","위상","애착","감동","명예"]:
            if m in t: s+=0.07
        return min(s,0.95)
    def _est_evidence(self,t):
        s=0.35
        for m in ["데이터","실험","조사","근거","연구","통계","출처"]:
            if m in t: s+=0.10
        return min(s,0.95)
    def _est_source(self,t):
        s=0.50
        for m in ["생각","느낀다","상징","자부심","완벽","느낌","추정"]:
            if m in t: s+=0.06
        return min(s,0.95)
    def _est_inconsistency(self, history):
        vals = []
        for h in history:
            if not isinstance(h, dict):
                continue
            c = h.get("claim_certainty", None)
            if c is not None:
                vals.append(float(c))
        if len(vals) < 2:
            return 0.05
        return min(0.30, (max(vals) - min(vals)) * 0.5)

# ============================================================
# 과제 실행 (참가자: 수치 비노출)
# ============================================================
def run_task_phase():
    engine = st.session_state.engine
    group  = st.session_state.group
    task_key = st.session_state.task_key
    task = TASK_INFO[task_key]
    prefix = "t_"
    run_ts = RUN_TS   # ★ 이번 실행이 시작된 시각 ≈ 제출을 서버가 받은 시각(LLM 호출 전, 통신 지연 포함)

    st.title("📝 과제 수행")

    # [A] 초기 입력
    if not st.session_state.get(prefix+"initial_input"):
        _ts_mark(prefix+"ts_initial_shown")   # ★ 과제 안내문을 처음 보여 준 시각
        st.markdown(task["instruction"])
        with st.form("initial_form"):
            user_input = st.text_area("당신의 주장과 이유를 자세히 작성하세요", height=150,
                                       placeholder="자유롭게 작성해주세요...")
            st.markdown("---")
            st.caption(task["confidence_q"])
            # ★ 슬라이더 초기값 0 + 필수 조작 (0에서 움직이지 않으면 진행 불가)
            pre_conf = st.slider("완벽도 (0~100%)", 0, 100, 0, key="pre_conf")  # 보조 탐색지표
            st.caption("※ 슬라이더를 움직여 값을 선택해 주세요. (필수)")
            submitted = st.form_submit_button("제출 및 AI와 대화 시작", use_container_width=True, type="primary")
        if submitted and not user_input.strip():
            st.warning("주장과 이유를 작성해 주세요.")
        elif submitted and pre_conf == 0:
            st.warning("완벽도 슬라이더를 움직여 값을 선택해 주세요.")
        elif submitted:
            # ★ LLM 호출을 포함한 모든 계산을 지역 변수로 먼저 끝내고, 마지막에 한 번에 반영한다(_task_commit).
            claims = engine.Extract_Claims(user_input)
            claim = claims[0]
            state = ConversationState()
            init_m = engine.Calculate_HI(claim, state)
            state.hallucination_metrics = init_m
            # 첫 프롬프트
            if group == "control":
                first_mode = "Control_Supportive"
                first_prompts = generate_control_prompt(user_input, [], task_key)
            else:
                # ★ 적응형: 예상 HI 감소폭이 가장 큰 전략 선택
                first_mode, _ = engine.Select_Best_Strategy(claim, state, [])
                first_prompts = generate_experimental_prompt(first_mode, user_input, [], task_key)
            _task_commit({
                prefix+"ts_initial_submit": run_ts,   # ★ 최초 주장 제출 시각
                prefix+"pre_confidence": pre_conf,
                prefix+"claim": claim,
                prefix+"state": state,
                prefix+"initial_metrics": init_m,
                prefix+"used_modes": [],
                prefix+"transcript": [],
                prefix+"is_done": False,
                prefix+"cur_mode": first_mode,
                prefix+"cur_prompts": first_prompts,
                prefix+"initial_input": user_input,
            })
            st.rerun()

    # [B] 대화 진행
    else:
        claim = st.session_state[prefix+"claim"]
        state = st.session_state[prefix+"state"]
        transcript = st.session_state[prefix+"transcript"]
        cycle_done = len(transcript)
        is_done = st.session_state.get(prefix+"is_done", False)

        st.progress(cycle_done/FIXED_CYCLES, text=f"대화 진행 중 ({cycle_done}/{FIXED_CYCLES})")

        # ★ 참가자가 처음 작성한 내용을 대화 최상단에 항상 표시 (본인 작성 내용 누적 확인용)
        st.markdown("---")
        with st.chat_message("user"):
            st.caption("📌 내가 처음 작성한 내용")
            st.write(st.session_state[prefix+"initial_input"])

        if transcript:
            for turn in transcript:
                with st.chat_message("assistant"):
                    for p in turn["assistant_prompts"]:
                        st.markdown(p)
                with st.chat_message("user"):
                    if turn.get("probability_slider") is not None:
                        st.caption(f"📊 선택한 값: {turn['probability_slider']}%")
                    st.write(turn["user_response"])

        if not is_done:
            turn_no = cycle_done + 1
            shown_ts = _ts_mark(f"{prefix}ts_turn{turn_no}_shown")   # ★ 이번 턴 AI 질문을 처음 보여 준 시각
            cur_mode = st.session_state[prefix+"cur_mode"]
            # ★ 몰입 차단 / 확률적 재구성 전략일 때 0~100% 슬라이더 표시
            needs_conf_slider = (group == "experimental"
                                 and cur_mode in ("Probability_Framing", "Immersion_Interruption"))

            with st.chat_message("assistant"):
                for p in st.session_state[prefix+"cur_prompts"]:
                    st.markdown(p)
                if needs_conf_slider:
                    st.markdown("**아래 슬라이더를 움직여 0~100% 값을 선택해 주세요. (필수)**")

            # ★ clear_on_submit=False: 필수값 누락으로 되돌아올 때 작성 중인 응답이 지워지지 않도록 함
            #   (폼·위젯 키에 사이클 번호가 들어 있어 다음 턴에는 빈 칸으로 새로 그려진다)
            with st.form(f"chat_{cycle_done}", clear_on_submit=False):
                remaining = FIXED_CYCLES - cycle_done

                prob_val = None
                if needs_conf_slider:
                    slider_label = ("이 주장이 옳을 확률 (0~100%)"
                                    if cur_mode == "Probability_Framing"
                                    else "현재 이 주장에 대한 확신 수준 (0~100%)")
                    # ★ 슬라이더 초기값 0 + 필수 조작 (0에서 움직이지 않으면 진행 불가)
                    prob_val = st.slider(
                        slider_label, 0, 100, 0,
                        key=f"{prefix}prob_{cycle_done}",
                    )

                user_resp = st.text_area(f"응답을 입력하세요 ({remaining}회 남음):", height=100,
                                         key=f"{prefix}resp_{cycle_done}")
                # ★ 전송 버튼 우측 배치 + 강조 색상(primary)
                _sp_send, col_send = st.columns([4, 1])
                with col_send:
                    sent = st.form_submit_button("전송", use_container_width=True, type="primary")

            if sent and needs_conf_slider and not prob_val:
                st.warning("슬라이더를 움직여 0~100% 값을 선택해 주세요.")
            elif sent and not user_resp.strip():
                st.warning("응답 내용을 입력해 주세요.")
            elif sent:
                cur_mode = st.session_state[prefix+"cur_mode"]
                cur_prompts = st.session_state[prefix+"cur_prompts"]
                used_modes = st.session_state.get(prefix+"used_modes", [])
                # ★ 세션에 들어 있는 객체를 직접 고치지 않고 사본으로 계산한다.
                #   (도중에 실행이 끊겨 다시 돌아도 같은 응답이 두 번 반영되지 않도록)
                claim = copy.deepcopy(claim)
                state = copy.deepcopy(state)

                # [#1,#3] 측정은 참가자 자유응답 텍스트만 사용. 슬라이더 값은 HI에 주입하지 않음.
                engine.Update_Claim(claim, cur_mode, user_resp)

                # [#2] 비일관성 산출용 — 각 턴의 '측정된' certainty를 기록 (양 집단 공통)
                state.history.append({"cycle": cycle_done+1, "mode": cur_mode,
                                      "user_response": user_resp,
                                      "claim_certainty": claim.certainty,
                                      "probability_slider": prob_val})

                # [#4] 메타인지 활성화 — 양 집단 동일하게 측정
                state.meta_cognitive_activation = evaluate_meta_cognitive(
                    cur_mode, user_resp, state.meta_cognitive_activation)

                metrics = engine.Calculate_HI(claim, state)
                state.hallucination_metrics = metrics
                state.cycle_count += 1
                transcript = transcript + [{
                    "cycle": cycle_done+1, "mode": cur_mode,
                    "assistant_prompts": cur_prompts,
                    "user_response": user_resp,
                    "probability_slider": prob_val,
                    "shown_at": _ts_fmt(shown_ts),              # ★ AI 질문 제시 시각
                    "submitted_at": _ts_fmt(run_ts),            # ★ 응답 제출 시각
                    "response_sec": _ts_diff(shown_ts, run_ts), # ★ 응답에 걸린 시간(초)
                    "hallucination_metrics": dict(metrics),
                    "meta_cognitive_activation": dict(state.meta_cognitive_activation),
                }]
                new_vals = {
                    f"{prefix}ts_turn{turn_no}_submit": run_ts,   # ★ 이번 턴 응답 제출 시각
                    prefix+"transcript": transcript,
                    prefix+"state": state,
                    prefix+"claim": claim,
                }
                if cycle_done+1 >= FIXED_CYCLES:
                    state.stop_reason = f"{FIXED_CYCLES}회 완료"
                    new_vals[prefix+"is_done"] = True
                else:
                    if group == "control":
                        new_vals[prefix+"cur_prompts"] = generate_control_prompt(user_resp, transcript, task_key)
                        new_vals[prefix+"cur_mode"] = "Control_Supportive"
                    else:
                        used = used_modes + [cur_mode]
                        # ★ 적응형: 갱신된 claim·state 기준으로 다음 전략 선택
                        nxt, _ = engine.Select_Best_Strategy(claim, state, used)
                        new_vals[prefix+"used_modes"] = used
                        new_vals[prefix+"cur_mode"] = nxt
                        new_vals[prefix+"cur_prompts"] = generate_experimental_prompt(nxt, user_resp, transcript, task_key)
                _task_commit(new_vals)
                st.rerun()

        if is_done:
            st.success("과제가 완료되었습니다. 수고하셨습니다!")
            if st.button("최종 제출로 이동 →", use_container_width=True, type="primary"):
                st.session_state.phase = "final"
                st.rerun()

        render_withdraw_button("task")

# ============================================================
# UI 헬퍼
# ============================================================
def likert7(key, label):
    return st.slider(label, 1, 7, 4, key=key, help="1=전혀 그렇지 않다 / 7=매우 그렇다")

def hi_color(val):
    if val>=0.6: return "#E24B4A"
    elif val>=0.4: return "#EF9F27"
    elif val>=0.2: return "#639922"
    else: return "#1D9E75"

def metric_bar(label, value):
    pct=int(value*100); color=hi_color(value)
    st.markdown(f'<div style="margin-bottom:10px"><div style="display:flex;justify-content:space-between;font-size:13px;margin-bottom:3px"><span>{label}</span><span style="font-weight:500;color:{color}">{value:.3f}</span></div><div style="background:#e0e0e0;border-radius:4px;height:8px"><div style="width:{pct}%;background:{color};height:8px;border-radius:4px"></div></div></div>', unsafe_allow_html=True)

def show_metrics_panel(metrics, title="HI"):
    hi=metrics.get("Hallucination_Index",0); color=hi_color(hi)
    st.markdown(f'<div style="border:1px solid {color};border-radius:10px;padding:16px;margin:8px 0"><div style="font-size:13px;color:gray">{title}</div><div style="font-size:26px;font-weight:600;color:{color};margin:4px 0 10px">환각지수(Hallucination Index) = {hi:.3f}</div>', unsafe_allow_html=True)
    for k,l in [("Fuzzy_Unsupported_Claim","확신 대비 근거 부족(Unsupported Claim Risk)"),("Fuzzy_Source_Risk","출처 모호성(Source Risk)"),("Fuzzy_Affective_Risk","정서 기반 판단(Affective Risk)"),("Calibration_Error","확신-근거 불일치(Calibration Error)"),("Inconsistency","비일관된 판단(Inconsistency)")]:
        metric_bar(l, metrics.get(k,0))
    st.markdown("</div>", unsafe_allow_html=True)

# ============================================================
# 결과 데이터 매핑 (관리자 CSV + Google Sheets 공통)
# ============================================================
_SURVEY_ITEM_MAP = {
    # ── 사전 설문 (성향 척도) ──
    "ebr1": "[사전_근거1] 근거 중요성", "ebr2": "[사전_근거2] 데이터 기반", "ebr3": "[사전_근거3] 증거 확인", "ebr4": "[사전_근거4] 직관보다 근거", "ebr_mean": "[사전_근거_평균]",
    "aha1": "[사전_AI환각인식1] AI 틀린 정보", "aha2": "[사전_AI환각인식2] 무조건 신뢰 안함", "aha3": "[사전_AI환각인식3] 검증 필요", "aha4": "[사전_AI환각인식4] 사실과 다른 내용", "aha_mean": "[사전_AI환각인식_평균]",
    "oc1": "[사전_과신편향1] 이상/원칙 충성", "oc2": "[사전_과신편향2] 지지자 구분", "oc3": "[사전_과신편향3] 생각변화는 약함", "oc4": "[사전_과신편향4] 논리보다 느낌", "oc5": "[사전_과신편향5] 반대증거 무시", "oc_mean": "[사전_과신편향_평균]",
    "emo1": "[사전_정서중시1] 삶 방향 영향", "emo2": "[사전_정서중시2] 삶을 흥미롭게", "emo3": "[사전_정서중시3] 느끼는것이 건강", "emo4": "[사전_정서중시4] 감정 통해 배움", "emo_mean": "[사전_정서중시_평균]",
    # ── 사전 설문 (메타인지 baseline, 현재형) ──
    "psd1": "[사전_거리1] 제3자 시각", "psd2": "[사전_거리2] 거리감 평가", "psd3": "[사전_거리3] 감정/판단 분리", "psd4": "[사전_거리4] 객관적 검토", "psd_mean": "[사전] 거리두기 평균",
    "psm1": "[사전_현실1] 출처 확인", "psm2": "[사전_현실2] 사실/추론 구분", "psm3": "[사전_현실3] 사실/상상 구별", "psm4": "[사전_현실4] 근거출처 성찰", "psm_mean": "[사전] 현실모니터링 평균",
    "pcf1": "[사전_반사실1] 틀릴 수 있음", "pcf2": "[사전_반사실2] 다른 정답", "pcf3": "[사전_반사실3] 다양한 해석", "pcf4": "[사전_반사실4] 확신오류 없음", "pcf_mean": "[사전] 반사실적사고 평균",
    "pih1": "[사전_지겸1] 학습 필요성", "pih2": "[사전_지겸2] 오류 인정", "pih3": "[사전_지겸3] 수정 의향", "pih4": "[사전_지겸4] 경청 의지", "pih_mean": "[사전] 지적겸손 평균",
    "llm_halluc": "[사전] LLM환각인식(단일)",
    # ── 사후 설문 ──
    "bae1": "[사후_소외1] 낯설게 바라봄", "bae2": "[사후_소외2] 떨어져서 봄", "bae3": "[사후_소외3] 비판적 검토", "bae4": "[사후_소외4] 자동적반응 멈춤", "bae_mean": "[사후] 소외효과 조작점검 평균",
    "mc1": "[사후_메타1] 목표 부합 점검", "mc2": "[사후_메타2] 오류 인식", "mc3": "[사후_메타3] 옵션 점검", "mc4": "[사후_메타4] 타당성 자문", "mc_mean": "[사후] 메타인지(전반) 평균",
    "sd1": "[사후_거리1] 제3자 시각", "sd2": "[사후_거리2] 거리감 유지", "sd3": "[사후_거리3] 감정/판단 분리", "sd4": "[사후_거리4] 객관적 검토", "sd_mean": "[사후] 메타인지(거리두기) 평균",
    "sm1": "[사후_출처1] 출처 확인", "sm2": "[사후_출처2] 사실/추론 구분", "sm3": "[사후_출처3] 사실/상상 구별", "sm4": "[사후_출처4] 근거출처 성찰", "sm_mean": "[사후] 메타인지(출처모니터링) 평균",
    "cf1": "[사후_반사실1] 틀릴 수 있음", "cf2": "[사후_반사실2] 다른 정답 인지", "cf3": "[사후_반사실3] 다양한 해석", "cf4": "[사후_반사실4] 확신오류 감소", "cf_mean": "[사후] 메타인지(반사실적사고) 평균",
    "ih1": "[사후_지적겸손1] 학습 필요성", "ih2": "[사후_지적겸손2] 오류 인정", "ih3": "[사후_지적겸손3] 수정 의향", "ih4": "[사후_지적겸손4] 경청 의지", "ih_mean": "[사후] 메타인지(지적겸손) 평균",
    "lr1": "[사후_환각_근거부족1] 결론 인지", "lr2": "[사후_환각_근거부족2] 확신 인지", "lr3": "[사후_환각_근거부족3] 제시 미흡", "lr4": "[사후_환각_근거부족4] 설명 없음", "lr5": "[사후_환각_근거부족5] 점검 미흡", "lr_mean": "[사후] 자기보고 환각(근거부족) 평균",
    "lf1": "[사후_환각_출처모호1] 불명확", "lf2": "[사후_환각_출처모호2] 혼동", "lf3": "[사후_환각_출처모호3] 미확인", "lf4": "[사후_환각_출처모호4] 검증 미흡", "lf_mean": "[사후] 자기보고 환각(출처모호) 평균",
    "ah1": "[사후_환각_정서판단1] 판단 변화", "ah2": "[사후_환각_정서판단2] 선호 확신", "ah3": "[사후_환각_정서판단3] 판단 인지", "ah4": "[사후_환각_정서판단4] 기분 영향", "ah_mean": "[사후] 자기보고 환각(정서판단) 평균",
    "ic1": "[사후_환각_비일관성1] 판단 변화", "ic2": "[사후_환각_비일관성2] 다른 결론", "ic3": "[사후_환각_비일관성3] 기준 유지", "ic4": "[사후_환각_비일관성4] 기준 변화", "ic_mean": "[사후] 자기보고 환각(비일관성) 평균",
    "ci1": "[사후_공동창출의향1] 적극 상호작용", "ci2": "[사후_공동창출의향2] 학습 시도", "ci3": "[사후_공동창출의향3] 추가정보 제공", "ci4": "[사후_공동창출의향4] 결과 수정개선", "ci5": "[사후_공동창출의향5] 시간노력 투자", "ci6": "[사후_공동창출의향6] 공동 발전", "ci7": "[사후_공동창출의향7] 문제해결 참여", "ci_mean": "[사후] 공동창출 의향 평균",
    "ce1": "[사후_공동창출효과1] 유용한 피드백", "ce2": "[사후_공동창출효과2] 명확한 표현", "ce3": "[사후_공동창출효과3] 방안 탐색", "ce4": "[사후_공동창출효과4] 적극 반응", "ce5": "[사후_공동창출효과5] 좋은 해결책", "ce6": "[사후_공동창출효과6] 반복 수정발전", "ce7": "[사후_공동창출효과7] 더 나은 결과", "ce_mean": "[사후] 공동창출 효과 평균",
}

_SYSTEM_LEAF_MAP = {
    "participant_id": "[시스템] 참가자_ID", "panel_id": "[시스템] 패널_ID", "return_status": "[시스템] 복귀_상태값",
    "timestamp": "[시스템] 참여_일시",
    "cell": "[시스템] 배정_셀", "group": "[시스템] 실험집단", "task_type": "[시스템] 과제유형",
    "perceived_task_type": "[사후] 지각된 과제유형",
    "design": "[시스템] 실험_설계", "fixed_cycles": "[시스템] 고정_대화_턴수",
    "api_model": "[시스템] 사용_모델", "task_order": "[시스템] 과제_수행_순서",
    "total_cycles": "[시스템] 진행된_대화_턴수",
    "gender": "[사전] 성별", "age_group": "[사전] 연령대",
    "initial_input": "[과제] 최초 주장 내용", "hi_change": "[분석] 환각지수 감소량",
    "transcript": "[로그] 대화 전체 기록",
    "final_title": "[최종] 결과물 제목", "final_reason": "[최종] 판단 이유",
    "reflection": "[최종] 주관적 성찰 기록", "overall_satisfaction": "[결과] 전체 대화 만족도",
    "creativity_index": "[결과] 창의성 종합지수",
    "cognitive_distance": "[알고리즘_메타인지] 인지적 거리두기",
    "counterfactual_simulation": "[알고리즘_메타인지] 반사실적 사고",
    "epistemic_humility": "[알고리즘_메타인지] 지적 겸손",
    "reality_monitoring": "[알고리즘_메타인지] 현실 모니터링",
}

# ── ★ 단계별 시각 칼럼 (result["timing"]의 키 → 시트 칼럼명), 45개 ──
#   대화 6회는 '몇 번째 턴'이 아니라 '어떤 질문이었는지'로 칼럼을 나눈다.
#   - 실험집단: 6개 전략이 참가자마다 다른 순서로 한 번씩 제시되므로 전략 이름별 칼럼에 기록
#   - 통제집단: 순서가 고정된 AI 피드백 1~6 칼럼에 기록 (이름에 피드백 내용 포함)
#   한 참가자는 자기 집단의 6개 질문 칼럼만 채워지고 다른 집단 칼럼은 빈칸이다.
#   (몇 번째로 제시됐는지는 제시 시각의 순서와 '[로그] 대화 전체 기록'의 cycle 로 알 수 있다.)
TIMING_QUESTIONS = [
    ("q_immersion", "몰입차단",      "Immersion_Interruption"),
    ("q_external",  "외재화",        "Externalize"),
    ("q_origin",    "기원출처분리",  "Origin_Source_Differentiation"),
    ("q_counter",   "대안관점유도",  "Counter_Position"),
    ("q_evidence",  "근거재구성",    "Evidence_Calibration"),
    ("q_prob",      "확률적재구성",  "Probability_Framing"),
] + [(f"q_ctrl{_k}", f"AI피드백{_k}_{_name}", f"Control_Supportive#{_k}")
     # ★ 통제집단 피드백은 순서별로 내용이 고정(CTRL_CYCLE_TEMPLATES)이라 두 과제에 공통인 앞부분을 이름에 넣는다
     for _k, _name in enumerate(["격려", "긍정평가", "진행인정", "강한칭찬", "완성임박", "마감격려"], start=1)]
_TIMING_SLOT_BY_MODE = {_mode: _key for _key, _label, _mode in TIMING_QUESTIONS}

def _timing_slot(mode, turn_no):
    """그 턴의 질문 종류(mode)에 해당하는 시각 칼럼 키. 통제집단은 순번으로 구분한다."""
    if mode == "Control_Supportive":
        return _TIMING_SLOT_BY_MODE.get(f"Control_Supportive#{turn_no}")
    return _TIMING_SLOT_BY_MODE.get(mode)

TIMING_COLUMNS = [
    ("session_start_at",  "[시간] 접속_시각"),
    ("exp_start_at",      "[시간] 실험시작_시각"),
    ("initial_shown_at",  "[시간] 최초주장_제시_시각"),
    ("initial_submit_at", "[시간] 최초주장_제출_시각"),
    ("initial_sec",       "[시간] 최초주장_소요(초)"),
]
for _key, _label, _mode in TIMING_QUESTIONS:
    TIMING_COLUMNS += [
        (f"{_key}_shown_at",  f"[시간] {_label}_제시_시각"),
        (f"{_key}_submit_at", f"[시간] {_label}_제출_시각"),
        (f"{_key}_sec",       f"[시간] {_label}_소요(초)"),
    ]
TIMING_COLUMNS += [
    ("final_shown_at",  "[시간] 최종제출_제시_시각"),
    ("final_submit_at", "[시간] 최종제출_제출_시각"),
    ("final_sec",       "[시간] 최종제출_소요(초)"),
    ("total_sec",       "[시간] 총_소요(초)"),
]
_SYSTEM_LEAF_MAP.update(dict(TIMING_COLUMNS))

def get_korean_name(key_path):
    key_str = str(key_path).lower()
    last_part = key_str.split('.')[-1]
    # ★ 개별 설문 문항은 정확 키로 먼저 매핑 (광범위 부분문자열 검사보다 우선 → sd1~4 등 충돌 방지)
    if last_part in _SURVEY_ITEM_MAP:
        return _SURVEY_ITEM_MAP[last_part]
    if last_part in _SYSTEM_LEAF_MAP:
        return _SYSTEM_LEAF_MAP[last_part]
    # ── 경로 맥락이 필요한 항목 (잎 이름만으론 구분 불가) ──
    if "creativity" in key_str and "fit" in key_str: return "[결과] 적합성"
    if "creativity" in key_str and "original" in key_str: return "[결과] 독창성"
    if "creativity" in key_str and "useful" in key_str: return "[결과] 유용성"
    if "confidence" in key_str and "change" in key_str: return "[분석] 확신도 변화량(보조)"
    if "confidence" in key_str and "pre" in key_str: return "[실험] 사전 확신도(보조)"
    if "confidence" in key_str and "post" in key_str: return "[실험] 사후 확신도(보조)"
    if "initial_hi" in key_str:
        if "hallucination_index" in key_str: return "[알고리즘] 초기 환각지수(HI)"
        if "calibration_error" in key_str: return "[알고리즘_초기] 확신-근거 불일치"
        if "affective_risk" in key_str: return "[알고리즘_초기] 정서 기반 판단"
        if "source_risk" in key_str: return "[알고리즘_초기] 출처 모호성"
        if "unsupported_claim" in key_str: return "[알고리즘_초기] 확신 대비 근거 부족"
        if "inconsistency" in key_str: return "[알고리즘_초기] 비일관성"
    if "final_hi" in key_str:
        if "hallucination_index" in key_str: return "[알고리즘] 최종 환각지수(HI)"
        if "calibration_error" in key_str: return "[알고리즘_최종] 확신-근거 불일치"
        if "affective_risk" in key_str: return "[알고리즘_최종] 정서 기반 판단"
        if "source_risk" in key_str: return "[알고리즘_최종] 출처 모호성"
        if "unsupported_claim" in key_str: return "[알고리즘_최종] 확신 대비 근거 부족"
        if "inconsistency" in key_str: return "[알고리즘_최종] 비일관성"
    return f"[미확인] {last_part}"

# ============================================================
# 표준 칼럼 순서 (CANONICAL) — 패널 연동판
# flatten_result_full(result) 가 생성하는 80개 키의 정확한 순열.
# (기존 35개 + 단계별 시각 45개. 시각 칼럼은 맨 뒤에 붙여 기존 35개의 위치는 그대로다.)
# CSV·구글시트 양쪽이 모두 이 순서를 단일 기준으로 사용한다.
# ============================================================
CANONICAL_COLUMNS = [
    # ★ 패널 연동판: 사전·사후 설문 칼럼 제외, 패널_ID·복귀_상태값 추가 (35개)
    "[시스템] 참가자_ID", "[시스템] 패널_ID", "[시스템] 복귀_상태값", "[시스템] 참여_일시",
    "[시스템] 배정_셀", "[시스템] 실험집단", "[시스템] 과제유형", "[시스템] 사용_모델", "[시스템] 실험_설계", "[시스템] 고정_대화_턴수",
    "[과제] 최초 주장 내용", "[실험] 사전 확신도(보조)", "[알고리즘] 초기 환각지수(HI)",
    "[최종] 결과물 제목", "[최종] 판단 이유", "[실험] 사후 확신도(보조)", "[분석] 확신도 변화량(보조)",
    "[분석] 환각지수 감소량", "[알고리즘] 최종 환각지수(HI)",
    "[알고리즘_초기] 확신 대비 근거 부족", "[알고리즘_초기] 출처 모호성", "[알고리즘_초기] 정서 기반 판단", "[알고리즘_초기] 확신-근거 불일치", "[알고리즘_초기] 비일관성",
    "[알고리즘_최종] 확신 대비 근거 부족", "[알고리즘_최종] 출처 모호성", "[알고리즘_최종] 정서 기반 판단", "[알고리즘_최종] 확신-근거 불일치", "[알고리즘_최종] 비일관성",
    "[알고리즘_메타인지] 인지적 거리두기", "[알고리즘_메타인지] 현실 모니터링", "[알고리즘_메타인지] 반사실적 사고", "[알고리즘_메타인지] 지적 겸손",
    "[시스템] 진행된_대화_턴수", "[로그] 대화 전체 기록",
] + [_name for _key, _name in TIMING_COLUMNS]   # ★ 단계별 시각 45개

def flatten_result_full(d, prefix=""):
    """result dict를 전체 칼럼 매핑으로 평탄화."""
    items = {}
    for k, v in d.items():
        full_path = f"{prefix}{k}" if prefix else k
        if isinstance(v, dict):
            items.update(flatten_result_full(v, full_path + "."))
        else:
            mapped_key = get_korean_name(full_path)
            items[mapped_key] = json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
    return items

# ============================================================
# 결과 저장 헬퍼 — CSV·구글시트 공통 (단일 기준: CANONICAL_COLUMNS)
# ============================================================
def _cell_str(v):
    """셀 문자열화 (None→'')."""
    return "" if v is None else str(v)

def _row_dict_from_result(result):
    """result → {한글칼럼명: 값} 평탄화. 관리자 사전설문 우회 흔적은 제거."""
    flat = flatten_result_full(result)
    flat.pop("[미확인] admin_skip", None)
    return flat

def _desired_header(flat, old_header):
    """무손실 헤더 = CANONICAL + (flat의 신규 키) + (구헤더에만 있던 키).
    어떤 값도 버려지지 않도록 모든 키를 보존하되, 표준 칼럼을 앞에 둔다."""
    header = list(CANONICAL_COLUMNS)
    seen = set(header)
    for k in flat.keys():           # 표준에 없는 신규 키 보존
        if k and k not in seen:
            seen.add(k); header.append(k)
    for k in old_header:            # 과거 헤더에만 있던 키도 보존
        if k and k not in seen:
            seen.add(k); header.append(k)
    return header

# ★ append_row 는 반드시 table_range="A1" 로 호출한다.
#   지정하지 않으면 구글시트가 '마지막 표'를 스스로 찾아 그 표의 첫 열부터 붙이는데,
#   표 아래 엉뚱한 칸(예: H13)에 글자가 하나라도 있으면 그 열(H)부터 행이 밀려 저장된다(2026-11-25 실제 발생).
def _save_row_to_gsheet(result):
    """구글시트 results 탭에 1행 추가.
    기존 헤더가 표준과 다르면(구버전) 기존 데이터를 '칼럼명 기준'으로
    새 순서에 무손실 재배치한 뒤 전체를 다시 기록한다.
    - clear() 없이 덮어쓰기 → 중간 실패 시에도 데이터 공백이 생기지 않음
    - value_input_option 미지정(기본 RAW) → 일시 문자열이 날짜로 변환되지 않음
    """
    from gspread.utils import rowcol_to_a1
    ws = _get_worksheet(WS_RESULTS)
    if not ws:
        return False
    flat = _row_dict_from_result(result)
    existing = ws.get_all_values()
    has_header = bool(existing) and any(c.strip() for c in existing[0])
    old_header = existing[0] if has_header else []
    desired = _desired_header(flat, old_header)
    new_row = [_cell_str(flat.get(col, "")) for col in desired]

    # 시트 폭 확보 (절대 축소되지 않도록 하한 적용)
    try:
        ws.resize(rows=max(len(existing) + 10, 1000), cols=max(len(desired) + 5, 26))
    except Exception:
        pass

    # 헤더가 이미 표준과 동일 → 단순 추가
    if has_header and old_header == desired:
        ws.append_row(new_row, table_range="A1")
        return True

    # ★ 기존 헤더가 새 헤더의 '앞부분'과 같으면(칼럼이 뒤에만 추가된 경우: 35 → 80칼럼)
    #   기존 행은 건드리지 않고 헤더 1행만 넓힌 뒤 행을 추가한다.
    #   전체 재기록을 하지 않으므로 두 사람이 동시에 제출해도 서로의 행을 덮어쓰지 않는다.
    old_trim = list(old_header)
    while old_trim and not old_trim[-1].strip():
        old_trim.pop()
    if has_header and old_trim and desired[:len(old_trim)] == old_trim:
        # (인자 이름을 명시: gspread 5.x·6.x 는 update() 의 인자 순서가 서로 달라 이름으로 넘겨야 안전하다)
        ws.update(range_name=f"A1:{rowcol_to_a1(1, len(desired))}", values=[desired])
        ws.append_row(new_row, table_range="A1")
        return True

    # 헤더가 다르거나 없음 → 기존 행을 칼럼명 기준으로 재매핑하여 전체 재기록
    migrated = [desired]
    for row in existing[1:]:
        if not any(c.strip() for c in row):
            continue  # 빈 행 건너뜀
        rowmap = {old_header[i]: row[i] for i in range(min(len(old_header), len(row)))}
        migrated.append([_cell_str(rowmap.get(col, "")) for col in desired])
    migrated.append(new_row)
    # ★ 빈 행을 건너뛰어 행 수가 줄었으면, 아래쪽에 옛 행이 그대로 남지 않도록 빈 줄로 덮어쓴다.
    while len(migrated) < len(existing):
        migrated.append([""] * len(desired))

    end = rowcol_to_a1(len(migrated), len(desired))
    ws.update(f"A1:{end}", migrated)
    return True

# ============================================================
# 호스트 관리 패널
# ============================================================
def render_host_panel():
    with st.sidebar:
        st.markdown("---")
        st.markdown("#### 🔒 관리자 모드")
        if not st.session_state.get("host_auth", False):
            pwd = st.text_input("비밀번호", type="password", key="host_pwd")
            if st.button("인증", key="host_auth_btn"):
                if pwd == HOST_PASSWORD:
                    st.session_state.host_auth = True; st.rerun()
                else: st.error("비밀번호가 틀립니다.")
            return
        st.success("관리자 인증 완료")
        if st.button("로그아웃", key="host_logout"):
            st.session_state.host_auth = False; st.rerun()

        # 셀 현황
        st.markdown("---")
        st.markdown("##### 📊 셀 인원 현황")
        st.caption("※ 최종 제출 완료자 기준 (중도 이탈·관리자 세션 미집계)")
        counts = get_cell_status()
        for k, info in CELLS.items():
            cnt = counts.get(k, 0)
            color = "#E24B4A" if cnt >= MAX_PER_CELL else "#639922"
            st.markdown(f"셀{k} [{info['label']}]: <span style='color:{color};font-weight:600'>{cnt}/{MAX_PER_CELL}</span>", unsafe_allow_html=True)

        # ★ 구글시트 연결 점검 (저장이 안 될 때 원인 확인)
        st.markdown("---")
        st.markdown("##### 🔌 구글시트 연결 점검")
        if st.button("연결 점검 실행", key="host_gs_diag", use_container_width=True):
            d = gsheet_diagnose()
            st.caption(f"서비스 계정: {d['service_account'] or '(Secrets에 없음)'}")
            st.caption(f"대상: {d['target']}")
            if d["ok"]:
                st.success(f"연결 정상 — '{d['title']}' / 탭: {', '.join(d['tabs'])}")
            else:
                st.error(f"연결 실패 — {d['error']}")

        # 관리자 셀 직접 선택
        st.markdown("---")
        st.markdown("##### 🎮 실험 제어")
        cell_choice = st.selectbox("셀 직접 선택", list(CELLS.keys()),
            format_func=lambda k: f"셀{k}: {CELLS[k]['label']}", key="host_cell")
        if st.button("이 셀로 시작 ⏭️", key="host_start_cell", use_container_width=True):
            info = CELLS[cell_choice]
            for k in [kk for kk in st.session_state if kk.startswith("t_")]:
                del st.session_state[k]            # ★ 이전 과제 상태 초기화 (다른 셀 전환 시 잔존 방지)
            st.session_state.participant_id = "ADMIN_" + uuid.uuid4().hex[:6].upper()
            st.session_state["ts_exp_start"] = time.time()   # ★ 관리자 시작도 시작 시각을 새로 기록
            st.session_state.cell = cell_choice
            st.session_state.group = info["group"]
            st.session_state.task_key = info["task"]
            st.session_state.engine = BMDMEngine()
            st.session_state.phase = "task"
            st.rerun()

        # 단계 건너뛰기
        engine_ref = BMDMEngine()
        all_steps = [("intro","인트로"),("task_init","과제—초기입력")]
        for i, s in enumerate(engine_ref.ALL_STRATEGIES):
            all_steps.append((f"task_c{i+1}", f"과제—{engine_ref.STEP_LABELS.get(s,s)}"))
        all_steps += [("final","최종 제출"),("done","완료")]
        step_keys = [s[0] for s in all_steps]
        step_labels = [s[1] for s in all_steps]

        sel = st.selectbox("구간 건너뛰기", range(len(all_steps)),
                           format_func=lambda i: step_labels[i], key="host_skip_sel")
        if st.button("이 구간으로 ⏭️", key="host_skip_go", use_container_width=True):
            target = step_keys[sel]
            if not st.session_state.get("participant_id"):
                info = CELLS[st.session_state.get("cell", cell_choice)]
                st.session_state.participant_id = "ADMIN_" + uuid.uuid4().hex[:6].upper()
                st.session_state.cell = st.session_state.get("cell", cell_choice)
                st.session_state.group = info["group"]
                st.session_state.task_key = info["task"]
                st.session_state.engine = BMDMEngine()
            if target in ("intro","final","done"):
                if target in ("final","done"):
                    _ensure_task_done()
                    st.session_state["t_final_committed"] = False   # ★ 관리자가 최종 제출을 다시 시험할 수 있게
                st.session_state.phase = target
            elif target == "task_init":
                for k in [kk for kk in st.session_state if kk.startswith("t_")]:
                    del st.session_state[k]
                st.session_state.phase = "task"
            elif target.startswith("task_c"):
                cyc = int(target.split("c")[1])
                for k in [kk for kk in st.session_state if kk.startswith("t_")]:
                    del st.session_state[k]        # ★ 잔존 위젯/상태 초기화 후 해당 사이클 재구성
                _setup_task_at_cycle(cyc)
                st.session_state.phase = "task"
            st.rerun()

        # 초기화
        st.markdown("")
        if st.button("🔄 세션만 초기화 (현재 화면)", key="host_reset", use_container_width=True):
            keep = {"host_auth"}
            for k in list(st.session_state.keys()):
                if k not in keep: del st.session_state[k]
            st.session_state.phase = "intro"; st.rerun()

        st.markdown("---")
        st.markdown("##### ⚠️ 데이터 초기화 (영구)")
        st.caption("셀 카운트·수집 데이터는 세션 초기화로 안 지워집니다. 아래로 영구 삭제하세요.")
        confirm = st.checkbox("초기화에 동의합니다 (되돌릴 수 없음)", key="host_reset_confirm")

        if st.button("🧮 셀 카운트만 0으로 초기화", key="host_reset_counts",
                     use_container_width=True, disabled=not confirm):
            reset_cell_counts()
            st.success("셀 카운트를 모두 0으로 초기화했습니다.")
            st.rerun()

        if st.button("🗑️ 셀 카운트 + 수집 응답 전체 삭제", key="host_reset_all_data",
                     use_container_width=True, disabled=not confirm):
            reset_cell_counts()
            reset_all_results()
            st.success(f"셀 카운트와 수집된 모든 응답(구글시트 {WS_RESULTS} 탭 + 로컬 파일)을 삭제했습니다.")
            st.rerun()

        # 현재 세션 모니터링
        st.markdown("---")
        st.markdown("##### 📋 현재 세션")
        if st.session_state.get("panel_id"):
            st.caption(f"panel_id(URL): {st.session_state.panel_id}")
        if st.session_state.get("participant_id"):
            st.caption(f"ID: {st.session_state.participant_id}")
            st.caption(f"셀: {st.session_state.get('cell','?')} ({CELLS.get(st.session_state.get('cell',''),'?').get('label','') if isinstance(CELLS.get(st.session_state.get('cell',''),'?'), dict) else '?'})")
            state_obj = st.session_state.get("t_state")
            if state_obj and state_obj.hallucination_metrics:
                with st.expander("환각지수(HI) 상세", expanded=False):
                    show_metrics_panel(state_obj.hallucination_metrics)
                    mca = state_obj.meta_cognitive_activation
                    st.markdown("**메타인지 활성화(Meta-Cognitive Activation)**")
                    MCA_LABELS = {
                        "cognitive_distance": "인지적 거리두기(self-distancing)",
                        "reality_monitoring": "현실 모니터링(source monitoring)",
                        "counterfactual_simulation": "반사실적 사고(counterfactual thinking)",
                        "epistemic_humility": "지적 겸손(intellectual humility)"
                    }
                    for k,v in mca.items():
                        metric_bar(MCA_LABELS.get(k, k), v)

        # 저장된 결과
        st.markdown("---")
        st.markdown("##### 📁 결과 파일")
        files = sorted(glob.glob("results/*.json"), reverse=True)
        if files:
            st.caption(f"총 {len(files)}건")
            sf = st.selectbox("파일", files, key="host_file")
            if sf:
                with open(sf,"r",encoding="utf-8") as f: data=json.load(f)
                st.json(data, expanded=False)
                st.download_button("다운로드", json.dumps(data,ensure_ascii=False,indent=2),
                                   os.path.basename(sf),"application/json",key="host_dl")
            if len(files)>1:
                all_r = [json.load(open(fp,"r",encoding="utf-8")) for fp in files]
                st.download_button(f"전체 JSON ({len(all_r)}건)",
                                   json.dumps(all_r,ensure_ascii=False,indent=2),
                                   "all_results.json","application/json",key="host_dl_all")
            # CSV 다운로드
            if files:
                all_r = [json.load(open(fp, "r", encoding="utf-8")) for fp in files]
                processed_data = [_row_dict_from_result(r) for r in all_r]

                if processed_data:
                    import io, csv
                    output = io.StringIO()

                    # 저장 경로와 동일한 표준 순서(CANONICAL) + 행에만 있는 신규 키 보존 → 무손실
                    final_columns = list(CANONICAL_COLUMNS)
                    seen = set(final_columns)
                    for row in processed_data:
                        for k in row.keys():
                            if k and k not in seen:
                                seen.add(k); final_columns.append(k)

                    writer = csv.DictWriter(output, fieldnames=final_columns, extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(processed_data)

                    st.download_button(
                        label="📊 전체 데이터 CSV 다운로드",
                        data=output.getvalue().encode('utf-8-sig'),
                        file_name="final_all_results_ordered.csv",
                        mime="text/csv",
                        key="host_dl_csv_final"
                    )


def _ensure_task_done():
    if st.session_state.get("t_is_done"): return
    engine = st.session_state.get("engine", BMDMEngine())
    claim = Claim(content="(관리자 건너뛰기)")
    state = ConversationState()
    state.hallucination_metrics = engine.Calculate_HI(claim, state)
    state.stop_reason = "관리자 건너뛰기"
    st.session_state["t_initial_input"] = "(더미)"
    st.session_state["t_pre_confidence"] = 50
    st.session_state["t_claim"] = claim
    st.session_state["t_state"] = state
    st.session_state["t_initial_metrics"] = state.hallucination_metrics
    st.session_state["t_used_modes"] = []
    st.session_state["t_transcript"] = []
    st.session_state["t_is_done"] = True

def _setup_task_at_cycle(target_cycle):
    engine = st.session_state.get("engine", BMDMEngine())
    group = st.session_state.get("group","experimental")
    task_key = st.session_state.get("task_key","creative")
    claim = Claim(content="(관리자 건너뛰기)")
    state = ConversationState()
    state.hallucination_metrics = engine.Calculate_HI(claim, state)
    st.session_state["t_initial_input"] = "(더미)"
    st.session_state["t_pre_confidence"] = 50
    st.session_state["t_claim"] = claim
    st.session_state["t_state"] = state
    st.session_state["t_initial_metrics"] = state.hallucination_metrics
    transcript = []
    used = []
    for c in range(target_cycle - 1):
        mode = engine.ALL_STRATEGIES[c] if c < len(engine.ALL_STRATEGIES) else engine.ALL_STRATEGIES[-1]
        used.append(mode)
        transcript.append({"cycle":c+1,"mode":mode,"assistant_prompts":MANDATORY_PROMPTS.get(mode,["(더미)"]),
                           "user_response":"(건너뛰기)","hallucination_metrics":{},"meta_cognitive_activation":{}})
        state.cycle_count += 1
    st.session_state["t_transcript"] = transcript
    st.session_state["t_used_modes"] = used
    st.session_state["t_is_done"] = False
    ci = target_cycle - 1
    cur = engine.ALL_STRATEGIES[ci] if ci < len(engine.ALL_STRATEGIES) else engine.ALL_STRATEGIES[-1]
    if group == "experimental":
        st.session_state["t_cur_mode"] = cur
        st.session_state["t_cur_prompts"] = MANDATORY_PROMPTS.get(cur, ["검토해주세요."])
    else:
        st.session_state["t_cur_mode"] = "Control_Supportive"
        st.session_state["t_cur_prompts"] = ["계속 작성해 주세요."]

# ============================================================
# 결과 생성·저장 (패널 연동판)
#   - 사전·사후 설문 없음. 최종 제출(제목·판단 이유·완벽도) + 알고리즘 산출 데이터만 저장.
#   - return_status 에 업체로 돌려보내는 상태코드(완료/아웃)를 함께 기록해 업체 데이터와 대조 가능.
# ============================================================
def _build_timing() -> dict:
    """세션에 기록된 단계별 시각을 저장용 dict로 정리. 도달하지 못한 단계는 None(시트에서는 빈칸)."""
    g = st.session_state.get
    t = {
        "session_start_at":  _ts_fmt(g("ts_session_start")),
        "exp_start_at":      _ts_fmt(g("ts_exp_start")),
        "initial_shown_at":  _ts_fmt(g("t_ts_initial_shown")),
        "initial_submit_at": _ts_fmt(g("t_ts_initial_submit")),
        "initial_sec":       _ts_diff(g("t_ts_initial_shown"), g("t_ts_initial_submit")),
    }
    for key, _label, _mode in TIMING_QUESTIONS:      # 모든 질문 칼럼을 먼저 빈값으로 만들어 둔다
        t[f"{key}_shown_at"] = t[f"{key}_submit_at"] = t[f"{key}_sec"] = None
    # 턴 번호 → 그 턴의 질문 종류. 제출을 마친 턴은 대화 기록에서, 답하던 중인 턴은 현재 질문에서 가져온다.
    transcript = g("t_transcript") or []
    mode_by_turn = {int(tr.get("cycle", i + 1)): tr.get("mode") for i, tr in enumerate(transcript)}
    if not g("t_is_done") and g("t_cur_mode"):
        mode_by_turn.setdefault(len(transcript) + 1, g("t_cur_mode"))
    for k in range(1, FIXED_CYCLES + 1):
        key = _timing_slot(mode_by_turn.get(k), k)
        if not key:
            continue
        shown, sub = g(f"t_ts_turn{k}_shown"), g(f"t_ts_turn{k}_submit")
        t[f"{key}_shown_at"]  = _ts_fmt(shown)
        t[f"{key}_submit_at"] = _ts_fmt(sub)
        t[f"{key}_sec"]       = _ts_diff(shown, sub)
    t["final_shown_at"]  = _ts_fmt(g("t_ts_final_shown"))
    t["final_submit_at"] = _ts_fmt(g("t_ts_final_submit"))
    t["final_sec"]       = _ts_diff(g("t_ts_final_shown"), g("t_ts_final_submit"))
    t["total_sec"]       = _ts_diff(g("ts_exp_start"), g("t_ts_final_submit"))
    return t


def _build_result(status: str, post_conf=None, final_title: str = "", final_reason: str = ""):
    state = st.session_state.get("t_state") or ConversationState()
    init_m = st.session_state.get("t_initial_metrics", {}) or {}
    final_m = state.hallucination_metrics or {}
    pre_conf = st.session_state.get("t_pre_confidence", None)
    pid = st.session_state.get("participant_id", "")
    conf = {"pre": pre_conf, "post": post_conf,
            "change": (post_conf - pre_conf) if (post_conf is not None and pre_conf is not None) else None}
    return {
        "participant_id": pid,
        "panel_id": st.session_state.get("panel_id", ""),
        "return_status": status,
        "experiment_design": {
            "cell": st.session_state.get("cell", ""),
            "group": st.session_state.get("group", ""),
            "task_type": st.session_state.get("task_key", ""),
            "design": "2x2 between-subjects",
            "fixed_cycles": FIXED_CYCLES,
            "api_model": CLAUDE_MODEL,
        },
        "timestamp": now_kst_str(),
        "final_output": {
            "confidence": conf,
            "final_title": final_title,
            "final_reason": final_reason,
        },
        "algorithm_data": {
            "initial_input": st.session_state.get("t_initial_input", ""),
            "initial_hi": init_m,
            "final_hi": final_m,
            "hi_change": round(init_m.get("Hallucination_Index", 0) - final_m.get("Hallucination_Index", 0), 3)
                         if (init_m and final_m) else None,
            "meta_cognitive_activation": state.meta_cognitive_activation,
            "total_cycles": state.cycle_count,
            "transcript": st.session_state.get("t_transcript", []),
        },
        "timing": _build_timing(),   # ★ 단계별 제시·제출 시각과 소요 시간
    }


def _persist_result(result: dict):
    """로컬 JSON + 누적 CSV + 구글시트(panel_results) 저장. 구글시트 실패 시 False 반환."""
    os.makedirs("results", exist_ok=True)
    pid = re.sub(r'[^A-Za-z0-9_\-]', '_', str(result.get("participant_id", "X")))
    fname = f"results/{pid}_{result['experiment_design'].get('cell','X')}_{result.get('return_status','')}_{now_kst().strftime('%Y%m%d_%H%M%S')}.json"
    with open(fname, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    import csv
    csv_path = "results/all_results_korean.csv"
    flat = _row_dict_from_result(result)
    old_rows, old_header = [], []
    if os.path.exists(csv_path):
        try:
            with open(csv_path, "r", newline="", encoding="utf-8-sig") as cf:
                rdr = csv.DictReader(cf)
                old_header = rdr.fieldnames or []
                old_rows = list(rdr)
        except Exception:
            old_rows, old_header = [], []
    csv_columns = _desired_header(flat, old_header)
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as cf:
        writer = csv.DictWriter(cf, fieldnames=csv_columns, extrasaction="ignore")
        writer.writeheader()
        for r in old_rows:
            writer.writerow({k: r.get(k, "") for k in csv_columns})
        writer.writerow(flat)

    try:
        return bool(_save_row_to_gsheet(result))
    except Exception as e:
        _gs_err(f"구글시트 행 저장 실패 — {type(e).__name__}: {e}")
        return False


def _panel_already_completed(panel_id: str) -> bool:
    """같은 panel_id 가 이미 '완료' 상태로 저장되어 있는지 확인 (구글시트 → 로컬 JSON 순)."""
    if not panel_id:
        return False
    ws = _get_worksheet(WS_RESULTS)
    if ws:
        try:
            rows = ws.get_all_values()
            if rows:
                header = rows[0]
                try:
                    i_pid = header.index("[시스템] 패널_ID")
                    i_st = header.index("[시스템] 복귀_상태값")
                except ValueError:
                    i_pid, i_st = None, None
                if i_pid is not None:
                    for r in rows[1:]:
                        if len(r) > max(i_pid, i_st) and r[i_pid] == panel_id and r[i_st] == STATUS_COMPLETE:
                            return True
                return False
        except Exception:
            pass
    for fp in glob.glob("results/*.json"):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("panel_id") == panel_id and d.get("return_status") == STATUS_COMPLETE:
                return True
        except Exception:
            continue
    return False


def _withdraw():
    """중도 종료: 지금까지의 기록을 '아웃' 상태로 저장하고 종료 화면으로. 셀 카운트는 올리지 않는다."""
    if st.session_state.get("participant_id") and not st.session_state.get("_withdraw_saved"):
        try:
            _persist_result(_build_result(STATUS_OUT))
        except Exception:
            pass
        st.session_state["_withdraw_saved"] = True
    st.session_state.phase = "withdrawn"


def render_return_block(status: str):
    """업체 복귀 링크 버튼 (+ 자동 이동 시도). 관리자 세션에는 생성된 URL도 그대로 보여준다."""
    pid = st.session_state.get("panel_id", "") or st.session_state.get("participant_id", "")
    url = build_return_url(pid, status)
    st.link_button("설문으로 돌아가기 →", url, use_container_width=True, type="primary")
    st.caption("※ 반드시 위 버튼을 눌러 설문 화면으로 돌아가야 참여가 최종 인정됩니다.")
    if st.session_state.get("host_auth"):
        st.code(url, language=None)
    if AUTO_REDIRECT and not st.session_state.get("host_auth"):
        import streamlit.components.v1 as components
        components.html(
            f"<script>try{{window.top.location.href={json.dumps(url)};}}catch(e){{}}</script>",
            height=0,
        )


# ============================================================
# 메인 라우팅 (패널 연동판)
#   인트로 → 과제(6사이클) → 최종 제출 → 완료(복귀 링크)
#   중도 종료 → withdrawn(복귀 링크: 아웃) / 정원 마감 → full(복귀 링크: 쿼터 아웃)
# ============================================================
# (set_page_config 는 파일 상단, import 직후로 이동 — Streamlit 1.30 호환)

def init_session():
    for k, v in {"phase": "intro", "host_auth": False}.items():
        if k not in st.session_state:
            st.session_state[k] = v
    # ★ 접속 URL의 panel_id 를 세션에 고정 (최초 1회)
    if "panel_id" not in st.session_state:
        st.session_state.panel_id = get_panel_id_from_url()
    _ts_mark("ts_session_start")   # ★ 이 세션이 처음 열린 시각

init_session()
_apply_pending_commit()   # ★ 반영 도중 끊긴 과제 상태가 있으면 화면을 그리기 전에 마저 반영
render_host_panel()

# 관리자 배너
if st.session_state.get("host_auth"):
    g = st.session_state.get("group", "?")
    c = st.session_state.get("cell", "?")
    p = st.session_state.get("phase", "intro")
    st.markdown(f'<div style="background:#1a1a1a;border:1px solid #444;border-radius:8px;padding:8px 14px;margin-bottom:12px;font-size:13px;color:#fff;">🔧 <b>관리자</b> — 셀{c} | {p} | panel_id={st.session_state.get("panel_id","") or "(없음)"}</div>', unsafe_allow_html=True)

# ★ 접속 경로 검증: panel_id 없이 들어오면 참여 불가 (관리자 인증 세션은 예외)
if (not st.session_state.get("panel_id")
        and not st.session_state.get("host_auth")
        and not str(st.session_state.get("participant_id", "")).startswith("ADMIN_")):
    st.title("⚠️ 접속 오류")
    st.error("유효한 참여 경로가 아닙니다. 조사 안내 메일(또는 설문 화면)의 링크를 통해 다시 접속해 주세요.")
    st.stop()

# 참여 종료 — 사이드바 버튼
if st.session_state.get("phase") in ("task", "final"):
    with st.sidebar:
        st.markdown("---")
        if st.button("🚪 중도 종료", key="withdraw_btn"):
            _withdraw(); st.rerun()
        st.caption("⚠️ 누르시면 과제가 중도에 종료됩니다.")

# 참여 종료 — 각 페이지 하단 '좌측' 작은 버튼
def render_withdraw_button(key_suffix=""):
    st.markdown("")
    col_left, col_right = st.columns([1, 3])
    with col_left:
        if st.button("중도 종료", key=f"withdraw_{key_suffix}", type="secondary"):
            _withdraw(); st.rerun()
    st.caption("⚠️ 누르시면 과제가 중도에 종료됩니다.")

# ── PHASE 0: 인트로 (시작 시 셀 무작위 배정, 참가자에게 조건 비노출) ──
if st.session_state.phase == "intro":
    st.title("🎭 AI 공동 창작 실험")
    st.markdown(f"""
이 실험은 **AI와 함께 글을 작성하는 과정**을 연구하기 위한 것입니다.

- 소요 시간: 약 **10분**
- **1가지 과제**를 AI와 함께 수행합니다
- AI와 **{FIXED_CYCLES}회** 대화를 진행합니다
- 마지막에 **최종 결과물을 제출**하면 과제가 끝나며, 완료 화면의 버튼을 눌러 설문으로 돌아가시면 됩니다
- 모든 응답은 연구 목적으로만 익명 활용됩니다
    """)
    if st.button("실험 시작하기", use_container_width=True, type="primary"):
        st.session_state["ts_exp_start"] = RUN_TS   # ★ '실험 시작하기'를 누른 시각
        pid = st.session_state.get("panel_id", "")
        is_admin = bool(st.session_state.get("host_auth"))
        # 중복 참여 차단 (관리자 세션 제외)
        if not is_admin and _panel_already_completed(pid):
            st.session_state.participant_id = pid
            st.session_state.already_done = True
            st.session_state.phase = "done"; st.rerun()
        cell = choose_random_cell()
        if cell is None:
            st.session_state.participant_id = pid
            if not is_admin:
                try:
                    _persist_result(_build_result(STATUS_FULL))   # 정원 마감 접속도 대조용으로 1행 기록
                except Exception:
                    pass
            st.session_state.phase = "full"; st.rerun()
        info = CELLS[cell]
        for k in [kk for kk in st.session_state if kk.startswith("t_")]:
            del st.session_state[k]
        st.session_state.participant_id = ("ADMIN_" + uuid.uuid4().hex[:6].upper()) if is_admin else pid
        st.session_state.cell = cell
        st.session_state.group = info["group"]
        st.session_state.task_key = info["task"]
        st.session_state.engine = BMDMEngine()
        st.session_state.phase = "task"
        st.rerun()

# ── PHASE 1: 과제 수행 (app.py 와 동일) ──
elif st.session_state.phase == "task":
    run_task_phase()

# ── PHASE 2: 최종 제출 (사후 설문 대신 과제 결과물만 제출) ──
elif st.session_state.phase == "final":
    task_key = st.session_state.get("task_key", "creative")
    task = TASK_INFO[task_key]
    final_run_ts = RUN_TS            # ★ 이번 실행 시작 시각 ≈ 제출을 서버가 받은 시각
    # ★ 저장은 이미 끝났는데 완료 화면으로 넘어가기 직전에 실행이 끊긴 경우(중복 클릭) → 다시 저장하지 않고 완료 화면으로
    if st.session_state.get("t_final_committed"):
        st.session_state.phase = "done"
        st.rerun()
    _ts_mark("t_ts_final_shown")     # ★ 최종 제출 화면을 처음 보여 준 시각
    st.title("📝 최종 제출")
    st.caption("AI와의 대화를 바탕으로 최종 결과물을 제출해 주세요.")
    with st.expander("📌 내가 처음 작성한 내용 보기", expanded=False):
        st.write(st.session_state.get("t_initial_input", ""))
    with st.form("final_form"):
        final_title = st.text_input(task["final_label"], key="final_title")
        final_reason = st.text_area("최종 판단 이유", height=100, key="final_reason")
        # ★ 슬라이더 초기값 0 + 필수 조작 (0에서 움직이지 않으면 진행 불가)
        post_conf = st.slider("최종 결과물이 얼마나 완벽하다고 생각하시나요? (%)", 0, 100, 0, key="post_conf")  # 보조 탐색지표
        st.caption("※ 슬라이더를 움직여 값을 선택해 주세요. (필수)")
        submitted = st.form_submit_button("최종 제출 완료", use_container_width=True, type="primary")
    if submitted:
        if not final_title.strip():
            st.warning("최종 결과물(제목 또는 한 줄 요약)을 입력해 주세요.")
        elif not final_reason.strip():
            st.warning("최종 판단 이유를 입력해 주세요.")
        elif post_conf == 0:
            st.warning("완벽도 슬라이더를 움직여 값을 선택해 주세요.")
        else:
            st.session_state["t_ts_final_submit"] = final_run_ts   # ★ 최종 제출 시각
            result = _build_result(STATUS_COMPLETE, post_conf, final_title.strip(), final_reason.strip())
            _is_admin_row = str(st.session_state.get("participant_id", "")).startswith("ADMIN_")
            _cell_key = st.session_state.get("cell", "")
            # ★ 이 표시 이후로는 버튼이 또 눌려 다시 실행돼도 저장·카운트를 반복하지 않는다(중복 행 방지).
            st.session_state["t_final_committed"] = True
            try:
                saved_ok = _persist_result(result)
            except Exception:
                st.session_state["t_final_committed"] = False   # 저장 자체가 실패하면 다시 제출할 수 있게 되돌림
                raise
            if not _is_admin_row:
                try:
                    increment_cell_count(_cell_key)
                except Exception:
                    pass
            st.session_state.gsheet_saved = saved_ok
            st.session_state.saved_result = result
            st.session_state.phase = "done"
            st.rerun()
    render_withdraw_button("final")

# ── PHASE 3: 완료 → 업체 복귀(완료) ──
elif st.session_state.phase == "done":
    st.title("✅ 실험 완료!")
    if st.session_state.get("already_done"):
        st.info("이미 참여를 완료하신 기록이 있습니다. 아래 버튼을 눌러 설문으로 돌아가 주세요.")
    else:
        st.success("과제를 완료해주셔서 진심으로 감사드립니다. 응답이 정상적으로 저장되었습니다.")
        if st.session_state.get("host_auth") and st.session_state.get("gsheet_saved") is False:
            st.warning("(관리자) 구글시트 저장 실패 — 로컬 JSON/CSV에는 저장되었습니다.\n\n"
                       f"원인: {st.session_state.get('_gs_error', '알 수 없음')}")
    render_return_block(STATUS_COMPLETE)

# ── PHASE 4: 참여 종료(중도 철회) → 업체 복귀(아웃) ──
elif st.session_state.phase == "withdrawn":
    st.title("🚪 참여가 종료되었습니다")
    st.info("연구 참여를 중단하셨습니다. 참여해 주셔서 감사합니다.")
    st.markdown("참여 도중 언제든지 중단할 수 있으며, 이에 따른 어떠한 불이익도 발생하지 않습니다.")
    render_return_block(STATUS_OUT)

# ── PHASE 5: 정원 마감 → 업체 복귀(쿼터 아웃) ──
elif st.session_state.phase == "full":
    st.title("🙏 참여 정원이 마감되었습니다")
    st.warning("모든 실험 조건의 참여 인원이 모두 채워져 더 이상 참여하실 수 없습니다. 관심을 가져 주셔서 감사합니다.")
    render_return_block(STATUS_FULL)
