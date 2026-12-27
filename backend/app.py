from __future__ import annotations

import base64
import html
import hashlib
import json
import ipaddress
import os
import re
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.cookies import SimpleCookie
from email.utils import format_datetime
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import boto3

from .auth import (
    generate_session_token,
    hash_password,
    session_token_hash,
    verify_password,
)
from .analytics import (
    decode_hll,
    empty_hll,
    hll_count,
    hll_merge,
    identify_visitor,
    is_diagnostic,
)
from .database import USE_AURORA_DATA_API, connection, init_db, utc_now
from . import i18n, knowledge
i18n.connection_provider = lambda: connection()

from .homepage import CASE_STUDY_SLUGS, HOME_DESCRIPTION, HOME_TITLE, render_home
from .article_redirects import REDIRECT_PROTECTION_MESSAGE, redirect_target
from .metrics import load_metrics_rows
from .growth import GROWTH_EVENTS, clean_metadata, growth_summary
from .research import read_research_rows
from .publication_protection import PUBLISHED_PROTECTION_MESSAGE, REVIEW_REQUIRED_MESSAGE
from .seo import search_description, search_title
from .x402_payment import (
    X402_NETWORK,
    X402_PAY_TO_ADDRESS,
    X402ConfigurationError,
    error_instructions,
    paid_price,
    process_paid_request,
    settle_paid_request,
)


ADMIN_KEY = os.environ.get("GEO_ADMIN_KEY", "geo-admin-demo")
ALLOW_ADMIN_KEY = os.environ.get(
    "GEO_ALLOW_ADMIN_KEY", "false"
).lower() in {"1", "true", "yes"}
ADMIN_COOKIE_NAME = "aperture_admin_session"
ADMIN_COOKIE_SECURE = os.environ.get(
    "GEO_ADMIN_COOKIE_SECURE", "false"
).lower() in {"1", "true", "yes"}
ADMIN_SESSION_HOURS = int(os.environ.get("GEO_ADMIN_SESSION_HOURS", "12"))
ADMIN_MAX_FAILED_ATTEMPTS = 5
ADMIN_LOCK_MINUTES = 15
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
PUBLIC_BASE_URL = os.environ.get(
    "GEO_PUBLIC_BASE_URL", "https://aperture.zhangwangshu.com"
).rstrip("/")
INDEXING_NOTIFIER_FUNCTION = os.environ.get(
    "GEO_INDEXING_NOTIFIER_FUNCTION",
    "geo-intelligence-indexing-notifier",
)
INDEXNOW_KEY = os.environ.get("INDEXNOW_KEY") or hashlib.sha256(
    PUBLIC_BASE_URL.encode("utf-8")
).hexdigest()[:32]
SCHEDULER_GROUP = "geo-intelligence-crawlers"
SCHEDULER_BRIDGE_FUNCTION = "geo-intelligence-scheduler-bridge"
CRAWLER_SCHEDULE_PRESETS = {
    "*/10 * * * *": ("cron(0/10 * * * ? *)", "每 10 分钟"),
    "*/15 * * * *": ("cron(0/15 * * * ? *)", "每 15 分钟"),
    "*/20 * * * *": ("cron(0/20 * * * ? *)", "每 20 分钟"),
    "*/30 * * * *": ("cron(0/30 * * * ? *)", "每 30 分钟"),
    "0 * * * *": ("cron(0 * * * ? *)", "每小时"),
    "0 */2 * * *": ("cron(0 0/2 * * ? *)", "每 2 小时"),
    "0 */3 * * *": ("cron(0 0/3 * * ? *)", "每 3 小时"),
    "0 */6 * * *": ("cron(0 0/6 * * ? *)", "每 6 小时"),
    "0 */12 * * *": ("cron(0 0/12 * * ? *)", "每 12 小时"),
}
EVIDENCE_DATA_SQL = """
CASE
    WHEN octet_length(data_json) <= 40000 THEN data_json
    ELSE jsonb_strip_nulls(
        jsonb_build_object(
            '_compacted', TRUE,
            '_originalBytes', octet_length(data_json),
            'seriesId', data_json::jsonb -> 'seriesId',
            'observationCount', data_json::jsonb -> 'observationCount',
            'missingObservationCount',
                data_json::jsonb -> 'missingObservationCount',
            'startDate', data_json::jsonb -> 'startDate',
            'endDate', data_json::jsonb -> 'endDate',
            'latest', data_json::jsonb -> 'latest',
            'latestDate', data_json::jsonb -> 'latestDate',
            'latestValue', data_json::jsonb -> 'latestValue',
            'startValue', data_json::jsonb -> 'startValue',
            'changePercent', data_json::jsonb -> 'changePercent',
            'changeFromPrevious',
                data_json::jsonb -> 'changeFromPrevious',
            'changeFromFirst', data_json::jsonb -> 'changeFromFirst',
            '_preview', left(data_json, 2000)
        )
    )::text
END
"""
SOURCE_METHODS = {"feed", "web", "browser", "api", "timeseries", "x402"}
SOURCE_STATUSES = {"active", "paused", "error"}
SOURCE_ACCESS_MODELS = {"open", "authenticated", "x402"}
SOURCE_AUTH_TYPES = {
    "none",
    "bearer",
    "apiKeyHeader",
    "basic",
    "cookie",
}
SOURCE_SECRET_NAME_PREFIX = "geo-intelligence/data-sources"
SOURCE_TEST_BATCH_LOCK = threading.Lock()
SOURCE_HOST_LOCKS_GUARD = threading.Lock()
SOURCE_HOST_LOCKS: dict[str, threading.Lock] = {}
SOURCE_HOST_LAST_REQUEST: dict[str, float] = {}
SOURCE_TEST_BATCH_STATE: dict[str, object] = {
    "running": False,
    "total": 0,
    "completed": 0,
    "success": 0,
    "failed": 0,
    "startedAt": None,
    "finishedAt": None,
}
CRAWLER_CONTACT_URL = os.environ.get(
    "CRAWLER_CONTACT_URL",
    os.environ.get(
        "X402_PUBLIC_BASE_URL",
        "https://d1tsbnft7iv51.cloudfront.net/",
    ),
)
X402_INTERNAL_PAYER_ADDRESSES = {
    address.strip().lower()
    for address in os.environ.get(
        "X402_INTERNAL_PAYER_ADDRESSES",
        "0xac80AcB75B732f4E2141A0B0785BfD79F745F045",
    ).split(",")
    if address.strip()
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validated_public_https_url(value: object) -> str:
    raw = str(value or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("数据源 URL 必须是公开的 HTTPS 地址")
    if parsed.port not in {None, 443}:
        raise ValueError("数据源 URL 仅允许使用 HTTPS 443 端口")
    return raw


def assert_public_hostname(url: str) -> None:
    hostname = urlparse(url).hostname or ""
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as error:
        raise ValueError(f"域名解析失败：{error}") from error
    if not addresses:
        raise ValueError("域名没有可用 IP 地址")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError("数据源不能解析到内网、环回或保留地址")


def normalized_source_config(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("config 必须是 JSON 对象")
    config = dict(value)
    raw_policy = config.get("requestPolicy")
    if raw_policy is not None:
        if not isinstance(raw_policy, dict):
            raise ValueError("requestPolicy 必须是 JSON 对象")
        policy = dict(raw_policy)
        if "userAgent" in policy:
            user_agent = str(policy["userAgent"] or "").strip()
            if (
                not user_agent
                or len(user_agent) > 500
                or "\r" in user_agent
                or "\n" in user_agent
            ):
                raise ValueError("requestPolicy.userAgent 无效")
            policy["userAgent"] = user_agent
        if "requestsPerSecond" in policy:
            requests_per_second = float(policy["requestsPerSecond"])
            if not 0.1 <= requests_per_second <= 10:
                raise ValueError("requestsPerSecond 必须在 0.1 到 10 之间")
            policy["requestsPerSecond"] = requests_per_second
        if "cacheTtlSeconds" in policy:
            cache_ttl = int(policy["cacheTtlSeconds"])
            if not 0 <= cache_ttl <= 604800:
                raise ValueError("cacheTtlSeconds 必须在 0 到 604800 之间")
            policy["cacheTtlSeconds"] = cache_ttl
        if "maxRetries" in policy:
            max_retries = int(policy["maxRetries"])
            if not 0 <= max_retries <= 5:
                raise ValueError("maxRetries 必须在 0 到 5 之间")
            policy["maxRetries"] = max_retries
        if "retryStatusCodes" in policy:
            statuses = policy["retryStatusCodes"]
            if not isinstance(statuses, list) or any(
                int(status) not in {403, 408, 425, 429, 500, 502, 503, 504}
                for status in statuses
            ):
                raise ValueError("retryStatusCodes 包含不安全的状态码")
            policy["retryStatusCodes"] = list(
                dict.fromkeys(int(status) for status in statuses)
            )
        if "maxRetryAfterSeconds" in policy:
            max_retry_after = int(policy["maxRetryAfterSeconds"])
            if not 1 <= max_retry_after <= 900:
                raise ValueError("maxRetryAfterSeconds 必须在 1 到 900 之间")
            policy["maxRetryAfterSeconds"] = max_retry_after
        config["requestPolicy"] = policy

    raw_auth = config.get("auth")
    if raw_auth is not None:
        if not isinstance(raw_auth, dict):
            raise ValueError("auth 必须是 JSON 对象")
        auth = dict(raw_auth)
        auth_type = str(auth.get("type") or "none")
        if auth_type not in SOURCE_AUTH_TYPES:
            raise ValueError("不支持的数据源认证方式")
        auth["type"] = auth_type
        key_fields = {
            "bearer": ("tokenKey", "token"),
            "apiKeyHeader": ("secretKey", "apiKey"),
            "basic": ("usernameKey", "username"),
            "cookie": ("cookieKey", "cookie"),
        }
        if auth_type in key_fields:
            field, default = key_fields[auth_type]
            key = str(auth.get(field) or default).strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", key):
                raise ValueError(f"auth.{field} 无效")
            auth[field] = key
        if auth_type == "basic":
            password_key = str(auth.get("passwordKey") or "password").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", password_key):
                raise ValueError("auth.passwordKey 无效")
            auth["passwordKey"] = password_key
        if auth_type == "apiKeyHeader":
            header_name = str(auth.get("headerName") or "X-API-Key").strip()
            if (
                not re.fullmatch(r"[A-Za-z0-9-]{1,100}", header_name)
                or header_name.lower()
                in {"host", "content-length", "connection", "proxy-authorization"}
            ):
                raise ValueError("auth.headerName 无效")
            auth["headerName"] = header_name
        config["auth"] = auth
    return config


def source_secret_json(secret_arn: str) -> dict[str, str]:
    if not secret_arn:
        raise ValueError("尚未配置 AWS Secrets Manager 凭据")
    try:
        response = boto3.client(
            "secretsmanager",
            region_name=AWS_REGION,
        ).get_secret_value(SecretId=secret_arn)
    except Exception as error:
        raise ValueError(f"读取认证凭据失败：{type(error).__name__}") from error
    raw = response.get("SecretString")
    if not raw:
        raise ValueError("认证凭据必须使用 SecretString JSON")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("认证凭据不是合法 JSON") from error
    if not isinstance(value, dict):
        raise ValueError("认证凭据必须是 JSON 对象")
    return {str(key): str(item) for key, item in value.items()}


def source_auth_headers(config: dict, secret_arn: str) -> dict[str, str]:
    auth = config.get("auth") or {}
    auth_type = str(auth.get("type") or "none")
    if auth_type == "none":
        return {}
    secret = source_secret_json(secret_arn)
    if auth_type == "bearer":
        token = secret.get(str(auth.get("tokenKey") or "token"), "")
        if not token:
            raise ValueError("Secret 中缺少 Bearer token")
        return {"Authorization": f"Bearer {token}"}
    if auth_type == "apiKeyHeader":
        api_key = secret.get(str(auth.get("secretKey") or "apiKey"), "")
        if not api_key:
            raise ValueError("Secret 中缺少 API Key")
        return {str(auth.get("headerName") or "X-API-Key"): api_key}
    if auth_type == "basic":
        username = secret.get(str(auth.get("usernameKey") or "username"), "")
        password = secret.get(str(auth.get("passwordKey") or "password"), "")
        if not username or not password:
            raise ValueError("Secret 中缺少 Basic Auth 用户名或密码")
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
        return {"Authorization": f"Basic {encoded}"}
    if auth_type == "cookie":
        cookie = secret.get(str(auth.get("cookieKey") or "cookie"), "")
        if not cookie or "\r" in cookie or "\n" in cookie:
            raise ValueError("Secret 中缺少有效 Cookie")
        return {"Cookie": cookie}
    raise ValueError("不支持的数据源认证方式")


def source_credential_payload(payload: dict, config: dict) -> dict[str, str] | None:
    if "credential" not in payload:
        return None
    credential = payload["credential"]
    if not isinstance(credential, dict):
        raise ValueError("credential 必须是 JSON 对象")
    auth = config.get("auth") or {}
    auth_type = str(auth.get("type") or "none")
    if auth_type == "bearer":
        token = str(credential.get("token") or "").strip()
        if not token:
            raise ValueError("Bearer Token 不能为空")
        return {str(auth.get("tokenKey") or "token"): token}
    if auth_type == "apiKeyHeader":
        api_key = str(credential.get("apiKey") or "").strip()
        if not api_key:
            raise ValueError("API Key 不能为空")
        return {str(auth.get("secretKey") or "apiKey"): api_key}
    if auth_type == "basic":
        username = str(credential.get("username") or "").strip()
        password = str(credential.get("password") or "")
        if not username or not password:
            raise ValueError("Basic Auth 用户名和密码不能为空")
        return {
            str(auth.get("usernameKey") or "username"): username,
            str(auth.get("passwordKey") or "password"): password,
        }
    if auth_type == "cookie":
        cookie = str(credential.get("cookie") or "").strip()
        if not cookie:
            raise ValueError("Cookie 不能为空")
        return {str(auth.get("cookieKey") or "cookie"): cookie}
    raise ValueError("保存凭据前必须选择认证方式")


def put_source_secret(
    source_id: int,
    current_arn: str,
    credential: dict[str, str],
) -> str:
    client = boto3.client("secretsmanager", region_name=AWS_REGION)
    secret_string = json.dumps(credential, ensure_ascii=False)
    managed_marker = f":secret:{SOURCE_SECRET_NAME_PREFIX}/"
    if current_arn:
        if managed_marker not in current_arn:
            raise ValueError("外部 Secret 只能引用，不能在本界面覆盖")
        client.put_secret_value(SecretId=current_arn, SecretString=secret_string)
        return current_arn
    name = f"{SOURCE_SECRET_NAME_PREFIX}/{source_id}"
    try:
        response = client.create_secret(
            Name=name,
            Description=f"Aperture GEO data source {source_id} credentials",
            SecretString=secret_string,
            Tags=[
                {"Key": "Application", "Value": "ApertureGEO"},
                {"Key": "DataSourceId", "Value": str(source_id)},
            ],
        )
        return str(response["ARN"])
    except client.exceptions.ResourceExistsException:
        client.put_secret_value(SecretId=name, SecretString=secret_string)
        response = client.describe_secret(SecretId=name)
        return str(response["ARN"])


def source_request_policy(config: dict) -> dict:
    policy = dict(config.get("requestPolicy") or {})
    user_agent = str(
        policy.get("userAgent")
        or "ApertureGEORegistryTest/2.0 (Aperture GEO; +{contactUrl})"
    )
    policy["userAgent"] = user_agent.replace("{contactUrl}", CRAWLER_CONTACT_URL)
    policy.setdefault("maxRetries", 1)
    policy.setdefault("retryStatusCodes", [429, 503])
    policy.setdefault("maxRetryAfterSeconds", 60)
    return policy


def wait_for_source_rate_limit(hostname: str, requests_per_second: object) -> None:
    with SOURCE_HOST_LOCKS_GUARD:
        host_lock = SOURCE_HOST_LOCKS.setdefault(hostname, threading.Lock())
    interval = 1.0 / max(0.1, min(float(requests_per_second or 2), 10.0))
    with host_lock:
        elapsed = time.monotonic() - SOURCE_HOST_LAST_REQUEST.get(hostname, 0.0)
        if elapsed < interval:
            time.sleep(interval - elapsed)
        SOURCE_HOST_LAST_REQUEST[hostname] = time.monotonic()


def test_data_source_url(
    url: str,
    *,
    config: dict | None = None,
    access_model: str = "open",
    secret_arn: str = "",
) -> dict[str, object]:
    current_url = validated_public_https_url(url)
    initial_hostname = urlparse(current_url).hostname
    opener = build_opener(_NoRedirect())
    policy = source_request_policy(config or {})
    auth_headers = source_auth_headers(config or {}, secret_arn)
    if access_model == "authenticated" and not auth_headers:
        raise ValueError("认证来源尚未选择认证方式或配置凭据")
    retries_remaining = int(policy["maxRetries"])
    redirects_remaining = 5
    while True:
        assert_public_hostname(current_url)
        headers = {
            "User-Agent": str(policy["userAgent"]),
            "Accept": (
                "application/rss+xml, application/xml, text/csv, "
                "text/html, application/json"
            ),
            "Range": "bytes=0-4095",
        }
        if urlparse(current_url).hostname == initial_hostname:
            headers.update(auth_headers)
        request = Request(
            current_url,
            headers=headers,
        )
        wait_for_source_rate_limit(
            urlparse(current_url).hostname or "",
            policy.get("requestsPerSecond", 2),
        )
        try:
            with opener.open(request, timeout=15) as response:
                response.read(4096)
                final_url = validated_public_https_url(response.geturl())
                assert_public_hostname(final_url)
                return {
                    "ok": True,
                    "statusCode": int(response.status),
                    "contentType": response.headers.get("Content-Type", ""),
                    "finalUrl": final_url,
                    "message": f"HTTP {response.status} · 来源可访问",
                }
        except HTTPError as error:
            if error.code in {301, 302, 303, 307, 308}:
                if redirects_remaining <= 0:
                    raise ValueError("重定向次数超过限制") from error
                location = error.headers.get("Location", "")
                if not location:
                    raise ValueError(f"HTTP {error.code} 缺少重定向地址") from error
                current_url = validated_public_https_url(urljoin(current_url, location))
                redirects_remaining -= 1
                continue
            if error.code == 402 and access_model == "x402":
                return {
                    "ok": True,
                    "statusCode": error.code,
                    "contentType": error.headers.get("Content-Type", ""),
                    "finalUrl": current_url,
                    "message": "HTTP 402 · x402 付费挑战正常",
                }
            if error.code in set(policy["retryStatusCodes"]) and retries_remaining > 0:
                raw_retry_after = str(error.headers.get("Retry-After", "")).strip()
                retry_after = int(raw_retry_after) if raw_retry_after.isdigit() else 1
                time.sleep(min(retry_after, int(policy["maxRetryAfterSeconds"])))
                retries_remaining -= 1
                continue
            raise ValueError(f"来源返回 HTTP {error.code}") from error
        except URLError as error:
            raise ValueError(f"连接失败：{error.reason}") from error


def parse_json(value: str | None, fallback):
    if not value:
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def run_registered_source_test(source_id: int) -> dict[str, object]:
    with connection() as conn:
        source = conn.execute(
            """
            SELECT url, access_model, secret_arn, config_json
            FROM data_sources
            WHERE id = %s
            """,
            (source_id,),
        ).fetchone()
    if not source:
        raise ValueError("数据源不存在")
    timestamp = utc_now()
    try:
        result = test_data_source_url(
            str(source["url"]),
            config=normalized_source_config(
                parse_json(source["config_json"], {})
            ),
            access_model=str(source["access_model"]),
            secret_arn=str(source["secret_arn"] or ""),
        )
        test_status = "success"
    except Exception as error:
        result = {
            "ok": False,
            "statusCode": None,
            "finalUrl": source["url"],
            "message": str(error)[:1000],
        }
        test_status = "failed"
    with connection() as conn:
        conn.execute(
            """
            UPDATE data_sources
            SET last_tested_at = %s, last_test_status = %s,
                last_test_message = %s, updated_at = %s
            WHERE id = %s
            """,
            (
                timestamp,
                test_status,
                str(result["message"])[:1000],
                timestamp,
                source_id,
            ),
        )
    return {
        "sourceId": source_id,
        "testedAt": timestamp,
        **result,
    }


def source_test_batch_snapshot() -> dict[str, object]:
    with SOURCE_TEST_BATCH_LOCK:
        return dict(SOURCE_TEST_BATCH_STATE)


def run_source_test_batch(source_ids: list[int]) -> None:
    try:
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(source_ids)))) as pool:
            futures = {
                pool.submit(run_registered_source_test, source_id): source_id
                for source_id in source_ids
            }
            for future in as_completed(futures):
                try:
                    result = future.result()
                    succeeded = bool(result.get("ok"))
                except Exception:
                    succeeded = False
                with SOURCE_TEST_BATCH_LOCK:
                    SOURCE_TEST_BATCH_STATE["completed"] = (
                        int(SOURCE_TEST_BATCH_STATE["completed"]) + 1
                    )
                    key = "success" if succeeded else "failed"
                    SOURCE_TEST_BATCH_STATE[key] = (
                        int(SOURCE_TEST_BATCH_STATE[key]) + 1
                    )
    finally:
        with SOURCE_TEST_BATCH_LOCK:
            SOURCE_TEST_BATCH_STATE["running"] = False
            SOURCE_TEST_BATCH_STATE["finishedAt"] = utc_now()


def start_source_test_batch(source_ids: list[int]) -> tuple[bool, dict[str, object]]:
    with SOURCE_TEST_BATCH_LOCK:
        if bool(SOURCE_TEST_BATCH_STATE["running"]):
            return False, dict(SOURCE_TEST_BATCH_STATE)
        SOURCE_TEST_BATCH_STATE.update(
            {
                "running": True,
                "total": len(source_ids),
                "completed": 0,
                "success": 0,
                "failed": 0,
                "startedAt": utc_now(),
                "finishedAt": None,
            }
        )
        snapshot = dict(SOURCE_TEST_BATCH_STATE)
    thread = threading.Thread(
        target=run_source_test_batch,
        args=(source_ids,),
        name="data-source-connectivity-test",
        daemon=True,
    )
    thread.start()
    return True, snapshot


def normalize_crawler_schedule(value: object) -> dict[str, str]:
    schedule = re.sub(r"\s+", " ", str(value or "").strip())
    if schedule == "0 */1 * * *":
        schedule = "0 * * * *"
    preset = CRAWLER_SCHEDULE_PRESETS.get(schedule)
    if preset:
        return {
            "schedule": schedule,
            "eventbridgeExpression": preset[0],
            "label": preset[1],
        }
    daily = re.fullmatch(r"([0-5]?\d) ([01]?\d|2[0-3]) \* \* \*", schedule)
    if daily:
        minute = int(daily.group(1))
        hour = int(daily.group(2))
        return {
            "schedule": f"{minute} {hour} * * *",
            "eventbridgeExpression": f"cron({minute} {hour} * * ? *)",
            "label": f"每天 {hour:02d}:{minute:02d}",
        }
    raise ValueError(
        "仅支持每 10/15/20/30 分钟、每 1/2/3/6/12 小时或每天固定时间"
    )


def eventbridge_schedule_states(slugs: list[str]) -> dict[str, str]:
    if not USE_AURORA_DATA_API:
        return {}
    scheduler = boto3.client("scheduler", region_name=AWS_REGION)
    states: dict[str, str] = {}
    for slug in slugs:
        name = f"geo-{slug}"
        try:
            response = scheduler.get_schedule(
                Name=name,
                GroupName=SCHEDULER_GROUP,
            )
            states[name] = str(response["State"])
        except scheduler.exceptions.ResourceNotFoundException:
            states[name] = "MISSING"
    return states


def sync_eventbridge_schedule(
    slug: str,
    *,
    status: str | None = None,
    schedule_expression: str | None = None,
) -> dict[str, str] | None:
    if not USE_AURORA_DATA_API:
        return None
    scheduler = boto3.client("scheduler", region_name=AWS_REGION)
    name = f"geo-{slug}"
    current = scheduler.get_schedule(Name=name, GroupName=SCHEDULER_GROUP)
    request = {
        "Name": name,
        "GroupName": SCHEDULER_GROUP,
        "ScheduleExpression": schedule_expression or current["ScheduleExpression"],
        "FlexibleTimeWindow": current["FlexibleTimeWindow"],
        "Target": current["Target"],
        "State": (
            "DISABLED"
            if status == "paused"
            else "ENABLED"
            if status is not None
            else current["State"]
        ),
    }
    for key in (
        "Description",
        "StartDate",
        "EndDate",
        "ScheduleExpressionTimezone",
        "KmsKeyArn",
        "ActionAfterCompletion",
    ):
        if key in current:
            request[key] = current[key]
    scheduler.update_schedule(**request)
    return {
        "state": request["State"],
        "scheduleExpression": request["ScheduleExpression"],
        "timezone": str(request.get("ScheduleExpressionTimezone") or "UTC"),
    }


def invoke_crawler_bridge(
    slug: str,
    *,
    asynchronous: bool = False,
    allow_payment: bool = False,
    force_analysis: bool = False,
) -> dict:
    client = boto3.client("lambda", region_name=AWS_REGION)
    response = client.invoke(
        FunctionName=SCHEDULER_BRIDGE_FUNCTION,
        InvocationType="Event" if asynchronous else "RequestResponse",
        Payload=json.dumps(
            {
                "crawlerSlug": slug,
                "scheduledTime": "admin-manual",
                "allowPayment": allow_payment,
                "forceAnalysis": force_analysis,
                "overridePaused": True,
            }
        ).encode("utf-8"),
    )
    if asynchronous:
        return {"submitted": response["StatusCode"] == 202}
    body = json.loads(response["Payload"].read().decode("utf-8"))
    if response.get("FunctionError"):
        raise RuntimeError(body.get("errorMessage", "Lambda bridge failed"))
    return body


def submit_indexing(
    *,
    slugs: list[str],
    categories: list[str],
    reason: str,
) -> bool:
    clean_slugs = sorted(
        {
            slug
            for slug in slugs
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,239}", slug)
        }
    )
    clean_categories = sorted(
        {
            category
            for category in categories
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", category)
        }
    )
    if not clean_slugs and not clean_categories:
        return False
    try:
        response = boto3.client("lambda", region_name=AWS_REGION).invoke(
            FunctionName=INDEXING_NOTIFIER_FUNCTION,
            InvocationType="Event",
            Payload=json.dumps(
                {
                    "slugs": clean_slugs,
                    "categories": clean_categories,
                    "reason": reason[:80],
                }
            ).encode("utf-8"),
        )
        return response.get("StatusCode") == 202
    except Exception as error:
        print(f"[indexing] asynchronous submission failed: {error}")
        return False


# Collection/search responses do not need article bodies. Avoid transferring
# them through Aurora for every card; long summaries still use chunked reads.
PUBLIC_ARTICLE_COLUMNS = """
    a.id, a.category_id, a.slug, a.title, a.dek, a.summary, a.author, a.author_role,
    a.read_minutes, a.published_at, a.updated_at, a.status, a.featured,
    a.hero_style, a.authority_score, a.citation_count, a.access_model,
    a.agent_price, a.keywords
"""


def public_article(row: dict, *, detailed: bool = False) -> dict:
    row = i18n.article_row(row, detailed=detailed)
    result = {
        "id": row["id"],
        "slug": row["slug"],
        "title": row["title"],
        "dek": row["dek"],
        "seoTitle": search_title(f"{row['title']} · Aperture Intelligence"),
        "seoDescription": search_description(row["dek"]),
        "summary": row["summary"],
        "author": row["author"],
        "authorRole": row["author_role"],
        "readMinutes": row["read_minutes"],
        "publishedAt": row["published_at"],
        "updatedAt": row["updated_at"],
        "featured": bool(row["featured"]),
        "heroStyle": row["hero_style"],
        "authorityScore": row["authority_score"],
        "citationCount": row["citation_count"],
        "accessModel": row["access_model"],
        "agentPrice": row["agent_price"],
        "keywords": parse_json(row["keywords"], []),
        "category": {
            "slug": row["category_slug"],
            "name": row["category_name"],
            "eyebrow": row["category_eyebrow"],
            "accent": row["category_accent"],
        },
    }
    if detailed:
        result["sections"] = parse_json(row["body_json"], [])
        result["sources"] = row.get("sources", [])
    return result


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "ApertureGEO-API/2.0"

    def end_headers(self) -> None:
        origin = self.headers.get("Origin", "*")
        allowed = origin if origin.startswith(("http://127.0.0.1:", "http://localhost:")) else "*"
        self.send_header("Access-Control-Allow-Origin", allowed)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Admin-Key, X-Agent-Name, PAYMENT-SIGNATURE, X-PAYMENT",
        )
        self.send_header(
            "Access-Control-Expose-Headers",
            "PAYMENT-REQUIRED, PAYMENT-RESPONSE",
        )
        if allowed != "*":
            self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Vary", "Origin, User-Agent")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        path = i18n.begin_request(path, query)

        if path == "/":
            self._home_page()
            return
        article_page_match = re.fullmatch(r"/article/([^/]+)", path)
        if article_page_match:
            self._article_page(article_page_match.group(1))
            return
        category_page_match = re.fullmatch(r"/category/([^/]+)", path)
        if category_page_match:
            self._category_page(category_page_match.group(1))
            return
        if path == "/methodology":
            self._methodology_page()
            return
        if path == "/knowledge":
            self._knowledge_page(query)
            return
        if path in {"/api/v1/knowledge", "/api/admin/knowledge"}:
            if path.startswith("/api/admin/") and not self._require_admin():
                return
            self._json(self._knowledge_data(query))
            return
        if path == "/about":
            self._about_page()
            return
        if path == "/authors/research-desk":
            self._author_page()
            return
        if path == "/editorial-policy":
            self._editorial_policy_page()
            return
        if path == "/corrections":
            self._corrections_page()
            return
        if path == "/robots.txt":
            self._robots()
            return
        if path == "/sitemap.xml":
            self._sitemap(articles_only=False)
            return
        if path == "/sitemap-articles.xml":
            self._sitemap(articles_only=True)
            return
        if path == "/feed.xml":
            self._feed()
            return
        if path == "/llms.txt":
            self._llms()
            return
        if path == "/indexnow-key.txt":
            self._text(
                INDEXNOW_KEY,
                content_type="text/plain; charset=utf-8",
                extra_headers={"Cache-Control": "public, max-age=86400"},
            )
            return
        if path == "/api/ping":
            self._json(
                {
                    "status": "ok",
                    "service": "aperture-geo-api",
                    "timestamp": utc_now(),
                }
            )
            return
        if path == "/api/health":
            self._health()
            return
        if path == "/api/v1/site":
            self._site_info()
            return
        if path == "/api/v1/categories":
            self._categories()
            return
        if path == "/api/v1/articles":
            self._articles(query)
            return
        if path.startswith("/api/v1/articles/"):
            self._article(path.split("/")[-1])
            return
        if path == "/api/v1/search":
            self._search(query)
            return
        paid_article_match = re.fullmatch(r"/agent/v1/articles/([^/]+)/paid", path)
        if paid_article_match:
            self._agent_article(paid_article_match.group(1), paid=True)
            return
        if path.startswith("/agent/v1/articles/"):
            self._agent_article(path.split("/")[-1], paid=False)
            return
        if path == "/api/admin/auth/me":
            self._auth_me()
            return
        if path == "/api/admin/metrics":
            if not self._require_admin():
                return
            self._admin_metrics(query)
            return
        if path == "/api/admin/articles":
            if not self._require_admin():
                return
            self._admin_articles()
            return
        admin_article_match = re.fullmatch(r"/api/admin/articles/(\d+)", path)
        if admin_article_match:
            if not self._require_admin():
                return
            self._admin_article_detail(int(admin_article_match.group(1)))
            return
        if path == "/api/admin/crawlers":
            if not self._require_admin():
                return
            self._admin_crawlers()
            return
        if path == "/api/admin/data-sources":
            if not self._require_admin():
                return
            self._admin_data_sources()
            return
        if path == "/api/admin/data-sources/test-batch":
            if not self._require_admin():
                return
            self._json(source_test_batch_snapshot())
            return
        if path == "/api/admin/jobs":
            if not self._require_admin():
                return
            self._admin_jobs()
            return
        if path == "/api/admin/research":
            if not self._require_admin():
                return
            self._admin_research()
            return
        research_match = re.fullmatch(r"/api/admin/research/(\d+)", path)
        if research_match:
            if not self._require_admin():
                return
            self._admin_research_detail(int(research_match.group(1)))
            return
        if path == "/api/admin/events":
            if not self._require_admin():
                return
            self._admin_events()
            return
        if path == "/api/admin/settings":
            if not self._require_admin():
                return
            self._admin_settings()
            return
        self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def _health(self) -> None:
        try:
            with connection() as conn:
                database = conn.execute(
                    """
                    SELECT current_database() AS name,
                           current_setting('server_version') AS version
                    """
                ).fetchone()
                article_count = conn.execute(
                    "SELECT COUNT(*) AS count FROM articles"
                ).fetchone()["count"]
            self._json(
                {
                    "status": "healthy",
                    "service": "aperture-geo-api",
                    "database": "aurora-postgresql" if USE_AURORA_DATA_API else "postgresql",
                    "databaseMode": "data-api" if USE_AURORA_DATA_API else "direct",
                    "databaseName": database["name"],
                    "databaseVersion": database["version"],
                    "articleCount": article_count,
                    "timestamp": utc_now(),
                }
            )
        except Exception as error:
            self._json(
                {
                    "status": "unhealthy",
                    "service": "aperture-geo-api",
                    "database": "aurora-postgresql" if USE_AURORA_DATA_API else "postgresql",
                    "databaseMode": "data-api" if USE_AURORA_DATA_API else "direct",
                    "error": str(error),
                    "timestamp": utc_now(),
                },
                HTTPStatus.SERVICE_UNAVAILABLE,
            )

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = i18n.begin_request(parsed.path.rstrip("/"), parse_qs(parsed.query))
        payload = self._read_json()
        if path == "/api/v1/track":
            self._track(payload)
            return
        if path == "/api/admin/auth/login":
            self._login(payload)
            return
        if path == "/api/admin/auth/logout":
            self._logout()
            return
        if path == "/api/admin/articles":
            if not self._require_admin():
                return
            self._create_article(payload)
            return
        if path == "/api/admin/data-sources":
            if not self._require_admin():
                return
            self._create_data_source(payload)
            return
        if path == "/api/admin/data-sources/test-all":
            if not self._require_admin():
                return
            self._test_all_data_sources(payload)
            return
        source_test_match = re.fullmatch(
            r"/api/admin/data-sources/(\d+)/test", path
        )
        if source_test_match:
            if not self._require_admin():
                return
            self._test_data_source(int(source_test_match.group(1)))
            return
        crawler_match = re.fullmatch(r"/api/admin/crawlers/(\d+)/run", path)
        if crawler_match:
            if not self._require_admin():
                return
            self._run_crawler(int(crawler_match.group(1)), payload)
            return
        if path == "/api/admin/crawlers/run-all":
            if not self._require_admin():
                return
            self._run_all_crawlers()
            return
        self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def _session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        try:
            cookie = SimpleCookie()
            cookie.load(raw_cookie)
            morsel = cookie.get(ADMIN_COOKIE_NAME)
            return morsel.value if morsel else None
        except Exception:
            return None

    def _current_admin(self) -> dict | None:
        token = self._session_token()
        if not token:
            return None
        token_digest = session_token_hash(token)
        timestamp = utc_now()
        with connection() as conn:
            user = conn.execute(
                """
                SELECT u.id, u.username, u.display_name, u.role, s.id session_id,
                       s.expires_at
                FROM admin_sessions s
                JOIN admin_users u ON u.id = s.user_id
                WHERE s.token_hash = %s AND s.expires_at > %s
                  AND u.status = 'active'
                """,
                (token_digest, timestamp),
            ).fetchone()
            if not user:
                return None
            conn.execute(
                "UPDATE admin_sessions SET last_seen_at = %s WHERE id = %s",
                (timestamp, user["session_id"]),
            )
        return dict(user)

    def _auth_me(self) -> None:
        user = self._current_admin()
        if not user:
            self._json({"error": "Authentication required"}, HTTPStatus.UNAUTHORIZED)
            return
        self._json(
            {
                "authenticated": True,
                "user": {
                    "id": user["id"],
                    "username": user["username"],
                    "displayName": user["display_name"],
                    "role": user["role"],
                    "sessionExpiresAt": user["expires_at"],
                },
            }
        )

    def _login(self, payload: dict) -> None:
        username = str(payload.get("username", "")).strip().lower()
        password = str(payload.get("password", ""))
        if not username or not password or len(username) > 120 or len(password) > 1024:
            self._json(
                {"error": "请输入用户名和密码"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        timestamp = now_dt.isoformat()
        with connection() as conn:
            user = conn.execute(
                """
                SELECT id, username, display_name, role, password_hash,
                       password_salt, password_iterations, status,
                       failed_attempts, locked_until
                FROM admin_users WHERE username = %s
                """,
                (username,),
            ).fetchone()

            if not user:
                hash_password(password, salt=b"aperture-login!")
                self._json(
                    {"error": "用户名或密码错误"},
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            locked_until = user["locked_until"]
            if locked_until:
                try:
                    if datetime.fromisoformat(locked_until) > now_dt:
                        self._json(
                            {"error": "登录失败次数过多，请稍后再试"},
                            HTTPStatus.UNAUTHORIZED,
                        )
                        return
                except ValueError:
                    pass

            valid = (
                user["status"] == "active"
                and verify_password(
                    password,
                    user["password_hash"],
                    user["password_salt"],
                    int(user["password_iterations"]),
                )
            )
            if not valid:
                failed_attempts = int(user["failed_attempts"] or 0) + 1
                next_locked_until = None
                if failed_attempts >= ADMIN_MAX_FAILED_ATTEMPTS:
                    next_locked_until = (
                        now_dt + timedelta(minutes=ADMIN_LOCK_MINUTES)
                    ).isoformat()
                conn.execute(
                    """
                    UPDATE admin_users
                    SET failed_attempts = %s, locked_until = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        failed_attempts,
                        next_locked_until,
                        timestamp,
                        user["id"],
                    ),
                )
                self._json(
                    {"error": "用户名或密码错误"},
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            token = generate_session_token()
            expires_at = (
                now_dt + timedelta(hours=ADMIN_SESSION_HOURS)
            ).isoformat()
            conn.execute(
                "DELETE FROM admin_sessions WHERE expires_at <= %s",
                (timestamp,),
            )
            conn.execute(
                """
                INSERT INTO admin_sessions(
                    user_id, token_hash, created_at, expires_at, last_seen_at,
                    user_agent, ip_address
                ) VALUES(%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user["id"],
                    session_token_hash(token),
                    timestamp,
                    expires_at,
                    timestamp,
                    self.headers.get("User-Agent", "")[:500],
                    self.client_address[0][:100],
                ),
            )
            conn.execute(
                """
                UPDATE admin_users
                SET failed_attempts = 0, locked_until = NULL, last_login = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (timestamp, timestamp, user["id"]),
            )

        cookie = (
            f"{ADMIN_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={ADMIN_SESSION_HOURS * 3600}"
        )
        if ADMIN_COOKIE_SECURE:
            cookie += "; Secure"
        self._json(
            {
                "authenticated": True,
                "user": {
                    "id": user["id"],
                    "username": user["username"],
                    "displayName": user["display_name"],
                    "role": user["role"],
                    "sessionExpiresAt": expires_at,
                },
            },
            extra_headers={"Set-Cookie": cookie},
        )

    def _logout(self) -> None:
        token = self._session_token()
        if token:
            with connection() as conn:
                conn.execute(
                    "DELETE FROM admin_sessions WHERE token_hash = %s",
                    (session_token_hash(token),),
                )
        cookie = (
            f"{ADMIN_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; "
            "Max-Age=0"
        )
        if ADMIN_COOKIE_SECURE:
            cookie += "; Secure"
        self._json(
            {"ok": True},
            extra_headers={"Set-Cookie": cookie},
        )

    def do_PATCH(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = i18n.begin_request(parsed.path.rstrip("/"), parse_qs(parsed.query))
        payload = self._read_json()
        if not self._require_admin():
            return
        if path == "/api/admin/articles/batch":
            self._batch_articles(payload)
            return
        article_match = re.fullmatch(r"/api/admin/articles/(\d+)", path)
        if article_match:
            self._update_article(int(article_match.group(1)), payload)
            return
        crawler_match = re.fullmatch(r"/api/admin/crawlers/(\d+)", path)
        if crawler_match:
            self._update_crawler(int(crawler_match.group(1)), payload)
            return
        source_match = re.fullmatch(r"/api/admin/data-sources/(\d+)", path)
        if source_match:
            self._update_data_source(int(source_match.group(1)), payload)
            return
        setting_match = re.fullmatch(r"/api/admin/settings/([a-z0-9_]+)", path)
        if setting_match:
            self._update_setting(setting_match.group(1), payload)
            return
        self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = i18n.begin_request(parsed.path.rstrip("/"), parse_qs(parsed.query))
        if not self._require_admin():
            return
        source_match = re.fullmatch(r"/api/admin/data-sources/(\d+)", path)
        if source_match:
            self._delete_data_source(int(source_match.group(1)))
            return
        self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def _site_info(self) -> None:
        with connection() as conn:
            article_count = conn.execute(
                "SELECT COUNT(*) AS count FROM articles WHERE status = 'published'"
            ).fetchone()["count"]
            source_count = conn.execute(
                "SELECT COUNT(*) AS count FROM sources"
            ).fetchone()["count"]
            latest = conn.execute(
                """
                SELECT MAX(updated_at) AS latest
                FROM articles WHERE status = 'published'
                """
            ).fetchone()["latest"]
        self._json(
            {
                "name": "Aperture Intelligence",
                "description": "面向 AI 时代的技术与商业研究",
                "articleCount": article_count,
                "sourceCount": source_count,
                "lastUpdated": latest,
                "machineAccess": "/agent/v1/articles/{slug}",
            }
        )

    def _load_public_article(self, slug: str) -> dict | None:
        with connection() as conn:
            row = conn.execute(
                """
                SELECT a.*, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.slug = %s AND a.status = 'published'
                """,
                (unquote(slug),),
            ).fetchone()
            if not row:
                return None
            sources = [
                dict(source)
                for source in conn.execute(
                    """
                    SELECT publisher, title, url, published_at publishedAt,
                           source_type sourceType
                    FROM sources WHERE article_id = %s ORDER BY id
                    """,
                    (row["id"],),
                ).fetchall()
            ]
            connections = knowledge.reading_connections(conn, row["id"])
            connection_by_id = {item["article_id"]: item for item in connections}
            related_filter = (
                "a.id IN (" + ",".join("%s" for _ in connections) + ")"
                if connections else "a.id != %s"
            )
            related = conn.execute(
                """
                SELECT a.*, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.status = 'published' AND """ + related_filter + """
                ORDER BY CASE WHEN a.category_id = %s THEN 0 ELSE 1 END,
                         a.published_at DESC,a.id DESC LIMIT 3
                """,
                (*connection_by_id, row["category_id"]) if connections
                else (row["id"], row["category_id"]),
            ).fetchall()
            if connections:
                order = {item["article_id"]: index for index, item in enumerate(connections)}
                related.sort(key=lambda item: order[item["id"]])
            guide = knowledge.article_document(conn, row["id"])
            revisions = conn.execute("""SELECT created_at,change_summary_json FROM article_revisions
                WHERE article_id=%s ORDER BY id DESC LIMIT 5""", (row["id"],)).fetchall()
        article_row = dict(row)
        article_row["sources"] = sources
        result = public_article(article_row, detailed=True)
        result["related"] = [
            {**public_article(dict(item)), "readingContext": connection_by_id.get(item["id"])}
            for item in related
        ]
        result["knowledge"] = guide
        result["revisionHistory"] = [{"date":r["created_at"],
                                      "summary":json.loads(r["change_summary_json"])}
                                     for r in revisions]
        return result

    def _navigation_html(self) -> str:
        with connection() as conn:
            rows = conn.execute(
                "SELECT slug, name FROM categories ORDER BY sort_order"
            ).fetchall()
        return ('<a href="/knowledge" data-link>' +
                ("知识地图" if i18n.language() == "zh" else "Knowledge map") + '</a>') + "".join(
            '<a href="/category/{slug}" data-link>{name}</a>'.format(
                slug=quote(str(row["slug"]), safe=""),
                name=html.escape(str(row["name"])),
            )
            for row in rows
        )

    def _knowledge_data(self, query):
        try:
            offset = int(query.get("offset", ["0"])[0])
        except (ValueError, TypeError):
            offset = 0
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return knowledge.overview(conn, locale=i18n.language(),
                                      node=query.get("node", [""])[0],
                                      query=query.get("q", [""])[0], offset=offset)

    def _reader_guide(self, guide, related=()):
        if not guide:
            return ""
        lang = i18n.language()
        labels = {"question": ("The question", "研究问题"), "audience": ("Who this helps", "适合谁读"),
                  "decision": ("The decision it informs", "帮助作出什么判断"),
                  "contribution": ("What you will learn", "能获得什么"),
                  "limitation": ("Limits of the evidence", "证据边界")}
        def fields(keys):
            return "".join(f'<dt>{labels[key][lang == "zh"]}</dt><dd>{html.escape(guide[key][lang])}</dd>'
                           for key in keys)
        parts = fields(("question", "contribution"))
        detail = fields(("audience", "decision", "limitation"))
        links = "".join(f'<a class="knowledge-chip" data-link href="{i18n.path_for("/knowledge")}?node={quote(n["id"])}">'
                        f'{html.escape(n["name"][lang])}</a>' for n in guide["nodes"])
        questions = "".join(
            f'<li><a data-link href="{i18n.path_for("/article/" + quote(item["slug"], safe=""))}">'
            f'{html.escape(item["readingContext"]["question"][lang])}</a></li>'
            for item in related if item.get("readingContext")
        )
        preview = (f'<div class="reading-preview"><h3>{"关联问题" if lang == "zh" else "Related questions"}</h3>'
                   f'<ul>{questions}</ul></div>') if questions else ""
        chips = f'<div class="knowledge-chips">{links}</div>' if links else ""
        return (f'<aside class="reader-guide"><h2>{"这篇文章的价值" if lang == "zh" else "Why this matters"}</h2>'
                f'<dl>{parts}</dl><details><summary>{"读者、决策与证据边界" if lang == "zh" else "Audience, decisions and evidence limits"}</summary>'
                f'<dl>{detail}</dl></details>{preview}{chips}</aside>')

    def _related_reading(self, articles):
        if not articles:
            return ""
        lang = i18n.language()
        zh = lang == "zh"
        cards = []
        for item in articles:
            context = item.get("readingContext")
            if context:
                topics = " · ".join(n["name"][lang] for n in context["topics"][:3])
                body = (
                    f'<p class="reading-context"><strong>{"共同讨论" if zh else "Shared context"}:</strong> {html.escape(topics)}</p>'
                    f'<p class="reading-question">{html.escape(context["question"][lang])}</p>'
                    f'<p class="reading-value"><strong>{"接着读能了解" if zh else "What you can learn"}:</strong> '
                    f'{html.escape(context["contribution"][lang])}</p>'
                )
            else:
                body = f'<p>{html.escape(str(item["dek"]))}</p>'
            path = i18n.path_for("/article/" + quote(str(item["slug"]), safe=""))
            cards.append(
                f'<a class="story-card" href="{path}" data-link><div class="story-body">'
                f'<span class="story-category">{html.escape(str(item["category"]["name"]))}</span>'
                f'<h3>{html.escape(str(item["title"]))}</h3>{body}</div></a>'
            )
        connected = any(item.get("readingContext") for item in articles)
        title = ("延伸理解" if zh else "Build a fuller picture") if connected else ("继续阅读" if zh else "More research")
        return (
            '<section class="related-band" id="connected-reading"><div class="related-inner">'
            f'<div class="section-heading"><div><p class="section-eyebrow">CONTINUE READING</p><h2>{title}</h2>'
            f'</div></div><div class="related-grid">{"".join(cards)}</div></div></section>'
        )

    def _knowledge_page(self, query):
        import math
        data = self._knowledge_data(query)
        zh = i18n.language() == "zh"
        label = lambda en, cn: cn if zh else en
        esc = html.escape
        root = "/zh/knowledge" if zh else "/knowledge"
        node = data["selected"]
        chips = "".join(
            f'<a class="knowledge-chip{" selected" if node and n["id"] == node["id"] else ""}" '
            f'href="{root}?node={quote(n["id"])}" data-link>{esc(n["name"])} <small>{n["articles"]}</small></a>'
            for n in data["nodes"])
        relation_names = {"uses":"使用", "enables":"支持", "constrains":"约束", "changes":"改变",
                          "measures":"衡量", "depends_on":"依赖", "competes_with":"竞争", "compares":"比较", "discusses":"讨论"}
        stance_names = {"reported":label("Reported evidence","来源事实"),
                        "analysis":label("Article analysis","文章分析"),
                        "hypothesis":label("Conditional hypothesis","条件性假设")}
        evidence = []
        neighbours = {}
        for edge in data["edges"]:
            for endpoint in ("source", "target"):
                n = edge[endpoint]
                if n["id"] != node["id"]:
                    neighbours[n["id"]] = n
            relation = relation_names[edge["relation"]] if zh else edge["relation"].replace("_"," ")
            links = ' '.join(f'<a href="{esc(self._safe_source_url(s["url"]), quote=True)}" rel="noreferrer">[S{s["number"]}] {esc(s["publisher"])}</a>'
                             for s in edge["citations"])
            if edge["citationRole"] == "background":
                links = label("Background sources for the article's reasoning: ", "文章推理使用的背景来源：") + links
            evidence.append(f'<article class="knowledge-edge"><p class="section-eyebrow">{stance_names[edge["stance"]]}</p>'
                f'<h3><a data-link href="{root}?node={quote(edge["source"]["id"])}">{esc(edge["source"]["name"])}</a>'
                f' → {esc(relation)} → <a data-link href="{root}?node={quote(edge["target"]["id"])}">{esc(edge["target"]["name"])}</a></h3>'
                f'<p>{esc(edge["explanation"])}</p><details><summary>{label("Read the evidence","查看关系证据")}</summary>'
                f'<blockquote>{esc(edge["quote"])}</blockquote><p>{links}</p>'
                f'<a href="{esc(edge["articleUrl"], quote=True)}" data-link>{label("Read the full research","阅读完整研究")}</a></details></article>')
        diagram = ""
        if node:
            neighbours = list(neighbours.values())[:12]
            coords = {node["id"]:(400,220)}
            for index, n in enumerate(neighbours):
                angle = 2*math.pi*index/max(1,len(neighbours))
                coords[n["id"]] = (400+280*math.cos(angle),220+165*math.sin(angle))
            lines = []
            seen = set()
            for edge in data["edges"]:
                a,b = edge["source"]["id"],edge["target"]["id"]
                if a not in coords or b not in coords or (a,b) in seen:
                    continue
                seen.add((a,b))
                x,y = coords[a]; u,v = coords[b]
                distance = math.hypot(u-x,v-y)
                lines.append(f'<line x1="{x+(u-x)*32/distance:.1f}" y1="{y+(v-y)*32/distance:.1f}" '
                             f'x2="{u-(u-x)*32/distance:.1f}" y2="{v-(v-y)*32/distance:.1f}" marker-end="url(#arrow)"/>')
            circles = []
            for n in [node, *neighbours]:
                x,y = coords[n["id"]]
                circles.append(f'<a href="{root}?node={quote(n["id"])}" data-link><title>{esc(n["name"])}</title>'
                               f'<circle cx="{x:.1f}" cy="{y:.1f}" r="27"/>'
                               f'<text x="{x:.1f}" y="{y+45:.1f}" text-anchor="middle">{esc(n["name"][:28])}</text></a>')
            diagram = f'<svg class="knowledge-diagram" viewBox="0 0 800 440" role="img" aria-label="{esc(node["name"],quote=True)}">'
            diagram += '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="#81958a"/></marker></defs>'
            diagram += "".join(lines+circles)+"</svg>"
        cards = "".join(f'<article class="knowledge-card"><p class="section-eyebrow">{esc(a["category"])}</p>'
                       f'<h3><a href="{esc(a["url"],quote=True)}" data-link>{esc(a["title"])}</a></h3>'
                       f'<p><strong>{esc(a["question"])}</strong></p><p>{esc(a["contribution"])}</p></article>'
                       for a in data["articles"])
        more = f'<a data-link href="{root}?node={quote(node["id"] if node else "")}&amp;offset={data["offset"]+12}">{label("More research →","更多研究 →")}</a>' if data["hasMore"] else ""
        title = label("Knowledge map","知识地图")
        description = label("Explore research through connected companies, technologies and questions. Every relationship links to its evidence.",
                            "从公司、技术和研究问题探索关联内容，每条关系都能追溯到原文和证据。")
        totals = data["totals"]
        main = f'<section class="knowledge-page"><header><p class="section-eyebrow">CONNECTED RESEARCH</p><h1>{title}</h1><p>{description}</p>'
        main += f'<p>{totals["mapped"]} / {totals["published"]} {label("articles with reviewed reader guides","篇文章已有审核导读")} · {totals["relationships"]} {label("reviewed relationships","条已审核关系")}</p></header>'
        main += f'<form action="{root}" method="get" class="knowledge-search"><label for="knowledgeSearch">{label("Find a company, technology or question","查找公司、技术或问题")}</label>'
        main += f'<div><input id="knowledgeSearch" name="q" maxlength="120" value="{esc(query.get("q",[""])[0],quote=True)}"><button type="submit">{label("Search","搜索")}</button><a href="{root}" data-link>{label("Reset","重置")}</a></div></form>'
        main += f'<nav class="knowledge-chips" aria-label="{title}">{chips or label("No matching topics.","没有匹配主题。")}</nav>'
        if node:
            main += f'<h2>{esc(node["name"])}</h2>{diagram}<p>{label("Select a connected node to continue exploring. Open the evidence below to distinguish reporting, analysis and hypotheses.","点击关联节点继续探索；展开下方证据，区分来源事实、文章分析和条件性假设。")}</p><div class="knowledge-edges">{"".join(evidence)}</div>'
        elif query.get("node"):
            main += f'<p role="status">{label("This topic has no current reviewed relationships.","此主题暂无有效的已审核关系。")}</p>'
        main += f'<h2>{label("Connected research" if node else "Explore the research","关联研究" if node else "探索研究")}</h2><div class="knowledge-grid">{cards}</div>{more}</section>'
        self._html(self._page_shell(title=title+" | Aperture Intelligence", description=description,
                                   canonical_path="/knowledge", main_html=main,
                                   schemas=[{"@context":"https://schema.org","@type":"CollectionPage",
                                             "name":title,"description":description,
                                             "url":PUBLIC_BASE_URL+root,
                                             "mainEntity":{"@type":"ItemList","itemListElement":[
                                                 {"@type":"ListItem","position":index,"url":PUBLIC_BASE_URL+a["url"],
                                                  "name":a["title"]} for index,a in enumerate(data["articles"],1)]}}],
                                   alternate_json_path="/api/v1/knowledge"),
                   extra_headers={"Cache-Control":"no-store"})

    def _page_shell(
        self,
        *,
        title: str,
        description: str,
        canonical_path: str,
        main_html: str,
        schemas: list[dict] | None = None,
        alternate_json_path: str | None = None,
        robots: str = "index, follow, max-snippet:-1, max-image-preview:large",
        open_graph_type: str = "website",
    ) -> str:
        escaped_title = html.escape(search_title(i18n.text(title)))
        escaped_description = html.escape(search_description(i18n.text(description)), quote=True)
        canonical = f"{PUBLIC_BASE_URL}{i18n.path_for(canonical_path)}"
        language_links = "".join(f'<link rel="alternate" hreflang="{lang}" href="{PUBLIC_BASE_URL}{i18n.path_for(canonical_path, locale)}" />' for lang, locale in (("en", "en"), ("zh-CN", "zh"), ("x-default", "en")))
        other_locale = "zh" if i18n.language() == "en" else "en"
        switch_path = i18n.path_for(canonical_path, other_locale)
        schema_tags = "".join(
            '<script type="application/ld+json" data-page-schema>{}</script>'.format(
                json.dumps(i18n.schema(schema, PUBLIC_BASE_URL), ensure_ascii=False, separators=(",", ":"))
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
            )
            for schema in (schemas or [])
        )
        alternate = (
            '<link rel="alternate" type="application/ld+json" href="{}" />'.format(
                html.escape(
                    f"{PUBLIC_BASE_URL}{alternate_json_path}?lang={i18n.language()}", quote=True
                )
            )
            if alternate_json_path
            else ""
        )
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{escaped_title}</title>
  <meta name="description" content="{escaped_description}" />
  <meta name="robots" content="{html.escape(robots, quote=True)}" />
  <link rel="canonical" href="{html.escape(canonical, quote=True)}" />
  {alternate}
  {language_links}
  <meta property="og:type" content="{html.escape(open_graph_type, quote=True)}" />
  <meta property="og:site_name" content="Aperture Intelligence" />
  <meta property="og:locale" content="{'zh_CN' if i18n.language() == 'zh' else 'en_US'}" />
  <meta property="og:title" content="{escaped_title}" />
  <meta property="og:description" content="{escaped_description}" />
  <meta property="og:url" content="{html.escape(canonical, quote=True)}" />
  <link rel="stylesheet" href="/styles.css" />
  {schema_tags}
</head>
<body data-ssr="true">
  <svg class="icon-sprite" aria-hidden="true">
    <symbol id="icon-arrow" viewBox="0 0 24 24"><path d="M5 12h14M14 7l5 5-5 5"></path></symbol>
    <symbol id="icon-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"></circle><path d="M16 16l5 5"></path></symbol>
    <symbol id="icon-menu" viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"></path></symbol>
    <symbol id="icon-close" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"></path></symbol>
    <symbol id="icon-agent" viewBox="0 0 24 24"><rect x="4" y="7" width="16" height="12" rx="4"></rect><path d="M12 3v4M8 12h.01M16 12h.01M9 16h6"></path></symbol>
  </svg>
  <div class="site-shell">
    <header class="site-header"><div class="header-inner">
      <a class="brand" href="/" data-link aria-label="Aperture Intelligence 首页">
        <span class="brand-mark"><i></i><i></i><i></i></span>
        <span class="brand-type"><b>APERTURE</b><small>INTELLIGENCE</small></span>
      </a>
      <nav class="primary-nav" id="primaryNav" aria-label="研究分类">{self._navigation_html()}</nav>
      <div class="header-actions">
        <a class="language-switch" data-language-switch href="{switch_path}" hreflang="{other_locale}" lang="{other_locale}">{'中文' if other_locale == 'zh' else 'English'}</a>
        <span class="freshness"><i></i> 持续更新</span>
        <button class="search-button" id="searchButton" aria-label="搜索研究内容"><svg><use href="#icon-search"></use></svg></button>
        <button class="menu-button" id="menuButton" aria-label="打开导航"><svg><use href="#icon-menu"></use></svg></button>
      </div>
    </div></header>
    <main id="app" tabindex="-1">{main_html}</main>
    <footer class="site-footer">
      <div class="footer-primary">
        <div class="footer-brand"><a class="brand light" href="/" data-link><span class="brand-type"><b>APERTURE</b><small>INTELLIGENCE</small></span></a><p>把复杂技术变化转化为可验证、可行动的专业判断。</p></div>
        <div class="footer-links">
          <div><strong>研究领域</strong><a href="/category/ai" data-link>AI 行业动向</a><a href="/category/agent" data-link>Agent 技术</a><a href="/category/cloud" data-link>云计算</a></div>
          <div><strong>行业观察</strong><a href="/category/commerce" data-link>电商与媒体</a><a href="/category/finance" data-link>金融市场</a><a href="/methodology" data-link>研究方法</a></div>
          <div><strong>关于我们</strong><a href="/about">机构介绍</a><a href="/authors/research-desk">研究编辑部</a><a href="/editorial-policy">编辑政策</a><a href="/corrections">纠错政策</a></div>
          <div><strong>机器访问</strong><a href="/llms.txt">llms.txt</a><a href="/feed.xml">RSS Feed</a><a href="/sitemap.xml">Sitemap</a></div>
        </div>
      </div>
      <div class="footer-bottom"><span>© 2026 Aperture Intelligence</span><span>研究内容不构成投资建议</span></div>
    </footer>
  </div>
  <div class="search-overlay" id="searchOverlay" aria-hidden="true"><div class="search-panel">
    <div class="search-top"><div class="search-input-wrap"><svg><use href="#icon-search"></use></svg><input id="searchInput" type="search" placeholder="搜索主题、公司、技术或研究观点…" autocomplete="off" /></div><button id="closeSearch" aria-label="关闭搜索"><svg><use href="#icon-close"></use></svg></button></div>
    <div class="search-prompt" id="searchPrompt"><span>热门主题</span><div><button data-search-term="Agent Runtime">Agent Runtime</button><button data-search-term="GEO">GEO</button><button data-search-term="云计算">云计算</button></div></div>
    <div class="search-results" id="searchResults"></div>
  </div></div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script src="/locales.js?v=20260925-coverage"></script>
  <script src="/i18n.js?v=20260925-2"></script>
  <script src="/growth.js?v=20260925-1"></script>
  <script src="/app.js?v=20260925-coverage"></script>
</body>
</html>"""

    @staticmethod
    def _safe_source_url(value: object) -> str:
        parsed = urlparse(str(value or ""))
        return str(value) if parsed.scheme in {"http", "https"} else "#"

    def _home_page(self) -> None:
        with connection() as conn:
            # Only summaries are needed here; large full bodies can exceed the
            # Data API response limit as the published catalogue grows.
            articles = conn.execute(
                """
                SELECT a.id, a.slug, a.title, a.dek, a.summary, a.author,
                       a.read_minutes, a.published_at, a.updated_at, a.hero_style,
                       c.name category_name, c.eyebrow category_eyebrow,
                       (SELECT COUNT(*) FROM sources s WHERE s.article_id = a.id) source_count
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.status = 'published'
                  AND (a.slug IN (%s, %s) OR a.id IN (
                    SELECT id FROM articles WHERE status='published'
                    ORDER BY published_at DESC,id DESC LIMIT 30
                  ))
                ORDER BY a.published_at DESC, a.id DESC
                """,
                CASE_STUDY_SLUGS,
            ).fetchall()
            categories = conn.execute(
                """
                SELECT c.*, COUNT(a.id) article_count
                FROM categories c LEFT JOIN articles a
                  ON a.category_id = c.id AND a.status = 'published'
                GROUP BY c.id ORDER BY c.sort_order
                """
            ).fetchall()
        main_html, schemas = render_home(
            [i18n.article_row(row) for row in articles], [dict(row) for row in categories], PUBLIC_BASE_URL
        )
        self._html(
            self._page_shell(
                title=HOME_TITLE, description=HOME_DESCRIPTION,
                canonical_path="/", main_html=main_html, schemas=schemas,
            ),
            extra_headers={"Cache-Control": "public, max-age=0, s-maxage=300, must-revalidate"},
        )

    def _article_page(self, slug: str) -> None:
        article = self._load_public_article(slug)
        if not article:
            if self._redirect_legacy_article(slug, "/article/"):
                return
            self._not_found_page()
            return
        escaped_slug = quote(str(article["slug"]), safe="")
        machine_path = f"/agent/v1/articles/{escaped_slug}"
        machine_url = f"{PUBLIC_BASE_URL}{machine_path}?lang={i18n.language()}"
        paid_machine_url = f"{PUBLIC_BASE_URL}{machine_path}/paid?lang={i18n.language()}"
        canonical_path = f"/article/{escaped_slug}"
        section_parts: list[str] = []
        for section in article["sections"]:
            heading = html.escape(str(section.get("heading") or "分析"))
            number = (
                f'<span class="section-number">{html.escape(str(section["number"]))}</span>'
                if section.get("number")
                else ""
            )
            paragraphs = "".join(
                f"<p>{html.escape(str(paragraph))}</p>"
                for paragraph in section.get("paragraphs", [])
            )
            stat = ""
            if isinstance(section.get("stat"), dict):
                stat = (
                    '<div class="article-stat"><strong>{}</strong><span>{}</span></div>'.format(
                        html.escape(str(section["stat"].get("value", ""))),
                        html.escape(str(section["stat"].get("label", ""))),
                    )
                )
            quote_html = (
                f'<blockquote class="article-quote">{html.escape(str(section["quote"]))}</blockquote>'
                if section.get("quote")
                else ""
            )
            table = ""
            if section.get("rows"):
                headers = "".join(
                    f"<th>{html.escape(str(cell))}</th>"
                    for cell in section.get("headers", [])
                )
                rows = "".join(
                    "<tr>"
                    + "".join(
                        f"<td>{html.escape(str(cell))}</td>" for cell in row
                    )
                    + "</tr>"
                    for row in section["rows"]
                )
                table = f'<div class="article-table-wrap"><table class="article-table"><thead><tr>{headers}</tr></thead><tbody>{rows}</tbody></table></div>'
            bullets = ""
            if section.get("bullets"):
                bullets = '<ul class="article-bullets">{}</ul>'.format(
                    "".join(
                        f"<li>{html.escape(str(item))}</li>"
                        for item in section["bullets"]
                    )
                )
            section_parts.append(
                f'<section class="article-section">{number}<h2>{heading}</h2>{paragraphs}{stat}{quote_html}{table}{bullets}'
                + (f'<pre class="article-code"><code>{html.escape(str(section["code"]))}</code></pre>' if section.get("code") else "")
                + '</section>'
            )
        source_items = "".join(
            '<li><a href="{url}" rel="noreferrer" target="_blank"><span>{publisher} · {kind}</span><strong>{title}</strong><small>{date}</small></a></li>'.format(
                url=html.escape(
                    self._safe_source_url(source.get("url")), quote=True
                ),
                publisher=html.escape(str(source.get("publisher") or "")),
                kind=html.escape(str(source.get("sourceType") or "")),
                title=html.escape(str(source.get("title") or "")),
                date=html.escape(str(source.get("publishedAt") or "")),
            )
            for source in article["sources"]
        )
        related = self._related_reading(article["related"])
        guide_html = self._reader_guide(article.get("knowledge"), article["related"])
        if article["revisionHistory"]:
            changes = "".join(f'<li><time>{html.escape(r["date"][:10])}</time> · '
                              f'{html.escape(r["summary"][i18n.language()])}</li>'
                              for r in article["revisionHistory"])
            guide_html += f'<details class="reader-guide"><summary>{"审核更新记录" if i18n.language()=="zh" else "Reviewed updates"}</summary><ul>{changes}</ul></details>'
        main_html = f"""
<article class="article-page">
  <header class="article-header"><div class="article-header-inner">
    <p class="article-eyebrow">{html.escape(str(article["category"]["eyebrow"]))}</p>
    <h1>{html.escape(str(article["title"]))}</h1>
    <p class="article-dek">{html.escape(str(article["dek"]))}</p>
    <div class="article-byline"><span><a href="/authors/research-desk"><b>{html.escape(str(article["author"]))}</b></a> · {html.escape(str(article["authorRole"]))}</span><i></i><time datetime="{html.escape(str(article["publishedAt"]), quote=True)}">{html.escape(str(article["publishedAt"]))}</time><i></i><span>{int(article["readMinutes"])} 分钟阅读</span></div>
  </div></header>
  <div class="article-layout">
    <div class="article-content">{guide_html}<p class="article-summary">{html.escape(str(article["summary"]))}</p>{''.join(section_parts)}
      <div class="reader-follow"><h2>继续关注工程实践</h2><p>用 RSS 阅读器订阅新文章，或把这篇文章分享给正在解决同类问题的人。</p><a href="/feed.xml" data-rss>订阅 RSS 更新</a><button type="button" data-share-article>复制文章链接</button></div>
    </div>
    <aside class="article-sidebar"><div class="sticky-sidebar">
      <div class="article-facts"><strong>RESEARCH PROFILE</strong><div class="fact-row"><span>内容权威度</span><b>{int(article["authorityScore"])} / 100</b></div><div class="fact-row"><span>证据来源</span><b>{len(article["sources"])} 个</b></div><div class="fact-row"><span>最后更新</span><b>{html.escape(str(article["updatedAt"]))}</b></div></div>
      <div class="machine-card"><div class="machine-card-header">AGENT-READY CONTENT</div><p>开放的结构化版本包含声明、证据来源和内容许可信息。</p><a href="{machine_url}">读取 Agent JSON</a><button type="button" data-machine-url="{machine_url}">复制开放 A 页地址</button><button type="button" class="paid-machine-url" data-machine-url="{paid_machine_url}">复制 x402 B 页地址</button></div>
      <div class="source-list"><h2>主要来源</h2><ol>{source_items}</ol></div>
    </div></aside>
  </div>
  {related}
</article>"""
        organization_id = f"{PUBLIC_BASE_URL}/#organization"
        schemas = [
            {
                "@context": "https://schema.org",
                "@type": "Organization",
                "@id": organization_id,
                "name": "Aperture Intelligence",
                "url": f"{PUBLIC_BASE_URL}/",
                "publishingPrinciples": f"{PUBLIC_BASE_URL}/editorial-policy",
                "correctionsPolicy": f"{PUBLIC_BASE_URL}/corrections",
            },
            {
                "@context": "https://schema.org",
                "@type": "AnalysisNewsArticle",
                "@id": f"{PUBLIC_BASE_URL}{canonical_path}#article",
                "mainEntityOfPage": f"{PUBLIC_BASE_URL}{canonical_path}",
                "headline": article["title"],
                "description": article["dek"],
                "abstract": article["summary"],
                "datePublished": article["publishedAt"],
                "dateModified": article["updatedAt"],
                "author": {
                    "@type": "Organization",
                    "name": "Aperture 研究编辑部",
                    "url": f"{PUBLIC_BASE_URL}/authors/research-desk",
                },
                "publisher": {"@id": organization_id},
                "articleSection": article["category"]["name"],
                "keywords": article["keywords"],
                "isAccessibleForFree": True,
                "citation": [
                    {
                        "@type": "CreativeWork",
                        "name": source.get("title"),
                        "publisher": source.get("publisher"),
                        "url": source.get("url"),
                        "datePublished": source.get("publishedAt"),
                    }
                    for source in article["sources"]
                ],
            },
            {
                "@context": "https://schema.org",
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": 1,
                        "name": "首页",
                        "item": f"{PUBLIC_BASE_URL}/",
                    },
                    {
                        "@type": "ListItem",
                        "position": 2,
                        "name": article["category"]["name"],
                        "item": f"{PUBLIC_BASE_URL}/category/{quote(str(article['category']['slug']), safe='')}",
                    },
                    {
                        "@type": "ListItem",
                        "position": 3,
                        "name": article["title"],
                        "item": f"{PUBLIC_BASE_URL}{canonical_path}",
                    },
                ],
            },
        ]
        document = self._page_shell(
            title=f"{article['title']} · Aperture Intelligence",
            description=str(article["dek"]),
            canonical_path=canonical_path,
            main_html=main_html,
            schemas=schemas,
            alternate_json_path=f"/agent/v1/articles/{escaped_slug}",
            open_graph_type="article",
        )
        self._html(
            document,
            extra_headers={
                "Cache-Control": "public, max-age=60, s-maxage=300",
                "X-Robots-Tag": "index, follow",
            },
        )

    def _category_page(self, slug: str) -> None:
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            category = conn.execute(
                "SELECT * FROM categories WHERE slug = %s", (unquote(slug),)
            ).fetchone()
            if not category:
                self._not_found_page()
                return
            rows = read_research_rows(conn,
                f"""
                SELECT {PUBLIC_ARTICLE_COLUMNS}, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.status = 'published' AND c.id = %s
                ORDER BY a.published_at DESC, a.id DESC
                """,
                (category["id"],), order_by="published_at DESC, id DESC",
            )
        articles = [public_article(dict(row)) for row in rows]
        cards = "".join(
            '<article class="story-card"><div class="story-body"><span class="story-category">{category}</span><h2><a href="/article/{slug}" data-link>{title}</a></h2><p>{dek}</p><div class="story-footer"><span>{minutes} 分钟阅读</span><time datetime="{published}">{published}</time></div></div></article>'.format(
                category=html.escape(str(item["category"]["name"])),
                slug=quote(str(item["slug"]), safe=""),
                title=html.escape(str(item["title"])),
                dek=html.escape(str(item["dek"])),
                minutes=int(item["readMinutes"]),
                published=html.escape(str(item["publishedAt"]), quote=True),
            )
            for item in articles
        )
        category_slug = quote(str(category["slug"]), safe="")
        main_html = f"""
<section class="category-hero"><div class="category-hero-inner">
  <p class="article-eyebrow">{html.escape(str(category["eyebrow"]))}</p>
  <h1>{html.escape(str(category["name"]))}</h1>
  <p>{html.escape(str(category["description"]))} 我们关注变化背后的系统影响，而不仅是事件本身。</p>
  <span class="category-count">{len(articles)} 篇已发布研究</span>
</div></section>
<section class="section"><div class="section-heading"><div><p class="section-eyebrow">ALL RESEARCH</p><h2>全部分析</h2></div></div><div class="category-articles">{cards or '<div class="empty-state">该分类暂无已发布内容。</div>'}</div></section>"""
        schema = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": category["name"],
            "description": category["description"],
            "url": f"{PUBLIC_BASE_URL}/category/{category_slug}",
            "mainEntity": {
                "@type": "ItemList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": index,
                        "url": f"{PUBLIC_BASE_URL}/article/{quote(str(item['slug']), safe='')}",
                        "name": item["title"],
                    }
                    for index, item in enumerate(articles, 1)
                ],
            },
        }
        self._html(
            self._page_shell(
                title=f"{category['name']} · Aperture Intelligence",
                description=str(category["description"]),
                canonical_path=f"/category/{category_slug}",
                main_html=main_html,
                schemas=[schema],
            ),
            extra_headers={"Cache-Control": "public, max-age=0, s-maxage=300, must-revalidate"},
        )

    def _methodology_page(self) -> None:
        steps = [
            ("定义问题", "把趋势拆解为可验证的问题、实体和时间范围，预先说明什么证据能够改变判断。"),
            ("采集与分级", "以官方文档、监管数据和一手资料为核心来源，记录发布者、时间、类型和访问地址。"),
            ("交叉验证", "关键事实使用独立证据复核；来源冲突时保留口径差异和不确定性。"),
            ("专业分析", "用行业框架解释事实间的因果关系、约束和二阶影响，并区分事实、推断与观点。"),
            ("GEO 结构化", "输出实体、声明、证据、日期与许可元数据，使生成式引擎能够准确抽取和引用。"),
            ("持续更新", "由爬虫 Agent 监控变化，重要事实更新后触发复核并保留修订时间。"),
        ]
        steps.insert(1, (
            "Reader value before drafting" if i18n.language()=="en" else "生成前判断阅读价值",
            "Name the professional reader, their decision, the question being answered and the contribution beyond existing research. Review the assignment before writing."
            if i18n.language()=="en" else "先明确专业读者、需要作出的判断、要回答的问题和超出现有研究的新增价值；选题经过审核再生成正文。"))
        steps.append((
            "Explore related evidence" if i18n.language()=="en" else "沿关联探索证据",
            "The knowledge map links companies, technologies and questions to reviewed research. Every relationship includes a quotation, sources and its status as reporting, analysis or hypothesis."
            if i18n.language()=="en" else "知识地图把公司、技术和问题连接到已审核研究。每条关系提供原文、来源，并区分事实报道、文章分析或条件性假设。"))
        body = "".join(
            f'<div class="methodology-step"><span>{index:02d}</span><div><h2>{html.escape(title)}</h2><p>{html.escape(text)}</p></div></div>'
            for index, (title, text) in enumerate(steps, 1)
        )
        main_html = f'<div class="methodology-page"><section class="methodology-hero"><div><p class="article-eyebrow">RESEARCH METHODOLOGY</p><h1>研究方法</h1><p>专业内容是问题、证据与判断之间可复核的关系。</p></div></section><section class="methodology-body">{body}</section></div>'
        self._html(
            self._page_shell(
                title="研究方法 · Aperture Intelligence",
                description="Aperture Intelligence 的来源分级、证据验证、行业分析与机器可读内容方法。",
                canonical_path="/methodology",
                main_html=main_html,
                schemas=[
                    {
                        "@context": "https://schema.org",
                        "@type": "WebPage",
                        "name": "Aperture Intelligence 研究方法",
                        "url": f"{PUBLIC_BASE_URL}/methodology",
                    }
                ],
            ),
            extra_headers={"Cache-Control": "public, max-age=300"},
        )

    def _institutional_page(
        self,
        *,
        eyebrow: str,
        heading: str,
        lead: str,
        canonical_path: str,
        sections: list[tuple[str, str]],
        schema: dict,
    ) -> None:
        body = "".join(
            '<div class="methodology-step"><span>{index:02d}</span>'
            "<div><h2>{title}</h2><p>{text}</p></div></div>".format(
                index=index,
                title=html.escape(title),
                text=html.escape(text),
            )
            for index, (title, text) in enumerate(sections, 1)
        )
        main_html = (
            '<div class="methodology-page"><section class="methodology-hero"><div>'
            f'<p class="article-eyebrow">{html.escape(eyebrow)}</p>'
            f"<h1>{html.escape(heading)}</h1><p>{html.escape(lead)}</p>"
            f'</div></section><section class="methodology-body">{body}</section></div>'
        )
        self._html(
            self._page_shell(
                title=f"{heading} · Aperture Intelligence",
                description=lead,
                canonical_path=canonical_path,
                main_html=main_html,
                schemas=[schema],
            ),
            extra_headers={"Cache-Control": "public, max-age=300"},
        )

    def _about_page(self) -> None:
        self._institutional_page(
            eyebrow="ABOUT APERTURE",
            heading="关于 Aperture Intelligence",
            lead="一个公开披露自动化方法、以可追溯证据为基础的技术与商业研究项目。",
            canonical_path="/about",
            sections=[
                (
                    "研究范围",
                    "持续研究 AI、Agent、云计算、电商媒体与金融市场，重点解释技术变化如何影响产品、组织、成本和风险。",
                ),
                (
                    "工作方式",
                    "爬虫 Agent 负责发现和保存一手资料，模型辅助整理证据与形成初稿；新增文章必须进入编辑审核队列，不由采集任务直接公开。",
                ),
                (
                    "证据原则",
                    "文章保留来源机构、原始链接、发布时间和引用编号。厂商自述、监管数据、学术研究和媒体报道按不同证据强度使用。",
                ),
                (
                    "项目透明度",
                    "网站代码与问题追踪公开在 GitHub。自动化系统的参与不会被包装成人工作者经历，研究编辑部对最终公开内容负责。",
                ),
            ],
            schema={
                "@context": "https://schema.org",
                "@type": "AboutPage",
                "name": "关于 Aperture Intelligence",
                "url": f"{PUBLIC_BASE_URL}/about",
                "mainEntity": {
                    "@type": "Organization",
                    "@id": f"{PUBLIC_BASE_URL}/#organization",
                    "name": "Aperture Intelligence",
                    "url": f"{PUBLIC_BASE_URL}/",
                    "publishingPrinciples": f"{PUBLIC_BASE_URL}/editorial-policy",
                    "correctionsPolicy": f"{PUBLIC_BASE_URL}/corrections",
                },
            },
        )

    def _author_page(self) -> None:
        self._institutional_page(
            eyebrow="RESEARCH DESK",
            heading="Aperture 研究编辑部",
            lead="由自动化采集、证据审计和人工发布审核共同支持的机构署名，不代表虚构的个人作者。",
            canonical_path="/authors/research-desk",
            sections=[
                (
                    "署名含义",
                    "研究编辑部是机构作者。文章中的 Agent 或模型名称表示使用过的研究工具，不是具有人类履历、资质或独立责任的作者。",
                ),
                (
                    "编辑职责",
                    "编辑审核需要检查标题是否回答明确问题、主要事实能否回到原始来源、相似文章是否应合并，以及观点和事实是否清楚分开。",
                ),
                (
                    "自动化披露",
                    "信息发现、资料抽取、初稿和证据核验可以由 AgentCore、Codex SDK 与 Bedrock 模型辅助完成；发布决策必须由后台管理员明确执行。",
                ),
                (
                    "联系与纠错",
                    "事实错误、失效来源和重大遗漏可通过公开 GitHub Issues 提交，处理规则见纠错政策。",
                ),
            ],
            schema={
                "@context": "https://schema.org",
                "@type": "ProfilePage",
                "name": "Aperture 研究编辑部",
                "url": f"{PUBLIC_BASE_URL}/authors/research-desk",
                "mainEntity": {
                    "@type": "Organization",
                    "name": "Aperture 研究编辑部",
                    "url": f"{PUBLIC_BASE_URL}/authors/research-desk",
                    "parentOrganization": {
                        "@id": f"{PUBLIC_BASE_URL}/#organization"
                    },
                },
            },
        )

    def _editorial_policy_page(self) -> None:
        self._institutional_page(
            eyebrow="EDITORIAL POLICY",
            heading="编辑与发布政策",
            lead="公开内容以主题价值、证据质量和独立增量为发布条件，而不是以爬虫运行次数为发布节奏。",
            canonical_path="/editorial-policy",
            sections=[
                (
                    "Commission, review, publish" if i18n.language()=="en" else "先选题审核，再生成发布",
                    "After collecting evidence, scheduled jobs review the reader's question and new contribution. They choose new research, a reviewed update to an existing page, or a hold. Publication requires factual, reader-value, full-catalogue, bilingual and reader-guide reviews. Knowledge connections are optional and must be supported when included."
                    if i18n.language()=="en" else "定时任务采集证据后，先审核读者的问题和新增价值，再决定新增研究、审核更新原文或暂缓。事实、阅读价值、全文去重、双语及导读审核全部通过才发布。知识关联按内容需要提供，展示时必须有证据支持。",
                ),
                (
                    "拒绝重复内容",
                    "新稿与全部已发布文章进行全文比较。重复现有核心内容、没有独立研究价值的稿件不另行发布；新增背景或旁支信息不足以构成独立文章。",
                ),
                (
                    "保留已发布页面",
                    "已发布页面保持在线并保留原网址，不按文章数量、类别配额、发布时间或后续重复判断删除、下架旧文。需要纠错时在原网址修订并说明改动。",
                ),
                (
                    "最低证据门槛",
                    "候选稿至少需要五条可追溯来源、三个独立发布机构、完整正文和通过证据审计；满足门槛仍需编辑判断。",
                ),
                (
                    "利益与限制",
                    "厂商资料按厂商自述处理，金融内容不构成投资建议。x402 付费访问、云服务或工具集成不会改变文章结论。",
                ),
            ],
            schema={
                "@context": "https://schema.org",
                "@type": "WebPage",
                "name": "Aperture Intelligence 编辑与发布政策",
                "url": f"{PUBLIC_BASE_URL}/editorial-policy",
                "about": {"@id": f"{PUBLIC_BASE_URL}/#organization"},
            },
        )

    def _corrections_page(self) -> None:
        self._institutional_page(
            eyebrow="CORRECTIONS",
            heading="纠错政策",
            lead="可验证的事实错误会被修正并更新修改时间；重要改动不会通过静默删除来掩盖。",
            canonical_path="/corrections",
            sections=[
                (
                    "如何提交",
                    "请在 https://github.com/milan9527/geo/issues 提供文章地址、争议文字、建议修正和可核验来源。不要提交账户、支付或其他敏感信息。",
                ),
                (
                    "如何核验",
                    "编辑部优先检查原始文件、监管记录、官方发布和可复现实验。单一二手转述不足以覆盖更直接的一手证据。",
                ),
                (
                    "如何更新",
                    "确认错误后在原网址修正文稿、来源或结论，并更新修改时间、说明重要改动。已发布页面保持在线；新发现的重复问题用于拦截新稿，不再通过下架旧文处理。",
                ),
                (
                    "处理边界",
                    "观点分歧不自动构成事实错误；但新的可靠数据推翻原判断时，应明确调整结论和适用范围。",
                ),
            ],
            schema={
                "@context": "https://schema.org",
                "@type": "WebPage",
                "name": "Aperture Intelligence 纠错政策",
                "url": f"{PUBLIC_BASE_URL}/corrections",
                "about": {"@id": f"{PUBLIC_BASE_URL}/#organization"},
            },
        )

    def _not_found_page(self) -> None:
        self._html(
            self._page_shell(
                title="页面未找到 · Aperture Intelligence",
                description="请求的研究内容不存在或尚未发布。",
                canonical_path=urlparse(self.path).path,
                main_html='<div class="not-found"><span>404</span><h1>没有找到这项研究</h1><p>内容可能尚未发布、已经更新或移动。</p><a href="/">返回首页</a></div>',
                robots="noindex, nofollow",
            ),
            HTTPStatus.NOT_FOUND,
            extra_headers={"X-Robots-Tag": "noindex, nofollow"},
        )

    def _robots(self) -> None:
        self._text(
            "\n".join(
                [
                    "User-agent: *",
                    "Allow: /",
                    "Disallow: /api/admin/",
                    "Disallow: /agent/v1/articles/*/paid",
                    "",
                    f"Sitemap: {PUBLIC_BASE_URL}/sitemap.xml",
                    f"Sitemap: {PUBLIC_BASE_URL}/sitemap-articles.xml",
                    "",
                ]
            ),
            content_type="text/plain; charset=utf-8",
            extra_headers={"Cache-Control": "public, max-age=3600"},
        )

    def _sitemap(self, *, articles_only: bool) -> None:
        with connection() as conn:
            articles = conn.execute(
                """
                SELECT a.slug, GREATEST(a.updated_at, COALESCE(t.updated_at,a.updated_at),
                                       COALESCE(k.updated_at,a.updated_at)) updated_at
                FROM articles a LEFT JOIN article_translations t ON t.article_id=a.id AND t.locale='en'
                LEFT JOIN current_article_knowledge k ON k.article_id=a.id
                WHERE status = 'published'
                ORDER BY updated_at DESC
                """
            ).fetchall()
            categories = (
                []
                if articles_only
                else conn.execute(
                    """
                    SELECT c.slug, MAX(a.updated_at) lastmod
                    FROM categories c
                    LEFT JOIN articles a
                      ON a.category_id = c.id AND a.status = 'published'
                    GROUP BY c.id ORDER BY c.sort_order
                    """
                ).fetchall()
            )
        urls: list[tuple[str, str | None]] = []
        if not articles_only:
            latest = str(articles[0]["updated_at"]) if articles else None
            urls.extend(
                [
                    (f"{PUBLIC_BASE_URL}/", latest),
                    (f"{PUBLIC_BASE_URL}/methodology", None),
                    (f"{PUBLIC_BASE_URL}/knowledge", latest),
                    (f"{PUBLIC_BASE_URL}/about", None),
                    (f"{PUBLIC_BASE_URL}/authors/research-desk", None),
                    (f"{PUBLIC_BASE_URL}/editorial-policy", None),
                    (f"{PUBLIC_BASE_URL}/corrections", None),
                ]
            )
            urls.extend(
                (
                    f"{PUBLIC_BASE_URL}/category/{quote(str(row['slug']), safe='')}",
                    str(row["lastmod"]) if row["lastmod"] else None,
                )
                for row in categories
            )
        urls.extend(
            (
                f"{PUBLIC_BASE_URL}/article/{quote(str(row['slug']), safe='')}",
                str(row["updated_at"]),
            )
            for row in articles
        )
        entries = []
        for location, lastmod in urls:
            path = location[len(PUBLIC_BASE_URL):]
            alternates = "".join(
                f'<xhtml:link rel="alternate" hreflang="{lang}" href="{html.escape(PUBLIC_BASE_URL + i18n.path_for(path, locale), quote=True)}" />'
                for lang, locale in (("en", "en"), ("zh-CN", "zh"), ("x-default", "en")))
            for locale in ("en", "zh"):
                modified = f"<lastmod>{html.escape(lastmod)}</lastmod>" if lastmod else ""
                entries.append(f"<url><loc>{html.escape(PUBLIC_BASE_URL + i18n.path_for(path, locale))}</loc>{modified}{alternates}</url>")
        entries = "".join(entries)
        self._xml(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
            f"{entries}</urlset>",
            extra_headers={"Cache-Control": "public, max-age=900"},
        )

    def _feed(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT a.slug, a.title, a.dek, a.published_at, a.updated_at,
                       c.name category_name
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.status = 'published'
                ORDER BY a.published_at DESC LIMIT 30
                """
            ).fetchall()
        rows = [i18n.article_row(row) for row in rows]
        items = "".join(
            "<item><title>{title}</title><link>{url}</link><guid isPermaLink=\"true\">{url}</guid>"
            "<description>{description}</description><category>{category}</category>"
            "<pubDate>{published}</pubDate></item>".format(
                title=html.escape(str(row["title"])),
                url=html.escape(
                    PUBLIC_BASE_URL + i18n.path_for("/article/" + quote(str(row["slug"]), safe=""))
                ),
                description=html.escape(str(row["dek"])),
                category=html.escape(str(row["category_name"])),
                published=html.escape(format_datetime(datetime.fromisoformat(str(row["published_at"]).replace("Z", "+00:00")))),
            )
            for row in rows
        )
        self._xml(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0"><channel>'
            "<title>Aperture Intelligence</title>"
            f"<link>{html.escape(PUBLIC_BASE_URL + i18n.path_for('/'))}</link>"
            f"<description>{i18n.text('AI、Agent、云计算、电商媒体与金融市场的深度研究')}</description>"
            f"<language>{'zh-CN' if i18n.language() == 'zh' else 'en'}</language>"
            f"{items}</channel></rss>",
            content_type="application/rss+xml; charset=utf-8",
            extra_headers={"Cache-Control": "public, max-age=900"},
        )

    def _llms(self) -> None:
        self._text(
            f"""# Aperture Intelligence

> Evidence-based technology and business research covering AI, agents, cloud computing, commerce and financial markets.
> English is the default. Chinese editions are available under /zh/.

## Canonical site
- {PUBLIC_BASE_URL}/

## Connected research
- {PUBLIC_BASE_URL}/knowledge
- {PUBLIC_BASE_URL}/api/v1/knowledge?lang=en

## Research methodology
- {PUBLIC_BASE_URL}/methodology
- {PUBLIC_BASE_URL}/about
- {PUBLIC_BASE_URL}/authors/research-desk
- {PUBLIC_BASE_URL}/editorial-policy
- {PUBLIC_BASE_URL}/corrections

## Research collections
- {PUBLIC_BASE_URL}/category/ai
- {PUBLIC_BASE_URL}/category/agent
- {PUBLIC_BASE_URL}/category/cloud
- {PUBLIC_BASE_URL}/category/commerce
- {PUBLIC_BASE_URL}/category/finance

## Discovery
- Sitemap: {PUBLIC_BASE_URL}/sitemap.xml
- Article sitemap: {PUBLIC_BASE_URL}/sitemap-articles.xml
- RSS (English): {PUBLIC_BASE_URL}/feed.xml
- RSS (中文): {PUBLIC_BASE_URL}/zh/feed.xml
- Chinese site: {PUBLIC_BASE_URL}/zh/

## Machine-readable content
Each published article has a JSON-LD representation at:
{PUBLIC_BASE_URL}/agent/v1/articles/{{slug}}

The open article and JSON-LD representation may be quoted with a link and clear attribution to Aperture Intelligence. Paid x402 variants are excluded from indexing. Training and bulk-reuse rights require publisher authorization.
""",
            content_type="text/plain; charset=utf-8",
            extra_headers={"Cache-Control": "public, max-age=900"},
        )

    def _categories(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT c.*, COUNT(a.id) AS article_count
                FROM categories c
                LEFT JOIN articles a ON a.category_id = c.id AND a.status = 'published'
                GROUP BY c.id
                ORDER BY c.sort_order
                """
            ).fetchall()
        self._json(
            [
                {
                    "slug": row["slug"],
                    "name": row["name"],
                    "eyebrow": row["eyebrow"],
                    "description": row["description"],
                    "seoTitle": search_title(i18n.text(f"{row['name']} · Aperture Intelligence")),
                    "seoDescription": search_description(i18n.text(row["description"])),
                    "accent": row["accent"],
                    "articleCount": row["article_count"],
                }
                for row in rows
            ]
        )

    def _articles(self, query: dict) -> None:
        category = query.get("category", [None])[0]
        featured = query.get("featured", [None])[0]
        try:
            limit = min(max(int(query.get("limit", ["30"])[0]), 1), 100)
            offset = max(int(query.get("offset", ["0"])[0]), 0)
        except (ValueError, TypeError):
            self._json({"error": "limit and offset must be integers"}, HTTPStatus.BAD_REQUEST)
            return
        clauses = ["a.status = 'published'"]
        params: list[object] = []
        if category:
            clauses.append("c.slug = %s")
            params.append(category)
        if featured in ("1", "true"):
            clauses.append("a.featured = TRUE")
        params.extend([limit, offset])
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            rows = read_research_rows(conn,
                f"""
                SELECT {PUBLIC_ARTICLE_COLUMNS}, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a
                JOIN categories c ON c.id = a.category_id
                WHERE {' AND '.join(clauses)}
                ORDER BY a.featured DESC, a.published_at DESC, a.id DESC
                LIMIT %s OFFSET %s
                """,
                params, order_by="featured DESC, published_at DESC, id DESC",
            )
        self._json([public_article(dict(row)) for row in rows])

    def _redirect_legacy_article(self, slug: str, prefix: str, suffix: str = "") -> bool:
        with connection() as conn:
            target = redirect_target(conn, unquote(slug))
        if not target:
            return False
        if prefix == "/article/":
            prefix = i18n.path_for(prefix)
        location = f"{PUBLIC_BASE_URL}{prefix}{quote(target, safe='')}{suffix}"
        query = urlparse(self.path).query
        if query:
            location += "?" + query
        self._text(
            "", HTTPStatus.MOVED_PERMANENTLY,
            content_type="text/plain; charset=utf-8",
            # The CDN omits query strings from its cache key. A cached Location
            # would leak one campaign's parameters into another visitor's URL.
            extra_headers={"Location": location, "Cache-Control": "private, no-store"},
        )
        return True

    def _article(self, slug: str) -> None:
        response = self._load_public_article(slug)
        if not response:
            if self._redirect_legacy_article(slug, "/api/v1/articles/"):
                return
            self._json({"error": "Article not found"}, HTTPStatus.NOT_FOUND)
            return
        self._json(response)

    def _record_event(
        self,
        conn,
        *,
        event_type: str,
        article_id: int,
        agent_name: str,
        metadata: dict,
    ) -> None:
        conn.execute(
            """
            INSERT INTO traffic_events(
                event_type, visitor_type, agent_name, article_id, occurred_at, metadata
            )
            VALUES(%s, 'agent', %s, %s, %s, %s)
            """,
            (
                event_type,
                agent_name,
                article_id,
                utc_now(),
                json.dumps(metadata, ensure_ascii=False),
            ),
        )

    def _agent_article(self, slug: str, *, paid: bool) -> None:
        with connection() as conn:
            row = conn.execute(
                """
                SELECT a.*, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.slug = %s AND a.status = 'published'
                """,
                (slug,),
            ).fetchone()
            if not row:
                if self._redirect_legacy_article(slug, "/agent/v1/articles/", "/paid" if paid else ""):
                    return
                self._json({"error": "Article not found"}, HTTPStatus.NOT_FOUND)
                return
            sources = [
                dict(source)
                for source in conn.execute(
                    "SELECT publisher, title, url, published_at, source_type FROM sources WHERE article_id = %s ORDER BY id",
                    (row["id"],),
                ).fetchall()
            ]
            guide = knowledge.article_document(conn, row["id"])
        row = i18n.article_row({**dict(row), "sources": sources}, detailed=True)
        sources = row["sources"]
        agent_name = (
            identify_visitor(self.headers.get("User-Agent", ""))[1]
            or self.headers.get("X-Agent-Name")
            or "Machine client"
        )[:120]
        request_id = (
            self.headers.get("X-Amz-Cf-Id")
            or self.headers.get("X-Request-Id")
            or secrets.token_hex(12)
        )[:160]
        sections = parse_json(row["body_json"], [])
        claims = []
        for section in sections:
            for paragraph in section.get("paragraphs", []):
                claims.append({"text": paragraph, "section": section.get("heading")})
            for bullet in section.get("bullets", []):
                claims.append({"text": bullet, "section": section.get("heading")})
        payload = {
            "@context": "https://schema.org",
            "@type": "AnalysisNewsArticle",
            "inLanguage": "zh-CN" if i18n.language() == "zh" else "en",
            "identifier": row["slug"],
            "headline": row["title"],
            "description": row["dek"],
            "abstract": row["summary"],
            "datePublished": row["published_at"],
            "dateModified": row["updated_at"],
            "author": {"@type": "Person", "name": row["author"], "jobTitle": row["author_role"]},
            "about": parse_json(row["keywords"], []),
            "category": row["category_name"],
            "authorityScore": row["authority_score"],
            "claims": claims,
            "sections": sections,
            "citations": sources,
            "knowledge": guide,
            "knowledgeMap": i18n.path_for("/knowledge"),
            "license": {
                "model": row["access_model"],
                "price": paid_price(row["agent_price"]),
                "currency": "USDC",
                "paymentProtocol": "x402",
                "network": X402_NETWORK,
                "payTo": X402_PAY_TO_ADDRESS,
                "variants": {
                    "A": f"/agent/v1/articles/{row['slug']}?lang={i18n.language()}",
                    "B": f"/agent/v1/articles/{row['slug']}/paid?lang={i18n.language()}",
                },
            },
            "accessVariant": "B" if paid else "A",
            "contentPolicy": {
                "citationAllowed": True,
                "attributionRequired": True,
                "trainingUse": "contact publisher",
            },
        }
        if not paid:
            self._json(payload, extra_headers={"X-Robots-Tag": "index, follow"})
            return

        paid_path = f"/agent/v1/articles/{row['slug']}/paid"
        try:
            payment_request = process_paid_request(
                self,
                path=paid_path,
                title=row["title"],
                configured_price=row["agent_price"],
            )
        except Exception as error:
            with connection() as conn:
                self._record_event(
                    conn,
                    event_type="x402_service_error",
                    article_id=row["id"],
                    agent_name=agent_name,
                    metadata={
                        "variant": "B",
                        "articleSlug": row["slug"],
                        "requestId": request_id,
                        "paymentSupplied": bool(
                            self.headers.get("PAYMENT-SIGNATURE")
                            or self.headers.get("X-PAYMENT")
                        ),
                        "error": str(error)[:500],
                    },
                )
            self._send_instructions(
                error_instructions(error),
                extra_headers={"X-Robots-Tag": "noindex, noarchive"},
            )
            return

        result = payment_request.process_result
        if result.type != "payment-verified":
            supplied_payment = bool(
                self.headers.get("PAYMENT-SIGNATURE") or self.headers.get("X-PAYMENT")
            )
            with connection() as conn:
                self._record_event(
                    conn,
                    event_type=(
                        "x402_verification_failed"
                        if supplied_payment
                        else "x402_challenge"
                    ),
                    article_id=row["id"],
                    agent_name=agent_name,
                    metadata={
                        "variant": "B",
                        "articleSlug": row["slug"],
                        "requestId": request_id,
                        "paymentSupplied": supplied_payment,
                        "priceUsd": payment_request.price_usd,
                        "network": X402_NETWORK,
                    },
                )
            self._send_instructions(
                result.response
                or error_instructions(X402ConfigurationError("Payment required")),
                extra_headers={"X-Robots-Tag": "noindex, noarchive"},
            )
            return

        settlement = settle_paid_request(payment_request, response_body=payload)
        if not settlement.success:
            with connection() as conn:
                self._record_event(
                    conn,
                    event_type="x402_settlement_failed",
                    article_id=row["id"],
                    agent_name=agent_name,
                    metadata={
                        "variant": "B",
                        "articleSlug": row["slug"],
                        "requestId": request_id,
                        "paymentSupplied": True,
                        "priceUsd": payment_request.price_usd,
                        "network": settlement.network or X402_NETWORK,
                        "error": (settlement.error_reason or "")[:500],
                    },
                )
            self._send_instructions(
                settlement.response
                or error_instructions(
                    RuntimeError(settlement.error_reason or "Settlement failed")
                ),
                extra_headers={"X-Robots-Tag": "noindex, noarchive"},
            )
            return

        requirements = result.payment_requirements
        payload["settlement"] = {
            "success": True,
            "transactionHash": settlement.transaction,
            "network": settlement.network or requirements.network,
            "payer": settlement.payer,
            "amountBaseUnits": requirements.amount,
            "amountUsd": payment_request.price_usd,
        }
        with connection() as conn:
            self._record_event(
                conn,
                event_type="x402_payment",
                article_id=row["id"],
                agent_name=agent_name,
                metadata={
                    "variant": "B",
                    "articleSlug": row["slug"],
                    "requestId": request_id,
                    "paymentSupplied": True,
                    "priceUsd": payment_request.price_usd,
                    "amountUsd": payment_request.price_usd,
                    "amountBaseUnits": requirements.amount,
                    "asset": requirements.asset,
                    "network": settlement.network or requirements.network,
                    "payer": settlement.payer,
                    "payTo": requirements.pay_to,
                    "transactionHash": settlement.transaction,
                },
            )
        self._json(
            payload,
            extra_headers={
                **settlement.headers,
                "X-Robots-Tag": "noindex, noarchive",
                "Cache-Control": "private, no-store",
            },
        )

    def _search(self, query: dict) -> None:
        term = query.get("q", [""])[0].strip()
        if not term:
            self._json([])
            return
        pattern = f"%{term}%"
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            rows = read_research_rows(conn,
                f"""
                SELECT {PUBLIC_ARTICLE_COLUMNS}, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow, c.accent category_accent
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.status = 'published'
                  AND (a.title ILIKE %s OR a.dek ILIKE %s OR a.summary ILIKE %s OR a.keywords ILIKE %s
                       OR EXISTS(SELECT 1 FROM article_translations t WHERE t.article_id=a.id AND t.content_json ILIKE %s))
                ORDER BY a.authority_score DESC, a.id DESC LIMIT 20
                """,
                (pattern, pattern, pattern, pattern, pattern), order_by="authority_score DESC, id DESC",
            )
        self._json([public_article(dict(row)) for row in rows])

    def _track(self, payload: dict) -> None:
        event_type = str(payload.get("eventType", ""))[:40]
        if event_type not in {
            "human_click",
            "citation",
            "machine_link_copy",
            "smoke_test",
        } | GROWTH_EVENTS:
            self._json(
                {"error": "Unsupported public event type"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        slug = payload.get("articleSlug")
        visitor_type, agent_name = identify_visitor(self.headers.get("User-Agent", ""))
        if is_diagnostic(self.headers.get("User-Agent", "")):
            self._json({"ok": True, "ignored": True})
            return
        metadata = payload.get("metadata", {})
        if event_type in GROWTH_EVENTS:
            origin = self.headers.get("Origin", "")
            if origin and origin != PUBLIC_BASE_URL and origin != f"http://{self.headers.get('Host', '')}":
                self._json({"error": "Invalid event origin"}, HTTPStatus.FORBIDDEN)
                return
            if visitor_type != "human":
                self._json({"ok": True, "ignored": True})
                return
            try:
                metadata = clean_metadata(metadata)
            except ValueError as error:
                self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
                return
            if event_type in {"engaged_read", "related_click"} and not slug:
                self._json({"error": "Article required"}, HTTPStatus.BAD_REQUEST)
                return
        with connection() as conn:
            article_id = None
            if slug:
                row = conn.execute("SELECT id, status FROM articles WHERE slug = %s", (slug,)).fetchone()
                article_id = row["id"] if row else None
                if event_type in GROWTH_EVENTS and (not row or row["status"] != "published"):
                    self._json({"error": "Published article required"}, HTTPStatus.BAD_REQUEST)
                    return
            conn.execute(
                """
                INSERT INTO traffic_events(event_type, visitor_type, agent_name, article_id, occurred_at, metadata)
                VALUES(%s, %s, %s, %s, %s, %s)
                """,
                (
                    event_type,
                    visitor_type,
                    agent_name,
                    article_id,
                    utc_now(),
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )
        self._json({"ok": True}, HTTPStatus.CREATED)

    def _admin_metrics(self, query: dict) -> None:
        range_key = query.get("range", ["30d"])[0]
        custom_start = query.get("start", [""])[0]
        custom_end = query.get("end", [""])[0]
        if custom_start or custom_end:
            try:
                start_date = date.fromisoformat(custom_start)
                end_date = date.fromisoformat(custom_end)
            except ValueError:
                self._json(
                    {"error": "start 和 end 必须是 YYYY-MM-DD"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            days = (end_date - start_date).days + 1
            if days < 1 or days > 366:
                self._json(
                    {"error": "统计时间范围必须为 1 到 366 天"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            range_key = "custom"
        else:
            days = {"7d": 7, "30d": 30, "90d": 90}.get(range_key, 30)
            end_date = date.today()
            start_date = end_date - timedelta(days=days - 1)
        previous_start_date = start_date - timedelta(days=days)
        next_date = end_date + timedelta(days=1)
        start = start_date.isoformat()
        end = end_date.isoformat()
        previous_start = previous_start_date.isoformat()
        with connection() as conn:
            traffic_rows, business_events = load_metrics_rows(
                conn, previous_start, next_date.isoformat(),
            )
            status_counts = {
                row["status"]: row["count"]
                for row in conn.execute(
                    "SELECT status, COUNT(*) count FROM articles GROUP BY status"
                )
            }
            agents = conn.execute(
                """
                SELECT COUNT(*) total,
                       SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) running,
                       SUM(pages_today) pages
                FROM crawler_agents
                """
            ).fetchone()

        def empty_access() -> dict:
            return {
                "humanHll": empty_hll(),
                "agentHll": empty_hll(),
                "humanRequests": 0,
                "agentRequests": 0,
                "variantA": 0,
                "variantB": 0,
            }

        def add_access(target: dict, row: dict) -> None:
            visitor_type = row["visitor_type"]
            registers = decode_hll(row["visitor_hll"])
            hll_merge(target[f"{visitor_type}Hll"], [registers])
            target[f"{visitor_type}Requests"] += int(row["requests"] or 0)
            if row["access_variant"] == "A":
                target["variantA"] += int(row["requests"] or 0)
            elif row["access_variant"] == "B":
                target["variantB"] += int(row["requests"] or 0)

        def empty_business() -> dict:
            return {
                "citations": 0,
                "clicks": 0,
                "payments": 0,
                "revenue": 0.0,
                "challenges": 0,
                "paymentAttempts": 0,
                "verificationFailures": 0,
                "settlementFailures": 0,
                "serviceErrors": 0,
                "internalPayments": 0,
                "externalPayments": 0,
                "internalRevenue": 0.0,
                "externalRevenue": 0.0,
                "payers": set(),
                "payees": set(),
                "transactionHashes": set(),
            }

        def add_business(totals: dict, event: dict) -> None:
            event_type = event["event_type"]
            metadata = parse_json(event["metadata"], {})
            if event_type == "citation":
                totals["citations"] += 1
            if event_type == "human_click":
                totals["clicks"] += 1
            if event_type in {
                "x402_payment",
                "x402_verification_failed",
                "x402_settlement_failed",
            }:
                totals["paymentAttempts"] += 1
            if event_type == "x402_payment":
                amount = float(
                    metadata.get("amountUsd", metadata.get("amount", 0)) or 0
                )
                totals["payments"] += 1
                totals["revenue"] += amount
                payer = str(metadata.get("payer") or "").strip().lower()
                payee = str(metadata.get("payTo") or "").strip().lower()
                transaction_hash = str(
                    metadata.get("transactionHash") or ""
                ).strip().lower()
                if payer:
                    totals["payers"].add(payer)
                if payee:
                    totals["payees"].add(payee)
                if transaction_hash:
                    totals["transactionHashes"].add(transaction_hash)
                if payer and payer in X402_INTERNAL_PAYER_ADDRESSES:
                    totals["internalPayments"] += 1
                    totals["internalRevenue"] += amount
                else:
                    totals["externalPayments"] += 1
                    totals["externalRevenue"] += amount
            if event_type == "x402_challenge":
                totals["challenges"] += 1
            if event_type == "x402_verification_failed":
                totals["verificationFailures"] += 1
            if event_type == "x402_settlement_failed":
                totals["settlementFailures"] += 1
            if event_type == "x402_service_error":
                totals["serviceErrors"] += 1

        current_access = empty_access()
        previous_access = empty_access()
        current_business = empty_business()
        previous_business = empty_business()
        daily_access = {
            (start_date + timedelta(days=offset)).isoformat(): empty_access()
            for offset in range(days)
        }
        daily_business = {
            (start_date + timedelta(days=offset)).isoformat(): empty_business()
            for offset in range(days)
        }
        source_hll: dict[str, bytearray] = {}
        source_requests: dict[str, int] = {}
        for row in traffic_rows:
            traffic_day = str(row["bucket_hour"])[:10]
            target = (
                current_access
                if start <= traffic_day <= end
                else previous_access
            )
            add_access(target, row)
            if traffic_day in daily_access:
                add_access(daily_access[traffic_day], row)
            if (
                start <= traffic_day <= end
                and row["visitor_type"] == "agent"
            ):
                name = row["agent_name"] or "Machine client"
                registers = source_hll.setdefault(name, empty_hll())
                hll_merge(registers, [decode_hll(row["visitor_hll"])])
                source_requests[name] = source_requests.get(name, 0) + int(
                    row["requests"] or 0
                )

        for event in business_events:
            event_day = str(event["occurred_at"])[:10]
            target = (
                current_business
                if start <= event_day <= end
                else previous_business
            )
            add_business(target, event)
            if event_day in daily_business:
                add_business(daily_business[event_day], event)

        x402_status_labels = {
            "x402_challenge": "challenge",
            "x402_payment": "settled",
            "x402_verification_failed": "verification_failed",
            "x402_settlement_failed": "settlement_failed",
            "x402_service_error": "service_error",
        }
        recent_x402_events = []
        for event in reversed(business_events):
            event_day = str(event["occurred_at"])[:10]
            event_type = str(event["event_type"])
            if (
                not start <= event_day <= end
                or event_type not in x402_status_labels
            ):
                continue
            metadata = parse_json(event["metadata"], {})
            payer = str(metadata.get("payer") or "").strip()
            recent_x402_events.append(
                {
                    "id": int(event["id"]),
                    "type": event_type,
                    "status": x402_status_labels[event_type],
                    "occurredAt": event["occurred_at"],
                    "agentName": event["agent_name"] or "Machine client",
                    "articleSlug": event.get("article_slug") or "",
                    "articleTitle": event.get("article_title") or "",
                    "requestId": str(metadata.get("requestId") or ""),
                    "paymentSupplied": bool(
                        metadata.get(
                            "paymentSupplied",
                            event_type
                            in {
                                "x402_payment",
                                "x402_verification_failed",
                                "x402_settlement_failed",
                            },
                        )
                    ),
                    "amountUsd": float(
                        metadata.get(
                            "amountUsd",
                            metadata.get("priceUsd", 0),
                        )
                        or 0
                    ),
                    "network": str(metadata.get("network") or ""),
                    "payer": payer,
                    "payTo": str(metadata.get("payTo") or ""),
                    "transactionHash": str(
                        metadata.get("transactionHash") or ""
                    ),
                    "internal": bool(
                        payer
                        and payer.lower() in X402_INTERNAL_PAYER_ADDRESSES
                    ),
                    "error": str(metadata.get("error") or "")[:300],
                }
            )
            if len(recent_x402_events) == 20:
                break

        daily = [
            {
                "day": day,
                "human_views": hll_count(
                    daily_access[day]["humanHll"]
                ),
                "agent_views": hll_count(
                    daily_access[day]["agentHll"]
                ),
                "human_requests": int(
                    daily_access[day]["humanRequests"]
                ),
                "agent_requests": int(
                    daily_access[day]["agentRequests"]
                ),
                "citations": int(daily_business[day]["citations"]),
                "clicks": int(daily_business[day]["clicks"]),
                "payments": int(daily_business[day]["payments"]),
                "revenue": round(daily_business[day]["revenue"], 6),
            }
            for day in daily_access
        ]
        source_counts = {
            name: hll_count(registers)
            for name, registers in source_hll.items()
        }
        source_total = sum(source_counts.values())
        sources = [
            {
                "name": name,
                "count": count,
                "requests": source_requests.get(name, 0),
                "value": round(count / max(1, source_total) * 100, 1),
            }
            for name, count in sorted(
                source_counts.items(), key=lambda item: item[1], reverse=True
            )[:5]
        ]

        current_values = {
            "human": hll_count(current_access["humanHll"]),
            "agent": hll_count(current_access["agentHll"]),
            "citations": current_business["citations"],
            "revenue": current_business["revenue"],
        }
        previous_values = {
            "human": hll_count(previous_access["humanHll"]),
            "agent": hll_count(previous_access["agentHll"]),
            "citations": previous_business["citations"],
            "revenue": previous_business["revenue"],
        }

        def growth(key: str) -> float:
            current_value = current_values[key]
            previous_value = previous_values[key]
            return (
                round(
                    (current_value - previous_value)
                    / previous_value
                    * 100,
                    1,
                )
                if previous_value
                else 0
            )

        self._json(
            {
                "range": days,
                "rangeKey": range_key,
                "startDate": start,
                "endDate": end,
                "summary": {
                    "humanViews": int(current_values["human"]),
                    "agentViews": int(current_values["agent"]),
                    "humanRequests": int(
                        current_access["humanRequests"]
                    ),
                    "agentRequests": int(
                        current_access["agentRequests"]
                    ),
                    "citations": int(current_business["citations"]),
                    "clicks": int(current_business["clicks"]),
                    "payments": int(current_business["payments"]),
                    "revenue": round(current_business["revenue"], 6),
                    "agentShare": round(
                        (current_values["agent"] or 0)
                        / max(
                            1,
                            current_values["human"]
                            + current_values["agent"],
                        )
                        * 100,
                        1,
                    ),
                    "citationRate": round(
                        (current_business["citations"] or 0)
                        / max(1, current_values["agent"])
                        * 100,
                        1,
                    ),
                },
                "growth": {key: growth(key) for key in ("human", "agent", "citations", "revenue")},
                "daily": daily,
                "agentSources": sources,
                "growthFunnel": growth_summary(business_events, start, end),
                "abTest": {
                    "variantAViews": int(current_access["variantA"]),
                    "variantBViews": int(current_access["variantB"]),
                    "challenges": int(current_business["challenges"]),
                    "unpaidChallengesEstimate": max(
                        0,
                        int(current_business["challenges"])
                        - int(current_business["payments"]),
                    ),
                    "paymentAttempts": int(
                        current_business["paymentAttempts"]
                    ),
                    "verificationFailures": int(
                        current_business["verificationFailures"]
                    ),
                    "settlementFailures": int(
                        current_business["settlementFailures"]
                    ),
                    "serviceErrors": int(
                        current_business["serviceErrors"]
                    ),
                    "payments": int(current_business["payments"]),
                    "conversionRate": round(
                        current_business["payments"]
                        / max(1, current_business["challenges"])
                        * 100,
                        1,
                    ),
                    "paymentSuccessRate": round(
                        current_business["payments"]
                        / max(1, current_business["paymentAttempts"])
                        * 100,
                        1,
                    ),
                    "revenue": round(current_business["revenue"], 6),
                    "averagePayment": round(
                        current_business["revenue"]
                        / max(1, current_business["payments"]),
                        6,
                    ),
                    "internalPayments": int(
                        current_business["internalPayments"]
                    ),
                    "externalPayments": int(
                        current_business["externalPayments"]
                    ),
                    "internalRevenue": round(
                        current_business["internalRevenue"],
                        6,
                    ),
                    "externalRevenue": round(
                        current_business["externalRevenue"],
                        6,
                    ),
                    "uniquePayers": len(current_business["payers"]),
                    "uniquePayees": len(current_business["payees"]),
                    "confirmedTransactions": len(
                        current_business["transactionHashes"]
                    ),
                    "recentEvents": recent_x402_events,
                },
                "dataSource": {
                    "traffic": "cloudfront-standard-logs-v2",
                    "businessEvents": "aurora",
                    "uniqueVisitors": "hll-estimate",
                    "freshness": "CloudFront 日志通常延迟数分钟",
                },
                "content": status_counts,
                "crawlers": {
                    "total": agents["total"] or 0,
                    "running": agents["running"] or 0,
                    "pagesToday": agents["pages"] or 0,
                },
            }
        )

    def _admin_articles(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.slug, a.title, a.status, a.featured, a.author,
                       a.updated_at, a.authority_score, a.citation_count,
                       a.access_model, a.agent_price, c.name category_name
                FROM articles a JOIN categories c ON c.id = a.category_id
                ORDER BY a.updated_at DESC
                """
            ).fetchall()
        self._json(
            [
                {
                    **dict(row),
                    "featured": bool(row["featured"]),
                }
                for row in rows
            ]
        )

    def _admin_article_detail(self, article_id: int) -> None:
        with connection() as conn:
            row = conn.execute(
                """
                SELECT a.*, c.slug category_slug, c.name category_name,
                       c.eyebrow category_eyebrow
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.id = %s
                """,
                (article_id,),
            ).fetchone()
            if not row:
                self._json({"error": "Article not found"}, HTTPStatus.NOT_FOUND)
                return
            sources = conn.execute(
                """
                SELECT publisher, title, url, published_at, source_type
                FROM sources WHERE article_id = %s ORDER BY id
                """,
                (article_id,),
            ).fetchall()
            research = conn.execute(
                """
                SELECT verification_status, verification_json
                FROM research_runs
                WHERE output_article_id = %s
                ORDER BY completed_at DESC NULLS LAST, id DESC
                LIMIT 1
                """,
                (article_id,),
            ).fetchone()
        item = dict(row)
        item["featured"] = bool(item["featured"])
        item["keywords"] = parse_json(item["keywords"], [])
        item["sections"] = parse_json(item.pop("body_json"), [])
        item["sources"] = [dict(source) for source in sources]
        item["verification"] = (
            {
                "status": research["verification_status"],
                **parse_json(research["verification_json"], {}),
            }
            if research
            else {}
        )
        self._json(item)

    def _batch_articles(self, payload: dict) -> None:
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list):
            self._json({"error": "ids must be an array"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            article_ids = sorted(
                {
                    int(article_id)
                    for article_id in raw_ids
                    if not isinstance(article_id, bool) and int(article_id) > 0
                }
            )
        except (TypeError, ValueError):
            self._json({"error": "ids contains an invalid value"}, HTTPStatus.BAD_REQUEST)
            return
        if not article_ids or len(article_ids) > 100:
            self._json(
                {"error": "请选择 1 到 100 篇内容"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        action = str(payload.get("action", "")).strip().lower()
        if action not in {"publish", "review", "delete"}:
            self._json({"error": "Unsupported batch action"}, HTTPStatus.BAD_REQUEST)
            return
        if action == "delete" and payload.get("confirm") is not True:
            self._json(
                {"error": "删除操作需要 confirm=true"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        placeholders = ", ".join(["%s"] * len(article_ids))
        timestamp = utc_now()
        indexing_slugs: list[str] = []
        indexing_categories: list[str] = []
        with connection() as conn:
            existing = conn.execute(
                f"""
                SELECT a.id, a.slug, a.status, c.slug category_slug
                FROM articles a JOIN categories c ON c.id = a.category_id
                WHERE a.id IN ({placeholders})
                FOR UPDATE OF a
                """,
                article_ids,
            ).fetchall()
            existing_ids = [int(row["id"]) for row in existing]
            if not existing_ids:
                self._json({"error": "未找到所选内容"}, HTTPStatus.NOT_FOUND)
                return
            if action in {"review", "delete"} and any(row["status"] == "published" for row in existing):
                self._json({"error": PUBLISHED_PROTECTION_MESSAGE}, HTTPStatus.CONFLICT)
                return
            if action == "publish" and any(row["status"] != "published" for row in existing):
                self._json({"error": REVIEW_REQUIRED_MESSAGE}, HTTPStatus.CONFLICT)
                return
            existing_placeholders = ", ".join(["%s"] * len(existing_ids))
            if action == "delete":
                redirected = conn.execute(
                    f"SELECT source_article_id FROM article_redirects WHERE source_article_id IN ({existing_placeholders}) LIMIT 1",
                    existing_ids,
                ).fetchone()
                if redirected:
                    self._json({"error": REDIRECT_PROTECTION_MESSAGE}, HTTPStatus.CONFLICT)
                    return
                conn.execute(
                    f"""
                    UPDATE research_runs SET output_article_id = NULL
                    WHERE output_article_id IN ({existing_placeholders})
                    """,
                    existing_ids,
                )
                conn.execute(
                    f"""
                    UPDATE crawler_jobs SET article_id = NULL
                    WHERE article_id IN ({existing_placeholders})
                    """,
                    existing_ids,
                )
                conn.execute(
                    f"""
                    UPDATE traffic_events SET article_id = NULL
                    WHERE article_id IN ({existing_placeholders})
                    """,
                    existing_ids,
                )
                conn.execute(
                    f"DELETE FROM articles WHERE id IN ({existing_placeholders})",
                    existing_ids,
                )
            else:
                status = "published" if action == "publish" else "review"
                conn.execute(
                    f"""
                    UPDATE articles SET status = %s, updated_at = %s
                    WHERE id IN ({existing_placeholders})
                    """,
                    [status, timestamp, *existing_ids],
                )
            conn.execute(
                """
                INSERT INTO traffic_events(
                    event_type, visitor_type, agent_name, article_id,
                    occurred_at, metadata
                ) VALUES(%s, 'human', %s, NULL, %s, %s)
                """,
                (
                    f"admin_batch_{action}",
                    self.admin_user.get("username", "administrator"),
                    timestamp,
                    json.dumps(
                        {"articleIds": existing_ids, "count": len(existing_ids)},
                        ensure_ascii=False,
                    ),
                ),
            )
            changes_public_index = action in {"publish", "delete"} or (
                action == "review"
                and any(str(row["status"]) == "published" for row in existing)
            )
            if changes_public_index:
                indexing_slugs = [str(row["slug"]) for row in existing]
                indexing_categories = [
                    str(row["category_slug"]) for row in existing
                ]
        indexing_submitted = submit_indexing(
            slugs=indexing_slugs,
            categories=indexing_categories,
            reason=f"admin_batch_{action}",
        )
        self._json(
            {
                "ok": True,
                "action": action,
                "count": len(existing_ids),
                "articleIds": existing_ids,
                "indexingSubmitted": indexing_submitted,
            }
        )

    def _admin_data_sources(self) -> None:
        with connection() as conn:
            sources = conn.execute(
                """
                SELECT ds.*, c.name category_name
                FROM data_sources ds
                JOIN categories c ON c.slug = ds.category_slug
                ORDER BY ds.status, ds.trust_tier, ds.publisher, ds.name
                """
            ).fetchall()
            assignments = conn.execute(
                """
                SELECT asa.source_id, asa.agent_id, asa.enabled, asa.priority,
                       asa.last_selected_at, asa.selection_count,
                       ca.name agent_name, ca.slug agent_slug, ca.kind agent_kind
                FROM agent_source_assignments asa
                JOIN crawler_agents ca ON ca.id = asa.agent_id
                ORDER BY asa.source_id, asa.priority, ca.id
                """
            ).fetchall()
        by_source: dict[int, list[dict]] = {}
        for row in assignments:
            assignment = dict(row)
            by_source.setdefault(int(assignment["source_id"]), []).append(
                assignment
            )
        result = []
        for row in sources:
            item = dict(row)
            item["respect_robots"] = bool(item["respect_robots"])
            item["config"] = parse_json(item.pop("config_json", "{}"), {})
            item["credentialsConfigured"] = bool(item.get("secret_arn"))
            item["assignments"] = by_source.get(int(item["id"]), [])
            item["agentIds"] = [
                assignment["agent_id"]
                for assignment in item["assignments"]
                if assignment["enabled"]
            ]
            result.append(item)
        self._json(result)

    def _source_values(
        self,
        payload: dict,
        *,
        partial: bool,
    ) -> tuple[dict[str, object], list[int] | None]:
        field_map = {
            "publisher": "publisher",
            "name": "name",
            "url": "url",
            "categorySlug": "category_slug",
            "sourceType": "source_type",
            "ingestionMethod": "ingestion_method",
            "status": "status",
            "trustTier": "trust_tier",
            "maxItems": "max_items",
            "respectRobots": "respect_robots",
            "accessModel": "access_model",
            "secretArn": "secret_arn",
            "notes": "notes",
            "config": "config_json",
        }
        required = {
            "publisher",
            "name",
            "url",
            "categorySlug",
            "sourceType",
            "ingestionMethod",
        }
        if not partial:
            missing = [field for field in required if not str(payload.get(field, "")).strip()]
            if missing:
                raise ValueError(f"缺少必填字段：{', '.join(sorted(missing))}")
        values: dict[str, object] = {}
        for input_name, column in field_map.items():
            if input_name not in payload:
                continue
            value: object = payload[input_name]
            if input_name == "url":
                value = validated_public_https_url(value)
            elif input_name in {
                "publisher",
                "name",
                "categorySlug",
                "sourceType",
                "secretArn",
                "notes",
            }:
                value = str(value or "").strip()
            elif input_name == "ingestionMethod":
                value = str(value or "").strip()
                if value not in SOURCE_METHODS:
                    raise ValueError("不支持的采集方式")
            elif input_name == "status":
                value = str(value or "").strip()
                if value not in SOURCE_STATUSES:
                    raise ValueError("不支持的数据源状态")
            elif input_name == "accessModel":
                value = str(value or "").strip()
                if value not in SOURCE_ACCESS_MODELS:
                    raise ValueError("不支持的访问模式")
            elif input_name == "trustTier":
                value = int(value)
                if not 1 <= value <= 4:
                    raise ValueError("可信等级必须在 1 到 4 之间")
            elif input_name == "maxItems":
                value = int(value)
                if not 1 <= value <= 50:
                    raise ValueError("单次条数必须在 1 到 50 之间")
            elif input_name == "respectRobots":
                if not isinstance(value, bool):
                    raise ValueError("respectRobots 必须是布尔值")
            elif input_name == "config":
                value = json.dumps(
                    normalized_source_config(value),
                    ensure_ascii=False,
                )
            values[column] = value
        secret_arn = str(values.get("secret_arn", ""))
        if secret_arn and not secret_arn.startswith("arn:aws:secretsmanager:"):
            raise ValueError("凭据必须引用 AWS Secrets Manager ARN")
        agent_ids = None
        if "agentIds" in payload:
            if not isinstance(payload["agentIds"], list):
                raise ValueError("agentIds 必须是数组")
            try:
                agent_ids = list(dict.fromkeys(int(item) for item in payload["agentIds"]))
            except (TypeError, ValueError) as error:
                raise ValueError("agentIds 包含无效 Agent ID") from error
            if len(agent_ids) > 50:
                raise ValueError("单个来源最多分配给 50 个 Agent")
        return values, agent_ids

    def _replace_source_assignments(
        self,
        conn,
        source_id: int,
        agent_ids: list[int],
        timestamp: str,
    ) -> None:
        if agent_ids:
            placeholders = ", ".join("%s" for _ in agent_ids)
            existing = conn.execute(
                f"SELECT id FROM crawler_agents WHERE id IN ({placeholders})",
                agent_ids,
            ).fetchall()
            if len(existing) != len(agent_ids):
                raise ValueError("分配列表包含不存在的 Agent")
        conn.execute(
            "DELETE FROM agent_source_assignments WHERE source_id = %s",
            (source_id,),
        )
        for priority, agent_id in enumerate(agent_ids, start=1):
            conn.execute(
                """
                INSERT INTO agent_source_assignments(
                    agent_id, source_id, enabled, priority, created_at, updated_at
                ) VALUES(%s, %s, TRUE, %s, %s, %s)
                """,
                (agent_id, source_id, priority * 10, timestamp, timestamp),
            )

    def _create_data_source(self, payload: dict) -> None:
        try:
            values, agent_ids = self._source_values(payload, partial=False)
            credential = source_credential_payload(
                payload,
                normalized_source_config(payload.get("config") or {}),
            )
        except (TypeError, ValueError) as error:
            self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        timestamp = utc_now()
        values.setdefault("status", "active")
        values.setdefault("trust_tier", 1)
        values.setdefault("max_items", 4)
        values.setdefault("respect_robots", True)
        values.setdefault("access_model", "open")
        values.setdefault("secret_arn", "")
        values.setdefault("notes", "")
        values.setdefault("config_json", "{}")
        config = normalized_source_config(payload.get("config") or {})
        if (
            values["status"] == "active"
            and values["access_model"] == "authenticated"
            and (
                str((config.get("auth") or {}).get("type") or "none") == "none"
                or not (credential or values["secret_arn"])
            )
        ):
            self._json(
                {"error": "启用认证来源前必须选择认证方式并配置 Secret"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        values["created_at"] = timestamp
        values["updated_at"] = timestamp
        columns = list(values)
        placeholders = ", ".join("%s" for _ in columns)
        try:
            with connection() as conn:
                source_id = conn.execute(
                    f"""
                    INSERT INTO data_sources({", ".join(columns)})
                    VALUES({placeholders})
                    RETURNING id
                    """,
                    [values[column] for column in columns],
                ).fetchone()["id"]
                if credential:
                    secret_arn = put_source_secret(
                        int(source_id),
                        str(values.get("secret_arn") or ""),
                        credential,
                    )
                    conn.execute(
                        "UPDATE data_sources SET secret_arn = %s WHERE id = %s",
                        (secret_arn, source_id),
                    )
                self._replace_source_assignments(
                    conn,
                    int(source_id),
                    agent_ids or [],
                    timestamp,
                )
        except ValueError as error:
            self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as error:
            if "unique" in str(error).lower() or "duplicate" in str(error).lower():
                self._json({"error": "该 URL 已存在于数据源注册中心"}, HTTPStatus.CONFLICT)
                return
            raise
        self._json(
            {
                "ok": True,
                "sourceId": source_id,
                "credentialsConfigured": bool(
                    credential or values.get("secret_arn")
                ),
            },
            HTTPStatus.CREATED,
        )

    def _update_data_source(self, source_id: int, payload: dict) -> None:
        try:
            values, agent_ids = self._source_values(payload, partial=True)
        except (TypeError, ValueError) as error:
            self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if (
            not values
            and agent_ids is None
            and "credential" not in payload
            and not payload.get("removeCredential")
        ):
            self._json({"error": "没有可更新字段"}, HTTPStatus.BAD_REQUEST)
            return
        timestamp = utc_now()
        try:
            with connection() as conn:
                source = conn.execute(
                    """
                    SELECT id, status, access_model, secret_arn, config_json
                    FROM data_sources WHERE id = %s
                    """,
                    (source_id,),
                ).fetchone()
                if not source:
                    self._json({"error": "数据源不存在"}, HTTPStatus.NOT_FOUND)
                    return
                config = normalized_source_config(
                    payload.get("config")
                    if "config" in payload
                    else parse_json(source["config_json"], {})
                )
                credential = source_credential_payload(payload, config)
                if payload.get("removeCredential"):
                    values["secret_arn"] = ""
                elif credential:
                    values["secret_arn"] = put_source_secret(
                        source_id,
                        str(
                            values.get("secret_arn")
                            or source["secret_arn"]
                            or ""
                        ),
                        credential,
                    )
                credentials_configured = bool(
                    values["secret_arn"]
                    if "secret_arn" in values
                    else source["secret_arn"]
                )
                effective_status = str(values.get("status") or source["status"])
                effective_access_model = str(
                    values.get("access_model") or source["access_model"]
                )
                if (
                    effective_status == "active"
                    and effective_access_model == "authenticated"
                    and (
                        str((config.get("auth") or {}).get("type") or "none")
                        == "none"
                        or not credentials_configured
                    )
                ):
                    raise ValueError(
                        "启用认证来源前必须选择认证方式并配置 Secret"
                    )
                if values:
                    values["updated_at"] = timestamp
                    assignments = ", ".join(
                        f"{column} = %s" for column in values
                    )
                    conn.execute(
                        f"UPDATE data_sources SET {assignments} WHERE id = %s",
                        [*values.values(), source_id],
                    )
                if agent_ids is not None:
                    self._replace_source_assignments(
                        conn,
                        source_id,
                        agent_ids,
                        timestamp,
                    )
        except ValueError as error:
            self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as error:
            if "unique" in str(error).lower() or "duplicate" in str(error).lower():
                self._json({"error": "该 URL 已存在于数据源注册中心"}, HTTPStatus.CONFLICT)
                return
            raise
        self._json(
            {
                "ok": True,
                "sourceId": source_id,
                "credentialsConfigured": credentials_configured,
            }
        )

    def _delete_data_source(self, source_id: int) -> None:
        with connection() as conn:
            cursor = conn.execute(
                "DELETE FROM data_sources WHERE id = %s",
                (source_id,),
            )
            if cursor.rowcount == 0:
                self._json({"error": "数据源不存在"}, HTTPStatus.NOT_FOUND)
                return
        self._json({"ok": True, "sourceId": source_id})

    def _test_data_source(self, source_id: int) -> None:
        try:
            result = run_registered_source_test(source_id)
        except ValueError as error:
            self._json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            return
        self._json(
            result,
            HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_GATEWAY,
        )

    def _test_all_data_sources(self, payload: dict) -> None:
        raw_source_ids = payload.get("sourceIds")
        if raw_source_ids is not None:
            if not isinstance(raw_source_ids, list):
                self._json(
                    {"error": "sourceIds 必须是数组"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            try:
                requested_ids = list(
                    dict.fromkeys(int(item) for item in raw_source_ids)
                )
            except (TypeError, ValueError):
                self._json(
                    {"error": "sourceIds 包含无效 ID"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
        else:
            requested_ids = []
        with connection() as conn:
            if requested_ids:
                placeholders = ", ".join("%s" for _ in requested_ids)
                rows = conn.execute(
                    f"""
                    SELECT id FROM data_sources
                    WHERE id IN ({placeholders})
                    ORDER BY id
                    """,
                    requested_ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM data_sources ORDER BY id"
                ).fetchall()
        source_ids = [int(row["id"]) for row in rows]
        if not source_ids:
            self._json(
                {"error": "没有可测试的数据源"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        started, state = start_source_test_batch(source_ids)
        self._json(
            {
                "accepted": started,
                **state,
            },
            HTTPStatus.ACCEPTED,
        )

    def _admin_crawlers(self) -> None:
        with connection() as conn:
            rows = conn.execute("SELECT * FROM crawler_agents ORDER BY id").fetchall()
            source_rows = conn.execute(
                """
                SELECT asa.agent_id, ds.id source_id, ds.name, ds.status,
                       ds.access_model
                FROM agent_source_assignments asa
                JOIN data_sources ds ON ds.id = asa.source_id
                WHERE asa.enabled = TRUE
                ORDER BY asa.agent_id, asa.priority, ds.id
                """
            ).fetchall()
        sources_by_agent: dict[int, list[dict]] = {}
        for source in source_rows:
            item = dict(source)
            sources_by_agent.setdefault(int(item["agent_id"]), []).append(item)
        schedule_states = eventbridge_schedule_states(
            [str(row["slug"]) for row in rows]
        )
        result = []
        for row in rows:
            item = dict(row)
            try:
                schedule_details = normalize_crawler_schedule(item["schedule"])
            except ValueError:
                schedule_details = {
                    "schedule": item["schedule"],
                    "eventbridgeExpression": "",
                    "label": item["schedule"],
                }
            item["industries"] = parse_json(item["industries"], [])
            item["config"] = parse_json(item["config_json"], {})
            item["dataSources"] = sources_by_agent.get(int(item["id"]), [])
            item["sourceCount"] = len(
                [
                    source
                    for source in item["dataSources"]
                    if source["status"] == "active"
                ]
            )
            item["scheduleLabel"] = schedule_details["label"]
            item["eventbridge"] = (
                {
                    "scheduleName": f"geo-{item['slug']}",
                    "state": schedule_states.get(
                        f"geo-{item['slug']}", "UNKNOWN"
                    ),
                    "group": SCHEDULER_GROUP,
                    "scheduleExpression": schedule_details[
                        "eventbridgeExpression"
                    ],
                    "timezone": "UTC",
                }
                if USE_AURORA_DATA_API
                else None
            )
            result.append(item)
        self._json(
            result
        )

    def _admin_jobs(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT j.*, a.name agent_name, a.kind agent_kind
                FROM crawler_jobs j JOIN crawler_agents a ON a.id = j.agent_id
                ORDER BY j.started_at DESC LIMIT 20
                """
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["toolTrace"] = parse_json(item.pop("tool_trace_json", "{}"), {})
            result.append(item)
        self._json(result)

    def _admin_research(self) -> None:
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            runs = read_research_rows(
                conn,
                """
                SELECT r.*, a.name agent_name, a.kind agent_kind,
                       o.title article_title, o.slug article_slug,
                       o.status article_status,
                       CASE
                           WHEN octet_length(o.body_json) <= 20000
                           THEN o.body_json
                           ELSE '[]'
                       END body_json,
                       (
                           SELECT COUNT(*)
                           FROM research_evidence e
                           WHERE e.run_id = r.id
                       ) evidence_count
                FROM research_runs r
                JOIN crawler_agents a ON a.id = r.agent_id
                LEFT JOIN articles o ON o.id = r.output_article_id
                ORDER BY r.started_at DESC, r.id DESC LIMIT 20
                """,
                order_by="started_at DESC, id DESC",
            )
            result = []
            for run in runs:
                item = dict(run)
                item["analysisProcess"] = parse_json(
                    item.pop("analysis_process_json"), []
                )
                item["toolTrace"] = parse_json(item.pop("tool_trace_json"), {})
                item["verification"] = parse_json(
                    item.pop("verification_json"), {}
                )
                item["sections"] = parse_json(item.pop("body_json"), [])
                evidence_rows = read_research_rows(
                    conn,
                    """
                    SELECT id, publisher, title, url, published_at, retrieved_at,
                           source_type, content_excerpt
                    FROM research_evidence
                    WHERE run_id = %s
                    """,
                    (run["id"],),
                    order_by="id",
                )
                item["evidence"] = [
                    {key: value for key, value in evidence.items() if key != "id"}
                    for evidence in evidence_rows
                ]
                result.append(item)
        self._json(result)

    def _admin_research_detail(self, run_id: int) -> None:
        with connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            runs = read_research_rows(
                conn,
                """
                SELECT r.*, a.name agent_name, a.kind agent_kind,
                       o.title article_title, o.slug article_slug,
                       o.status article_status,
                       CASE
                           WHEN octet_length(o.body_json) <= 200000
                           THEN o.body_json
                           ELSE '[]'
                       END body_json
                FROM research_runs r
                JOIN crawler_agents a ON a.id = r.agent_id
                LEFT JOIN articles o ON o.id = r.output_article_id
                WHERE r.id = %s
                """,
                (run_id,),
                order_by="id",
            )
            if not runs:
                self._json({"error": "Research run not found"}, HTTPStatus.NOT_FOUND)
                return
            item = runs[0]
            item["analysisProcess"] = parse_json(
                item.pop("analysis_process_json"), []
            )
            item["toolTrace"] = parse_json(item.pop("tool_trace_json"), {})
            item["verification"] = parse_json(item.pop("verification_json"), {})
            item["sections"] = parse_json(item.pop("body_json"), [])
            evidence_rows = read_research_rows(
                conn,
                """
                SELECT id, publisher, title, url, published_at, retrieved_at,
                       source_type, content_excerpt
                FROM research_evidence WHERE run_id = %s
                """,
                (run_id,),
                order_by="id",
            )
            item["evidence"] = []
            for evidence in evidence_rows:
                payloads = read_research_rows(
                    conn,
                    (
                        "SELECT id, "
                        + EVIDENCE_DATA_SQL
                        + " AS data_json "
                        "FROM research_evidence WHERE id = %s"
                    ),
                    (evidence.pop("id"),),
                    order_by="id",
                )
                payload = payloads[0] if payloads else None
                evidence["data"] = parse_json(
                    payload["data_json"] if payload else "{}", {}
                )
                item["evidence"].append(evidence)
        self._json(item)

    def _admin_events(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                """
                SELECT e.*, a.title article_title
                FROM traffic_events e LEFT JOIN articles a ON a.id = e.article_id
                ORDER BY e.occurred_at DESC LIMIT 30
                """
            ).fetchall()
        self._json(
            [{**dict(row), "metadata": parse_json(row["metadata"], {})} for row in rows]
        )

    def _admin_settings(self) -> None:
        with connection() as conn:
            rows = conn.execute(
                "SELECT key, value, value_type, updated_at FROM app_settings ORDER BY key"
            ).fetchall()
        settings = {}
        for row in rows:
            value: object = row["value"]
            if row["value_type"] == "boolean":
                value = row["value"].lower() == "true"
            elif row["value_type"] == "integer":
                value = int(row["value"])
            settings[row["key"]] = {
                "value": value,
                "type": row["value_type"],
                "updatedAt": row["updated_at"],
            }
        self._json(settings)

    def _create_article(self, payload: dict) -> None:
        title = str(payload.get("title", "")).strip()
        category_slug = str(payload.get("categorySlug", "")).strip()
        author = str(payload.get("author", "")).strip()
        dek = str(payload.get("dek", "")).strip()
        if not all((title, category_slug, author, dek)):
            self._json(
                {"error": "title, categorySlug, author and dek are required"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        requested_slug = str(payload.get("slug", "")).strip().lower()
        slug = re.sub(r"[^a-z0-9-]+", "-", requested_slug).strip("-")
        if not slug:
            slug = f"research-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        status = payload.get("status", "draft")
        if status == "published":
            self._json({"error": REVIEW_REQUIRED_MESSAGE}, HTTPStatus.CONFLICT)
            return
        if status not in {"draft", "review", "published"}:
            status = "draft"
        now = utc_now()
        summary = str(payload.get("summary") or dek)
        sections = payload.get("sections")
        if not isinstance(sections, list) or not sections:
            sections = [
                {
                    "type": "lead",
                    "heading": "研究摘要",
                    "paragraphs": [summary],
                }
            ]
        with connection() as conn:
            category = conn.execute(
                "SELECT id FROM categories WHERE slug = %s", (category_slug,)
            ).fetchone()
            if not category:
                self._json({"error": "Category not found"}, HTTPStatus.BAD_REQUEST)
                return
            existing = conn.execute(
                "SELECT id FROM articles WHERE slug = %s", (slug,)
            ).fetchone()
            if existing:
                self._json({"error": "Slug already exists"}, HTTPStatus.CONFLICT)
                return
            article_id = conn.execute(
                """
                INSERT INTO articles(
                    category_id, slug, title, dek, summary, author, author_role,
                    read_minutes, published_at, updated_at, status, featured,
                    hero_style, authority_score, citation_count, access_model,
                    agent_price, keywords, body_json
                ) VALUES(
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE,
                    %s, %s, 0, %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    category["id"],
                    slug,
                    title,
                    dek,
                    summary,
                    author,
                    str(payload.get("authorRole") or "研究分析师"),
                    int(payload.get("readMinutes") or 6),
                    now,
                    now,
                    status,
                    str(payload.get("heroStyle") or "evidence"),
                    int(payload.get("authorityScore") or 70),
                    str(payload.get("accessModel") or "open"),
                    float(payload.get("agentPrice") or 0),
                    json.dumps(payload.get("keywords") or [], ensure_ascii=False),
                    json.dumps(sections, ensure_ascii=False),
                ),
            ).fetchone()["id"]
        indexing_submitted = (
            submit_indexing(
                slugs=[slug],
                categories=[category_slug],
                reason="admin_create_published",
            )
            if status == "published"
            else False
        )
        self._json(
            {
                "ok": True,
                "articleId": article_id,
                "slug": slug,
                "status": status,
                "indexingSubmitted": indexing_submitted,
            },
            HTTPStatus.CREATED,
        )

    def _update_article(self, article_id: int, payload: dict) -> None:
        allowed = {"status", "featured", "access_model", "agent_price"}
        updates = {key: value for key, value in payload.items() if key in allowed}
        if not updates:
            self._json({"error": "No supported fields"}, HTTPStatus.BAD_REQUEST)
            return
        updates["updated_at"] = utc_now()
        columns = ", ".join(f"{key} = %s" for key in updates)
        article = None
        previous_status = None
        with connection() as conn:
            previous = conn.execute(
                "SELECT status FROM articles WHERE id = %s FOR UPDATE",
                (article_id,),
            ).fetchone()
            previous_status = str(previous["status"]) if previous else None
            if previous_status == "published" and updates.get("status", "published") != "published":
                self._json({"error": PUBLISHED_PROTECTION_MESSAGE}, HTTPStatus.CONFLICT)
                return
            if previous_status and previous_status != "published" and updates.get("status") == "published":
                self._json({"error": REVIEW_REQUIRED_MESSAGE}, HTTPStatus.CONFLICT)
                return
            cursor = conn.execute(
                f"""
                UPDATE articles SET {columns} WHERE id = %s
                RETURNING slug, status, category_id
                """,
                [*updates.values(), article_id],
            )
            article = cursor.fetchone()
            if not article:
                self._json({"error": "Article not found"}, HTTPStatus.NOT_FOUND)
                return
            category = conn.execute(
                "SELECT slug FROM categories WHERE id = %s",
                (article["category_id"],),
            ).fetchone()
        indexing_submitted = (
            submit_indexing(
                slugs=[str(article["slug"])],
                categories=[str(category["slug"])],
                reason=(
                    "admin_update_published"
                    if article["status"] == "published"
                    else "admin_unpublish"
                ),
            )
            if article["status"] == "published" or previous_status == "published"
            else False
        )
        self._json(
            {
                "ok": True,
                "articleId": article_id,
                "updated": updates,
                "indexingSubmitted": indexing_submitted,
            }
        )

    def _update_crawler(self, crawler_id: int, payload: dict) -> None:
        has_status = "status" in payload
        has_schedule = "schedule" in payload
        if not has_status and not has_schedule:
            self._json(
                {"error": "status or schedule is required"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        status = payload.get("status") if has_status else None
        if has_status and status not in {"running", "paused", "idle"}:
            self._json({"error": "Invalid status"}, HTTPStatus.BAD_REQUEST)
            return
        schedule_details = None
        if has_schedule:
            try:
                schedule_details = normalize_crawler_schedule(
                    payload.get("schedule")
                )
            except ValueError as error:
                self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
                return
        with connection() as conn:
            crawler = conn.execute(
                "SELECT slug, status, schedule FROM crawler_agents WHERE id = %s",
                (crawler_id,),
            ).fetchone()
            if not crawler:
                self._json({"error": "Crawler not found"}, HTTPStatus.NOT_FOUND)
                return
        try:
            scheduler_result = sync_eventbridge_schedule(
                crawler["slug"],
                status=status if has_status else None,
                schedule_expression=(
                    schedule_details["eventbridgeExpression"]
                    if schedule_details
                    else None
                ),
            )
        except Exception as error:
            self._json(
                {
                    "error": "EventBridge schedule update failed",
                    "detail": str(error),
                },
                HTTPStatus.BAD_GATEWAY,
            )
            return
        next_status = status if has_status else crawler["status"]
        next_schedule = (
            schedule_details["schedule"]
            if schedule_details
            else crawler["schedule"]
        )
        with connection() as conn:
            cursor = conn.execute(
                """
                UPDATE crawler_agents SET status = %s, schedule = %s
                WHERE id = %s
                """,
                (next_status, next_schedule, crawler_id),
            )
            if cursor.rowcount == 0:
                self._json({"error": "Crawler not found"}, HTTPStatus.NOT_FOUND)
                return
        self._json(
            {
                "ok": True,
                "crawlerId": crawler_id,
                "status": next_status,
                "schedule": next_schedule,
                "scheduleLabel": (
                    schedule_details["label"]
                    if schedule_details
                    else normalize_crawler_schedule(next_schedule)["label"]
                ),
                "eventbridge": scheduler_result,
                "eventbridgeState": (
                    scheduler_result["state"] if scheduler_result else None
                ),
            }
        )

    def _update_setting(self, key: str, payload: dict) -> None:
        if "value" not in payload:
            self._json({"error": "value is required"}, HTTPStatus.BAD_REQUEST)
            return
        with connection() as conn:
            current = conn.execute(
                "SELECT value_type FROM app_settings WHERE key = %s", (key,)
            ).fetchone()
            if not current:
                self._json({"error": "Setting not found"}, HTTPStatus.NOT_FOUND)
                return
            value = payload["value"]
            if current["value_type"] == "boolean":
                if not isinstance(value, bool):
                    self._json({"error": "Invalid boolean"}, HTTPStatus.BAD_REQUEST)
                    return
                value = "true" if value else "false"
            elif current["value_type"] == "integer":
                try:
                    value = str(int(value))
                except (TypeError, ValueError):
                    self._json({"error": "Invalid integer"}, HTTPStatus.BAD_REQUEST)
                    return
            else:
                value = str(value)
            conn.execute(
                "UPDATE app_settings SET value = %s, updated_at = %s WHERE key = %s",
                (value, utc_now(), key),
            )
        self._json({"ok": True, "key": key, "value": payload["value"]})

    def _run_crawler(self, crawler_id: int, payload: dict) -> None:
        now = utc_now()
        with connection() as conn:
            crawler = conn.execute(
                "SELECT id, name, slug FROM crawler_agents WHERE id = %s", (crawler_id,)
            ).fetchone()
            if not crawler:
                self._json({"error": "Crawler not found"}, HTTPStatus.NOT_FOUND)
                return
        if USE_AURORA_DATA_API:
            try:
                result = invoke_crawler_bridge(
                    crawler["slug"],
                    allow_payment=bool(payload.get("allowPayment")),
                    force_analysis=bool(payload.get("forceAnalysis")),
                )
            except Exception as error:
                self._json(
                    {"error": "AgentCore invocation failed", "detail": str(error)},
                    HTTPStatus.BAD_GATEWAY,
                )
                return
            runtime_result = result.get("result", {})
            self._json(
                {
                    "ok": True,
                    "jobId": runtime_result.get("jobId"),
                    "dispatchId": runtime_result.get("dispatchId"),
                    "agent": crawler["name"],
                    "message": runtime_result.get(
                        "message", "AgentCore Runtime 已接收后台任务"
                    ),
                    "runtimeSessionId": result.get("runtimeSessionId"),
                },
                HTTPStatus.ACCEPTED,
            )
            return
        with connection() as conn:
            job_id = conn.execute(
                """
                INSERT INTO crawler_jobs(agent_id, status, started_at, documents, message)
                VALUES(%s, 'running', %s, 0, '已写入 PostgreSQL 任务队列')
                RETURNING id
                """,
                (crawler_id, now),
            ).fetchone()["id"]
            conn.execute(
                "UPDATE crawler_agents SET status = 'running', last_run = %s WHERE id = %s",
                (now, crawler_id),
            )
        self._json(
            {
                "ok": True,
                "jobId": job_id,
                "agent": crawler["name"],
                "message": "任务已写入 PostgreSQL 队列",
            },
            HTTPStatus.ACCEPTED,
        )

    def _run_all_crawlers(self) -> None:
        now = utc_now()
        jobs = []
        with connection() as conn:
            crawlers = conn.execute(
                "SELECT id, name, slug FROM crawler_agents WHERE status != 'paused'"
            ).fetchall()
        if USE_AURORA_DATA_API:
            for crawler in crawlers:
                try:
                    result = invoke_crawler_bridge(crawler["slug"], asynchronous=True)
                    jobs.append(
                        {
                            "agent": crawler["name"],
                            "submitted": result["submitted"],
                        }
                    )
                except Exception as error:
                    jobs.append(
                        {
                            "agent": crawler["name"],
                            "submitted": False,
                            "error": str(error),
                        }
                    )
            self._json({"ok": True, "jobs": jobs}, HTTPStatus.ACCEPTED)
            return
        with connection() as conn:
            for crawler in crawlers:
                job_id = conn.execute(
                    """
                    INSERT INTO crawler_jobs(agent_id, status, started_at, documents, message)
                    VALUES(%s, 'running', %s, 0, '批量增量抓取')
                    RETURNING id
                    """,
                    (crawler["id"], now),
                ).fetchone()["id"]
                jobs.append({"jobId": job_id, "agent": crawler["name"]})
            conn.execute(
                "UPDATE crawler_agents SET status = 'running', last_run = %s WHERE status != 'paused'",
                (now,),
            )
        self._json({"ok": True, "jobs": jobs}, HTTPStatus.ACCEPTED)

    def _require_admin(self) -> bool:
        user = self._current_admin()
        if user:
            self.admin_user = user
            return True
        if ALLOW_ADMIN_KEY and secrets.compare_digest(
            self.headers.get("X-Admin-Key", ""),
            ADMIN_KEY,
        ):
            self.admin_user = {
                "id": 0,
                "username": "service-key",
                "display_name": "Service API Key",
                "role": "service",
            }
            return True
        self._json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
        return False

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, json.JSONDecodeError):
            return {}

    def _json(
        self,
        payload,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(i18n.payload(payload), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if not extra_headers or not any(
            key.lower() == "cache-control" for key in extra_headers
        ):
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _html(
        self,
        payload: str,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._text(
            i18n.markup(payload),
            status,
            content_type="text/html; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _xml(
        self,
        payload: str,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        content_type: str = "application/xml; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._text(
            payload,
            status,
            content_type=content_type,
            extra_headers=extra_headers,
        )

    def _text(
        self,
        payload: str,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not extra_headers or not any(
            key.lower() == "cache-control" for key in extra_headers
        ):
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _send_instructions(
        self,
        instructions,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        payload = instructions.body
        if instructions.is_html:
            body = (
                payload.encode("utf-8")
                if isinstance(payload, str)
                else bytes(payload or b"")
            )
            content_type = "text/html; charset=utf-8"
        else:
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        self.send_response(instructions.status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in instructions.headers.items():
            if key.lower() not in {"content-type", "content-length"}:
                self.send_header(key, value)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[geo-api] {self.address_string()} - {fmt % args}")


init_db()
