#!/usr/bin/env python3
"""百度识图公开图盲测（研究用，非产品链路，不消耗厂商额度）。

通过 PicImageSearch 的 Baidu 引擎调用 ``graph.baidu.com`` 的网页识图：
上传本地图 → 结果页 → ``window.cardData`` → 同图（same）与相似图列表。
这是**非官方接口**，只用于回答「百度识图能否补足官方来源覆盖」；
产品化应改用百度千帆「智能识图」或录制回放，不把这个引擎接进 app。

统计口径与 ``app/eval/serpapi_blind.py`` 完全一致：同一份
``fixtures/eval_blind/china_public_ads/sources.json``，Top-5 来源主机/页面命中，
命中 URL 取结果的页面地址（``fromUrl``），同图结果排在相似图之前。

用法：

    python scripts/eval_baidu_blind.py                 # 跑 15 张并写报告
    python scripts/eval_baidu_blind.py --limit 3       # 只跑前 3 张
    python scripts/eval_baidu_blind.py --no-compare    # 不读 SerpAPI 对照报告
    python scripts/eval_baidu_blind.py --engine qianfan         # 官方千帆智能识图
    python scripts/eval_baidu_blind.py --engine qianfan --elements --cutout

``--engine qianfan`` 走百度千帆「智能识图」官方接口
（``POST https://qianfan.baidubce.com/v2/tools/image_general``），
Bearer 取 ``QIANFAN_API_KEY`` 或 ``QIANFAN_SECRET_KEY``（``bce-v3/ALTAK-…`` 格式），
每次请求都计费，默认只跑整图。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from io import BytesIO
from pathlib import Path

from app.eval.serpapi_blind import (
    DEFAULT_SOURCES,
    EntryResult,
    evaluate_entry,
    load_sources,
    percentile,
    summarize,
    wilson,
)
from app.pipeline import elements as element_pipeline
from app.pipeline import ocr
from app.tools.websearch import classify_domain
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "baidu_blind_raw"
ELEMENT_RAW_DIR = ROOT / "data" / "baidu_element_raw"
ELEMENT_CROP_DIR = ROOT / "data" / "baidu_element_crops"
QIANFAN_RAW_DIR = ROOT / "data" / "qianfan_blind_raw"
QIANFAN_ELEMENT_RAW_DIR = ROOT / "data" / "qianfan_element_raw"
QIANFAN_ELEMENT_CROP_DIR = ROOT / "data" / "qianfan_element_crops"
QIANFAN_URL = "https://qianfan.baidubce.com/v2/tools/image_general"
SERPAPI_REPORT = ROOT / "serpapi_blind_report.json"
WHOLE_BAIDU_REPORT = ROOT / "eval_blind_baidu_report.json"
KIND_ORDER = {"product": 0, "logo": 1, "person": 2}


def _to_data(resp, latency_s: float) -> dict:
    """把 PicImageSearch 响应收敛成盲测脚本认识的 matches 结构。"""
    matches: list[dict] = []
    seen: set[str] = set()

    def add(items, match_type: str) -> None:
        for item in items:
            url = str(getattr(item, "url", "") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            matches.append(
                {
                    "url": url,
                    "title": str(getattr(item, "title", "") or "")[:300],
                    "match_type": match_type,
                    "domain_kind": classify_domain(url),
                    "thumbnail": str(getattr(item, "thumbnail", "") or ""),
                }
            )

    add(getattr(resp, "exact_matches", []) or [], "full")
    add(getattr(resp, "raw", []) or [], "similar")
    return {
        "provider": "baidu_graph",
        "matches": matches,
        "_meta": {
            "exact_matches": len(getattr(resp, "exact_matches", []) or []),
            "visual_matches": len(getattr(resp, "raw", []) or []),
            "latency_s": round(latency_s, 3),
        },
    }


def _env_value(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    env_path = ROOT / ".env"
    if not env_path.exists():
        return ""
    wanted = set(names)
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() in wanted:
            cleaned = value.strip().strip('"').strip("'")
            if cleaned:
                return cleaned
    return ""


def _qianfan_image_bytes(
    image: Image.Image, *, max_side: int = 800, budget: int = 100_000
) -> bytes:
    """千帆建议 <800px、<100KB；按质量逐档压缩到预算内。"""
    work = image if image.mode == "RGB" else image.convert("RGB")
    if max(work.size) > max_side:
        work = work.copy()
        work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    payload = b""
    for quality in (85, 75, 65, 55, 45):
        buffer = BytesIO()
        work.save(buffer, format="JPEG", quality=quality)
        payload = buffer.getvalue()
        if len(payload) <= budget:
            break
    return payload


def _to_qianfan_data(payload: dict, latency_s: float) -> dict:
    """把千帆智能识图响应收敛成盲测脚本认识的 matches 结构。"""
    code = str(payload.get("code"))
    if code != "0":
        raise RuntimeError(
            f"qianfan code={payload.get('code')} msg={payload.get('message')}"
        )
    data = payload.get("data") or {}
    results = (data.get("rag_data") or {}).get("search_results") or []
    matches: list[dict] = []
    seen: set[str] = set()
    same = similar = 0
    for item in results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("fromurl") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        match_type = "full" if str(item.get("item_cate")) == "CATE_SAME" else "similar"
        if match_type == "full":
            same += 1
        else:
            similar += 1
        matches.append(
            {
                "url": url,
                "title": str(item.get("title") or "")[:300],
                "match_type": match_type,
                "domain_kind": classify_domain(url),
                "thumbnail": str(item.get("objurl") or ""),
                "site_name": str(item.get("site_name") or ""),
            }
        )
    context = data.get("query_context") or {}
    words = [
        str(item.get("word") or "")
        for item in context.get("guesswords") or []
        if isinstance(item, dict) and item.get("word")
    ]
    return {
        "provider": "qianfan_image_general",
        "matches": matches,
        "guesswords": words[:5],
        "post_intention": context.get("post_intention"),
        "_meta": {
            "exact_matches": same,
            "visual_matches": similar,
            "latency_s": round(latency_s, 3),
        },
    }


def _graph_whole_searcher(engine):
    async def search(path: Path, timeout: float):
        started = time.perf_counter()
        resp = await asyncio.wait_for(engine.search(file=path), timeout=timeout)
        latency = time.perf_counter() - started
        return _to_data(resp, latency), getattr(resp, "origin", None), None

    return search


def _graph_image_searcher(engine):
    async def search(image: Image.Image, timeout: float):
        started = time.perf_counter()
        resp = await asyncio.wait_for(
            engine.search(file=_prepare_crop(image)), timeout=timeout
        )
        latency = time.perf_counter() - started
        return _to_data(resp, latency), getattr(resp, "origin", None), None

    return search


def _qianfan_searcher(client, key: str):
    async def search(image: Image.Image, timeout: float):
        body = {
            "image_b64": base64.b64encode(_qianfan_image_bytes(image)).decode("ascii")
        }
        started = time.perf_counter()
        response = await asyncio.wait_for(
            client.post(
                QIANFAN_URL,
                headers={"Authorization": f"Bearer {key}"},
                json=body,
            ),
            timeout=timeout,
        )
        response.raise_for_status()
        latency = time.perf_counter() - started
        payload = response.json()
        return _to_qianfan_data(payload, latency), payload.get("requestId"), payload

    return search


def _qianfan_whole_searcher(client, key: str):
    async def search(path: Path, timeout: float):
        with Image.open(path) as source:
            image = source.convert("RGB")
        return await _qianfan_searcher(client, key)(image, timeout)

    return search


async def _whole_loop(
    entries: list[dict], *, search, timeout: float, sleep_s: float
) -> tuple[list[EntryResult], dict]:
    results: list[EntryResult] = []
    raw_all: dict[str, dict] = {}
    total = len(entries)
    for index, entry in enumerate(entries, start=1):
        path = Path(entry["path"])
        data = origin = raw = error = None
        try:
            data, origin, raw = await search(path, timeout)
        except Exception as exc:  # 单张失败不阻塞整组
            error = f"{type(exc).__name__}: {exc}"
        if error:
            raw_all[entry["id"]] = {"error": error}
        elif raw is not None:
            raw_all[entry["id"]] = raw
        else:
            raw_all[entry["id"]] = {
                "result_url": origin or "",
                "latency_s": (data or {}).get("_meta", {}).get("latency_s"),
                "matches": (data or {}).get("matches", []),
                "origin": origin,
            }
        result = evaluate_entry(entry, data, top_n=5)
        if error:
            result.error = error
        results.append(result)
        print(
            f"[{index}/{total}] {entry['id']} exact={result.exact} "
            f"similar={result.visual} host={'Y' if result.host_hit else 'N'} "
            f"page={'Y' if result.page_hit else 'N'} "
            f"{str(result.latency_s) + 's' if result.latency_s else '—'}"
        )
        await asyncio.sleep(sleep_s)
    return results, raw_all


async def _run(
    entries: list[dict], *, timeout: float, sleep_s: float, engine: str = "baidu",
    key: str = "",
) -> tuple[list[EntryResult], dict]:
    if engine == "qianfan":
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            search = _qianfan_whole_searcher(client, key)
            return await _whole_loop(
                entries, search=search, timeout=timeout, sleep_s=sleep_s
            )

    try:
        from PicImageSearch import BaiDu, Network
    except ImportError as exc:
        raise SystemExit(
            "缺少 PicImageSearch；先 pip install PicImageSearch==3.12.11（仅研究用）"
        ) from exc

    async with Network(timeout=timeout) as client:
        search = _graph_whole_searcher(BaiDu(client=client))
        return await _whole_loop(
            entries, search=search, timeout=timeout, sleep_s=sleep_s
        )


def _prepare_crop(image: Image.Image) -> bytes:
    """元素裁剪转 JPEG；RGBA 铺白底，小图放大到短边 ≥128，长边不超过 1024。"""
    if image.mode == "RGBA":
        work = Image.new("RGB", image.size, (255, 255, 255))
        work.paste(image, mask=image.getchannel("A"))
    else:
        work = image.convert("RGB")
    width, height = work.size
    short = max(1, min(width, height))
    if short < 128:
        factor = min(8, max(2, (128 + short - 1) // short))
        work = work.resize((width * factor, height * factor), Image.Resampling.LANCZOS)
    longest = max(work.size)
    if longest > 1024:
        scale = 1024 / longest
        work = work.resize(
            (max(1, int(work.width * scale)), max(1, int(work.height * scale))),
            Image.Resampling.LANCZOS,
        )
    buffer = BytesIO()
    work.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _select_elements(candidates, allowed: set[str], limit: int):
    picked = [candidate for candidate in candidates if candidate.kind in allowed]
    picked.sort(
        key=lambda candidate: (
            KIND_ORDER.get(candidate.kind, 9),
            -(
                (candidate.bbox[2] - candidate.bbox[0])
                * (candidate.bbox[3] - candidate.bbox[1])
            ),
        )
    )
    return picked[:limit]


async def _elements_loop(
    entries: list[dict],
    *,
    search,
    timeout: float,
    sleep_s: float,
    max_elements: int,
    allowed: set[str],
    use_cutout: bool,
    crop_dir_root: Path,
) -> tuple[list[dict], dict]:
    """逐图拆分产品/人物/logo，再逐个送识图引擎。"""
    image_results: list[dict] = []
    raw_all: dict[str, list] = {}
    total = len(entries)
    for index, entry in enumerate(entries, start=1):
        path = Path(entry["path"])
        with Image.open(path) as source:
            image = source.convert("RGB")
        ocr_result = ocr.ocr_image(path)
        ocr_lines = [line.to_dict() for line in ocr_result.lines]
        candidates = element_pipeline.split_frame(
            path,
            ocr_lines=ocr_lines,
            signals=[],
            frame_meta={"index": 0, "timestamp": 0.0},
        )
        picked = _select_elements(candidates, allowed, max_elements)
        elements_payload: list[dict] = []
        raw_elements: list[dict] = []
        for element_index, candidate in enumerate(picked):
            crop = element_pipeline._crop(image, candidate.bbox)
            payload_image = crop
            if use_cutout and candidate.cutout is not None:
                payload_image = element_pipeline._crop(candidate.cutout, candidate.bbox)
            crop_dir = crop_dir_root / entry["id"]
            crop_dir.mkdir(parents=True, exist_ok=True)
            suffix = "_cut" if payload_image is not crop else ""
            crop_path = crop_dir / f"{element_index:02d}_{candidate.kind}{suffix}.png"
            payload_image.save(crop_path)
            data = origin = raw = error = None
            try:
                data, origin, raw = await search(payload_image, timeout)
            except Exception as exc:  # 单元素失败不影响整图
                error = f"{type(exc).__name__}: {exc}"
            pseudo_entry = {
                "id": f"{entry['id']}#{element_index}:{candidate.kind}",
                "title": candidate.label,
                "path": str(crop_path),
                "source_page": entry.get("source_page", ""),
                "image_url": entry.get("image_url", ""),
            }
            result = evaluate_entry(pseudo_entry, data, top_n=5)
            if error:
                result.error = error
            item = {
                "id": pseudo_entry["id"],
                "kind": candidate.kind,
                "label": candidate.label,
                "bbox": [round(value, 4) for value in candidate.bbox],
                "matches": (data or {}).get("matches", []),
                "match_count": result.matches,
                "exact": result.exact,
                "visual": result.visual,
                "host_hit": result.host_hit,
                "page_hit": result.page_hit,
                "hit_rank": result.hit_rank,
                "first_url": result.first_url,
                "first_host": result.first_host,
                "latency_s": result.latency_s,
                "error": error,
            }
            elements_payload.append(item)
            raw_item: dict = {
                "id": item["id"],
                "error": error,
                "origin": origin,
                "matches": item["matches"],
            }
            if raw is not None:
                raw_item["raw"] = raw
            raw_elements.append(raw_item)
            print(
                f"[{index}/{total}] {item['id']} matches={item['match_count']} "
                f"host={'Y' if item['host_hit'] else 'N'} "
                f"page={'Y' if item['page_hit'] else 'N'} "
                f"{str(item['latency_s']) + 's' if item['latency_s'] else '—'}"
            )
            await asyncio.sleep(sleep_s)
        hits = [item for item in elements_payload if item["host_hit"]]
        best = min(hits, key=lambda item: item["hit_rank"] or 99) if hits else None
        image_results.append(
            {
                "id": entry["id"],
                "elements": elements_payload,
                "host_hit": bool(hits),
                "page_hit": any(item["page_hit"] for item in elements_payload),
                "best": best,
            }
        )
        raw_all[entry["id"]] = raw_elements
        print(
            f"[{index}/{total}] {entry['id']} elements={len(elements_payload)} "
            f"image_hit={'Y' if hits else 'N'}"
        )
    return image_results, raw_all


async def _run_elements(
    entries: list[dict],
    *,
    timeout: float,
    sleep_s: float,
    max_elements: int,
    allowed: set[str],
    use_cutout: bool,
    engine: str = "baidu",
    key: str = "",
) -> tuple[list[dict], dict]:
    if engine == "qianfan":
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            return await _elements_loop(
                entries,
                search=_qianfan_searcher(client, key),
                timeout=timeout,
                sleep_s=sleep_s,
                max_elements=max_elements,
                allowed=allowed,
                use_cutout=use_cutout,
                crop_dir_root=QIANFAN_ELEMENT_CROP_DIR,
            )
    from PicImageSearch import BaiDu, Network

    async with Network(timeout=timeout) as client:
        return await _elements_loop(
            entries,
            search=_graph_image_searcher(BaiDu(client=client)),
            timeout=timeout,
            sleep_s=sleep_s,
            max_elements=max_elements,
            allowed=allowed,
            use_cutout=use_cutout,
            crop_dir_root=ELEMENT_CROP_DIR,
        )


def _load_serpapi_hits() -> dict[str, dict]:
    if not SERPAPI_REPORT.exists():
        return {}
    payload = json.loads(SERPAPI_REPORT.read_text(encoding="utf-8"))
    return {str(item.get("id")): item for item in payload.get("items") or []}


def _render(
    results: list[EntryResult],
    summary: dict,
    *,
    dataset: str,
    serpapi: dict,
    engine: str = "baidu",
    graph_items: dict | None = None,
) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    low, high = summary["host_wilson"]
    page_low, page_high = summary["page_wilson"]
    baidu_hits = {item.id for item in results if item.recorded and item.host_hit}
    serpapi_hits = {item_id for item_id, item in serpapi.items() if item.get("host_hit")}
    qianfan = engine == "qianfan"
    display = "百度千帆智能识图" if qianfan else "百度识图"
    provider = (
        "百度千帆「智能识图」官方接口"
        "（POST qianfan.baidubce.com/v2/tools/image_general）"
        if qianfan
        else "百度识图（graph.baidu.com）× PicImageSearch 3.12.11"
    )
    lines = [
        f"# {display}盲测报告",
        "",
        f"- 数据集：{dataset}（{summary['total']} 张）",
        f"- provider：{provider}，Top 5",
        f"- **Top-5 来源主机命中：{summary['host_hits']}/{summary['recorded']}"
        f"（{pct(summary['host_rate'])}，Wilson {pct(low)}–{pct(high)}）**",
        f"- Top-5 来源页面路径命中：{summary['page_hits']}/{summary['recorded']}"
        f"（{pct(summary['page_rate'])}，Wilson {pct(page_low)}–{pct(page_high)}）",
        f"- 第 1 名命中：{summary['top1_hits']}；同图 / 相似："
        f"{summary['exact']} / {summary['visual']}",
        f"- 单图耗时 p50 / p90：{summary['latency_p50']}s / {summary['latency_p90']}s",
        f"- Top-5 域名分布：{summary['domains'] or '无'}",
    ]
    if summary["errors"]:
        lines.append(f"- 失败：{summary['errors']} 张（已记入逐图结果）")
    if serpapi:
        union = baidu_hits | serpapi_hits
        lines += [
            "",
            "## 与 SerpAPI Google Lens 同集对比（Top-5 主机命中）",
            "",
            f"- Google Lens：{len(serpapi_hits)}/{len(serpapi)}"
            + (f"（{'、'.join(sorted(serpapi_hits))}）" if serpapi_hits else ""),
            f"- {display}：{len(baidu_hits)}/{len(results)}"
            + (f"（{'、'.join(sorted(baidu_hits))}）" if baidu_hits else ""),
        ]
        if qianfan and graph_items:
            graph_hits = {
                item_id for item_id, item in graph_items.items() if item.get("host_hit")
            }
            lines.append(
                f"- 百度网页识图（graph.baidu.com）：{len(graph_hits)}/{len(graph_items)}"
                + (f"（{'、'.join(sorted(graph_hits))}）" if graph_hits else "")
            )
        lines.append(
            f"- 并集（Google ∪ {display}）：{len(union)}；仅本通道命中："
            f"{'、'.join(sorted(baidu_hits - serpapi_hits)) or '无'}；"
            f"仅 Google 命中：{'、'.join(sorted(serpapi_hits - baidu_hits)) or '无'}"
        )
    if qianfan:
        note = (
            "千帆智能识图走官方接口、按次计费，返回的 `rag_data.search_results` 与本项目"
            "「同图/相似」映射一致；同图/相似结果仍按项目规则只作 P2 线索。"
        )
    else:
        note = (
            "百度识图的同图结果多为新闻/微博/百家号转载，命中官方来源才计主机命中。"
            "PicImageSearch 走的是网页识图的非官方接口，**仅用于研究**；"
            "产品化应改用千帆智能识图或录制回放。"
        )
    lines += [
        "",
        "> 本盲测只统计「公开来源页是否出现在 Top-5」，不是侵权判定。" + note,
        "",
        "## 逐图结果（Top 5）",
        "| # | 图片 | 主机命中 | 页面命中 | 名次 | 首个来源主机 | 同图/相似 | 耗时 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, item in enumerate(results, start=1):
        if item.error:
            lines.append(
                f"| {index} | {item.id} | — | — | — | 失败：{item.error} | — | — |"
            )
            continue
        lines.append(
            f"| {index} | {item.id} | {'是' if item.host_hit else '否'} "
            f"| {'是' if item.page_hit else '否'} | {item.hit_rank or '—'} "
            f"| {item.first_host or '—'} | {item.exact}/{item.visual} "
            f"| {item.latency_s if item.latency_s is not None else '—'}s |"
        )
    lines.append("")
    return "\n".join(lines)


def _element_summary(image_results: list[dict]) -> dict:
    total_images = len(image_results)
    hit_images = sum(1 for item in image_results if item["host_hit"])
    page_images = sum(1 for item in image_results if item["page_hit"])
    elements = [element for item in image_results for element in item["elements"]]
    element_hits = sum(1 for element in elements if element["host_hit"])
    failures = sum(1 for element in elements if element.get("error"))
    latencies = [
        element["latency_s"]
        for element in elements
        if isinstance(element.get("latency_s"), (int, float))
    ]
    per_kind: dict[str, dict] = {}
    for element in elements:
        bucket = per_kind.setdefault(element["kind"], {"searched": 0, "hits": 0})
        bucket["searched"] += 1
        bucket["hits"] += int(bool(element["host_hit"]))
    image_low, image_high = wilson(hit_images, total_images)
    element_low, element_high = wilson(element_hits, len(elements))
    return {
        "images": total_images,
        "images_hit": hit_images,
        "image_rate": round(hit_images / total_images, 4) if total_images else 0.0,
        "image_wilson": [round(image_low, 4), round(image_high, 4)],
        "images_page_hit": page_images,
        "images_page_rate": round(page_images / total_images, 4) if total_images else 0.0,
        "elements": len(elements),
        "element_hits": element_hits,
        "element_rate": round(element_hits / len(elements), 4) if elements else 0.0,
        "element_wilson": [round(element_low, 4), round(element_high, 4)],
        "failures": failures,
        "latency_p50": round(percentile(latencies, 0.5), 2),
        "latency_p90": round(percentile(latencies, 0.9), 2),
        "per_kind": per_kind,
    }


def _render_elements(
    image_results: list[dict],
    summary: dict,
    *,
    dataset: str,
    serpapi: dict,
    whole_baidu: dict | None,
    max_elements: int,
    allowed: set[str],
    use_cutout: bool,
    engine: str = "baidu",
    whole_label: str = "百度网页识图整图",
) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    element_hit_ids = {item["id"] for item in image_results if item["host_hit"]}
    serpapi_hits = {
        item_id for item_id, item in serpapi.items() if item.get("host_hit")
    }
    union = element_hit_ids | serpapi_hits
    whole_hits = 0
    if whole_baidu:
        whole_hits = int((whole_baidu.get("summary") or {}).get("host_hits") or 0)
    image_low, image_high = summary["image_wilson"]
    element_low, element_high = summary["element_wilson"]
    qianfan = engine == "qianfan"
    display = "百度千帆智能识图" if qianfan else "百度识图"
    lines = [
        f"# {display}元素级盲测报告（研究用）",
        "",
        f"- 数据集：{dataset}（{summary['images']} 张）",
        f"- 拆分：`split_frame`（OCR + 启发式），每张最多 {max_elements} 个 "
        f"{' / '.join(sorted(allowed))} 元素，"
        + (
            "产品/人物使用透明抠图铺白底后上传"
            if use_cutout
            else "使用矩形裁剪上传"
        ),
        f"- **图片级命中（任一元素 Top-5 出现官方来源）："
        f"{summary['images_hit']}/{summary['images']}"
        f"（{pct(summary['image_rate'])}，"
        f"Wilson {pct(image_low)}–{pct(image_high)}）**",
        f"- 图片级页面命中：{summary['images_page_hit']}/{summary['images']}"
        f"（{pct(summary['images_page_rate'])}）",
        f"- 元素级命中：{summary['element_hits']}/{summary['elements']}"
        f"（{pct(summary['element_rate'])}，"
        f"Wilson {pct(element_low)}–{pct(element_high)}）",
        f"- 失败：{summary['failures']}；单次 p50 / p90："
        f"{summary['latency_p50']}s / {summary['latency_p90']}s",
        "",
        "## 与整图检索对比（Top-5 官方来源主机）",
        "",
        f"- {whole_label}：{whole_hits}/{summary['images']}",
        f"- Google Lens 整图：{len(serpapi_hits)}/{len(serpapi)}"
        + (f"（{'、'.join(sorted(serpapi_hits))}）" if serpapi_hits else ""),
        f"- {display}元素：{len(element_hit_ids)}/{summary['images']}"
        + (f"（{'、'.join(sorted(element_hit_ids))}）" if element_hit_ids else ""),
        f"- 并集（Google 整图 ∪ {display}元素）：{len(union)}/{summary['images']}；"
        f"仅元素命中：{'、'.join(sorted(element_hit_ids - serpapi_hits)) or '无'}；"
        f"仅 Google 命中：{'、'.join(sorted(serpapi_hits - element_hit_ids)) or '无'}",
        "",
        "## 分类型（元素级）",
        "",
        "| 类型 | 搜索 | 命中 | 命中率 |",
        "| --- | --- | --- | --- |",
    ]
    for kind in ("product", "logo", "person"):
        bucket = summary["per_kind"].get(kind) or {}
        searched = bucket.get("searched", 0)
        hits = bucket.get("hits", 0)
        rate = f"{hits / searched * 100:.1f}%" if searched else "—"
        lines.append(f"| {kind} | {searched} | {hits} | {rate} |")
    lines += [
        "",
        "## 逐图结果",
        "",
        "| # | 图片 | 元素数 | 命中 | 命中元素（类型 / 名次 / 主机） |",
        "| --- | --- | --- | --- | --- |",
    ]
    for index, item in enumerate(image_results, start=1):
        best = item.get("best") or {}
        best_text = (
            f"{best.get('kind')} / #{best.get('hit_rank')} / {best.get('first_host')}"
            if best
            else "—"
        )
        lines.append(
            f"| {index} | {item['id']} | {len(item['elements'])} "
            f"| {'是' if item['host_hit'] else '否'} | {best_text} |"
        )
    if qianfan:
        element_note = "千帆元素搜索走官方接口、按次计费。"
    else:
        element_note = "百度的元素搜索走 PicImageSearch 的网页识图非官方接口，**仅用于研究**。"
    lines += [
        "",
        "> 元素级命中以「该元素 Top-5 里出现原图的官方来源主机」计，不是侵权判定。"
        "元素来自原广告的拆分，命中官方来源页说明该素材片段在官网也能找到，"
        "不等于授权关系；同图/相似结果仍按项目规则只作 P2 线索。"
        + element_note,
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="百度识图盲测（研究用）")
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--sleep", type=float, default=1.0, help="每次请求之间的间隔秒数")
    parser.add_argument("--no-compare", action="store_true", help="不读 SerpAPI 对照报告")
    parser.add_argument("--elements", action="store_true", help="逐元素搜索（默认整图）")
    parser.add_argument("--cutout", action="store_true", help="元素模式：产品/人物用透明抠图")
    parser.add_argument("--max-elements", type=int, default=4)
    parser.add_argument(
        "--element-kinds", default="product,logo,person", help="参与搜索的元素类型"
    )
    parser.add_argument("--report-prefix", default="")
    parser.add_argument(
        "--engine",
        choices=["baidu", "qianfan"],
        default="baidu",
        help="识图引擎：baidu=网页识图（研究），qianfan=官方智能识图（计费）",
    )
    args = parser.parse_args(argv)

    engine = args.engine
    key = ""
    if engine == "qianfan":
        key = _env_value("QIANFAN_API_KEY", "QIANFAN_SECRET_KEY")
        if not key:
            print("缺少千帆 API Key：请在 .env 里设置 QIANFAN_API_KEY（bce-v3/…）")
            return 1

    entries = load_sources(args.sources)
    if args.limit:
        entries = entries[: args.limit]
    if not entries:
        print(f"来源表为空：{args.sources}")
        return 1

    if args.elements:
        allowed = {
            part.strip().lower()
            for part in args.element_kinds.split(",")
            if part.strip().lower() in KIND_ORDER
        }
        if not allowed:
            print("--element-kinds 至少包含 product / logo / person 之一")
            return 1
        max_elements = max(1, args.max_elements)
        image_results, raw_all = asyncio.run(
            _run_elements(
                entries,
                timeout=args.timeout,
                sleep_s=args.sleep,
                max_elements=max_elements,
                allowed=allowed,
                use_cutout=args.cutout,
                engine=engine,
                key=key,
            )
        )
        summary = _element_summary(image_results)
        serpapi = {} if args.no_compare else _load_serpapi_hits()
        whole_report_path = (
            ROOT / "eval_blind_qianfan_report.json"
            if engine == "qianfan"
            else WHOLE_BAIDU_REPORT
        )
        whole_label = "千帆整图" if engine == "qianfan" else "百度网页识图整图"
        whole_baidu = None
        if not args.no_compare and whole_report_path.exists():
            whole_baidu = json.loads(whole_report_path.read_text(encoding="utf-8"))
        markdown = _render_elements(
            image_results,
            summary,
            dataset=args.sources,
            serpapi=serpapi,
            whole_baidu=whole_baidu,
            max_elements=max_elements,
            allowed=allowed,
            use_cutout=args.cutout,
            engine=engine,
            whole_label=whole_label,
        )
        payload = {
            "dataset": args.sources,
            "provider": "qianfan_image_general" if engine == "qianfan" else "baidu_graph",
            "mode": "elements",
            "max_elements": max_elements,
            "cutout": args.cutout,
            "summary": summary,
            "images": image_results,
        }
        raw_dir = QIANFAN_ELEMENT_RAW_DIR if engine == "qianfan" else ELEMENT_RAW_DIR
        if args.report_prefix:
            report_prefix = args.report_prefix
        elif engine == "qianfan":
            report_prefix = (
                "eval_blind_qianfan_elements_cutout_report"
                if args.cutout
                else "eval_blind_qianfan_elements_report"
            )
        else:
            report_prefix = (
                "eval_blind_baidu_elements_cutout_report"
                if args.cutout
                else "eval_blind_baidu_elements_report"
            )
    else:
        results, raw_all = asyncio.run(
            _run(entries, timeout=args.timeout, sleep_s=args.sleep, engine=engine, key=key)
        )
        summary = summarize(results)
        serpapi = {} if args.no_compare else _load_serpapi_hits()
        graph_items = None
        if engine == "qianfan" and not args.no_compare and WHOLE_BAIDU_REPORT.exists():
            graph_payload = json.loads(WHOLE_BAIDU_REPORT.read_text(encoding="utf-8"))
            graph_items = {str(item.get("id")): item for item in graph_payload.get("items") or []}
        markdown = _render(
            results,
            summary,
            dataset=args.sources,
            serpapi=serpapi,
            engine=engine,
            graph_items=graph_items,
        )
        payload = {
            "dataset": args.sources,
            "provider": "qianfan_image_general" if engine == "qianfan" else "baidu_graph",
            "top_n": 5,
            "summary": summary,
            "items": [item.to_dict() for item in results],
        }
        raw_dir = QIANFAN_RAW_DIR if engine == "qianfan" else RAW_DIR
        report_prefix = args.report_prefix or (
            "eval_blind_qianfan_report" if engine == "qianfan" else "eval_blind_baidu_report"
        )

    raw_dir.mkdir(parents=True, exist_ok=True)
    for item_id, raw_payload in raw_all.items():
        (raw_dir / f"{item_id}.json").write_text(
            json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    json_path = ROOT / f"{report_prefix}.json"
    md_path = ROOT / f"{report_prefix}.md"
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md_path.write_text(markdown, encoding="utf-8")

    if args.elements:
        print(
            f"元素盲测完成：图片级命中 {summary['images_hit']}/{summary['images']}"
            f"（{summary['image_rate'] * 100:.1f}%），元素级命中 "
            f"{summary['element_hits']}/{summary['elements']}，"
            f"p50 {summary['latency_p50']}s"
        )
    else:
        print(
            f"盲测完成：主机命中 {summary['host_hits']}/{summary['recorded']}"
            f"（{summary['host_rate'] * 100:.1f}%），页面命中 {summary['page_hits']}"
            f"（{summary['page_rate'] * 100:.1f}%），p50 {summary['latency_p50']}s"
        )
    print(f"报告：{md_path.name} / {json_path.name}")
    print(f"原始响应：{raw_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
