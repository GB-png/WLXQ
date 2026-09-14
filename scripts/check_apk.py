#!/usr/bin/env python3

import os
import re
import sys
import json
import time
import hashlib
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from androguard.core.apk import APK


# ============================================================
# 配置
# ============================================================

OFFICIAL_URL = "https://wlxq.cn/"

GITHUB_API = "https://api.github.com"

REQUEST_TIMEOUT = (20, 60)

# APK 大约 1GB，下载时每块 8MB
CHUNK_SIZE = 8 * 1024 * 1024

# 下载失败重试次数
DOWNLOAD_RETRIES = 5

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0 Safari/537.36"
)


session = requests.Session()

session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "*/*",
})


# ============================================================
# GitHub
# ============================================================

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")

if not GITHUB_TOKEN:
    print("ERROR: GITHUB_TOKEN 未设置")
    sys.exit(1)


REPO = os.environ.get("GITHUB_REPOSITORY")

if not REPO:
    print("ERROR: GITHUB_REPOSITORY 未设置")
    sys.exit(1)


github_headers = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "X-GitHub-Api-Version": "2026-03-10",
}


# ============================================================
# 官网
# ============================================================

def get_official_page():
    print(f"[1] 访问官网: {OFFICIAL_URL}")

    r = session.get(
        OFFICIAL_URL,
        timeout=REQUEST_TIMEOUT,
    )

    r.raise_for_status()

    print(f"    HTTP {r.status_code}")
    print(f"    页面大小: {len(r.content):,} bytes")

    return r.text


# ============================================================
# 获取 APK URL
# ============================================================

def extract_apk_url(html):
    """
    从官网页面中寻找 APK 下载地址。

    第一优先级：
        直接寻找 .apk URL

    第二优先级：
        寻找包含 dlapk.chuangyuejoy.com 的 URL

    第三优先级：
        查找所有 href / src / data-* 属性
    """

    soup = BeautifulSoup(html, "html.parser")

    candidates = []

    # --------------------------------------------------------
    # 1. 所有 HTML 属性
    # --------------------------------------------------------

    for tag in soup.find_all(True):

        for attr_name, attr_value in tag.attrs.items():

            if isinstance(attr_value, list):
                values = attr_value
            else:
                values = [attr_value]

            for value in values:

                if not isinstance(value, str):
                    continue

                value = value.strip()

                if not value:
                    continue

                if ".apk" in value.lower():
                    candidates.append(value)

                elif "dlapk.chuangyuejoy.com" in value:
                    candidates.append(value)

    # --------------------------------------------------------
    # 2. HTML 原始文本
    # --------------------------------------------------------

    patterns = [
        r'https?://[^"\']+\.apk(?:\?[^"\']*)?',
        r'https?://dlapk\.chuangyuejoy\.com/[^"\']+',
    ]

    for pattern in patterns:

        matches = re.findall(
            pattern,
            html,
            flags=re.IGNORECASE,
        )

        candidates.extend(matches)

    # --------------------------------------------------------
    # 3. 清理
    # --------------------------------------------------------

    cleaned = []

    for url in candidates:

        url = url.strip()

        url = url.replace("&amp;", "&")

        # JS 字符串里可能出现转义
        url = url.replace("\\/", "/")

        if url.startswith("//"):
            url = "https:" + url

        if url.startswith("/"):
            url = urljoin(OFFICIAL_URL, url)

        if url.lower().startswith("http"):

            if (
                ".apk" in url.lower()
                or "dlapk.chuangyuejoy.com" in url.lower()
            ):
                cleaned.append(url)

    # 去重
    result = []

    for url in cleaned:

        if url not in result:
            result.append(url)

    print("    找到候选 APK 地址:")

    for url in result:
        print("    ", url)

    if not result:
        raise RuntimeError(
            "没有从官网页面找到 APK 下载地址。\n"
            "可能官网改成 JS 动态生成，需要进一步调整解析逻辑。"
        )

    # 优先选择 dlapk
    for url in result:

        if "dlapk.chuangyuejoy.com" in url:
            return url

    return result[0]


# ============================================================
# HEAD
# ============================================================

def get_remote_metadata(url):

    print("\n[2] 检查 APK HTTP 信息")
    print("    URL:", url)

    try:

        r = session.head(
            url,
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )

        print("    HTTP:", r.status_code)
        print("    Final URL:", r.url)

        return {
            "url": r.url,
            "etag": r.headers.get("ETag"),
            "last_modified": r.headers.get("Last-Modified"),
            "content_length": r.headers.get("Content-Length"),
            "content_type": r.headers.get("Content-Type"),
        }

    except Exception as e:

        print("    HEAD 请求失败:", e)

        return {
            "url": url,
            "etag": None,
            "last_modified": None,
            "content_length": None,
            "content_type": None,
        }


# ============================================================
# GitHub Release
# ============================================================

def release_exists(version_name):

    tag = f"v{version_name}"

    url = (
        f"{GITHUB_API}/repos/{REPO}/releases/tags/"
        f"{tag}"
    )

    r = requests.get(
        url,
        headers=github_headers,
        timeout=REQUEST_TIMEOUT,
    )

    if r.status_code == 200:
        return True

    if r.status_code == 404:
        return False

    r.raise_for_status()

    return False


# ============================================================
# 获取全部 Release
# ============================================================

def get_existing_versions():

    print("\n[3] 获取 GitHub Releases")

    versions = set()

    page = 1

    while True:

        url = (
            f"{GITHUB_API}/repos/{REPO}/releases"
            f"?per_page=100&page={page}"
        )

        r = requests.get(
            url,
            headers=github_headers,
            timeout=REQUEST_TIMEOUT,
        )

        r.raise_for_status()

        releases = r.json()

        if not releases:
            break

        for release in releases:

            tag = release.get("tag_name", "")

            if tag.startswith("v"):
                versions.add(tag[1:])

        if len(releases) < 100:
            break

        page += 1

    print("    已存在版本:", sorted(versions))

    return versions


# ============================================================
# 下载 APK
# ============================================================

def download_apk(url, output_path):

    print("\n[4] 开始下载 APK")

    print("    URL:", url)

    for attempt in range(
        1,
        DOWNLOAD_RETRIES + 1,
    ):

        try:

            print(
                f"    第 {attempt}/{DOWNLOAD_RETRIES} 次尝试"
            )

            with session.get(
                url,
                stream=True,
                timeout=(30, 120),
            ) as r:

                r.raise_for_status()

                total = int(
                    r.headers.get(
                        "Content-Length",
                        "0"
                    )
                )

                downloaded = 0

                with open(
                    output_path,
                    "wb",
                ) as f:

                    last_report = time.time()

                    for chunk in r.iter_content(
                        chunk_size=CHUNK_SIZE
                    ):

                        if not chunk:
                            continue

                        f.write(chunk)

                        downloaded += len(chunk)

                        now = time.time()

                        if now - last_report >= 5:

                            if total:

                                percent = (
                                    downloaded
                                    / total
                                    * 100
                                )

                                print(
                                    f"    "
                                    f"{downloaded / 1024 / 1024:.0f} MB "
                                    f"/ "
                                    f"{total / 1024 / 1024:.0f} MB "
                                    f"({percent:.1f}%)"
                                )

                            else:

                                print(
                                    f"    "
                                    f"{downloaded / 1024 / 1024:.0f} MB"
                                )

                            last_report = now

            print(
                f"    下载完成: "
                f"{downloaded / 1024 / 1024:.1f} MB"
            )

            return

        except Exception as e:

            print(
                f"    下载失败: {e}"
            )

            if attempt < DOWNLOAD_RETRIES:

                print("    10 秒后重试...")

                time.sleep(10)

            else:

                raise


# ============================================================
# APK 版本
# ============================================================

def get_apk_info(apk_path):

    print("\n[5] 解析 APK")

    print("    文件:", apk_path)

    apk = APK(apk_path)

    package_name = apk.get_package()

    version_name = apk.get_androidversion_name()

    version_code = apk.get_androidversion_code()

    print("    package:", package_name)
    print("    versionName:", version_name)
    print("    versionCode:", version_code)

    if not version_name:
        raise RuntimeError(
            "APK 没有读取到 versionName"
        )

    return {
        "package": package_name,
        "version_name": str(version_name),
        "version_code": str(version_code),
    }


# ============================================================
# SHA256
# ============================================================

def calculate_sha256(path):

    print("\n[6] 计算 SHA256")

    sha256 = hashlib.sha256()

    with open(
        path,
        "rb",
    ) as f:

        while True:

            data = f.read(CHUNK_SIZE)

            if not data:
                break

            sha256.update(data)

    digest = sha256.hexdigest()

    print("    SHA256:", digest)

    return digest


# ============================================================
# 创建 Release
# ============================================================

def create_release(
    version_name,
    version_code,
    apk_path,
    sha256,
    apk_url,
):

    tag = f"v{version_name}"

    print("\n[7] 创建 GitHub Release")

    print("    Tag:", tag)

    body = f"""# 永远的蔚蓝星球 {version_name}

自动从官方网站检测并下载。

## APK

- versionName: `{version_name}`
- versionCode: `{version_code}`
- SHA256: `{sha256}`
- 官方下载地址: `{apk_url}`

## 来源

官方网站：

{OFFICIAL_URL}

本 Release 由 GitHub Actions 自动创建。
"""

    create_url = (
        f"{GITHUB_API}/repos/{REPO}/releases"
    )

    payload = {
        "tag_name": tag,
        "target_commitish": "main",
        "name": f"永远的蔚蓝星球 {version_name}",
        "body": body,
        "draft": False,
        "prerelease": False,
    }

    r = requests.post(
        create_url,
        headers=github_headers,
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    if r.status_code not in (201,):

        print(
            "GitHub 创建 Release 失败:"
        )

        print(r.text)

        r.raise_for_status()

    release = r.json()

    release_id = release["id"]

    print(
        "    Release ID:",
        release_id,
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

    print("\n[8] 上传 APK 到 Release")

    release_id = release["id"]

    upload_url = release["upload_url"]

    upload_url = upload_url.split(
        "{",
        1
    )[0]

    upload_url += (
        "?name="
        + requests.utils.quote(
            asset_name
        )
    )

    headers = {
        "Accept":
            "application/vnd.github+json",

        "Authorization":
            f"Bearer {GITHUB_TOKEN}",

        "X-GitHub-Api-Version":
            "2026-03-10",

        "Content-Type":
            "application/vnd.android.package-archive",
    }

    file_size = os.path.getsize(
        apk_path
    )

    print(
        f"    文件大小: "
        f"{file_size / 1024 / 1024:.1f} MB"
    )

    with open(
        apk_path,
        "rb",
    ) as f:

        r = requests.post(
            upload_url,
            headers=headers,
            data=f,
            timeout=(60, 600),
        )

    if r.status_code not in (201,):

        print(
            "上传失败:"
        )

        print(r.text)

        r.raise_for_status()

    asset = r.json()

    print(
        "    上传成功:"
    )

    print(
        "    ",
        asset.get(
            "browser_download_url"
        )
    )

    return asset


# ============================================================
# 主程序
# ============================================================

def main():

    print("=" * 70)

    print(
        "永远的蔚蓝星球 APK 自动更新"
    )

    print("=" * 70)

    # --------------------------------------------------------
    # 1. 官网
    # --------------------------------------------------------

    html = get_official_page()

    # --------------------------------------------------------
    # 2. APK 地址
    # --------------------------------------------------------

    apk_url = extract_apk_url(
        html
    )

    print(
        "\n当前 APK URL:"
    )

    print(apk_url)

    # --------------------------------------------------------
    # 3. HTTP 信息
    # --------------------------------------------------------

    metadata = get_remote_metadata(
        apk_url
    )

    # --------------------------------------------------------
    # 4. 目前 Release
    # --------------------------------------------------------

    existing_versions = (
        get_existing_versions()
    )

    # --------------------------------------------------------
    # 临时目录
    # --------------------------------------------------------

    with tempfile.TemporaryDirectory() as temp:

        apk_path = os.path.join(
            temp,
            "source.apk"
        )

        # ----------------------------------------------------
        # 5. 下载
        # ----------------------------------------------------

        download_apk(
            metadata["url"],
            apk_path
        )

        # ----------------------------------------------------
        # 6. APK 信息
        # ----------------------------------------------------

        apk_info = get_apk_info(
            apk_path
        )

        version_name = (
            apk_info["version_name"]
        )

        version_code = (
            apk_info["version_code"]
        )

        print(
            "\n检测到版本:"
        )

        print(
            f"versionName = {version_name}"
        )

        print(
            f"versionCode = {version_code}"
        )

        # ----------------------------------------------------
        # 7. 判断是否已经存在
        # ----------------------------------------------------

        if version_name in existing_versions:

            print(
                "\n这个版本已经存在于 GitHub Release。"
            )

            print(
                f"v{version_name}"
            )

            print(
                "不重复上传。"
            )

            return

        # ----------------------------------------------------
        # 8. SHA256
        # ----------------------------------------------------

        sha256 = calculate_sha256(
            apk_path
        )

        # ----------------------------------------------------
        # 9. APK 文件名
        # ----------------------------------------------------

        safe_version = re.sub(
            r"[^0-9A-Za-z._-]",
            "_",
            version_name
        )

        asset_name = (
            f"永远的蔚蓝星球_"
            f"v{safe_version}_"
            f"vc{version_code}.apk"
        )

        # ----------------------------------------------------
        # 10. 创建 Release
        # ----------------------------------------------------

        release = create_release(
            version_name,
            version_code,
            apk_path,
            sha256,
            metadata["url"],
        )

        # ----------------------------------------------------
        # 11. 上传
        # ----------------------------------------------------

        upload_asset(
            release,
            apk_path,
            asset_name,
        )

        print("\n" + "=" * 70)

        print(
            "新版本发布成功！"
        )

        print(
            f"版本: v{version_name}"
        )

        print(
            f"文件: {asset_name}"
        )

        print("=" * 70)


if __name__ == "__main__":

    try:

        main()

    except Exception as e:

        print("\n程序执行失败:")
        print(str(e))

        sys.exit(1)
