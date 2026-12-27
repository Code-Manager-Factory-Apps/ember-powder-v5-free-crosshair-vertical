#!/usr/bin/env python3
"""Offline Playwright regression and visual proof for Ember & Powder v5."""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, ConsoleMessage, Page, Request, sync_playwright

BASE_W = 480.0
BASE_H = 640.0
MUZZLE_X = 268.0
MUZZLE_Y = 570.0
ENEMY_CENTER = (240.0, 102.0)
SHORT_GROUND = (240.0, 380.0)


@dataclass(frozen=True)
class View:
    cw: float
    ch: float
    s: float
    ox: float
    oy: float
    max_r: float


def compute_view(cw: float, ch: float) -> View:
    s = min(cw / BASE_W, ch / BASE_H)
    ox = (cw - BASE_W * s) / 2.0
    oy = (ch - BASE_H * s) / 2.0
    corners = [(0.0, 0.0), (cw, 0.0), (0.0, ch), (cw, ch)]
    max_r = 0.0
    for cx, cy in corners:
        wx = (cx - ox) / s
        wy = (cy - oy) / s
        max_r = max(max_r, math.hypot(wx - MUZZLE_X, wy - MUZZLE_Y))
    return View(cw=cw, ch=ch, s=s, ox=ox, oy=oy, max_r=max_r)


def world_pt(v: View, cx: float, cy: float) -> tuple[float, float]:
    return ((cx - v.ox) / v.s, (cy - v.oy) / v.s)


def screen_pt(v: View, wx: float, wy: float) -> tuple[float, float]:
    return (v.ox + wx * v.s, v.oy + wy * v.s)


def solve_expected(v: View, cx: float, cy: float) -> tuple[float, float, float, float]:
    cx_c = max(0.0, min(v.cw, cx))
    cy_c = max(0.0, min(v.ch, cy))
    wx, wy = world_pt(v, cx_c, cy_c)
    r = math.hypot(wx - MUZZLE_X, wy - MUZZLE_Y)
    power = max(0.0, min(100.0, 100.0 * r / v.max_r)) if v.max_r > 0 else 0.0
    return (wx, wy, r, power)


def rects_overlap(a: dict[str, float], b: dict[str, float]) -> bool:
    return (
        a["left"] < b["right"]
        and a["right"] > b["left"]
        and a["top"] < b["bottom"]
        and a["bottom"] > b["top"]
    )


class PointerDriver:
    """Drives real mouse or touch input without mutating game state."""

    def __init__(self, page: Page, is_touch: bool) -> None:
        self.page = page
        self.is_touch = is_touch
        self.cdp = page.context.new_cdp_session(page) if is_touch else None
        self.x = 0.0
        self.y = 0.0
        self.active = False

    def down(self, x: float, y: float) -> None:
        self.x, self.y = x, y
        self.active = True
        if self.is_touch and self.cdp is not None:
            self.cdp.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchStart",
                    "touchPoints": [{"x": x, "y": y, "radiusX": 4, "radiusY": 4, "force": 1.0, "id": 1}],
                },
            )
        else:
            self.page.mouse.move(x, y)
            self.page.mouse.down()

    def move(self, x: float, y: float, steps: int = 5) -> None:
        sx, sy = self.x, self.y
        for i in range(1, steps + 1):
            nx = sx + (x - sx) * (i / steps)
            ny = sy + (y - sy) * (i / steps)
            if self.is_touch and self.cdp is not None:
                self.cdp.send(
                    "Input.dispatchTouchEvent",
                    {
                        "type": "touchMove",
                        "touchPoints": [{"x": nx, "y": ny, "radiusX": 4, "radiusY": 4, "force": 1.0, "id": 1}],
                    },
                )
            else:
                self.page.mouse.move(nx, ny)
            self.page.wait_for_timeout(16)
        self.x, self.y = x, y

    def up(self, x: float | None = None, y: float | None = None) -> None:
        if x is not None and y is not None:
            self.x, self.y = x, y
        if self.is_touch and self.cdp is not None:
            self.cdp.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchEnd",
                    "touchPoints": [],
                },
            )
        else:
            self.page.mouse.up()
        self.active = False


def get_scene_rect(page: Page) -> dict[str, float]:
    rect = page.evaluate(
        """() => {
            const r = document.getElementById('scene').getBoundingClientRect();
            return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
        }"""
    )
    assert rect["width"] > 0 and rect["height"] > 0, f"Invalid #scene rect: {rect}"
    return rect


def install_impact_listener(page: Page) -> None:
    page.evaluate(
        """() => {
            window.__epImpacts = [];
            document.getElementById('scene').addEventListener('ep-impact', (ev) => {
                window.__epImpacts.push({
                    x: ev.detail.x,
                    y: ev.detail.y,
                    hit: ev.detail.hit,
                    ts: performance.now()
                });
            });
        }"""
    )


def get_impacts(page: Page) -> list[dict[str, Any]]:
    return page.evaluate("() => window.__epImpacts || []")


def parse_enemy_hp(page: Page) -> tuple[int, int]:
    text = page.locator("#ehText").inner_text().strip()
    m = re.match(r"^(\d+)\s*/\s*(\d+)$", text)
    assert m, f"Unexpected #ehText format: {text!r}"
    return int(m.group(1)), int(m.group(2))


def parse_gold(page: Page) -> int:
    text = page.locator("#gold").inner_text().strip()
    m = re.search(r"(\d+)", text)
    assert m, f"Unexpected #gold format: {text!r}"
    return int(m.group(1))


def wait_cannon_ready(page: Page, timeout_ms: int = 7000) -> None:
    page.wait_for_function(
        "() => document.getElementById('cannonstate')?.textContent?.trim() === 'READY'",
        timeout=timeout_ms,
    )


def wait_for_impact(page: Page, prev_count: int, timeout_ms: int = 4000) -> dict[str, Any]:
    page.wait_for_function(
        f"() => (window.__epImpacts || []).length > {prev_count}",
        timeout=timeout_ms,
    )
    impacts = get_impacts(page)
    return impacts[prev_count]


def assert_no_overflow(page: Page, context_name: str) -> None:
    overflow = page.evaluate(
        "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
    )
    assert overflow["scrollW"] <= overflow["innerW"], (
        f"[{context_name}] Horizontal overflow: scrollWidth={overflow['scrollW']} > innerWidth={overflow['innerW']}"
    )


def assert_gauge_clear_of_keeps_and_cannon(page: Page, rect: dict[str, float], v: View, label: str) -> None:
    boxes = page.evaluate(
        """() => {
            const g = document.getElementById('powerGauge').getBoundingClientRect();
            const l = document.getElementById('powerLabel').getBoundingClientRect();
            return {
                gauge: { left: g.left, top: g.top, right: g.right, bottom: g.bottom },
                label: { left: l.left, top: l.top, right: l.right, bottom: l.bottom },
                vw: window.innerWidth,
                vh: window.innerHeight
            };
        }"""
    )
    for name in ("gauge", "label"):
        b = boxes[name]
        assert b["left"] >= 0 and b["right"] <= boxes["vw"], f"[{label}] {name} out of horizontal viewport: {b}"
        assert b["top"] >= 0 and b["bottom"] <= boxes["vh"], f"[{label}] {name} out of vertical viewport: {b}"

    e_tl = screen_pt(v, 240.0 - 58.0, 44.0)
    e_br = screen_pt(v, 240.0 + 58.0, 140.0)
    enemy_keep = {
        "left": rect["left"] + e_tl[0],
        "top": rect["top"] + e_tl[1],
        "right": rect["left"] + e_br[0],
        "bottom": rect["top"] + e_br[1],
    }

    p_tl = screen_pt(v, 240.0 - 58.0, 500.0)
    p_br = screen_pt(v, 240.0 + 58.0, 610.0)
    player_keep_cannon = {
        "left": rect["left"] + p_tl[0],
        "top": rect["top"] + p_tl[1],
        "right": rect["left"] + p_br[0],
        "bottom": rect["top"] + p_br[1],
    }

    for name in ("gauge", "label"):
        b = boxes[name]
        assert not rects_overlap(b, enemy_keep), f"[{label}] {name} overlaps enemy keep: {b} vs {enemy_keep}"
        assert not rects_overlap(b, player_keep_cannon), (
            f"[{label}] {name} overlaps player keep/cannon: {b} vs {player_keep_cannon}"
        )


def assert_aim_matches(page: Page, rect: dict[str, float], v: View, cx: float, cy: float, label: str) -> None:
    page.wait_for_timeout(240)
    data = page.evaluate(
        """() => {
            const ret = document.getElementById('reticle');
            const rr = ret.getBoundingClientRect();
            const gauge = document.getElementById('powerGauge');
            const lbl = document.getElementById('powerLabel');
            const clip = gauge.querySelector('.power-clip').getBoundingClientRect();
            const fill = document.getElementById('powerFill').getBoundingClientRect();
            return {
                retHidden: ret.classList.contains('hidden'),
                retCx: rr.left + rr.width / 2,
                retCy: rr.top + rr.height / 2,
                gaugeActive: gauge.classList.contains('is-active'),
                ariaHidden: gauge.getAttribute('aria-hidden'),
                ariaNow: Number(gauge.getAttribute('aria-valuenow')),
                labelText: lbl.textContent.trim(),
                fillPct: clip.height > 0 ? (fill.height / clip.height) * 100 : 0
            };
        }"""
    )
    assert not data["retHidden"], f"[{label}] #reticle should be visible"
    assert data["gaugeActive"] and data["ariaHidden"] == "false", f"[{label}] #powerGauge should be active"

    actual_cx = data["retCx"] - rect["left"]
    actual_cy = data["retCy"] - rect["top"]
    dist = math.hypot(actual_cx - cx, actual_cy - cy)
    assert dist <= 2.0, (
        f"[{label}] Reticle center ({actual_cx:.2f}, {actual_cy:.2f}) != expected ({cx:.2f}, {cy:.2f}), dist={dist:.2f}"
    )

    _, _, _, exp_power = solve_expected(v, cx, cy)
    exp_round = round(exp_power)
    m = re.match(r"^POWER\s+(\d+)%$", data["labelText"])
    assert m, f"[{label}] Unexpected #powerLabel text: {data['labelText']!r}"
    lbl_val = int(m.group(1))

    assert abs(data["ariaNow"] - exp_round) <= 2, (
        f"[{label}] aria-valuenow={data['ariaNow']} != expected {exp_round}"
    )
    assert abs(lbl_val - exp_round) <= 2, (
        f"[{label}] #powerLabel={lbl_val}% != expected {exp_round}%"
    )
    assert abs(data["fillPct"] - exp_power) <= 2.0, (
        f"[{label}] #powerFill={data['fillPct']:.2f}% != expected {exp_power:.2f}%"
    )


def assert_gauge_hidden_and_reticle_hidden(page: Page, label: str) -> None:
    state = page.evaluate(
        """() => {
            const g = document.getElementById('powerGauge');
            const r = document.getElementById('reticle');
            return {
                active: g.classList.contains('is-active'),
                ariaHidden: g.getAttribute('aria-hidden'),
                opacity: parseFloat(getComputedStyle(g).opacity),
                retHidden: r.classList.contains('hidden')
            };
        }"""
    )
    assert not state["active"], f"[{label}] #powerGauge still has .is-active"
    assert state["ariaHidden"] == "true", f"[{label}] #powerGauge aria-hidden={state['ariaHidden']}"
    assert state["opacity"] <= 0.05, f"[{label}] #powerGauge opacity={state['opacity']} not collapsed"
    assert state["retHidden"], f"[{label}] #reticle should be hidden"


def run_viewport_suite(
    browser: Browser,
    html_uri: str,
    evidence_dir: Path,
    width: int,
    height: int,
    is_touch: bool,
    prefix: str,
) -> None:
    ctx_kwargs: dict[str, Any] = {
        "viewport": {"width": width, "height": height},
        "has_touch": is_touch,
        "is_mobile": is_touch,
        "offline": True,
    }
    context = browser.new_context(**ctx_kwargs)
    page = context.new_page()

    page_errors: list[str] = []
    console_errors: list[str] = []
    external_requests: list[str] = []

    def on_pageerror(err: Any) -> None:
        page_errors.append(str(err))

    def on_console(msg: ConsoleMessage) -> None:
        if msg.type == "error":
            console_errors.append(msg.text)

    def on_request(req: Request) -> None:
        if not req.url.startswith(("file://", "data:", "blob:")):
            external_requests.append(req.url)

    page.on("pageerror", on_pageerror)
    page.on("console", on_console)
    page.on("request", on_request)

    try:
        page.goto(html_uri, wait_until="load")
        page.locator("#new").click()
        page.locator("#modal").wait_for(state="hidden", timeout=3000)

        install_impact_listener(page)
        assert_no_overflow(page, prefix)

        rect = get_scene_rect(page)
        v = compute_view(rect["width"], rect["height"])
        ptr = PointerDriver(page, is_touch=is_touch)

        # 1. Center / mid-fill
        cx_mid, cy_mid = rect["width"] * 0.5, rect["height"] * 0.5
        ptr.down(rect["left"] + cx_mid, rect["top"] + cy_mid)
        assert_aim_matches(page, rect, v, cx_mid, cy_mid, f"{prefix}:center")
        assert_gauge_clear_of_keeps_and_cannon(page, rect, v, f"{prefix}:center")
        page.screenshot(path=str(evidence_dir / f"{prefix}_center.png"))

        # 2. Near top
        top_sx, top_sy = screen_pt(v, 240.0, 48.0)
        top_sx = max(12.0, min(rect["width"] - 12.0, top_sx))
        top_sy = max(12.0, min(rect["height"] - 12.0, top_sy))
        ptr.move(rect["left"] + top_sx, rect["top"] + top_sy, steps=6)
        assert_aim_matches(page, rect, v, top_sx, top_sy, f"{prefix}:near_top")
        assert_gauge_clear_of_keeps_and_cannon(page, rect, v, f"{prefix}:near_top")

        # 3. Back toward muzzle (cancel by proximity)
        muz_sx, muz_sy = screen_pt(v, MUZZLE_X, MUZZLE_Y)
        impacts_before = len(get_impacts(page))
        ptr.move(rect["left"] + muz_sx, rect["top"] + muz_sy, steps=6)
        ptr.up(rect["left"] + muz_sx, rect["top"] + muz_sy)
        page.wait_for_timeout(220)
        assert_gauge_hidden_and_reticle_hidden(page, f"{prefix}:muzzle_cancel")
        assert page.locator("#cannonstate").inner_text().strip() == "READY", (
            f"[{prefix}] Muzzle cancel should not fire"
        )
        assert len(get_impacts(page)) == impacts_before

        # 4. Cancel / Escape
        ptr.down(rect["left"] + cx_mid, rect["top"] + cy_mid)
        assert_aim_matches(page, rect, v, cx_mid, cy_mid, f"{prefix}:before_escape")
        page.keyboard.press("Escape")
        ptr.up(rect["left"] + cx_mid, rect["top"] + cy_mid)
        page.wait_for_timeout(220)
        assert_gauge_hidden_and_reticle_hidden(page, f"{prefix}:escape_cancel")
        assert page.locator("#cannonstate").inner_text().strip() == "READY", (
            f"[{prefix}] Escape cancel should not fire"
        )

        # 5. Keyboard aiming & Space fire
        for _ in range(12):
            page.keyboard.press("ArrowUp")
        for _ in range(4):
            page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(220)
        kb_pos = page.evaluate(
            """() => {
                const ret = document.getElementById('reticle');
                const rr = ret.getBoundingClientRect();
                return { hidden: ret.classList.contains('hidden'), cx: rr.left + rr.width / 2, cy: rr.top + rr.height / 2 };
            }"""
        )
        assert not kb_pos["hidden"], f"[{prefix}] Keyboard Arrow keys should show #reticle"
        assert (kb_pos["cy"] - rect["top"]) < muz_sy - 60, f"[{prefix}] ArrowUp should move reticle upward"
        assert (kb_pos["cx"] - rect["left"]) < muz_sx - 20, f"[{prefix}] ArrowLeft should move reticle left"

        impacts_before = len(get_impacts(page))
        page.keyboard.press("Space")
        page.wait_for_timeout(210)
        assert_gauge_hidden_and_reticle_hidden(page, f"{prefix}:keyboard_fire")
        assert page.locator("#cannonstate").inner_text().strip().startswith("RELOADING"), (
            f"[{prefix}] Space should fire cannon"
        )
        wait_for_impact(page, impacts_before)
        wait_cannon_ready(page)

        # 6. Short ground splash unchanged HP
        hp_before, _ = parse_enemy_hp(page)
        short_sx, short_sy = screen_pt(v, *SHORT_GROUND)
        impacts_before = len(get_impacts(page))
        ptr.down(rect["left"] + short_sx, rect["top"] + short_sy)
        assert_aim_matches(page, rect, v, short_sx, short_sy, f"{prefix}:short_ground")
        ptr.up(rect["left"] + short_sx, rect["top"] + short_sy)

        short_impact = wait_for_impact(page, impacts_before)
        assert short_impact["hit"] == "ground", f"[{prefix}] Expected ground hit, got {short_impact}"
        assert math.hypot(short_impact["x"] - SHORT_GROUND[0], short_impact["y"] - SHORT_GROUND[1]) <= 2.5, (
            f"[{prefix}] Short impact coords mismatch: {short_impact}"
        )
        hp_after_short, _ = parse_enemy_hp(page)
        assert hp_after_short == hp_before, (
            f"[{prefix}] Short ground splash changed enemy HP: {hp_before} -> {hp_after_short}"
        )
        wait_cannon_ready(page)

        # 7. Enemy tap -86 HP, gauge gone by 200ms, declining reload countdown
        hp_before, _ = parse_enemy_hp(page)
        enemy_sx, enemy_sy = screen_pt(v, *ENEMY_CENTER)
        impacts_before = len(get_impacts(page))
        ptr.down(rect["left"] + enemy_sx, rect["top"] + enemy_sy)
        assert_aim_matches(page, rect, v, enemy_sx, enemy_sy, f"{prefix}:enemy_held")
        assert_gauge_clear_of_keeps_and_cannon(page, rect, v, f"{prefix}:enemy_held")
        page.screenshot(path=str(evidence_dir / f"{prefix}_enemy_held.png"))
        ptr.up(rect["left"] + enemy_sx, rect["top"] + enemy_sy)

        page.wait_for_timeout(205)
        assert_gauge_hidden_and_reticle_hidden(page, f"{prefix}:after_fire_200ms")
        assert page.locator("#cannonstate").inner_text().strip().startswith("RELOADING")

        r1_text = page.locator("#reloadtxt").inner_text().strip()
        m1 = re.match(r"^RELOADING\s+([\d.]+)s$", r1_text)
        assert m1, f"[{prefix}] Expected declining reload text, got {r1_text!r}"
        t1 = float(m1.group(1))
        page.screenshot(path=str(evidence_dir / f"{prefix}_fired_reloading.png"))

        page.wait_for_timeout(750)
        r2_text = page.locator("#reloadtxt").inner_text().strip()
        m2 = re.match(r"^RELOADING\s+([\d.]+)s$", r2_text)
        assert m2, f"[{prefix}] Expected declining reload text at +750ms, got {r2_text!r}"
        t2 = float(m2.group(1))
        assert t2 < t1, f"[{prefix}] Reload countdown did not decline: {t1}s -> {t2}s"

        enemy_impact = wait_for_impact(page, impacts_before)
        assert enemy_impact["hit"] == "tower", f"[{prefix}] Expected tower hit, got {enemy_impact}"
        assert math.hypot(enemy_impact["x"] - ENEMY_CENTER[0], enemy_impact["y"] - ENEMY_CENTER[1]) <= 2.5, (
            f"[{prefix}] Enemy impact coords mismatch: {enemy_impact}"
        )
        hp_after_enemy, _ = parse_enemy_hp(page)
        assert hp_before - hp_after_enemy == 86, (
            f"[{prefix}] Expected -86 HP on enemy citadel, got {hp_before} -> {hp_after_enemy}"
        )

        # 8. Smoke test income, spending, and save/resume
        gold_start = parse_gold(page)
        page.wait_for_function(
            f"() => {{ const m = document.getElementById('gold')?.textContent?.match(/\\d+/); return m && Number(m[0]) >= {gold_start + 8}; }}",
            timeout=5500,
        )
        gold_after_income = parse_gold(page)
        assert gold_after_income >= gold_start + 8, (
            f"[{prefix}] Income did not arrive: {gold_start} -> {gold_after_income}"
        )

        # Spend 45 on Foundry (+4 / 4s income upgrade)
        page.locator('[data-up="income"]').click()
        page.wait_for_timeout(120)
        gold_after_spend = parse_gold(page)
        assert gold_after_spend <= gold_after_income - 45 + 12, (
            f"[{prefix}] Spending did not deduct cost: {gold_after_income} -> {gold_after_spend}"
        )
        income_text = page.locator("#income").inner_text().strip()
        assert "+12 / 4s" in income_text, f"[{prefix}] Income upgrade not reflected: {income_text!r}"

        # Reload and verify Continue Campaign restores upgraded income & gold
        page.reload(wait_until="load")
        cont_btn = page.locator("#cont")
        cont_btn.wait_for(state="visible", timeout=3000)
        cont_btn.click()
        page.locator("#modal").wait_for(state="hidden", timeout=3000)
        assert "+12 / 4s" in page.locator("#income").inner_text().strip(), (
            f"[{prefix}] Save/resume lost income upgrade"
        )
        resumed_gold = parse_gold(page)
        assert resumed_gold >= gold_after_spend, (
            f"[{prefix}] Save/resume lost gold: {gold_after_spend} -> {resumed_gold}"
        )

        assert_no_overflow(page, f"{prefix}:end")
        assert not external_requests, f"[{prefix}] External requests detected: {external_requests}"
        assert not page_errors, f"[{prefix}] Page errors detected: {page_errors}"
        assert not console_errors, f"[{prefix}] Console errors detected: {console_errors}"
    finally:
        context.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline Playwright regression for Ember & Powder v5")
    parser.add_argument(
        "--html",
        type=Path,
        default=Path(__file__).resolve().parent / "index.html",
        help="Path to index.html",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=Path(os.environ.get("EP_EVIDENCE_DIR") or (Path(tempfile.gettempdir()) / "ep_v5_evidence")),
        help="Directory outside source to write screenshot proof",
    )
    args = parser.parse_args()

    html_path = args.html.resolve()
    if not html_path.is_file():
        print(f"ERROR: index.html not found at {html_path}", file=sys.stderr)
        return 2

    evidence_dir = args.evidence_dir.resolve()
    source_root = html_path.parent
    if evidence_dir == source_root or source_root in evidence_dir.parents:
        print(f"ERROR: evidence_dir ({evidence_dir}) must be outside source ({source_root})", file=sys.stderr)
        return 2
    evidence_dir.mkdir(parents=True, exist_ok=True)

    html_uri = html_path.as_uri()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            run_viewport_suite(
                browser, html_uri, evidence_dir,
                width=1440, height=900, is_touch=False, prefix="desktop"
            )
            print("PASS: desktop 1440x900")
            run_viewport_suite(
                browser, html_uri, evidence_dir,
                width=390, height=844, is_touch=True, prefix="mobile"
            )
            print("PASS: mobile 390x844")
        finally:
            browser.close()

    print(f"ALL CHECKS PASSED. Screenshots saved to {evidence_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
