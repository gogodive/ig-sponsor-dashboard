"""수집·분석 결과 → 단일 HTML 대시보드 (ig-ref-dashboard 렌더러 개조판)."""

from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, Undefined, select_autoescape

from src import metrics as mx

KST = timezone(timedelta(hours=9))
_TEMPLATE_DIR = Path(__file__).parent

BRAND_COLORS = {
    "고고다이브": "#1565c0",   # 파란색
    "딥바이브": "#00acc1",     # 아쿠아
    "라세린": "#d81b60",       # 핑크
    "시크릿스": "#6d4c41",     # 브라운
    "인투더블루": "#2e7d32",   # 녹색
    "기타": "#616161",
}
BRAND_ORDER = ["고고다이브", "인투더블루", "딥바이브", "라세린", "시크릿스", "기타"]


def _fmt_num(v) -> str:
    if v is None or isinstance(v, Undefined):
        return "–"
    return f"{v:,}" if isinstance(v, int) else f"{v:,.0f}"


def _fmt_pct(v) -> str:
    if v is None or isinstance(v, Undefined):
        return "–"
    return f"{v * 100:.1f}%"


def _fmt_x(v) -> str:
    if v is None or isinstance(v, Undefined):
        return "–"
    return f"{v:.1f}x"


def _fmt_krw(v) -> str:
    if v is None or isinstance(v, Undefined):
        return "–"
    if v >= 10_000:
        return f"{v / 10_000:,.0f}만원"
    return f"{v:,.0f}원"


def _fmt_date(ts) -> str:
    """ISO datetime('2026-07-10T07:11:00Z') 또는 'YYYY-MM-DD' → KST 날짜."""
    if not ts or isinstance(ts, Undefined):
        return ""
    ts = str(ts)
    try:
        dt = datetime.fromisoformat(ts.replace("+0000", "+00:00").replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = dt.astimezone(KST)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return ts[:10]


def _thumb_proxy(url) -> str:
    """인스타 CDN 은 CORP: same-origin 이라 weserv 이미지 프록시를 경유시킨다."""
    if not url or isinstance(url, Undefined):
        return ""
    return "https://images.weserv.nl/?url=" + urllib.parse.quote(str(url), safe="")


def _vs_class(v) -> str:
    if v is None:
        return "na"
    if v >= 1.5:
        return "good"
    if v >= 0.7:
        return "mid"
    return "bad"


def _primary_brand(row: dict) -> str:
    brands = row.get("brands") or []
    return brands[0] if brands else "기타"


def _agg(rows: list[dict], key_fn, kind: str) -> list[dict]:
    """브랜드/담당자별 유형 분리 집계. kind='릴스'는 조회 기준, '피드'는 참여 기준."""
    want_reel = kind == "릴스"
    buckets: dict[str, dict] = {}
    for r in rows:
        typed = [p for p in r.get("posts", [])
                 if p.get("metrics_updated_at")
                 and ((p.get("media_kind") or "피드") == "릴스") == want_reel]
        if not typed:
            continue
        key = key_fn(r) or "미지정"
        b = buckets.setdefault(key, {"key": key, "rows": 0, "posts": 0,
                                     "total": 0, "vs": [], "cost": []})
        b["rows"] += 1
        for p in typed:
            b["posts"] += 1
            m = p.get("metrics", {})
            c = p.get("computed", {})
            b["total"] += (m.get("views") or 0) if want_reel else \
                (mx.engagement(m) or 0)
            if isinstance(c.get("vs_baseline"), (int, float)):
                b["vs"].append(c["vs_baseline"])
            cost = c.get("cost_per_view") if want_reel else c.get("cost_per_eng")
            if isinstance(cost, (int, float)):
                b["cost"].append(cost)
    out = []
    for b in buckets.values():
        b["vs_mean"] = sum(b["vs"]) / len(b["vs"]) if b["vs"] else None
        b["cost_mean"] = sum(b["cost"]) / len(b["cost"]) if b["cost"] else None
        out.append(b)
    out.sort(key=lambda x: -(x["vs_mean"] or 0))
    return out


def _ranking(rows: list[dict], kind: str, limit: int = 20) -> list[dict]:
    """협찬 건별 절대 성과 랭킹 (유형별). kind='릴스'는 조회당 비용, '피드'는 참여당 비용 순.

    상품가액은 협찬 건 전체 기준(피드+릴스 포함)이라 유형 분리 시에도 그대로 사용.
    """
    want_reel = kind == "릴스"
    items = []
    for r in rows:
        views = eng = n = 0
        live_days = []
        # 피드 랭킹은 참여 기준이라 좋아요 숨김 게시물을 빼고 그 몫의 가액도 뺀다
        def _usable(p):
            return want_reel or not mx.likes_hidden(p.get("metrics", {}))
        typed_total = sum(1 for p in r.get("posts", [])
                          if ((p.get("media_kind") or "피드") == "릴스") == want_reel
                          and _usable(p))
        for p in r.get("posts", []):
            if not p.get("metrics_updated_at"):
                continue
            if ((p.get("media_kind") or "피드") == "릴스") != want_reel:
                continue
            if not _usable(p):
                continue
            m = p.get("metrics", {})
            n += 1
            if not p.get("frozen"):
                live_days.append(p.get("days_since_post"))
            if isinstance(m.get("views"), int):
                views += m["views"]
            eng += mx.engagement(m) or 0
        if n == 0:
            continue
        # 상품가액은 유형별 게시물 수 비율로 배분 (릴스1+피드1에 14만원 → 각 7만원)
        value = r.get("product_value_krw")
        total_posts = len(r.get("posts", []))
        share = (value * typed_total / total_posts) if value and total_posts else None
        days = [d for d in live_days if isinstance(d, int)]
        items.append({
            "row": r, "posts_n": n, "views": views or None, "eng": eng or None,
            "value_share": share,
            "frozen_all": not live_days,          # 집계된 게시물이 전부 확정
            "live_days": min(days) if days else None,  # 집계중인 게시물 중 가장 최근 D+n
            "cpe": (share / eng) if share and eng else None,
            "cpv": (share / views) if share and views else None,
        })
    if want_reel:
        items.sort(key=lambda x: (x["cpv"] is None, x["cpv"] or 0, -(x["views"] or 0)))
    else:
        items.sort(key=lambda x: (x["cpe"] is None, x["cpe"] or 0, -(x["eng"] or 0)))
    return items[:limit]


def render_html(rows: list[dict], flags: dict, digest: dict | None,
                generated_at: datetime) -> str:
    env = Environment(
        loader=FileSystemLoader(_TEMPLATE_DIR),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["num"] = _fmt_num
    env.filters["pct"] = _fmt_pct
    env.filters["x"] = _fmt_x
    env.filters["krw"] = _fmt_krw
    env.filters["date"] = _fmt_date
    env.filters["thumb"] = _thumb_proxy
    tpl = env.get_template("template.html")

    # 결과물 URL 이 있는 행만 카드로 노출 (URL 없는 행은 ⚠️ 패널에서만 관리)
    visible = [r for r in rows
               if not r.get("flags", {}).get("non_instagram")
               and not r.get("flags", {}).get("unresolvable_username")
               and r.get("posts")]
    for r in visible:
        # 게시물당 비용은 항상 배분 가액 기준으로 렌더 시 재계산
        # (동결·정산된 행의 저장분이 옛 기준이어도 표시는 일관되게)
        n = len(r.get("posts", []))
        value = r.get("product_value_krw")
        alloc = (value / n) if value and n else None
        for p in r.get("posts", []):
            c = p.setdefault("computed", {})
            c["cost_per_eng"] = mx.cost_per_engagement(alloc, p.get("metrics", {}))
            c["cost_per_view"] = mx.cost_per_view(alloc, p.get("metrics", {}))
            p["_vs_class"] = _vs_class(c.get("vs_baseline"))
        r["_last_post"] = max((p.get("posted_at") or p.get("upload_date_notion") or ""
                               for p in r.get("posts", [])), default="")

    by_brand: dict[str, list[dict]] = {}
    for r in visible:
        by_brand.setdefault(_primary_brand(r), []).append(r)
    order = [b for b in BRAND_ORDER if b in by_brand] + \
            [b for b in by_brand if b not in BRAND_ORDER]
    groups = []
    for b in order:
        rs = by_brand[b]
        rs.sort(key=lambda r: r["_last_post"], reverse=True)  # 최신 게시물 순
        groups.append({"name": b, "color": BRAND_COLORS.get(b, "#616161"), "rows": rs,
                       "ranking_reels": _ranking(rs, "릴스"),
                       "ranking_feeds": _ranking(rs, "피드")})

    tracked = [p for r in visible for p in r.get("posts", []) if p.get("metrics_updated_at")]
    live = [p for p in tracked if not p.get("frozen")]
    vs_vals = [p["computed"]["vs_baseline"] for p in tracked
               if isinstance(p.get("computed", {}).get("vs_baseline"), (int, float))]
    kpi = {
        "rows": len(visible),
        "live_posts": len(live),
        "frozen_posts": len(tracked) - len(live),
        "vs_mean": (sum(vs_vals) / len(vs_vals)) if vs_vals else None,
        "total_value": sum(r.get("product_value_krw") or 0 for r in visible
                           if r.get("status") == "진행 중"),
    }

    return tpl.render(
        groups=groups,
        kpi=kpi,
        flags=flags,
        digest=digest,
        brand_colors=BRAND_COLORS,
        ranking_reels=_ranking(visible, "릴스"),
        ranking_feeds=_ranking(visible, "피드"),
        agg_brand_reels=_agg(visible, _primary_brand, "릴스"),
        agg_brand_feeds=_agg(visible, _primary_brand, "피드"),
        agg_mgr_reels=_agg(visible, lambda r: r.get("manager"), "릴스"),
        agg_mgr_feeds=_agg(visible, lambda r: r.get("manager"), "피드"),
        generated_label=generated_at.astimezone(KST).strftime("%Y-%m-%d %H:%M"),
    )
