#!/usr/bin/env python3
import hashlib
import http.client
from asset_selection import choose_versioned_asset
import io
import json
import os
import shutil
import socket
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "apps.json"
V1_INDEX = ROOT / "fnpack-v1.json"
V2_INDEX = ROOT / "fnpack.json"
V2_ALIAS = ROOT / "fnpack-v2.json"
ICONS = ROOT / "assets" / "icons"
ICONS.mkdir(parents=True, exist_ok=True)

TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()

def headers():
    h = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "fnOS-FnDepot-dual-indexer",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    return h

def retry_delay(error, attempt):
    delay = 2 ** attempt
    if isinstance(error, urllib.error.HTTPError):
        if error.code not in (408, 429, 500, 502, 503, 504):
            return None
        wait = (error.headers or {}).get("Retry-After")
        if wait is not None:
            # 不无视服务端的限流等待，也不让一次刷新长时间卡住。
            if not wait.isascii() or not wait.isdecimal() or len(wait) > 3:
                return None
            delay = max(delay, int(wait))
            if delay > 30:
                return None
        return delay
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, socket.gaierror):
        return delay if reason.errno == socket.EAI_AGAIN else None
    if isinstance(reason, (ConnectionError, TimeoutError, http.client.IncompleteRead)):
        return delay
    return None

def read_with_retry(req, timeout, context, reader):
    attempts = 4
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return reader(response)
        except (OSError, http.client.HTTPException) as error:
            delay = retry_delay(error, attempt)
            code = f" HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else ""
            detail = f"{type(error).__name__}{code}"
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            if delay is None or attempt == attempts:
                raise RuntimeError(f"{context} 失败（第 {attempt}/{attempts} 次）：{detail}") from error
            print(f"{context} 第 {attempt}/{attempts} 次失败：{detail}；{delay} 秒后重试", flush=True)
            time.sleep(delay)

def request_json(url, context):
    req = urllib.request.Request(url, headers=headers())
    return read_with_retry(req, 60, context, json.load)

def request_bytes(url, context):
    req = urllib.request.Request(
        url,
        headers={**headers(), "Accept": "application/octet-stream"},
    )
    return read_with_retry(req, 180, context, lambda response: response.read())

def parse_manifest(blob):
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        manifest_member = None
        icon_member = None

        for member in tf.getmembers():
            normalized = member.name.lstrip("./")
            if normalized == "manifest":
                manifest_member = member
            if normalized in ("ICON_256.PNG", "ICON.PNG") and icon_member is None:
                icon_member = member
            if normalized == "ICON_256.PNG":
                icon_member = member

        if manifest_member is None:
            raise RuntimeError("FPK 中找不到根目录 manifest")

        f = tf.extractfile(manifest_member)
        if f is None:
            raise RuntimeError("无法读取 FPK manifest")

        text = f.read().decode("utf-8", errors="replace")

        icon_bytes = None
        if icon_member is not None:
            f = tf.extractfile(icon_member)
            if f is not None:
                icon_bytes = f.read()

    manifest = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        manifest[k.strip()] = v.strip()

    return manifest, icon_bytes

def release_time(release):
    value = release.get("published_at") or release.get("created_at") or ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)

def latest_non_draft_release(repo, release_tag=None, release_name_prefix=None,
                             asset_prefix=None):
    releases = request_json(
        f"https://api.github.com/repos/{repo}/releases?per_page=100",
        f"{repo} 查询 Releases",
    )
    releases = [r for r in releases if not r.get("draft", False)]
    if release_tag:
        releases = [r for r in releases if r.get("tag_name") == release_tag]
    if release_name_prefix:
        releases = [
            r for r in releases
            if str(r.get("name") or "").startswith(release_name_prefix)
        ]
    if asset_prefix:
        # 聚合式 Release（一个 Release 里放多个应用的 fpk）：
        # 只保留「含有该前缀资产」的 Release，否则某天只有别的应用更新时
        # 会误取到不含本应用产物的 Release。
        releases = [
            r for r in releases
            if any(
                str(a.get("name", "")).startswith(asset_prefix)
                and str(a.get("name", "")).lower().endswith(".fpk")
                for a in (r.get("assets") or [])
            )
        ]
    if not releases:
        return None
    return max(releases, key=release_time)

def choose_fpk_asset(release, preferred_name=None, asset_prefix=None):
    assets = [
        a for a in (release.get("assets") or [])
        if str(a.get("name", "")).lower().endswith(".fpk")
    ]
    if not assets:
        return None
    if asset_prefix:
        assets = [
            a for a in assets
            if str(a.get("name", "")).startswith(asset_prefix)
        ]
        if not assets:
            return None
    if preferred_name:
        for asset in assets:
            if asset.get("name") == preferred_name:
                return asset
        return None

    def score(a):
        n = str(a.get("name", "")).lower()
        s = 0
        if "x86" in n or "amd64" in n:
            s += 10
        if "arm" in n or "aarch64" in n:
            s -= 20
        return s

    return choose_versioned_asset(assets, asset_prefix, score)

def clean_changelog(text, prerelease):
    text = (text or "").strip()
    prefix = "【Pre-release 自动构建】\n\n" if prerelease else ""
    if not text:
        return prefix + "由 GitHub Actions 自动同步的 fnOS 构建。"
    # 去掉之前错误写入的内部标记
    text = text.replace("citePre-release 自动构建 ", "")
    return prefix + text[:6000]

def mb_string(size_bytes):
    mb = size_bytes / 1024 / 1024
    if mb < 1:
        return f"{mb:.2f} MB"
    if mb < 10:
        return f"{mb:.1f} MB"
    return f"{mb:.0f} MB"

def load_existing_v2():
    if not V2_INDEX.exists():
        return {}
    try:
        return json.loads(V2_INDEX.read_text(encoding="utf-8")).get("apps", {})
    except Exception:
        return {}

def load_existing_v1():
    if not V1_INDEX.exists():
        return {}
    try:
        return json.loads(V1_INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {}

def find_old_appname_by_display_name(old_v2, display_name):
    for appname, app in old_v2.items():
        if app.get("display_name") == display_name:
            return appname
    return None

def main():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))

    v1 = {}
    v2 = {
        "schema_version": "2",
        "source_info": cfg["source_info"],
        "apps": {},
    }

    # 冻结应用的旧索引（不再联网扫描，直接沿用上次收录结果）
    old_v2 = load_existing_v2()
    old_v1 = load_existing_v1()

    # 清理旧 V1 app 目录，避免残留
    managed_names = []

    for item in cfg["repositories"]:
        repo = item["repo"]
        asset_prefix = item.get("asset_prefix")

        if item.get("frozen"):
            # 冻结：包仍由各应用仓自行发版，但本仓不再自动扫描/更新。
            # 直接沿用上次收录结果，避免索引里出现「版本还在、下载失效」。
            appname = item.get("appname") or find_old_appname_by_display_name(
                old_v2, item["display_name"]
            )
            print(f"\n=== 冻结 {item['display_name']}（不再扫描 {repo}） ===")
            if not appname or appname not in old_v2:
                print("警告：旧索引里找不到，跳过")
                continue
            v2["apps"][appname] = old_v2[appname]
            if appname in old_v1:
                v1[appname] = old_v1[appname]
            managed_names.append(appname)
            print(f"沿用: {appname} {sorted(old_v2[appname]['releases'])}")
            continue

        print(f"\n=== 检查 {repo} ===")

        release = latest_non_draft_release(
            repo,
            release_tag=item.get("release_tag"),
            release_name_prefix=item.get("release_name_prefix"),
            asset_prefix=asset_prefix,
        )
        if release is None:
            print("没有 Release，跳过")
            fallback = find_old_appname_by_display_name(old_v2, item["display_name"])
            if fallback:
                print(f"沿用旧记录: {fallback}")
                v2["apps"][fallback] = old_v2[fallback]
                if fallback in old_v1:
                    v1[fallback] = old_v1[fallback]
                managed_names.append(fallback)
            continue

        asset = choose_fpk_asset(
            release,
            item.get("asset_name"),
            asset_prefix=asset_prefix,
        )
        if asset is None:
            print("Release 中没有 FPK，跳过")
            fallback = find_old_appname_by_display_name(old_v2, item["display_name"])
            if fallback:
                print(f"沿用旧记录: {fallback}")
                v2["apps"][fallback] = old_v2[fallback]
                if fallback in old_v1:
                    v1[fallback] = old_v1[fallback]
                managed_names.append(fallback)
            continue

        context = f"{repo} {release.get('tag_name', '?')} 下载 {asset['name']}"
        print(context, flush=True)
        blob = request_bytes(asset["browser_download_url"], context)
        manifest, icon_bytes = parse_manifest(blob)

        appname = manifest.get("appname", "").strip()
        version = manifest.get("version", "").strip()
        platform = manifest.get("platform", "").strip()
        service_port = manifest.get("service_port", "").strip()

        if not appname or not version:
            raise RuntimeError(f"{repo}: manifest 缺少 appname/version")
        if platform not in ("x86", "all"):
            raise RuntimeError(f"{repo}: 当前只收录 x86/all，实际 {platform!r}")

        sha256 = hashlib.sha256(blob).hexdigest()
        size = len(blob)
        prerelease = bool(release.get("prerelease"))
        changelog_override = item.get("changelog")
        if changelog_override:
            # 包由集中构建仓产出时，上游 Release 正文（属于构建仓）与本应用
            # 无关，改用 apps.json 里的模板，{version} 会被替换。
            changelog = changelog_override.replace("{version}", version)
        else:
            changelog = clean_changelog(release.get("body"), prerelease)
        updated_at = (
            release.get("published_at")
            or release.get("created_at")
            or ""
        )
        run_as = item.get("run_as", "package")

        # 允许在 apps.json 里覆盖展示用链接（例如包集中在 FnDepot 时，
        # 上游项目页应与构建仓区分开）
        readme_url = item.get("readme_url") or f"https://github.com/{repo}"
        distributor_url = item.get("distributor_url") or f"https://github.com/{repo}"

        # 保存通用图标
        icon_rel = f"assets/icons/{appname}.png"
        if icon_bytes:
            (ROOT / icon_rel).write_bytes(icon_bytes)

        # V1 老客户端习惯读取 /{appname}/ICON.PNG
        app_dir = ROOT / appname
        app_dir.mkdir(parents=True, exist_ok=True)
        managed_names.append(appname)
        if icon_bytes:
            (app_dir / "ICON.PNG").write_bytes(icon_bytes)

        # ---------- V1 ----------
        # 旧客户端字段：根节点直接 appname -> metadata
        v1[appname] = {
            "display_name": item["display_name"],
            "platform": "x86",
            "version": version,
            "desc": item["desc"],
            "labels": item.get("labels", "原生"),
            "distributor": item.get("distributor", cfg["source_info"]["author"]),
            "distributor_url": distributor_url,
            "bug_report_url": item.get(
                "bug_report_url",
                f"https://github.com/{repo}/issues",
            ),
            "install_type": "存储空间",
            "isdocker": "false",
            "size": mb_string(size),
            "download_url": asset["browser_download_url"],
            "changelog": changelog,
        }

        # ---------- V2 ----------
        v2["apps"][appname] = {
            "display_name": item["display_name"],
            "desc": item["desc"],
            "platform": ["x86"],
            "categories": item["categories"],
            "icon_url": icon_rel,
            "readme_url": readme_url,
            "bug_report_url": item.get(
                "bug_report_url",
                f"https://github.com/{repo}/issues",
            ),
            "maintainer": item["maintainer"],
            "maintainer_url": item["maintainer_url"],
            "distributor": item.get("distributor", cfg["source_info"]["author"]),
            "distributor_url": distributor_url,
            "run_as": run_as,
            "install_type": "",
            "is_docker": False,
            "service_port": service_port,
            "releases": {
                version: {
                    "changelog": changelog,
                    "updated_at": updated_at,
                    "service_port": service_port,
                    "packages": {
                        "x86": {
                            "download_url": asset["browser_download_url"],
                            "sha256": sha256,
                            "size": size,
                            "updated_at": updated_at,
                            "run_as": run_as,
                            "install_type": "",
                            "is_docker": False,
                            "service_port": service_port,
                        }
                    },
                }
            },
        }

        kind = "Pre-release" if prerelease else "正式 Release"
        print(f"收录: {appname} {version} ({kind})")

    # 兜底：旧索引里存在、但本次未出现在 apps.json 清单中的应用，
    # 原样保留（避免清单遗漏导致商店里的应用被静默下架）。
    for appname, app in old_v2.items():
        if appname not in v2["apps"]:
            print(f"\n保留未在清单中的应用: {appname}")
            v2["apps"][appname] = app
            if appname in old_v1:
                v1[appname] = old_v1[appname]

    v1 = dict(sorted(v1.items(), key=lambda x: x[0].lower()))
    v2["apps"] = dict(sorted(v2["apps"].items(), key=lambda x: x[0].lower()))

    V1_INDEX.write_text(
        json.dumps(v1, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    V2_INDEX.write_text(
        json.dumps(v2, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 保留已有 V2 JSON 直链，避免影响使用 fnpack-v2.json 的用户
    V2_ALIAS.write_text(V2_INDEX.read_text(encoding="utf-8"), encoding="utf-8")

    # 严格 JSON 自检
    json.loads(V1_INDEX.read_text(encoding="utf-8"))
    v2_check = json.loads(V2_INDEX.read_text(encoding="utf-8"))
    if v2_check.get("schema_version") != "2":
        raise RuntimeError('V2 schema_version 必须为字符串 "2"')

    print(f"\n完成：V1 {len(v1)} 个应用，V2 {len(v2['apps'])} 个应用")
    print("fnpack.json = V2 GitHub 仓库源")
    print("fnpack-v1.json = V1 兼容直链")
    print("fnpack-v2.json = V2 兼容直链")

if __name__ == "__main__":
    main()
