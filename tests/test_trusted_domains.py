from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from trusted_domains import (  # noqa: E402
    is_huawei_host,
    is_trusted_host,
    is_trusted_url,
    normalize_host,
)


def test_huawei_host_matching_covers_subdomains_and_cloud_domains():
    assert is_trusted_host("ai.threecloud.huawei.com") is True
    assert is_huawei_host("ai.threecloud.huawei.com") is True
    assert is_trusted_host("models.ascend.huawei.com") is True
    assert is_trusted_host("maas-api.cn-north-4.myhuaweicloud.com") is True
    assert is_trusted_host("www.huaweicloud.com") is True
    assert is_trusted_host("huawei.com") is True
    assert is_trusted_host("HUAWEI.COM") is True
    assert is_trusted_host("huawei.com:443") is True
    assert is_trusted_host("http://ai.threecloud.huawei.com/models/tools/deepseekv4f/v1") is True
    assert (
        normalize_host("https://maas-api.cn-north-4.myhuaweicloud.com/v1")
        == "maas-api.cn-north-4.myhuaweicloud.com"
    )


def test_lookalike_and_unrelated_domains_do_not_match():
    assert is_trusted_host("evilhuawei.com") is False
    assert is_trusted_host("not-huawei.com") is False
    assert is_trusted_host("example.com") is False
    assert is_trusted_host("") is False


def test_trusted_url_uses_host_only():
    url = "http://ai.threecloud.huawei.com/models/tools/deepseekv4f/v1"
    assert is_trusted_url(url) is True
    assert is_trusted_url("https://myhuaweicloud.com/a/b?x=1") is True
    assert is_trusted_url("https://example.com/huawei") is False
    assert is_trusted_url("ftp://ai.threecloud.huawei.com/x") is False
