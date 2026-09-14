import os
import re
import sys
import json
import time
import hashlib
import tempfile
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup


# ============================================================
# 配置
# ============================================================

OFFICIAL_URL = "https://wlxq.cn/"
GITHUB_API = "https://api.github.com"

REQUEST_TIMEOUT = (20, 60)
CHUNK_SIZE = 8 * 1024 * 1024
DOWNLOAD_RETRIES = 5

USER_AGENT = (
    "Mozilla/5.0 "
    "(Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 "
    "(KHTML, like Gecko) "
    "Chrome/140.0 Safari/537.36"
)

STATE_FILE = Path("state.json")


# ============================================================
# GitHub 环境
# ============================================================

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")

if not GITHUB_TOKEN:
    raise RuntimeError("未找到 GITHUB_TOKEN")

if not GITHUB_REPOSITORY:
    raise RuntimeError("未找到 GITHUB_REPOSITORY")


# ============================================================
# HTTP Session
# ============================================================

session = requests.Session()
session.headers.update(
    {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
    }
)


# ============================================================
# 日志
# ============================================================

def log(message=""):
    print(message, flush=True)


def section(title):
    log()
    log("─" * 60)
    log(f"[{title}]")
    log("─" * 60)


def success(message):
    log(f"      ✓ {message}")


def info(message):
    log(f"      {message}")


def warning(message):
    log(f"      ⚠ {message}")


def error(message):
    log(f"      ✗ {message}")


# ============================================================
# GitHub API Headers
# ============================================================

def github_headers():
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2026-03-10",
    }


# ============================================================
# 状态文件
# ============================================================

def load_state():
    if not STATE_FILE.exists():
        return {}

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        warning("state.json 无法读取，将按首次运行处理")
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            state,
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


# ============================================================
# 官网
# ============================================================

def get_official_page():
    section("官网")
    info(f"访问：{OFFICIAL_URL}")

    response = session.get(
        OFFICIAL_URL,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    success(f"访问成功 HTTP {response.status_code}")
    return response.text


# ============================================================
# 提取 APK 地址
# ============================================================

def extract_apk_url(html):
    candidates = set()

    patterns = [
        r'https?://[^"\'<>\s]+\.apk(?:\?[^"\'<>\s]*)?',
        r'//[^"\'<>\s]+\.apk(?:\?[^"\'<>\s]*)?',
    ]

    for pattern in patterns:
        matches = re.findall(pattern, html, re.I)

        for url in matches:
            if url.startswith("//"):
                url = "https:" + url
            candidates.add(url)

    # 只选择安卓官服：
    # yydwlxq_gwp_528.apk
    #
    # 排除：
    # yydwlxq_vxgwp_103.apk
    official_android = []

    for url in candidates:
        filename = os.path.basename(urlparse(url).path).lower()

        if re.fullmatch(r"yydwlxq_gwp_\d+\.apk", filename):
            official_android.append(url)

    if not official_android:
        raise RuntimeError(
            "未找到安卓官服 APK：yydwlxq_gwp_*.apk"
        )

    def get_number(url):
        filename = os.path.basename(urlparse(url).path)
        match = re.search(
            r"yydwlxq_gwp_(\d+)\.apk",
            filename,
            re.I,
        )
        return int(match.group(1))

    official_android.sort(
        key=get_number,
        reverse=True,
    )

    selected = official_android[0]
    filename = os.path.basename(urlparse(selected).path)

    success(f"安卓官服：{filename}")
    return selected


# ============================================================
# HTTP 元数据
# ============================================================

def get_remote_metadata(url):
    section("远程检查")
    info("检查 APK URL / HTTP 元数据")

    response = session.head(
        url,
        allow_redirects=True,
        timeout=REQUEST_TIMEOUT,
    )

    # 某些服务器 HEAD 不完善
    if response.status_code >= 400:
        warning(
            f"HEAD 返回 HTTP {response.status_code}，尝试 Range 请求"
        )

        response = session.get(
            url,
            headers={"Range": "bytes=0-0"},
            stream=True,
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )

    response.raise_for_status()

    final_url = response.url
    headers = response.headers

    content_length = headers.get("Content-Length", "")
    etag = headers.get("ETag", "")
    last_modified = headers.get("Last-Modified", "")
    content_type = headers.get("Content-Type", "")

    filename = os.path.basename(urlparse(final_url).path)

    log()
    info(f"文件：{filename}")

    if content_length:
        try:
            size_mb = int(content_length) / 1024 / 1024
            info(f"大小：{size_mb:.1f} MB")
        except ValueError:
            info(f"大小：{content_length}")
    else:
        info("大小：服务器未提供")

    info(f"ETag：{etag}" if etag else "ETag：无")
    info(
        f"Last-Modified：{last_modified}"
        if last_modified
        else "Last-Modified：无"
    )

    return {
        "url": url,
        "final_url": final_url,
        "filename": filename,
        "content_length": content_length,
        "etag": etag,
        "last_modified": last_modified,
        "content_type": content_type,
    }


# ============================================================
# 判断远程 APK 是否发生变化
#
# 设计原则：
# 1. URL 变化              -> 一定变化
# 2. 文件大小变化          -> 一定变化
# 3. URL + 大小 + ETag 相同 -> 无变化
# 4. URL + 大小 + Last-Modified 相同 -> 无变化
# 5. 只有 ETag / Last-Modified 变化
#                         -> 可疑，下载后用 SHA256 最终确认
# 6. 没有可靠元数据        -> 保守下载
#
# 注意：
# HEAD 元数据无法 100% 证明文件内容没变。
# 因此“可疑变化”必须下载并计算 SHA256。
# ============================================================

def metadata_changed(current, previous):
    if not previous:
        return True, "没有历史状态"

    current_url = current.get("final_url") or current.get("url", "")
    previous_url = previous.get("final_url") or previous.get("url", "")

    if current_url != previous_url:
        return True, "下载 URL 发生变化"

    current_size = current.get("content_length", "")
    previous_size = previous.get("content_length", "")

    # 两边都有 Content-Length，且大小不同 -> 100% 应重新下载
    if current_size and previous_size:
        if current_size != previous_size:
            return True, (
                f"文件大小变化：{previous_size} -> {current_size}"
            )

    current_etag = current.get("etag", "")
    previous_etag = previous.get("etag", "")

    current_modified = current.get("last_modified", "")
    previous_modified = previous.get("last_modified", "")

    # 最强的正常判断：
    # URL + 大小 + ETag 全部一致
    if (
        current_size
        and previous_size
        and current_etag
        and previous_etag
        and current_size == previous_size
        and current_etag == previous_etag
    ):
        return False, "URL、文件大小、ETag 均未变化"

    # 第二种稳定判断：
    # URL + 大小 + Last-Modified 全部一致
    if (
        current_size
        and previous_size
        and current_modified
        and previous_modified
        and current_size == previous_size
        and current_modified == previous_modified
    ):
        return False, "URL、文件大小、Last-Modified 均未变化"

    # 如果大小一致，但 ETag 或 Last-Modified 变化，
    # 不直接认为内容一定变化，而是下载后用 SHA256 验证。
    if current_size and previous_size and current_size == previous_size:
        changed_signals = []

        if (
            current_etag
            and previous_etag
            and current_etag != previous_etag
        ):
            changed_signals.append("ETag")

        if (
            current_modified
            and previous_modified
            and current_modified != previous_modified
        ):
            changed_signals.append("Last-Modified")

        if changed_signals:
            return True, (
                "、".join(changed_signals)
                + "发生变化，将下载后通过 SHA256 最终确认"
            )

        # 大小相同，且没有可比较的 validator。
        # 无法安全证明内容没变，因此保守下载。
        return True, "文件大小相同，但缺少可比较的完整校验信息"

    # 如果历史没有 Content-Length，或者当前没有 Content-Length，
    # 无法通过大小辅助判断，保守下载。
    return True, "HTTP 元数据不足，无法安全确认文件未变化"


# ============================================================
# GitHub Releases
# ============================================================

def get_existing_versions():
    section("历史版本")

    url = (
        f"{GITHUB_API}/repos/"
        f"{GITHUB_REPOSITORY}/releases"
    )

    releases = []
    page = 1

    while True:
        response = session.get(
            url,
            headers=github_headers(),
            params={
                "per_page": 100,
                "page": page,
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()

        data = response.json()

        if not data:
            break

        releases.extend(data)

        if len(data) < 100:
            break

        page += 1

    versions = []

    for release in releases:
        tag = release.get("tag_name", "")

        if tag.startswith("v"):
            versions.append(tag[1:])

    versions.sort(reverse=True)

    if versions:
        success(
            "已归档版本："
            + "、".join(versions[:10])
        )

        if len(versions) > 10:
            info(f"共 {len(versions)} 个版本")
    else:
        info("暂无历史版本")

    return releases, versions


def get_release_by_tag(tag):
    url = (
        f"{GITHUB_API}/repos/"
        f"{GITHUB_REPOSITORY}/releases/tags/{tag}"
    )

    response = session.get(
        url,
        headers=github_headers(),
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 404:
        return None

    response.raise_for_status()
    return response.json()


# ============================================================
# 下载 APK
# ============================================================

def download_apk(url, output_path):
    section("下载")
    info("发现 APK 需要进一步验证/归档")
    info(f"地址：{url}")

    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        try:
            info(f"下载尝试：{attempt}/{DOWNLOAD_RETRIES}")

            response = session.get(
                url,
                stream=True,
                allow_redirects=True,
                timeout=(30, 600),
            )
            response.raise_for_status()

            total = response.headers.get("Content-Length")
            total = int(total) if total else None

            downloaded = 0
            last_percent = -1

            with open(output_path, "wb") as f:
                for chunk in response.iter_content(
                    chunk_size=CHUNK_SIZE
                ):
                    if not chunk:
                        continue

                    f.write(chunk)
                    downloaded += len(chunk)

                    if total:
                        percent = int(downloaded * 100 / total)

                        if percent // 10 > last_percent // 10:
                            last_percent = percent

                            downloaded_gb = (
                                downloaded / 1024 / 1024 / 1024
                            )
                            total_gb = (
                                total / 1024 / 1024 / 1024
                            )

                            info(
                                f"{percent:3d}%  "
                                f"{downloaded_gb:.2f} GB"
                                f" / "
                                f"{total_gb:.2f} GB"
                            )

            size = os.path.getsize(output_path)
            size_gb = size / 1024 / 1024 / 1024

            success(f"下载完成：{size_gb:.2f} GB")
            return

        except Exception as e:
            warning(f"下载失败：{e}")

            if attempt < DOWNLOAD_RETRIES:
                info("等待 5 秒后重试")
                time.sleep(5)
            else:
                raise RuntimeError(
                    "APK 下载失败，"
                    f"已重试 {DOWNLOAD_RETRIES} 次"
                )


# ============================================================
# SHA256
# ============================================================

def calculate_sha256(path):
    section("校验")
    info("计算 SHA256")

    sha256 = hashlib.sha256()

    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)

            if not chunk:
                break

            sha256.update(chunk)

    result = sha256.hexdigest()

    success(result)
    return result


# ============================================================
# APK 信息
# ============================================================

def get_apk_info(apk_path):
    section("解析 APK")
    info(f"文件：{apk_path}")

    try:
        result = subprocess.run(
            [
                "aapt2",
                "dump",
                "badging",
                apk_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("aapt2 解析 APK 超时")

    if result.returncode != 0:
        error("aapt2 解析失败")

        if result.stderr:
            log(result.stderr)

        raise RuntimeError("无法解析 APK")

    output = result.stdout

    package_match = re.search(
        r"package:.*?name='([^']+)'",
        output,
    )

    version_code_match = re.search(
        r"versionCode='([^']+)'",
        output,
    )

    version_name_match = re.search(
        r"versionName='([^']+)'",
        output,
    )

    if not version_name_match:
        raise RuntimeError("APK 中没有找到 versionName")

    package_name = (
        package_match.group(1)
        if package_match
        else ""
    )

    version_code = (
        version_code_match.group(1)
        if version_code_match
        else ""
    )

    version_name = version_name_match.group(1)

    success(f"版本：{version_name}")
    info(f"VersionCode：{version_code}")
    info(f"Package：{package_name}")

    return {
        "package": package_name,
        "version_name": version_name,
        "version_code": version_code,
    }


# ============================================================
# Release 创建
# ============================================================

def create_release(
    version_name,
    version_code,
    package_name,
    sha256,
    apk_url,
):
    section("发布")

    tag = f"v{version_name}"
    release_name = f"永远的蔚蓝星球 {version_name}"

    info(f"Tag：{tag}")
    info(f"标题：{release_name}")

    body = f"""## 永远的蔚蓝星球

### APK 信息

- 版本：{version_name}
- VersionCode：{version_code}
- Package：{package_name}
- 官方下载地址：{apk_url}

### 文件校验

SHA256：

`{sha256}`

> 本文件由 GitHub Actions 自动从官方网站归档。
"""

    url = (
        f"{GITHUB_API}/repos/"
        f"{GITHUB_REPOSITORY}/releases"
    )

    payload = {
        "tag_name": tag,
        "name": release_name,
        "body": body,
        "draft": False,
        "prerelease": False,
    }

    response = session.post(
        url,
        headers=github_headers(),
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 422:
        # 可能是 Release 已存在
        warning(f"Release {tag} 已存在，改为获取")

        release = get_release_by_tag(tag)

        if release is None:
            error(response.text)
            raise RuntimeError(
                f"创建 Release 失败：{response.status_code}"
            )

        return release

    response.raise_for_status()

    release = response.json()

    success(f"Release 创建成功：{tag}")
    return release


# ============================================================
# Release Asset
# ============================================================

def list_release_assets(release):
    release_id = release["id"]

    url = (
        f"{GITHUB_API}/repos/"
        f"{GITHUB_REPOSITORY}/releases/"
        f"{release_id}/assets"
    )

    response = session.get(
        url,
        headers=github_headers(),
        params={"per_page": 100},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    return response.json()


def find_asset(release, asset_name):
    assets = list_release_assets(release)

    for asset in assets:
        if asset.get("name") == asset_name:
            return asset

    return None


def delete_asset(asset):
    asset_id = asset["id"]

    url = (
        f"{GITHUB_API}/repos/"
        f"{GITHUB_REPOSITORY}/releases/assets/"
        f"{asset_id}"
    )

    response = session.delete(
        url,
        headers=github_headers(),
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code not in (204, 404):
        response.raise_for_status()

    success(f"已删除旧 Asset：{asset.get('name', asset_id)}")


def normalize_digest(digest):
    if not digest:
        return ""

    # GitHub Asset API 通常返回：
    # sha256:xxxxxxxx
    if digest.lower().startswith("sha256:"):
        return digest.split(":", 1)[1].lower()

    return digest.lower()


def upload_asset(release, apk_path, asset_name):
    section("上传")

    info(f"文件：{asset_name}")

    upload_url = release["upload_url"]
    upload_url = upload_url.split("{")[0]

    file_size = os.path.getsize(apk_path)

    info(
        f"大小："
        f"{file_size / 1024 / 1024 / 1024:.2f} GB"
    )

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/vnd.android.package-archive",
        "Content-Length": str(file_size),
        "X-GitHub-Api-Version": "2026-03-10",
    }

    with open(apk_path, "rb") as f:
        response = session.post(
            upload_url,
            headers=headers,
            params={"name": asset_name},
            data=f,
            timeout=(30, 900),
        )

    if response.status_code >= 400:
        error(f"上传失败 HTTP {response.status_code}")
        error(response.text)
        raise RuntimeError("GitHub Release Asset 上传失败")

    asset = response.json()

    # GitHub API 返回 state / size / digest / browser_download_url
    state = asset.get("state")
    remote_size = asset.get("size")
    digest = normalize_digest(asset.get("digest"))
    browser_url = asset.get("browser_download_url")

    info(f"Asset state：{state}")
    info(f"Asset size：{remote_size}")
    info(f"Asset digest：{digest or '无'}")
    info(f"下载地址：{browser_url or '无'}")

    if state != "uploaded":
        raise RuntimeError(
            f"Asset 上传后状态异常：{state}"
        )

    if remote_size != file_size:
        raise RuntimeError(
            f"Asset 大小校验失败："
            f"本地 {file_size}，GitHub {remote_size}"
        )

    success("APK 上传并校验完成")

    return asset


def ensure_asset(
    release,
    apk_path,
    asset_name,
    local_sha256,
):
    """
    确保 Release 中存在正确的 APK Asset。

    返回：
        asset, changed

    changed=False：
        已有 Asset 与本次 APK 内容完全一致，无需重新上传。

    changed=True：
        新建/替换了 Asset。
    """

    existing = find_asset(release, asset_name)

    if existing:
        remote_size = existing.get("size")
        remote_digest = normalize_digest(
            existing.get("digest")
        )

        local_size = os.path.getsize(apk_path)

        info(
            f"发现同名 Asset：{asset_name}"
        )
        info(f"GitHub Asset size：{remote_size}")
        info(
            f"GitHub Asset SHA256："
            f"{remote_digest or 'API 未提供'}"
        )

        # 如果 GitHub 已经有 digest，而且和本地一致，
        # 说明内容就是同一个 APK。
        if (
            remote_size == local_size
            and remote_digest
            and remote_digest == local_sha256.lower()
        ):
            success("GitHub Asset 与本次 APK SHA256 一致，无需重新上传")
            return existing, False

        # 如果没有 digest，则至少通过大小无法证明内容一致，
        # 为避免错误归档，删除旧 Asset 后重新上传。
        warning("现有 Asset 与本次 APK 无法确认完全一致")
        delete_asset(existing)

    asset = upload_asset(
        release,
        apk_path,
        asset_name,
    )

    return asset, True


# ============================================================
# 主流程
# ============================================================

def main():
    start_time = time.time()

    log()
    log("=" * 60)
    log(" 永远的蔚蓝星球 APK 自动检查")
    log("=" * 60)

    # --------------------------------------------------------
    # 1. 官网
    # --------------------------------------------------------

    html = get_official_page()
    apk_url = extract_apk_url(html)

    filename = os.path.basename(
        urlparse(apk_url).path
    )

    # --------------------------------------------------------
    # 2. HTTP 元数据
    # --------------------------------------------------------

    metadata = get_remote_metadata(apk_url)

    # --------------------------------------------------------
    # 3. 读取状态
    # --------------------------------------------------------

    state = load_state()
    previous_metadata = state.get("metadata", {})

    # --------------------------------------------------------
    # 4. 判断是否需要下载
    # --------------------------------------------------------

    changed, reason = metadata_changed(
        metadata,
        previous_metadata,
    )

    if not changed:
        section("检查结果")
        success("APK 未发生变化")
        info(f"判断依据：{reason}")
        info(f"当前文件：{filename}")

        if state.get("version_name"):
            info(f"当前版本：{state['version_name']}")

        info("无需下载，无需上传")

        elapsed = time.time() - start_time

        log()
        log("=" * 60)
        log(f" ✓ 检查完成，耗时 {elapsed:.1f} 秒")
        log("=" * 60)

        return

    # --------------------------------------------------------
    # 5. 检测到变化/需要进一步验证
    # --------------------------------------------------------

    section("检查结果")
    warning(f"需要进一步验证：{reason}")
    info(f"当前文件：{filename}")

    if previous_metadata:
        info(
            "上一状态："
            f"{previous_metadata.get('filename', '未知')}"
        )

    # --------------------------------------------------------
    # 6. 下载 + 解析 + SHA256
    # --------------------------------------------------------

    with tempfile.TemporaryDirectory() as temp_dir:
        apk_path = os.path.join(
            temp_dir,
            "source.apk",
        )

        download_apk(
            metadata["final_url"],
            apk_path,
        )

        # 实际下载大小检查
        downloaded_size = os.path.getsize(apk_path)

        if metadata.get("content_length"):
            try:
                remote_size = int(
                    metadata["content_length"]
                )

                if downloaded_size != remote_size:
                    raise RuntimeError(
                        "下载后文件大小与服务器 Content-Length 不一致："
                        f"{downloaded_size} != {remote_size}"
                    )
            except ValueError:
                pass

        # ----------------------------------------------------
        # 7. 解析 APK
        # ----------------------------------------------------

        apk_info = get_apk_info(apk_path)

        version_name = apk_info["version_name"]
        version_code = apk_info["version_code"]
        package_name = apk_info["package"]

        # ----------------------------------------------------
        # 8. SHA256
        # ----------------------------------------------------

        sha256 = calculate_sha256(apk_path)

        # ----------------------------------------------------
        # 9. 如果 SHA256 和历史状态一致，
        #    说明虽然 HTTP 元数据变了，但实际文件内容没变。
        # ----------------------------------------------------

        previous_sha256 = (
            state.get("sha256", "").lower()
        )

        if (
            previous_sha256
            and previous_sha256 == sha256.lower()
        ):
            section("内容结果")

            success(
                "HTTP 元数据发生变化，但 APK 实际内容未变化"
            )
            info(f"SHA256：{sha256}")
            info("不会重复上传 Release Asset")

            # 更新状态，使下一次检查恢复稳定
            new_state = {
                "schema": 2,
                "metadata": metadata,
                "version_name": version_name,
                "version_code": version_code,
                "package": package_name,
                "sha256": sha256,
                "release_tag": state.get(
                    "release_tag",
                    f"v{version_name}",
                ),
                "asset_name": state.get(
                    "asset_name",
                    f"yydwlxq_v{version_name}_vc{version_code}.apk",
                ),
                "asset_id": state.get("asset_id"),
                "asset_url": state.get("asset_url"),
                "updated_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.gmtime(),
                ),
            }

            save_state(new_state)
            success("状态已更新")

        else:
            # ------------------------------------------------
            # 10. 真正发生内容变化
            # ------------------------------------------------

            section("版本结果")

            info(f"检测到实际 APK 内容变化")
            info(f"版本：{version_name}")
            info(f"VersionCode：{version_code}")
            info(f"SHA256：{sha256}")

            tag = f"v{version_name}"
            asset_name = (
                f"yydwlxq_v{version_name}"
                f"_vc{version_code}.apk"
            )

            # ------------------------------------------------
            # 11. 创建/获取 Release
            # ------------------------------------------------

            release = create_release(
                version_name,
                version_code,
                package_name,
                sha256,
                metadata["final_url"],
            )

            # ------------------------------------------------
            # 12. 创建/替换 Asset
            # ------------------------------------------------

            asset, asset_changed = ensure_asset(
                release,
                apk_path,
                asset_name,
                sha256,
            )

            # ------------------------------------------------
            # 13. 再次获取 Release，确认 Asset 已存在
            # ------------------------------------------------

            verified_release = get_release_by_tag(tag)

            if verified_release is None:
                raise RuntimeError(
                    f"上传后无法重新获取 Release：{tag}"
                )

            verified_asset = find_asset(
                verified_release,
                asset_name,
            )

            if verified_asset is None:
                raise RuntimeError(
                    f"上传后无法确认 Asset 存在：{asset_name}"
                )

            if verified_asset.get("state") != "uploaded":
                raise RuntimeError(
                    "上传后 Asset 状态不是 uploaded："
                    f"{verified_asset.get('state')}"
                )

            verified_size = verified_asset.get("size")

            if verified_size != os.path.getsize(apk_path):
                raise RuntimeError(
                    "上传后 Asset 大小校验失败"
                )

            verified_digest = normalize_digest(
                verified_asset.get("digest")
            )

            # 某些 GitHub API 情况下 digest 可能为空。
            # 如果有 digest，则必须与本地 SHA256 一致。
            if (
                verified_digest
                and verified_digest != sha256.lower()
            ):
                raise RuntimeError(
                    "上传后 Asset SHA256 校验失败："
                    f"GitHub={verified_digest}, "
                    f"Local={sha256.lower()}"
                )

            # ------------------------------------------------
            # 14. 保存状态
            # ------------------------------------------------

            new_state = {
                "schema": 2,
                "metadata": metadata,
                "version_name": version_name,
                "version_code": version_code,
                "package": package_name,
                "sha256": sha256,
                "release_tag": tag,
                "asset_name": asset_name,
                "asset_id": verified_asset.get("id"),
                "asset_url": verified_asset.get(
                    "browser_download_url"
                ),
                "updated_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.gmtime(),
                ),
            }

            save_state(new_state)

            success("状态已更新")

            section("完成")

            if asset_changed:
                success(
                    f"永远的蔚蓝星球 {version_name} "
                    "已成功归档"
                )
            else:
                success(
                    f"永远的蔚蓝星球 {version_name} "
                    "内容已确认一致"
                )

            info(f"Release：{tag}")
            info(f"Asset：{asset_name}")
            info(
                "下载地址："
                f"{verified_asset.get('browser_download_url', '无')}"
            )

    # --------------------------------------------------------
    # 总结
    # --------------------------------------------------------

    elapsed = time.time() - start_time

    log()
    log("=" * 60)
    log(f" ✓ 更新完成，耗时 {elapsed:.1f} 秒")
    log("=" * 60)


# ============================================================
# 程序入口
# ============================================================

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log()
        log("=" * 60)
        error("本次检查失败")
        error(str(e))
        log("=" * 60)
        sys.exit(1)
