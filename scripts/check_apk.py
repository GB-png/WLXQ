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

# 状态文件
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

    success(
        f"访问成功 HTTP {response.status_code}"
    )

    return response.text


# ============================================================
# 提取 APK 地址
# ============================================================

def extract_apk_url(html):

    candidates = set()

    # --------------------------------------------------------
    # 从 HTML 中提取 APK URL
    # --------------------------------------------------------

    patterns = [
        r'https?://[^"\'<>\s]+\.apk(?:\?[^"\'<>\s]*)?',
        r'//[^"\'<>\s]+\.apk(?:\?[^"\'<>\s]*)?',
    ]

    for pattern in patterns:

        matches = re.findall(
            pattern,
            html,
            re.I,
        )

        for url in matches:

            if url.startswith("//"):
                url = "https:" + url

            candidates.add(url)

    # --------------------------------------------------------
    # 只保留安卓官服
    #
    # 目标：
    # yydwlxq_gwp_528.apk
    #
    # 不要：
    # yydwlxq_vxgwp_103.apk
    # --------------------------------------------------------

    official_android = []

    for url in candidates:

        filename = os.path.basename(
            urlparse(url).path
        ).lower()

        if re.fullmatch(
            r"yydwlxq_gwp_\d+\.apk",
            filename,
        ):
            official_android.append(url)

    if not official_android:

        raise RuntimeError(
            "未找到安卓官服 APK："
            "yydwlxq_gwp_*.apk"
        )

    # --------------------------------------------------------
    # 如果出现多个 gwp APK
    # 选择数字最大的一个
    # --------------------------------------------------------

    def get_number(url):

        filename = os.path.basename(
            urlparse(url).path
        )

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

    filename = os.path.basename(
        urlparse(selected).path
    )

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
    # 如果 HEAD 失败，尝试 GET 0 字节范围
    if response.status_code >= 400:

        warning(
            f"HEAD 返回 HTTP {response.status_code}，"
            "尝试 Range 请求"
        )

        response = session.get(
            url,
            headers={
                "Range": "bytes=0-0",
            },
            stream=True,
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )

    response.raise_for_status()

    final_url = response.url

    headers = response.headers

    content_length = headers.get(
        "Content-Length",
        "",
    )

    etag = headers.get(
        "ETag",
        "",
    )

    last_modified = headers.get(
        "Last-Modified",
        "",
    )

    content_type = headers.get(
        "Content-Type",
        "",
    )

    filename = os.path.basename(
        urlparse(final_url).path
    )

    log()
    info(f"文件：{filename}")

    if content_length:

        try:
            size_mb = int(content_length) / 1024 / 1024

            info(
                f"大小：{size_mb:.1f} MB"
            )

        except ValueError:

            info(
                f"大小：{content_length}"
            )

    else:

        info("大小：服务器未提供")

    if etag:
        info(f"ETag：{etag}")
    else:
        info("ETag：无")

    if last_modified:
        info(
            f"Last-Modified：{last_modified}"
        )
    else:
        info("Last-Modified：无")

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
# ============================================================

def metadata_changed(current, previous):

    if not previous:
        return True

    # URL 变化
    if current.get("final_url") != previous.get("final_url"):
        return True

    # 文件大小变化
    if (
        current.get("content_length")
        and previous.get("content_length")
        and current.get("content_length")
        != previous.get("content_length")
    ):
        return True

    # ETag
    if (
        current.get("etag")
        and previous.get("etag")
        and current.get("etag")
        != previous.get("etag")
    ):
        return True

    # Last-Modified
    if (
        current.get("last_modified")
        and previous.get("last_modified")
        and current.get("last_modified")
        != previous.get("last_modified")
    ):
        return True

    # 如果服务器没有提供任何可靠校验字段
    # 为安全起见，认为可能发生变化
    has_reliable_metadata = any(
        [
            current.get("content_length"),
            current.get("etag"),
            current.get("last_modified"),
        ]
    )

    if not has_reliable_metadata:
        return True

    return False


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
            versions.append(
                tag[1:]
            )

    versions.sort(
        reverse=True
    )

    if versions:

        success(
            "已归档版本："
            + "、".join(versions[:10])
        )

        if len(versions) > 10:
            info(
                f"共 {len(versions)} 个版本"
            )

    else:

        info("暂无历史版本")

    return versions


# ============================================================
# 下载 APK
# ============================================================

def download_apk(url, output_path):

    section("下载")

    info("发现 APK 发生变化")
    info(f"地址：{url}")

    for attempt in range(
        1,
        DOWNLOAD_RETRIES + 1,
    ):

        try:

            info(
                f"下载尝试：{attempt}/{DOWNLOAD_RETRIES}"
            )

            response = session.get(
                url,
                stream=True,
                timeout=REQUEST_TIMEOUT,
            )

            response.raise_for_status()

            total = response.headers.get(
                "Content-Length"
            )

            total = (
                int(total)
                if total
                else None
            )

            downloaded = 0

            last_percent = -1

            with open(
                output_path,
                "wb",
            ) as f:

                for chunk in response.iter_content(
                    chunk_size=CHUNK_SIZE
                ):

                    if not chunk:
                        continue

                    f.write(chunk)

                    downloaded += len(chunk)

                    if total:

                        percent = int(
                            downloaded
                            * 100
                            / total
                        )

                        # 每 10% 输出一次
                        if (
                            percent // 10
                            > last_percent // 10
                        ):

                            last_percent = percent

                            downloaded_gb = (
                                downloaded
                                / 1024
                                / 1024
                                / 1024
                            )

                            total_gb = (
                                total
                                / 1024
                                / 1024
                                / 1024
                            )

                            info(
                                f"{percent:3d}%  "
                                f"{downloaded_gb:.2f} GB"
                                f" / "
                                f"{total_gb:.2f} GB"
                            )

            size = (
                os.path.getsize(output_path)
            )

            size_gb = (
                size
                / 1024
                / 1024
                / 1024
            )

            success(
                f"下载完成：{size_gb:.2f} GB"
            )

            return

        except Exception as e:

            warning(
                f"下载失败：{e}"
            )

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

    with open(
        path,
        "rb",
    ) as f:

        while True:

            chunk = f.read(
                CHUNK_SIZE
            )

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

        raise RuntimeError(
            "aapt2 解析 APK 超时"
        )

    if result.returncode != 0:

        error("aapt2 解析失败")

        if result.stderr:

            log(result.stderr)

        raise RuntimeError(
            "无法解析 APK"
        )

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

        raise RuntimeError(
            "APK 中没有找到 versionName"
        )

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

    version_name = (
        version_name_match.group(1)
    )

    success(
        f"版本：{version_name}"
    )

    info(
        f"VersionCode：{version_code}"
    )

    info(
        f"Package：{package_name}"
    )

    return {
        "package": package_name,
        "version_name": version_name,
        "version_code": version_code,
    }


# ============================================================
# 创建 GitHub Release
# ============================================================

def create_release(
    version_name,
    version_code,
    apk_path,
    sha256,
    apk_url,
):

    section("发布")

    tag = f"v{version_name}"

    release_name = (
        f"永远的蔚蓝星球 {version_name}"
    )

    info(f"Tag：{tag}")
    info(f"标题：{release_name}")

    body = f"""## 永远的蔚蓝星球

### APK 信息

- 版本：{version_name}
- VersionCode：{version_code}
- Package：{apk_path}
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

    # Release 已经存在
    if response.status_code == 422:

        warning(
            f"Release {tag} 已存在"
        )

        response = session.get(
            f"{url}/tags/{tag}",
            headers=github_headers(),
            timeout=REQUEST_TIMEOUT,
        )

    response.raise_for_status()

    release = response.json()

    success(
        f"Release 创建/获取成功：{tag}"
    )

    return release


# ============================================================
# 上传 Release Asset
# ============================================================

def upload_asset(
    release,
    apk_path,
    asset_name,
):

    section("上传")

    info(f"文件：{asset_name}")

    upload_url = release[
        "upload_url"
    ]

    # 去掉 {?name,label} 模板
    upload_url = upload_url.split(
        "{"
    )[0]

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/vnd.android.package-archive",
        "X-GitHub-Api-Version": "2026-03-10",
    }

    file_size = os.path.getsize(
        apk_path
    )

    info(
        f"大小："
        f"{file_size / 1024 / 1024 / 1024:.2f} GB"
    )

    with open(
        apk_path,
        "rb",
    ) as f:

        response = session.post(
            upload_url,
            headers=headers,
            params={
                "name": asset_name,
            },
            data=f,
            timeout=(30, 600),
        )

    if response.status_code >= 400:

        error(
            f"上传失败 HTTP {response.status_code}"
        )

        error(response.text)

        raise RuntimeError(
            "GitHub Release Asset 上传失败"
        )

    success("APK 上传完成")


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

    apk_url = extract_apk_url(
        html
    )

    filename = os.path.basename(
        urlparse(apk_url).path
    )

    # --------------------------------------------------------
    # 2. HTTP 元数据
    # --------------------------------------------------------

    metadata = get_remote_metadata(
        apk_url
    )

    # --------------------------------------------------------
    # 3. 读取上次状态
    # --------------------------------------------------------

    state = load_state()

    previous_metadata = state.get(
        "metadata",
        {}
    )

    # --------------------------------------------------------
    # 4. 判断是否变化
    # --------------------------------------------------------

    changed = metadata_changed(
        metadata,
        previous_metadata,
    )

    if not changed:

        section("检查结果")

        success(
            "APK 未发生变化"
        )

        info(
            f"当前文件：{filename}"
        )

        if state.get("version_name"):

            info(
                f"当前版本："
                f"{state['version_name']}"
            )

        info(
            "无需下载，无需上传"
        )

        elapsed = (
            time.time() - start_time
        )

        log()
        log("=" * 60)
        log(
            f" ✓ 检查完成，耗时 {elapsed:.1f} 秒"
        )
        log("=" * 60)

        return

    # --------------------------------------------------------
    # 5. 检测到变化
    # --------------------------------------------------------

    section("检查结果")

    log("      ★ 检测到 APK 发生变化")

    if previous_metadata:

        old_filename = previous_metadata.get(
            "filename",
            "未知",
        )

        info(
            f"旧文件：{old_filename}"
        )

    info(
        f"新文件：{filename}"
    )

    # --------------------------------------------------------
    # 6. 获取历史 Release
    # --------------------------------------------------------

    versions = get_existing_versions()

    # --------------------------------------------------------
    # 7. 下载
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

        # ----------------------------------------------------
        # 8. 解析 APK
        # ----------------------------------------------------

        apk_info = get_apk_info(
            apk_path
        )

        version_name = apk_info[
            "version_name"
        ]

        version_code = apk_info[
            "version_code"
        ]

        # ----------------------------------------------------
        # 9. 判断 Release 是否已经存在
        # ----------------------------------------------------

        tag = f"v{version_name}"

        if version_name in versions:

            section("版本结果")

            warning(
                f"版本 {version_name} 已存在"
            )

            info(
                "不会重复创建 Release"
            )

            # 即使 Release 已存在，
            # 也更新状态，避免以后每天重复下载
            state = {
                "metadata": metadata,
                "version_name": version_name,
                "version_code": version_code,
                "updated_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.gmtime(),
                ),
            }

            save_state(state)

            success(
                "状态已更新"
            )

        else:

            # ------------------------------------------------
            # 10. SHA256
            # ------------------------------------------------

            sha256 = calculate_sha256(
                apk_path
            )

            # ------------------------------------------------
            # 11. 创建 Release
            # ------------------------------------------------

            release = create_release(
                version_name,
                version_code,
                filename,
                sha256,
                metadata["final_url"],
            )

            # ------------------------------------------------
            # 12. 上传
            # ------------------------------------------------

            asset_name = (
                f"yydwlxq_v"
                f"{version_name}_vc"
                f"{version_code}.apk"
            )

            upload_asset(
                release,
                apk_path,
                asset_name,
            )

            # ------------------------------------------------
            # 13. 保存状态
            # ------------------------------------------------

            state = {
                "metadata": metadata,
                "version_name": version_name,
                "version_code": version_code,
                "sha256": sha256,
                "release_tag": tag,
                "updated_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.gmtime(),
                ),
            }

            save_state(state)

            # ------------------------------------------------
            # 14. 完成
            # ------------------------------------------------

            section("完成")

            success(
                f"永远的蔚蓝星球 {version_name}"
                " 已成功归档"
            )

            info(
                f"Release：{tag}"
            )

            info(
                f"Asset：{asset_name}"
            )

    # --------------------------------------------------------
    # 总结
    # --------------------------------------------------------

    elapsed = (
        time.time() - start_time
    )

    log()
    log("=" * 60)
    log(
        f" ✓ 更新完成，耗时 {elapsed:.1f} 秒"
    )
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
