#!/usr/bin/env python3
"""混合图标库构建脚本：整合本地自有图标 + 外部 JSON 图标库。

零第三方依赖，仅使用 Python 3 标准库。
用法：
  python3 build.py               # 构建全部（本地 + 已启用的外部源）
  python3 build.py --local-only  # 仅扫描本地 images/，不拉取网络源
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import html
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse, urlunparse

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
MIRROR_ROOT = ROOT / "mirrored"
VALID_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico"}
USER_AGENT = "emby-icon-hub-builder/1.0"
BEIJING_TZ = timezone(timedelta(hours=8))


def resolve_description(
    template: str,
    existing_json_path: Path,
    new_name: str,
    new_author: str,
    new_icons: list[dict[str, str]],
) -> str:
    if "{date}" not in template:
        return template

    today_str = datetime.now(BEIJING_TZ).strftime("%y%m%d")
    new_desc = template.replace("{date}", today_str)

    if existing_json_path.exists():
        try:
            old_data = json.loads(existing_json_path.read_text(encoding="utf-8"))
            old_desc = str(old_data.get("description", ""))
            pattern = "^" + re.escape(template).replace(r"\{date\}", r"(\d{6})") + "$"
            if (
                re.match(pattern, old_desc)
                and old_data.get("name") == new_name
                and old_data.get("author") == new_author
                and old_data.get("icons") == new_icons
            ):
                return old_desc
        except (OSError, json.JSONDecodeError):
            pass

    return new_desc


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        sys.exit(f"错误：找不到配置文件 {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def get_base_url(github_cfg: dict[str, Any]) -> str:
    user = github_cfg["user"].strip("/")
    repo = github_cfg["repo"].strip("/")
    branch = github_cfg.get("branch", "main").strip("/")
    cdn = str(github_cfg.get("cdn", "raw")).strip()

    if cdn.startswith(("http://", "https://")):
        return cdn.rstrip("/")
    if cdn == "jsdelivr":
        return f"https://cdn.jsdelivr.net/gh/{user}/{repo}@{branch}"
    if cdn == "fastly":
        return f"https://fastly.jsdelivr.net/gh/{user}/{repo}@{branch}"
    return f"https://raw.githubusercontent.com/{user}/{repo}/{branch}"


def encode_repo_url(base_url: str, rel_path: Path) -> str:
    encoded = "/".join(quote(part) for part in rel_path.parts)
    return f"{base_url}/{encoded}"


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\-]+", "_", text.strip(), flags=re.ASCII).strip("_")
    if cleaned:
        return cleaned.lower()
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def matches_patterns(name: str, patterns: list[str]) -> bool:
    name_low = name.lower()
    return any(fnmatch.fnmatch(name_low, p.lower()) for p in patterns)


def collect_local_icons(local_cfg: dict[str, Any], base_url: str) -> list[dict[str, str]]:
    if not local_cfg.get("enabled", True):
        return []

    local_dir = ROOT / local_cfg.get("dir", "images")
    if not local_dir.exists():
        print(f"提示：本地图标目录 {local_dir} 不存在，跳过。")
        return []

    files = sorted(
        (
            p
            for p in local_dir.rglob("*")
            if p.is_file()
            and not p.name.startswith(".")
            and p.suffix.lower() in VALID_EXTS
        ),
        key=lambda p: p.relative_to(ROOT).as_posix().lower(),
    )

    icons: list[dict[str, str]] = []
    for path in files:
        rel = path.relative_to(ROOT)
        icons.append(
            {
                "name": path.stem.strip(),
                "url": encode_repo_url(base_url, rel),
            }
        )
    return icons


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    safe_path = quote(unquote(parsed.path), safe="/:@!$&'()*+,;=-._~")
    safe_query = quote(unquote(parsed.query), safe="=&:@!$'*+,;/?-._~")
    return urlunparse(parsed._replace(path=safe_path, query=safe_query))


def http_get_bytes(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(normalize_url(url), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_external_json(url: str) -> list[dict[str, str]]:
    raw = http_get_bytes(url, timeout=25)
    text = raw.decode("utf-8-sig")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # 兼容部分手写 JSON 末尾多出来的逗号
        cleaned = re.sub(r",(\s*[}\]])", r"\1", text)
        payload = json.loads(cleaned)

    if isinstance(payload, dict):
        items = payload.get("icons", [])
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    parsed: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        icon_url = str(
            item.get("url") or item.get("icon") or item.get("img") or ""
        ).strip()
        if name and icon_url:
            parsed.append({"name": name, "url": icon_url})
    return parsed


def mirror_single_icon(
    icon: dict[str, str],
    target_dir: Path,
    base_url: str,
) -> dict[str, str]:
    orig_url = icon["url"]
    parsed = urlparse(orig_url)
    orig_name = unquote(Path(parsed.path).name)
    ext = Path(orig_name).suffix.lower()
    if ext not in VALID_EXTS:
        ext = ".png"

    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(orig_name).stem).strip(" .")
    if not stem:
        stem = "icon"
    url_hash = hashlib.sha1(orig_url.encode("utf-8")).hexdigest()[:8]
    filename = f"{stem}_{url_hash}{ext}"
    dest = target_dir / filename

    if not dest.exists() or dest.stat().st_size == 0:
        try:
            data = http_get_bytes(orig_url, timeout=20)
            dest.write_bytes(data)
        except Exception as exc:
            print(f"  [警告] 镜像下载失败，回退为原链接 ({icon['name']}): {exc}")
            return icon

    rel = dest.relative_to(ROOT)
    return {
        "name": icon["name"],
        "url": encode_repo_url(base_url, rel),
    }


def collect_external_source(
    source: dict[str, Any],
    base_url: str,
) -> list[dict[str, str]]:
    src_name = source.get("name", source["url"])
    src_url = source["url"]
    mode = source.get("mode", "reference").lower()
    prefix = source.get("prefix", "")
    include = source.get("include") or []
    exclude = source.get("exclude") or []

    target_dir = MIRROR_ROOT / slugify(source.get("slug") or src_name)
    manifest_path = target_dir / "_manifest.json"

    print(f"正在拉取外部源：{src_name} ({mode} 模式)...")
    try:
        raw_icons = fetch_external_json(src_url)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        if mode == "mirror" and manifest_path.exists():
            print(f"  [警告] 拉取 {src_name} 失败（{exc}），已自动回退使用本地镜像备份。")
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            print(f"  -> 从本地镜像恢复 {len(cached)} 个图标")
            return cached
        print(f"  [错误] 拉取 {src_name} 失败，已跳过：{exc}")
        return []

    filtered: list[dict[str, str]] = []
    for item in raw_icons:
        name = item["name"]
        if include and not matches_patterns(name, include):
            continue
        if exclude and matches_patterns(name, exclude):
            continue
        filtered.append(
            {
                "name": f"{prefix}{name}" if prefix else name,
                "url": item["url"],
            }
        )

    if mode == "mirror" and filtered:
        target_dir.mkdir(parents=True, exist_ok=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(mirror_single_icon, item, target_dir, base_url)
                for item in filtered
            ]
            filtered = [f.result() for f in futures]
        manifest_path.write_text(
            json.dumps(filtered, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    print(f"  -> 获取 {len(filtered)} 个图标")
    return filtered


def merge_and_dedupe(
    groups: list[tuple[str, str, list[dict[str, str]]]],
    dedupe_mode: str,
) -> tuple[list[dict[str, str]], list[tuple[str, str, list[dict[str, str]]]]]:
    """合并分组并去重。

    - 相同 URL 始终去重。
    - 相同名称不同 URL：
      - dedupe_mode == "skip"：保留先出现的（本地优先，外部源按配置顺序优先）。
      - dedupe_mode == "rename"：全部保留，重名自动追加 _1, _2...
    """
    seen_urls: set[str] = set()
    used_names: set[str] = set()
    final_icons: list[dict[str, str]] = []
    final_groups: list[tuple[str, str, list[dict[str, str]]]] = []

    for group_title, group_mode, items in groups:
        kept: list[dict[str, str]] = []
        for item in items:
            url = item["url"]
            if url in seen_urls:
                continue

            name = item["name"]
            if name in used_names:
                if dedupe_mode == "skip":
                    continue
                idx = 1
                while f"{name}_{idx}" in used_names:
                    idx += 1
                name = f"{name}_{idx}"

            seen_urls.add(url)
            used_names.add(name)
            entry = {"name": name, "url": url}
            final_icons.append(entry)
            kept.append(entry)
        final_groups.append((group_title, group_mode, kept))

    return final_icons, final_groups


def render_grid_table(icons: list[dict[str, str]], columns: int) -> str:
    if not icons:
        return "_暂无图标_\n"

    cols = max(1, columns)
    header = "| " + " | ".join(["图标"] * cols) + " |"
    sep = "| " + " | ".join([":---:"] * cols) + " |"
    rows = [header, sep]

    for i in range(0, len(icons), cols):
        chunk = icons[i : i + cols]
        cells = []
        for item in chunk:
            safe_name = html.escape(item["name"]).replace("|", "\\|")
            safe_url = item["url"].replace('"', "%22")
            cells.append(
                f'<img src="{safe_url}" width="48" height="48" alt="{safe_name}"><br><sub>{safe_name}</sub>'
            )
        while len(cells) < cols:
            cells.append("")
        rows.append("| " + " | ".join(cells) + " |")

    return "\n".join(rows) + "\n"


def generate_readme(
    cfg: dict[str, Any],
    description: str,
    total_count: int,
    groups: list[tuple[str, str, list[dict[str, str]]]],
) -> str:
    meta = cfg.get("meta", {})
    github = cfg["github"]
    out_cfg = cfg.get("output", {})
    json_file = out_cfg.get("json_file", "icons.json")
    cols = int(out_cfg.get("readme_columns", 6))

    user = github["user"]
    repo = github["repo"]
    branch = github.get("branch", "main")
    raw_sub = f"https://raw.githubusercontent.com/{user}/{repo}/{branch}/{json_file}"
    cdn_sub = f"https://cdn.jsdelivr.net/gh/{user}/{repo}@{branch}/{json_file}"

    lines = [
        f"# {meta.get('name', '我的图标库')}",
        "",
        description,
        "",
        "## 订阅地址",
        "",
        "- **GitHub Raw（直连）**：",
        f"  `{raw_sub}`",
        "- **jsDelivr（CDN 加速）**：",
        f"  `{cdn_sub}`",
        "",
        "## 图标统计",
        "",
        "| 来源 | 模式 | 数量 |",
        "| :--- | :---: | ---: |",
    ]
    for title, mode, items in groups:
        lines.append(f"| {title} | `{mode}` | {len(items)} |")
    lines.append(f"| **合计** | - | **{total_count}** |")

    lines.extend(
        [
            "",
            "## 快速维护指南",
            "",
            "1. **添加自己的图标**：把透明背景 PNG（推荐 `144×144` 或 `256×256`）放进 `images/` 目录（可建子文件夹）。",
            "2. **整合外部图标库**：编辑 `config.json` 中的 `external_sources`：",
            "   - `\"mode\": \"reference\"`：直接引用原链接，仓库体积小且自动同步上游。",
            "   - `\"mode\": \"mirror\"`：下载图片到本仓库 `mirrored/`，防止原仓库删库失效。",
            "   - `\"dedupe_mode\"`：`\"rename\"` 保留所有重名图标（自动加 `_1`），`\"skip\"` 则用自有图标覆盖外部同名图标。",
            "3. **更新索引**：本地运行 `python3 build.py`，或直接推送到 GitHub 由 Actions 自动构建。",
            "",
            "## 图标预览",
            "",
        ]
    )

    for title, _, items in groups:
        count = len(items)
        table_md = render_grid_table(items, cols)
        # 超过 30 个图标的分组默认折叠，避免 README 过长
        if count > 30:
            lines.extend(
                [
                    f"<details>",
                    f"<summary><strong>{html.escape(title)}</strong>（共 {count} 个，点击展开预览）</summary>",
                    "",
                    table_md,
                    "</details>",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    f"### {title}（{count}）",
                    "",
                    table_md,
                ]
            )

    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="构建混合图标库 JSON 与 README 预览")
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="仅扫描本地 images/ 目录，不请求外部网络源",
    )
    args = parser.parse_args()

    cfg = load_config(CONFIG_PATH)
    base_url = get_base_url(cfg["github"])
    dedupe_mode = cfg.get("dedupe_mode", "rename").lower()
    out_cfg = cfg.get("output", {})

    groups: list[tuple[str, str, list[dict[str, str]]]] = []

    # 1. 本地自有图标（排在最前，优先展示；在 skip 模式下可覆盖外部同名图标）
    local_icons = collect_local_icons(cfg.get("local", {}), base_url)
    print(f"扫描本地目录：获取 {len(local_icons)} 个自有图标")
    groups.append(("自有图标", "local", local_icons))

    # 2. 外部图标源
    if not args.local_only:
        for src in cfg.get("external_sources", []):
            if not src.get("enabled", True):
                continue
            ext_icons = collect_external_source(src, base_url)
            groups.append((src.get("name", src["url"]), src.get("mode", "reference"), ext_icons))
    else:
        print("已启用 --local-only，跳过外部图标源。")

    # 3. 合并去重
    final_icons, final_groups = merge_and_dedupe(groups, dedupe_mode)

    # 4. 写入 JSON（仅在实际有内容变动时刷新当前版本 yymmdd）
    meta = cfg.get("meta", {})
    json_path = ROOT / out_cfg.get("json_file", "icons.json")
    meta_name = meta.get("name", "我的图标库")
    meta_author = meta.get("author", "")
    resolved_desc = resolve_description(
        meta.get("description", ""),
        json_path,
        meta_name,
        meta_author,
        final_icons,
    )
    output_payload = {
        "name": meta_name,
        "description": resolved_desc,
        "author": meta_author,
        "icons": final_icons,
    }
    json_path.write_text(
        json.dumps(output_payload, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )
    print(f"已写入 {json_path.name}，共 {len(final_icons)} 个图标。")

    # 5. 生成 README 预览
    if out_cfg.get("generate_readme", True):
        readme_path = ROOT / out_cfg.get("readme_file", "README.md")
        readme_path.write_text(
            generate_readme(cfg, resolved_desc, len(final_icons), final_groups),
            encoding="utf-8",
        )
        print(f"已更新 {readme_path.name}。")


if __name__ == "__main__":
    main()
