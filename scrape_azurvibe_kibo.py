#!/usr/bin/env python3
"""
아주르바이브(azur.vibeattic.com) 키보 이미지 + 인자(선천/추천 8칸/장착 가능 풀) 자동 수집 스크립트
대상 프로젝트: hoyeong-1/AzurDPS (Python 3.10~3.14 / Windows · macOS · Linux)

[설치]
  pip install playwright pillow requests
  playwright install chromium

[실행 예시]
  # 1) 화염 뿔소(500246) 1마리만 먼저 테스트 (브라우저 창 띄워서 동작 확인)
  python scrape_azurvibe_kibo.py --test 500246 --headed

  # 2) 전체 99종 키보 이미지 + 인자 수집 (중단 후 재실행 시 이어받기 지원)
  python scrape_azurvibe_kibo.py

  # 3) 수집 완료 후 로컬 kibos_db.json / config_db.json에 자동 반영 (.bak 백업 생성)
  python scrape_azurvibe_kibo.py --apply

  # 4) 이미지만 / 인자만 따로 수집
  python scrape_azurvibe_kibo.py --only-images
  python scrape_azurvibe_kibo.py --only-genes
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

from playwright.sync_api import Page, sync_playwright

BASE_URL = "https://azur.vibeattic.com"
GH_RAW = "https://raw.githubusercontent.com/hoyeong-1/AzurDPS/main"

TIER_SUFFIX_RE = re.compile(r"[·・.\-\s]*(희귀|우수|일반)\s*$")
STAR_RE = re.compile(r"[★☆✦◆◇]+")


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def strip_gene_tier(raw_name: str) -> tuple[str, str | None]:
    """'열정·희귀' -> ('열정', '희귀')"""
    s = clean_text(raw_name)
    s = STAR_RE.sub("", s).strip()
    m = TIER_SUFFIX_RE.search(s)
    tier = m.group(1) if m else None
    base = TIER_SUFFIX_RE.sub("", s).strip()
    return base, tier


def norm_key(name: str) -> str:
    base, _ = strip_gene_tier(name)
    return re.sub(r"[\s·・.\-_'\"()]+", "", base).lower()


def load_json_local_or_gh(local_path: Path, gh_filename: str) -> dict[str, Any]:
    if local_path.exists():
        print(f"[로드] 로컬 파일 사용: {local_path}")
        return json.loads(local_path.read_text(encoding="utf-8"))
    url = f"{GH_RAW}/{gh_filename}"
    print(f"[로드] 로컬에 없어 GitHub에서 다운로드: {url}")
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    return resp.json()


def build_gene_name_index(genes_db: dict[str, Any]) -> dict[str, str]:
    """한글 인자명(등급 제거) -> kibo_genes_db.json의 대표 key 매핑"""
    idx: dict[str, str] = {}
    for key, g in (genes_db or {}).items():
        names = [g.get("name", "")]
        for t in g.get("tiers", []) or []:
            if isinstance(t, dict) and t.get("name"):
                names.append(t["name"])
        for nm in names:
            nk = norm_key(nm)
            if nk and nk not in idx:
                idx[nk] = str(key)
    return idx


def map_gene_names_to_keys(
    items: list[dict[str, Any]],
    gene_index: dict[str, str],
) -> tuple[list[str], list[str]]:
    """추출된 인자 객체 리스트를 AzurDPS 인자 ID 리스트로 변환"""
    keys: list[str] = []
    unmapped: list[str] = []
    seen: set[str] = set()
    for it in items:
        raw = it.get("name") or ""
        base, _ = strip_gene_tier(raw)
        if not base:
            continue
        k = gene_index.get(norm_key(base))
        if k:
            if k not in seen:
                seen.add(k)
                keys.append(k)
        else:
            if base not in unmapped:
                unmapped.append(base)
    return keys, unmapped


def save_image_as_webp(img_bytes: bytes, dest_path: Path) -> bool:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if not img_bytes or len(img_bytes) < 512:
        return False
    # 이미 WebP 매직 바이트(RIFF....WEBP)면 그대로 저장
    if img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        dest_path.write_bytes(img_bytes)
        return True
    if HAS_PIL:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.save(dest_path, format="WEBP", quality=92, method=6)
            return True
        except Exception as e:
            print(f"  [경고] Pillow WebP 변환 실패({e}), 원본 확장자로 저장합니다.")
    dest_path.write_bytes(img_bytes)
    return True


def extract_main_kibo_image(page: Page, game_id: str, out_dir: Path) -> dict[str, Any]:
    """키보 상세 페이지 우측 대표 일러스트 URL 탐색 및 다운로드"""
    candidates = page.evaluate(
        """(gid) => {
            const imgs = Array.from(document.querySelectorAll('img'));
            const out = [];
            for (const img of imgs) {
                const src = img.currentSrc || img.getAttribute('src') || '';
                if (!src || src.startsWith('data:')) continue;
                const r = img.getBoundingClientRect();
                const nw = img.naturalWidth || 0;
                const nh = img.naturalHeight || 0;
                const area = r.width * r.height;
                let score = 0;
                if (src.includes(String(gid))) score += 500;
                if (/kibo|pet|monster|art|full/i.test(src)) score += 200;
                if (/icon|badge|elem|type|role|gene/i.test(src)) score -= 250;
                if (nw >= 220 && nh >= 220) score += 300;
                else if (nw >= 120 && nh >= 120) score += 100;
                score += Math.min(400, area / 400);
                out.push({ src, alt: img.alt || '', nw, nh, w: Math.round(r.width), h: Math.round(r.height), score });
            }
            out.sort((a, b) => b.score - a.score);
            return out.slice(0, 8);
        }""",
        str(game_id),
    )

    dest = out_dir / f"{game_id}.webp"
    for cand in candidates:
        src = urljoin(BASE_URL, cand["src"])
        try:
            resp = page.request.get(
                src,
                headers={"Referer": page.url},
                timeout=20000,
            )
            if resp.ok and save_image_as_webp(resp.body(), dest):
                return {
                    "ok": True,
                    "url": src,
                    "file": str(dest),
                    "size": f"{cand['nw']}x{cand['nh']}",
                }
        except Exception:
            continue

    return {"ok": False, "url": candidates[0]["src"] if candidates else None, "candidates": candidates[:3]}


def extract_8_slots(page: Page) -> list[dict[str, Any]]:
    """현재 표시 중인 인자 8칸(선천 1칸 + 추천 7칸)을 DOM에서 추출"""
    return page.evaluate(
        """() => {
            // '인자' 섹션 범위 찾기
            const allEls = Array.from(document.querySelectorAll('section, div, article'));
            let section = null;
            let bestLen = Infinity;
            for (const el of allEls) {
                const txt = (el.innerText || '');
                if (txt.includes('인자') && txt.includes('8칸') && (txt.includes('선천') || txt.includes('추천 8칸'))) {
                    if (txt.length < bestLen && txt.length > 40) {
                        bestLen = txt.length;
                        section = el;
                    }
                }
            }
            const root = section || document.body;
            // 8칸 카드 후보: 버튼/div 중 '·희귀' | '·우수' | '·일반' 또는 선천/추천 배지를 포함한 요소
            const btns = Array.from(root.querySelectorAll('button, [role="button"], div'));
            const slots = [];
            const seen = new Set();
            for (const el of btns) {
                if (el.querySelectorAll('button').length > 2) continue;
                const txt = (el.innerText || '').trim();
                if (!txt || txt.length > 60) continue;
                const hasTier = /[·・](희귀|우수|일반)/.test(txt);
                const isSlotTag = /^(선천|추천|\d+번)/.test(txt) || el.closest('[data-slot]');
                if (!hasTier) continue;
                // 상위 카드에 '선천' / '추천' 라벨이 붙어있는지 확인
                let tag = '';
                const parentTxt = (el.parentElement?.innerText || '').trim();
                if (txt.includes('선천') || parentTxt.startsWith('선천')) tag = '선천';
                else if (txt.includes('추천') || parentTxt.startsWith('추천')) tag = '추천';

                // 하단 'N번 칸 고르기' 피커 안의 항목은 제외
                const pickerHeading = Array.from(root.querySelectorAll('*')).find(
                    x => /\\d+번\\s*칸\\s*고르기/.test((x.textContent || '').trim()) && x.children.length === 0
                );
                if (pickerHeading) {
                    const pRect = pickerHeading.getBoundingClientRect();
                    const eRect = el.getBoundingClientRect();
                    if (eRect.top >= pRect.top - 5) continue;
                }

                const lines = txt.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                const nameLine = lines.find(l => /[·・](희귀|우수|일반)/.test(l)) || '';
                if (!nameLine) continue;
                const r = el.getBoundingClientRect();
                const posKey = `${Math.round(r.top / 10)}_${Math.round(r.left / 10)}_${nameLine}`;
                if (seen.has(posKey)) continue;
                seen.add(posKey);
                slots.push({
                    tag: tag || (slots.length === 0 ? '선천' : '추천'),
                    name: nameLine,
                    top: Math.round(r.top),
                    left: Math.round(r.left),
                });
            }
            // 시각적 위치(위→아래, 좌→우)로 정렬 후 최대 8개
            slots.sort((a, b) => (Math.abs(a.top - b.top) > 15 ? a.top - b.top : a.left - b.left));
            // 겹치는 중첩 요소 제거 (동일 좌표)
            const dedup = [];
            for (const s of slots) {
                if (!dedup.some(d => Math.abs(d.top - s.top) < 20 && Math.abs(d.left - s.left) < 40)) {
                    dedup.push(s);
                }
            }
            return dedup.slice(0, 8).map((s, idx) => ({ slot: idx + 1, tag: s.tag, name: s.name }));
        }"""
    )


def extract_picker_genes(page: Page) -> list[dict[str, str]]:
    """현재 열려 있는 'N번 칸 고르기' 패널 내부의 모든 인자 카드(이름 + 효과 설명) 추출"""
    return page.evaluate(
        """() => {
            // 'N번 칸 고르기' 제목 요소 찾기
            const heading = Array.from(document.querySelectorAll('*')).find(
                el => el.children.length === 0 && /^\\d+번\\s*칸\\s*고르기$/.test((el.textContent || '').trim())
            );
            if (!heading) return [];
            // 피커 컨테이너까지 올라가기
            let box = heading.parentElement;
            for (let i = 0; i < 6 && box; i++) {
                const t = box.innerText || '';
                if (t.includes('이름') || t.includes('일반 인자') || t.includes('반짝 인자') || box.querySelectorAll('button').length >= 4) {
                    if (t.length < 30000) break;
                }
                box = box.parentElement;
            }
            if (!box) return [];

            const hTop = heading.getBoundingClientRect().bottom;
            const out = [];
            const seen = new Set();
            const cards = Array.from(box.querySelectorAll('button, [role="button"], li, div'));
            for (const el of cards) {
                const r = el.getBoundingClientRect();
                if (r.top < hTop + 10 || r.width < 90 || r.height < 28 || r.height > 180) continue;
                // 내부에 또 다른 인자 카드가 여러 개 들어있는 래퍼는 제외
                const txt = (el.innerText || '').trim();
                if (!txt || txt.length > 260) continue;
                const lines = txt.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                if (lines.length < 2) continue;
                const first = lines[0];
                // 필터 버튼('일반 인자', '희귀', '우수', '일반') 제외
                if (/^(일반 인자|반짝 인자|디버프 인자|선천 인자|등급|일반|우수|희귀|전체)$/.test(first)) continue;
                // 인자 이름은 보통 '이름·희귀' 또는 2~16자 한글
                if (first.length > 28) continue;
                const desc = lines.slice(1).join(' ');
                if (desc.length < 4) continue;
                // 자식 요소에 동일 텍스트를 가진 카드가 있으면 부모 래퍼 건너뛰기
                const childMatch = Array.from(el.children).some(ch => (ch.innerText || '').trim() === txt);
                if (childMatch) continue;
                const k = `${first}||${desc}`;
                if (seen.has(k)) continue;
                seen.add(k);
                out.push({ name: first, desc });
            }
            return out;
        }"""
    )


def click_by_text(page: Page, pattern: str, exact: bool = False, timeout: int = 2500) -> bool:
    try:
        loc = page.get_by_role("button", name=re.compile(f"^{pattern}$" if exact else pattern))
        if loc.count() > 0:
            loc.first.click(timeout=timeout)
            page.wait_for_timeout(180)
            return True
    except Exception:
        pass
    try:
        loc2 = page.locator("button, [role='tab'], [role='button']").filter(
            has_text=re.compile(f"^{pattern}$" if exact else pattern)
        )
        if loc2.count() > 0:
            loc2.first.click(timeout=timeout)
            page.wait_for_timeout(180)
            return True
    except Exception:
        pass
    return False


def click_slot_box(page: Page, slot_index_1based: int) -> bool:
    """8칸 인자 그리드에서 N번째 칸(1=선천, 2=일반 등)을 클릭해 'N번 칸 고르기' 패널 오픈"""
    slots = extract_8_slots(page)
    if not slots or slot_index_1based > len(slots):
        return False
    target = slots[slot_index_1based - 1]
    ok = page.evaluate(
        """(targetName) => {
            const btns = Array.from(document.querySelectorAll('button, [role="button"], div'));
            const pickerHeading = Array.from(document.querySelectorAll('*')).find(
                x => /\\d+번\\s*칸\\s*고르기/.test((x.textContent || '').trim()) && x.children.length === 0
            );
            const pTop = pickerHeading ? pickerHeading.getBoundingClientRect().top : 999999;
            for (const el of btns) {
                const r = el.getBoundingClientRect();
                if (r.top >= pTop - 5 || r.width < 60 || r.height < 24) continue;
                const txt = (el.innerText || '').trim();
                if (txt.includes(targetName) && txt.length < 70 && el.querySelectorAll('button').length <= 1) {
                    el.click();
                    return true;
                }
            }
            return false;
        }""",
        target["name"],
    )
    if ok:
        page.wait_for_timeout(250)
    return bool(ok)


def extract_kibo_info_sidebar(page: Page) -> dict[str, str]:
    """우측 '키보 정보' 박스 텍스트 파싱 (전투 역할, 대전 성향, 별빛 이름 등)"""
    return page.evaluate(
        """() => {
            const out = {};
            const labels = ['체급', '크기', '전투 역할', '대전 성향', '탈것', '탈것 속도', '별빛 이름', '도감 조사 보상'];
            const all = Array.from(document.querySelectorAll('*'));
            for (const lbl of labels) {
                const el = all.find(x => x.children.length === 0 && (x.textContent || '').trim() === lbl);
                if (el && el.nextElementSibling) {
                    out[lbl] = (el.nextElementSibling.textContent || '').trim();
                }
            }
            return out;
        }"""
    )


def scrape_one_kibo(
    page: Page,
    kibo_name: str,
    game_id: str,
    img_dir: Path,
    only_images: bool,
    only_genes: bool,
    grab_slot2_pools: bool,
) -> dict[str, Any]:
    url = f"{BASE_URL}/kibo/{game_id}"
    page.goto(url, wait_until="networkidle", timeout=35000)
    page.wait_for_timeout(450)

    result: dict[str, Any] = {
        "name": kibo_name,
        "gameId": str(game_id),
        "url": url,
    }

    # 1) 이미지 다운로드
    if not only_genes:
        result["image"] = extract_main_kibo_image(page, str(game_id), img_dir)

    if only_images:
        return result

    # 2) 키보 정보(사이드바)
    result["info"] = extract_kibo_info_sidebar(page)

    # 3) 추천 8칸 - 콘텐츠(PvE) & 키보 대전(PvP)
    click_by_text(page, r"추천\s*8칸")
    click_by_text(page, r"콘텐츠")
    result["rec_pve"] = extract_8_slots(page)

    if click_by_text(page, r"키보\s*대전"):
        result["rec_pvp"] = extract_8_slots(page)
    else:
        result["rec_pvp"] = []

    # 4) '내 인자로 채우기' 탭에서 키보별 장착 가능 인자 풀 추출
    click_by_text(page, r"내\s*인자로\s*채우기")
    click_by_text(page, r"콘텐츠")
    page.wait_for_timeout(200)

    # 1번 칸 (선천 인자 풀 — 키보마다 고유하게 붙을 수 있는 선천 인자!)
    talent_pool: list[dict[str, str]] = []
    if click_slot_box(page, 1):
        # 등급 '희귀' 선택 (대표 수치 기준)
        click_by_text(page, r"희귀", exact=True)
        talent_pool = extract_picker_genes(page)
        # 반짝 선천 인자 탭이 별도로 있으면 함께 수집
        if click_by_text(page, r"반짝\s*인자"):
            shiny_t = extract_picker_genes(page)
            existing = {x["name"] for x in talent_pool}
            for it in shiny_t:
                if it["name"] not in existing:
                    it["subcat"] = "shiny"
                    talent_pool.append(it)
    result["talent_pool_raw"] = talent_pool

    # 2번 칸 (일반 / 반짝 / 디버프 인자 풀)
    attachable: dict[str, list[dict[str, str]]] = {}
    if grab_slot2_pools and click_slot_box(page, 2):
        for tab_key, tab_pat in [
            ("normal", r"일반\s*인자"),
            ("shiny", r"반짝\s*인자"),
            ("debuff", r"디버프\s*인자"),
        ]:
            if click_by_text(page, tab_pat):
                click_by_text(page, r"희귀", exact=True)
                attachable[tab_key] = extract_picker_genes(page)
    result["attachable_raw"] = attachable

    return result


def build_pools_patch(
    raw_all: dict[str, Any],
    gene_index: dict[str, str],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """수집된 원본 데이터를 AzurDPS config_db.json(kiboGenePools) 형식으로 변환"""
    pools: dict[str, Any] = {}
    all_unmapped: dict[str, list[str]] = {}

    for gid, rec in raw_all.items():
        t_keys, t_un = map_gene_names_to_keys(rec.get("talent_pool_raw") or [], gene_index)
        pve_slots = rec.get("rec_pve") or []
        pvp_slots = rec.get("rec_pvp") or []

        # 추천 8칸에서 선천(1번칸)과 일반(2~8번칸) 분리
        pve_keys, pve_un = map_gene_names_to_keys(pve_slots, gene_index)
        pvp_keys, pvp_un = map_gene_names_to_keys(pvp_slots, gene_index)

        # 선천 풀이 비었으면 추천 1번 칸을 fallback으로 추가
        if not t_keys and pve_keys:
            t_keys = [pve_keys[0]]
        elif pve_keys and pve_keys[0] in t_keys:
            # 추천 1번 선천 인자를 맨 앞으로 배치
            t_keys = [pve_keys[0]] + [k for k in t_keys if k != pve_keys[0]]

        rec_non_talent = [k for k in pve_keys if k not in t_keys]
        pvp_non_talent = [k for k in pvp_keys if k not in t_keys]

        attachable_keys: dict[str, list[str]] = {}
        att_un: list[str] = []
        for cat, items in (rec.get("attachable_raw") or {}).items():
            ak, au = map_gene_names_to_keys(items, gene_index)
            if ak:
                attachable_keys[cat] = ak
            att_un.extend(au)

        un = sorted(set(t_un + pve_un + pvp_un + att_un))
        if un:
            all_unmapped[f"{rec.get('name', gid)}({gid})"] = un

        pools[str(gid)] = {
            "name": rec.get("name", ""),
            "talent": t_keys,
            "rec": rec_non_talent,
            "pick": rec_non_talent[:7],
            "pvpPick": pvp_non_talent[:7],
            "attachable": attachable_keys,
        }

    return pools, all_unmapped


def apply_to_local_dbs(
    pools: dict[str, Any],
    genes_db: dict[str, Any],
    kibos_path: Path,
    config_path: Path,
) -> None:
    """로컬 kibos_db.json 및 config_db.json에 수집된 인자 풀을 안전하게 병합"""
    if kibos_path.exists():
        shutil.copy2(kibos_path, kibos_path.with_suffix(".json.bak"))
        kibos_db = json.loads(kibos_path.read_text(encoding="utf-8"))
        updated = 0
        for name, kb in kibos_db.items():
            gid = str(kb.get("gameId", ""))
            kp = pools.get(gid)
            if not kp:
                continue
            if kp.get("talent"):
                kb["talentPool"] = kp["talent"]
            if kp.get("rec"):
                kb["recPool"] = kp["rec"]
            # defaultGenes 8칸 재구성
            def_list = []
            if kp.get("talent"):
                t0 = kp["talent"][0]
                t_tiers = len((genes_db.get(t0) or {}).get("tiers") or [1])
                def_list.append({"key": t0, "tierIdx": max(0, t_tiers - 1)})
            for rk in kp.get("pick") or kp.get("rec") or []:
                if len(def_list) >= 8:
                    break
                r_tiers = len((genes_db.get(rk) or {}).get("tiers") or [1])
                def_list.append({"key": rk, "tierIdx": max(0, r_tiers - 1)})
            while len(def_list) < 8:
                def_list.append(None)
            kb["defaultGenes"] = def_list
            if kp.get("attachable"):
                kb["attachableGenes"] = kp["attachable"]
            updated += 1
        kibos_path.write_text(json.dumps(kibos_db, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[적용 완료] {kibos_path} ({updated}종 갱신, 백업: {kibos_path.name}.bak)")
    else:
        print(f"[건너뜀] 로컬 {kibos_path} 없음")

    if config_path.exists():
        shutil.copy2(config_path, config_path.with_suffix(".json.bak"))
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        k_pools = cfg.get("kiboGenePools") or {}
        for gid, kp in pools.items():
            k_pools[gid] = {
                "talent": kp["talent"],
                "rec": kp["rec"],
                "pick": kp["pick"],
            }
        cfg["kiboGenePools"] = k_pools
        config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[적용 완료] {config_path} kiboGenePools ({len(pools)}종 갱신, 백업: {config_path.name}.bak)")
    else:
        print(f"[건너뜀] 로컬 {config_path} 없음")


def main() -> None:
    parser = argparse.ArgumentParser(description="아주르바이브 키보 이미지 & 인자 스크래퍼")
    parser.add_argument("--kibos-db", default="kibos_db.json", help="키보 DB 경로 (없으면 GitHub에서 자동 로드)")
    parser.add_argument("--genes-db", default="kibo_genes_db.json", help="인자 DB 경로 (없으면 GitHub에서 자동 로드)")
    parser.add_argument("--config-db", default="config_db.json", help="--apply 시 갱신할 config_db.json 경로")
    parser.add_argument("--img-dir", default="azur_images/kibos", help="키보 이미지 저장 폴더")
    parser.add_argument("--out-raw", default="azurvibe_kibo_scraped.json", help="원본 수집 결과 JSON")
    parser.add_argument("--out-pools", default="kibo_gene_pools_vibe.json", help="AzurDPS 매핑 결과 JSON")
    parser.add_argument("--test", default="", help="특정 gameId 또는 키보명 1개만 테스트 (예: 500246 또는 '화염 뿔소')")
    parser.add_argument("--headed", action="store_true", help="브라우저 창을 띄워서 실행 (디버깅/클라우드플레어 확인용)")
    parser.add_argument("--force", action="store_true", help="이미 수집된 키보도 처음부터 다시 수집")
    parser.add_argument("--only-images", action="store_true", help="이미지만 다운로드")
    parser.add_argument("--only-genes", action="store_true", help="인자 데이터만 수집")
    parser.add_argument("--skip-slot2-after-first", action="store_true", help="2번 칸(일반/반짝/디버프)은 첫 키보에서만 수집해 속도 향상")
    parser.add_argument("--delay", type=float, default=0.6, help="페이지 간 대기 시간(초)")
    parser.add_argument("--apply", action="store_true", help="수집 결과를 로컬 kibos_db.json / config_db.json에 바로 반영")
    args = parser.parse_args()

    kibos_path = Path(args.kibos_db)
    genes_path = Path(args.genes_db)
    config_path = Path(args.config_db)
    img_dir = Path(args.img_dir)
    out_raw_path = Path(args.out_raw)
    out_pools_path = Path(args.out_pools)

    kibos_db = load_json_local_or_gh(kibos_path, "kibos_db.json")
    genes_db = load_json_local_or_gh(genes_path, "kibo_genes_db.json")
    gene_index = build_gene_name_index(genes_db)
    print(f"[준비 완료] 키보 {len(kibos_db)}종 · 인자 사전 {len(genes_db)}종 (이름 인덱스 {len(gene_index)}개)")

    # 기존 체크포인트 로드
    raw_all: dict[str, Any] = {}
    if out_raw_path.exists() and not args.force:
        try:
            raw_all = json.loads(out_raw_path.read_text(encoding="utf-8"))
            print(f"[이어받기] 기존 수집 완료 {len(raw_all)}종 로드됨")
        except Exception:
            raw_all = {}

    targets: list[tuple[str, str]] = []
    for name, kb in kibos_db.items():
        gid = str(kb.get("gameId") or "").strip()
        if not gid:
            continue
        if args.test:
            if args.test != gid and args.test != name:
                continue
        targets.append((name, gid))

    if not targets:
        print(f"[오류] 대상 키보를 찾지 못했습니다: {args.test}")
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed)
        context = browser.new_context(
            viewport={"width": 1440, "height": 960},
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/132.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # 네트워크 JSON 응답 자동 감시 (사이트 내부 API 구조 확인용 로그)
        captured_apis: list[str] = []

        def on_response(resp):
            ct = resp.headers.get("content-type", "")
            if "application/json" in ct and BASE_URL in resp.url and resp.url not in captured_apis:
                captured_apis.append(resp.url)

        page.on("response", on_response)

        total = len(targets)
        for i, (name, gid) in enumerate(targets, 1):
            already_has_img = (img_dir / f"{gid}.webp").exists()
            already_has_gene = gid in raw_all and bool(raw_all[gid].get("rec_pve") or raw_all[gid].get("talent_pool_raw"))

            if not args.force:
                if args.only_images and already_has_img:
                    print(f"[{i:02d}/{total:02d}] {name} ({gid}) — 이미지 이미 존재, 건너뜀")
                    continue
                if args.only_genes and already_has_gene:
                    print(f"[{i:02d}/{total:02d}] {name} ({gid}) — 인자 이미 수집, 건너뜀")
                    continue
                if not args.only_images and not args.only_genes and already_has_img and already_has_gene:
                    print(f"[{i:02d}/{total:02d}] {name} ({gid}) — 이미 완료, 건너뜀")
                    continue

            grab_s2 = (not args.skip_slot2_after_first) or (i == 1)
            print(f"[{i:02d}/{total:02d}] {name} ({gid}) 수집 중...", end=" ", flush=True)
            try:
                rec = scrape_one_kibo(
                    page=page,
                    kibo_name=name,
                    game_id=gid,
                    img_dir=img_dir,
                    only_images=args.only_images,
                    only_genes=args.only_genes,
                    grab_slot2_pools=grab_s2,
                )
                if gid in raw_all:
                    raw_all[gid].update(rec)
                else:
                    raw_all[gid] = rec

                img_st = rec.get("image", {})
                img_msg = f"IMG:OK({img_st.get('size','')})" if img_st.get("ok") else ("IMG:SKIP" if args.only_genes else "IMG:FAIL")
                t_cnt = len(rec.get("talent_pool_raw") or [])
                pve_cnt = len(rec.get("rec_pve") or [])
                s2_n = len((rec.get("attachable_raw") or {}).get("normal") or [])
                s2_s = len((rec.get("attachable_raw") or {}).get("shiny") or [])
                print(f"{img_msg} | 선천:{t_cnt} 추천:{pve_cnt} 일반:{s2_n} 반짝:{s2_s}")

                # 매 키보마다 중간 저장
                out_raw_path.write_text(json.dumps(raw_all, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                print(f"[실패] {e}")

            if args.delay > 0 and i < total:
                time.sleep(args.delay)

        browser.close()

    if captured_apis:
        print("\n[감지된 사이트 JSON API]")
        for u in captured_apis[:10]:
            print("  -", u)

    # AzurDPS 포맷 매핑 저장
    if not args.only_images and raw_all:
        pools, unmapped = build_pools_patch(raw_all, gene_index)
        out_pools_path.write_text(json.dumps(pools, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[저장 완료] 원본: {out_raw_path} / 매핑: {out_pools_path} ({len(pools)}종)")
        if unmapped:
            print(f"[주의] kibo_genes_db.json에 미매핑된 인자 ({len(unmapped)}종 키보):")
            for k, v in list(unmapped.items())[:15]:
                print(f"  - {k}: {', '.join(v)}")
        if args.apply:
            apply_to_local_dbs(pools, genes_db, kibos_path, config_path)


if __name__ == "__main__":
    main()
