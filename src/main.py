"""엔트리포인트: 노션 협찬 DB → 결과물 URL → Apify 수집 → 지표·분석 → 노션 기입 → 대시보드.

사용:
  python -m src.main                  # 전체 파이프라인
  python -m src.main --dry-run        # 노션 기입 생략 (수집·분석·렌더만)
  python -m src.main --only user1,user2
  python -m src.main --skip-analysis  # Claude 호출 생략
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from src import analysis as az
from src import metrics as mx
from src.apify_client import fetch_account, fetch_followers, fetch_posts_by_urls
from src.merge import merge_sponsored_post
from src.notion_source import fetch_output_rows, fetch_sponsor_rows, find_output_db_id
from src.notion_write import update_hub_status, update_output_row, update_row_score
from src.render import render_html
from src.usernames import extract_shortcode, normalize_username, parse_follower_count

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent.parent
SPON_DIR = ROOT / "data" / "sponsorships"
ACC_DIR = ROOT / "data" / "accounts"

log = logging.getLogger("main")


def load_config(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _load_json(f: Path) -> dict:
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("손상된 데이터 파일 무시: %s", f)
    return {}


def _save_json(f: Path, data: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _page_key(page_id: str) -> str:
    return page_id.replace("-", "")


def build_row_states(notion_rows: list[dict], cfg: dict, now: datetime) -> list[dict]:
    """노션 행 + 저장분 → 작업 상태 목록. 결과물 DB도 여기서 읽는다 (필요한 행만)."""
    version = cfg["notion"]["version"]
    states = []
    for nrow in notion_rows:
        stored = _load_json(SPON_DIR / f"{_page_key(nrow['page_id'])}.json")
        state = {**stored, **nrow}
        state["username"] = normalize_username(nrow["row_title_raw"])
        state["followers_notion"] = parse_follower_count(nrow["followers_notion_raw"])
        state.setdefault("posts", [])
        state["flags"] = {
            "unresolvable_username": state["username"] is None,
            "non_instagram": "인스타" not in (nrow["media"] or ["인스타"]),
            "overdue_no_output": False,
            "account_unavailable": stored.get("flags", {}).get("account_unavailable", False),
        }
        if state["flags"]["non_instagram"] or state["flags"]["unresolvable_username"]:
            states.append(state)
            continue

        # 종료 + 전부 동결·지표·노션 기입·최종 평가 완료 → 하위 DB·Apify 재조회 생략 (비용 고정)
        # 최종 평가가 없으면 계속 처리 대상으로 남겨 재시도한다 (동결 게시물이라 Apify 비용은 없음)
        all_done = (nrow["status"] == "종료" and state["posts"]
                    and all(p.get("frozen") and p.get("metrics_updated_at")
                            and p.get("last_written_reaction")
                            and (p.get("analysis") or {}).get("final_verdict")
                            for p in state["posts"])
                    and state.get("last_written_score") is not None)
        state["_settled"] = bool(all_done)
        if all_done:
            states.append(state)
            continue

        if not state.get("child_db_id"):
            state["child_db_id"] = find_output_db_id(nrow["page_id"], version)
        output_rows = fetch_output_rows(state["child_db_id"], version) if state["child_db_id"] else []

        # 결과물 행(URL 있는 것)을 posts 뼈대로 병합 — 저장분과 notion_row_id 로 매칭
        by_row_id = {p.get("notion_row_id"): p for p in state["posts"]}
        posts = []
        url_count = 0
        for orow in output_rows:
            sc = extract_shortcode(orow["url"])
            if orow["url"]:
                url_count += 1
            if not sc:
                continue  # URL 없음(미업로드) 또는 인스타 게시물 URL 아님
            old = by_row_id.get(orow["notion_row_id"], {})
            posts.append({**old, "notion_row_id": orow["notion_row_id"],
                          "url": orow["url"], "shortcode": sc,
                          "media_kind": orow["media_kind"] or "피드",
                          "upload_date_notion": orow["upload_date_notion"]})
        # 결과물 DB 접근 불가 등으로 이번에 못 읽었으면 저장분 유지
        state["posts"] = posts if output_rows else state["posts"]
        state["flags"]["overdue_no_output"] = mx.overdue_flag(
            nrow["status"], nrow["delivery_date"], url_count,
            now.date(), cfg["flags"]["overdue_days"])
        states.append(state)
    return states


COLLECT = {"calls": 0, "fails": 0, "direct_fail": False}  # Apify 호출 건전성 (실행 끝에 판정)


def _refresh_snapshot(username: str, acc_stored: dict, cfg: dict,
                      now: datetime) -> dict:
    """계정 스냅샷(최근 게시물+팔로워) 갱신 — 주기 실행. 실패 시 저장분 유지."""
    actor = cfg["apify"]["actor"]
    try:
        snap = fetch_account(username, actor, cfg["apify"]["results_type"],
                             cfg["apify"]["recent_limit"])
        followers = snap["followers_count"]
        followers_at = acc_stored.get("followers_updated_at")
        if not followers:
            try:
                followers = fetch_followers(username, actor)
                followers_at = now.isoformat()
            except Exception as e:  # noqa: BLE001
                log.warning("팔로워 조회 실패 @%s: %s", username, str(e).splitlines()[0])
                followers = acc_stored.get("followers_count")
        else:
            followers_at = now.isoformat()
        # 프로필이 정상 응답인데 빈 결과 → 비공개/삭제 후보.
        # 일시적 차단일 수 있어 empty_streak 2회 연속일 때만 '조회 불가'로 판정.
        if not snap["posts"] and not followers:
            streak = (acc_stored.get("empty_streak") or 0) + 1
            log.warning("계정 빈 응답 @%s (연속 %d회%s)", username, streak,
                        " → 조회 불가 판정" if streak >= 2 else "")
            return {**acc_stored, "username": username,
                    "recent_posts": acc_stored.get("recent_posts", []),
                    "empty_streak": streak, "ok": False, "_fresh_snap": False}
        return {
            "username": username,
            "followers_count": followers,
            "followers_updated_at": followers_at,
            "recent_posts": snap["posts"],
            "fetched_at": now.isoformat(),
            "empty_streak": 0,
            "ok": True,
            "_fresh_snap": True,
        }
    except Exception as e:  # noqa: BLE001
        # API 오류(한도 초과 등)는 계정 상태와 무관 → empty_streak 유지, 플래그 근거 아님
        COLLECT["fails"] += 1
        log.warning("수집 실패 @%s: %s — 저장분 유지", username, str(e).splitlines()[0])
        return {**acc_stored, "username": username,
                "recent_posts": acc_stored.get("recent_posts", []),
                "ok": False, "_fresh_snap": False}


def collect_accounts(states: list[dict], cfg: dict, now: datetime) -> dict[str, dict]:
    """수집 전략: 협찬 게시물 지표는 매일 URL 직접 조회(게시물당 결과 1건),
    계정 스냅샷(베이스라인·팔로워)은 baseline_refresh_days 주기로만 갱신 — 비용 최소화.

    반환: username → {followers_count, recent_posts(베이스라인용), fresh_posts(오늘 지표), ok}
    """
    need: dict[str, set[str]] = {}
    for s in states:
        if s.get("_settled") or not s.get("username"):
            continue
        pending = [p for p in s["posts"]
                   if not (p.get("frozen") and p.get("metrics_updated_at"))]
        if pending:
            need.setdefault(s["username"], set()).update(
                p["shortcode"] for p in pending)

    refresh_days = cfg["apify"].get("baseline_refresh_days", 7)
    accounts: dict[str, dict] = {}
    for username in need:
        acc_stored = _load_json(ACC_DIR / f"{username}.json")
        snap_age = None
        if acc_stored.get("fetched_at"):
            try:
                snap_age = (now - datetime.fromisoformat(acc_stored["fetched_at"])).days
            except ValueError:
                snap_age = None
        if (not acc_stored.get("recent_posts") or snap_age is None
                or snap_age >= refresh_days):
            COLLECT["calls"] += 1
            accounts[username] = _refresh_snapshot(username, acc_stored, cfg, now)
        else:
            accounts[username] = {**acc_stored, "username": username,
                                  "ok": True, "_fresh_snap": False}
        accounts[username]["fresh_posts"] = list(
            accounts[username]["recent_posts"]) if accounts[username].get("_fresh_snap") else []

    # 오늘 스냅샷에 없는 협찬 게시물 → 전 계정 모아 한 번에 직접 조회 (게시물당 결과 1건)
    url_by_shortcode: dict[str, str] = {}
    for s in states:
        u = s.get("username")
        if not u or u not in accounts:
            continue
        have = {p["post_id"] for p in accounts[u]["fresh_posts"]}
        for p in s["posts"]:
            if (p["shortcode"] in need.get(u, set()) and p["shortcode"] not in have):
                url_by_shortcode[p["shortcode"]] = p["url"]
    missing_urls = list(dict.fromkeys(url_by_shortcode.values()))
    if missing_urls:
        log.info("협찬 게시물 %d개 직접 조회", len(missing_urls))
        COLLECT["calls"] += 1
        try:
            direct = fetch_posts_by_urls(missing_urls, cfg["apify"]["actor"])
            sc_to_user = {sp["shortcode"]: s2["username"] for s2 in states
                          if s2.get("username") for sp in s2["posts"]}
            for p in direct:
                owner = (p.get("owner_username") or "").lower()
                u = owner if owner in accounts else sc_to_user.get(p["post_id"])
                if u in accounts:
                    accounts[u]["fresh_posts"].append(p)
        except Exception as e:  # noqa: BLE001
            COLLECT["fails"] += 1
            COLLECT["direct_fail"] = True
            log.warning("직접 조회 실패: %s", " ".join(str(e).split())[:400])

    for u, acc in accounts.items():
        _save_json(ACC_DIR / f"{u}.json",
                   {k: v for k, v in acc.items() if not k.startswith("_") and k != "fresh_posts"})
    return accounts


def finalize_row(state: dict, accounts: dict[str, dict], cfg: dict, now: datetime,
                 dry_run: bool, skip_analysis: bool) -> dict:
    """행 하나: 병합 → 지표 → 분석 → 노션 기입 → 저장."""
    username = state.get("username")
    acc = accounts.get(username) if username else None
    if acc is not None:
        # 빈 응답 2회 연속일 때만 조회 불가 — API 오류(수집 실패)는 플래그 근거가 아님
        state["flags"]["account_unavailable"] = (acc.get("empty_streak") or 0) >= 2
    if acc:
        state["followers"] = acc.get("followers_count") or state.get("followers_notion")
    else:
        state["followers"] = state.get("followers") or state.get("followers_notion")

    # 오늘 지표는 fresh_posts(직접 조회+오늘 스냅샷)에서만 — 지난 스냅샷의 낡은 지표 금지
    fresh_by_sc = {p["post_id"]: p for p in (acc or {}).get("fresh_posts", [])}
    all_sponsored = {p["shortcode"] for p in state["posts"]}

    # 상품가액은 게시물 수로 균등 배분 (릴스1+피드1에 14만원이면 각 7만원)
    n_posts = len(state["posts"])
    alloc_value = ((state.get("product_value_krw") or 0) / n_posts
                   if n_posts and state.get("product_value_krw") else None)

    merged_posts = []
    for post in state["posts"]:
        fresh = fresh_by_sc.get(post["shortcode"])
        baseline = None
        if acc and acc.get("recent_posts"):
            # 베이스라인은 주기 갱신되는 스냅샷 기준 (평소 중앙값은 하루 만에 안 변함)
            baseline = mx.compute_baseline(
                acc["recent_posts"], all_sponsored, post.get("media_kind") or "피드",
                cfg["baseline"]["max_posts"], cfg["baseline"]["min_posts"])
        p = merge_sponsored_post(post, fresh, baseline, now, cfg["freeze_days"])
        p["computed"] = {
            "er": mx.engagement_rate(p.get("metrics", {}), state["followers"]),
            "vs_baseline": mx.vs_baseline(p, p.get("baseline")),
            "cost_per_eng": mx.cost_per_engagement(alloc_value, p.get("metrics", {})),
            "cost_per_view": mx.cost_per_view(alloc_value, p.get("metrics", {})),
        }
        merged_posts.append(p)
    state["posts"] = merged_posts

    # 분석 (게시물당 D+3·D+14 각 1회 + 동결 전환 시 최종 1회, 전부 캐시)
    if not skip_analysis:
        for p in state["posts"]:
            if not p.get("metrics_updated_at"):
                continue
            days = p.get("days_since_post")
            if not p.get("frozen") and isinstance(days, int):
                a = p.get("analysis", {})
                if 3 <= days < 14 and not a.get("d3"):
                    out = az.analyze_post_checkpoint(state, p, "초기", cfg["claude"], now)
                    if out:
                        p["analysis"] = {**a, "d3": out}
                a = p.get("analysis", {})
                if days >= 14 and not a.get("d14"):
                    out = az.analyze_post_checkpoint(state, p, "중간", cfg["claude"], now)
                    if out:
                        p["analysis"] = {**a, "d14": out}
            if p.get("frozen") and not p.get("analysis", {}).get("final_verdict"):
                out = az.analyze_post_final(state, p, cfg["claude"], now)
                if out:
                    p["analysis"] = {**p.get("analysis", {}), **out}

    # 노션 기입 (멱등: 직전 기록과 같으면 생략)
    if not dry_run:
        version = cfg["notion"]["version"]
        for p in state["posts"]:
            if not p.get("metrics_updated_at"):
                continue
            reaction = mx.reaction_text(p)
            if reaction != p.get("last_written_reaction"):
                if update_output_row(p["notion_row_id"], reaction,
                                     now.strftime("%Y-%m-%d"), version,
                                     db_id=state.get("child_db_id")):
                    p["last_written_reaction"] = reaction
                    log.info("노션 반응도 기입 @%s %s: %s", username, p["shortcode"], reaction)
        score = mx.row_score(state["posts"])
        if score is not None and score != state.get("last_written_score"):
            if update_row_score(state["page_id"], score, version):
                state["last_written_score"] = score
                log.info("노션 메인 반응도 기입 @%s: %d", username, score)

    _save_json(SPON_DIR / f"{_page_key(state['page_id'])}.json",
               {k: v for k, v in state.items() if not k.startswith("_")})
    n_collected = sum(1 for p in state["posts"] if p.get("metrics_updated_at"))
    log.info("%s(@%s): 게시물 %d개 중 지표 %d개 · 상태 %s%s",
             state["row_title_raw"], username, len(state["posts"]), n_collected,
             state["status"],
             " · ⚠️업로드누락" if state["flags"]["overdue_no_output"] else "")
    return state


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="노션 기입 생략")
    ap.add_argument("--only", default=None, help="특정 username 만 (콤마 구분)")
    ap.add_argument("--skip-analysis", action="store_true", help="Claude 분석 생략")
    args = ap.parse_args()

    for key in ("NOTION_TOKEN", "ANTHROPIC_API_KEY", "APIFY_TOKEN"):
        if not os.environ.get(key):
            print(f"{key} 환경변수가 없습니다", file=sys.stderr)
            return 1

    cfg = load_config(ROOT / "config.yaml")
    now = datetime.now(KST)

    notion_rows = fetch_sponsor_rows(cfg["notion"]["sponsor_db_id"], cfg["notion"]["version"])
    log.info("협찬 행 %d개 (진행 중·종료)", len(notion_rows))
    states = build_row_states(notion_rows, cfg, now)

    if args.only:
        wanted = {u.strip().lower() for u in args.only.split(",")}
        work = [s for s in states if s.get("username") in wanted]
    else:
        work = states
    log.info("이번 실행 대상 %d행 (전체 %d행)", len(work), len(states))

    accounts = collect_accounts(work, cfg, now)
    done_by_page = {}
    for s in work:
        if s["flags"]["non_instagram"] or s["flags"]["unresolvable_username"]:
            _save_json(SPON_DIR / f"{_page_key(s['page_id'])}.json",
                       {k: v for k, v in s.items() if not k.startswith("_")})
            done_by_page[s["page_id"]] = s
        elif s.get("_settled"):
            done_by_page[s["page_id"]] = s
        else:
            done_by_page[s["page_id"]] = finalize_row(
                s, accounts, cfg, now, args.dry_run, args.skip_analysis)

    # --only 로 일부만 처리해도 대시보드는 항상 전체 행으로 렌더
    all_rows = [done_by_page.get(s["page_id"], s) for s in states]

    flags = {
        "overdue": [s for s in all_rows if s["flags"].get("overdue_no_output")],
        "unresolvable": [s for s in all_rows if s["flags"].get("unresolvable_username")],
        "unavailable": [s for s in all_rows if s["flags"].get("account_unavailable")],
        "non_instagram": [s for s in all_rows if s["flags"].get("non_instagram")],
    }
    digest = None
    if not args.skip_analysis:
        digest = az.daily_digest(all_rows, flags, cfg["claude"], now)

    site = ROOT / "site"
    site.mkdir(exist_ok=True)
    (site / "index.html").write_text(
        render_html(all_rows, flags, digest, now), encoding="utf-8")

    # 실행 건전성: 수집·AI 가 절반 이상 실패하면 실패로 본다. 실행 자체는 끝까지 돌려
    # 대시보드는 갱신하되, 워크플로 마지막 단계가 health.txt 를 보고 실행을 '실패'로
    # 표시해 GitHub 메일 알림이 가게 한다 (크레딧 소진·토큰 만료가 몇 주씩 묻혔던 문제).
    problems = []
    for name, st in (("Apify 수집", COLLECT), ("AI 분석", az.STATS)):
        if st["fails"] >= 1 and st["fails"] * 2 >= st["calls"]:
            problems.append(f"{name} 실패 {st['fails']}/{st['calls']}건")
    # 게시물 지표 대부분이 하루 한 번의 직접 조회로 들어오므로, 이게 실패하면 그것만으로 이상
    if COLLECT["direct_fail"] and not any(x.startswith("Apify") for x in problems):
        problems.append("Apify 게시물 직접 조회 실패")
    (ROOT / "health.txt").write_text("\n".join(problems), encoding="utf-8")
    if problems:
        log.error("실행 건전성 이상: %s", " · ".join(problems))

    # 허브 페이지 상단 콜아웃에 실행 요약 1줄
    if not args.dry_run and cfg["notion"].get("hub_page_id"):
        tracked = [p for r in all_rows for p in r.get("posts", [])
                   if p.get("metrics_updated_at")]
        live = sum(1 for p in tracked if not p.get("frozen"))
        n_flags = sum(len(v) for v in flags.values())
        update_hub_status(
            cfg["notion"]["hub_page_id"],
            f"마지막 자동 분석: {now.strftime('%Y-%m-%d %H:%M')} KST · "
            f"추적 협찬 {len(all_rows)}건 · 지표 수집 게시물 {len(tracked)}개"
            f"(집계 중 {live}) · 확인 필요 {n_flags}건"
            + (f" · ⚠️ {' · '.join(problems)}" if problems else ""),
            cfg["notion"]["version"])

    print(f"완료: 협찬 {len(all_rows)}행 → site/index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
