from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row

from .data_api import DataApiConnection


DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://geo:geo_dev_password@127.0.0.1:55432/geo",
)
USE_AURORA_DATA_API = os.environ.get("AWS_DATA_API", "").lower() in {"1", "true", "yes"}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def connection() -> Iterator[Any]:
    conn = (
        DataApiConnection()
        if USE_AURORA_DATA_API
        else psycopg.connect(DATABASE_URL, row_factory=dict_row)
    )
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id BIGSERIAL PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    eyebrow TEXT NOT NULL,
    description TEXT NOT NULL,
    accent TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS articles (
    id BIGSERIAL PRIMARY KEY,
    category_id BIGINT NOT NULL REFERENCES categories(id),
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    dek TEXT NOT NULL,
    summary TEXT NOT NULL,
    author TEXT NOT NULL,
    author_role TEXT NOT NULL,
    read_minutes INTEGER NOT NULL,
    published_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('draft', 'review', 'published')),
    featured BOOLEAN NOT NULL DEFAULT FALSE,
    hero_style TEXT NOT NULL,
    authority_score INTEGER NOT NULL,
    citation_count INTEGER NOT NULL DEFAULT 0,
    access_model TEXT NOT NULL DEFAULT 'open',
    agent_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    keywords TEXT NOT NULL,
    body_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id BIGSERIAL PRIMARY KEY,
    article_id BIGINT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    publisher TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    source_type TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawler_agents (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    industries TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running', 'paused', 'idle', 'error')),
    schedule TEXT NOT NULL,
    last_run TEXT,
    pages_today INTEGER NOT NULL DEFAULT 0,
    success_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
    cost_per_doc DOUBLE PRECISION NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS data_sources (
    id BIGSERIAL PRIMARY KEY,
    publisher TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    category_slug TEXT NOT NULL REFERENCES categories(slug),
    source_type TEXT NOT NULL,
    ingestion_method TEXT NOT NULL
        CHECK(ingestion_method IN ('feed', 'web', 'browser', 'api', 'timeseries', 'x402')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'paused', 'error')),
    trust_tier INTEGER NOT NULL DEFAULT 1 CHECK(trust_tier BETWEEN 1 AND 4),
    max_items INTEGER NOT NULL DEFAULT 4 CHECK(max_items BETWEEN 1 AND 50),
    respect_robots BOOLEAN NOT NULL DEFAULT TRUE,
    access_model TEXT NOT NULL DEFAULT 'open'
        CHECK(access_model IN ('open', 'authenticated', 'x402')),
    secret_arn TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    last_tested_at TEXT,
    last_test_status TEXT CHECK(last_test_status IN ('success', 'failed')),
    last_test_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_source_assignments (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES crawler_agents(id) ON DELETE CASCADE,
    source_id BIGINT NOT NULL REFERENCES data_sources(id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    priority INTEGER NOT NULL DEFAULT 100,
    last_selected_at TEXT,
    selection_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(agent_id, source_id)
);

CREATE TABLE IF NOT EXISTS crawler_jobs (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES crawler_agents(id),
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'completed', 'failed')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    documents INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    research_run_id BIGINT,
    article_id BIGINT REFERENCES articles(id),
    tool_trace_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS research_runs (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES crawler_agents(id),
    job_id BIGINT REFERENCES crawler_jobs(id),
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'skipped', 'failed')),
    category_slug TEXT NOT NULL,
    topic TEXT NOT NULL,
    evidence_hash TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    model_id TEXT,
    analysis_process_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    output_article_id BIGINT REFERENCES articles(id),
    error_message TEXT NOT NULL DEFAULT '',
    tool_trace_json TEXT NOT NULL DEFAULT '{}',
    verification_status TEXT NOT NULL DEFAULT 'pending',
    verification_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS research_evidence (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES research_runs(id) ON DELETE CASCADE,
    publisher TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    source_type TEXT NOT NULL,
    content_excerpt TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS crawler_artifacts (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES crawler_agents(id),
    source_hash TEXT NOT NULL,
    crawl_style TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    source_code TEXT NOT NULL,
    test_plan TEXT NOT NULL DEFAULT '',
    safety_notes_json TEXT NOT NULL DEFAULT '[]',
    usage_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_used_at TEXT,
    UNIQUE(agent_id, source_hash)
);

ALTER TABLE crawler_jobs ADD COLUMN IF NOT EXISTS research_run_id BIGINT;
ALTER TABLE crawler_jobs ADD COLUMN IF NOT EXISTS article_id BIGINT REFERENCES articles(id);
ALTER TABLE crawler_jobs ADD COLUMN IF NOT EXISTS tool_trace_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS tool_trace_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS verification_status TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS verification_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE agent_source_assignments ADD COLUMN IF NOT EXISTS last_selected_at TEXT;
ALTER TABLE agent_source_assignments ADD COLUMN IF NOT EXISTS selection_count INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS analytics_daily (
    day TEXT PRIMARY KEY,
    human_views INTEGER NOT NULL,
    agent_views INTEGER NOT NULL,
    citations INTEGER NOT NULL,
    clicks INTEGER NOT NULL,
    payments INTEGER NOT NULL,
    revenue DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS traffic_events (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    visitor_type TEXT NOT NULL,
    agent_name TEXT,
    article_id BIGINT REFERENCES articles(id),
    occurred_at TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS traffic_hourly (
    bucket_hour TEXT NOT NULL,
    visitor_type TEXT NOT NULL CHECK(visitor_type IN ('human', 'agent')),
    agent_name TEXT NOT NULL DEFAULT '',
    path_group TEXT NOT NULL,
    article_slug TEXT NOT NULL DEFAULT '',
    access_variant TEXT NOT NULL DEFAULT '',
    requests BIGINT NOT NULL DEFAULT 0,
    successful_requests BIGINT NOT NULL DEFAULT 0,
    bytes_sent BIGINT NOT NULL DEFAULT 0,
    visitor_hll TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(
        bucket_hour, visitor_type, agent_name, path_group,
        article_slug, access_variant
    )
);

CREATE TABLE IF NOT EXISTS traffic_log_objects (
    object_key TEXT PRIMARY KEY,
    bucket_name TEXT NOT NULL,
    etag TEXT NOT NULL DEFAULT '',
    record_count INTEGER NOT NULL DEFAULT 0,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    value_type TEXT NOT NULL DEFAULT 'boolean',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_users (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'administrator',
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    password_iterations INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'disabled')),
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    last_login TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    ip_address TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_articles_category ON articles(category_id);
CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_sources_article ON sources(article_id);
CREATE INDEX IF NOT EXISTS idx_data_sources_status ON data_sources(status);
CREATE INDEX IF NOT EXISTS idx_data_sources_category ON data_sources(category_slug);
CREATE INDEX IF NOT EXISTS idx_agent_source_agent ON agent_source_assignments(agent_id);
CREATE INDEX IF NOT EXISTS idx_agent_source_source ON agent_source_assignments(source_id);
CREATE INDEX IF NOT EXISTS idx_events_occurred ON traffic_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_traffic_hourly_bucket
    ON traffic_hourly(bucket_hour);
CREATE INDEX IF NOT EXISTS idx_research_runs_started ON research_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_research_evidence_run ON research_evidence(run_id);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_user ON admin_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires ON admin_sessions(expires_at);
"""


CATEGORIES = [
    {
        "slug": "ai",
        "name": "AI 行业动向",
        "eyebrow": "ARTIFICIAL INTELLIGENCE",
        "description": (
            "追踪 AI 大模型、推理系统与算力产业动态，"
            "结合一手资料分析技术进展、商业影响和关键风险。"
        ),
        "accent": "#5D7CFF",
        "sort_order": 1,
    },
    {
        "slug": "agent",
        "name": "Agent 技术",
        "eyebrow": "AGENT SYSTEMS",
        "description": (
            "聚焦 AI Agent 运行时、工具调用、协议、身份、记忆、安全治理与机器支付，"
            "基于官方文档和实测证据，分析 Agent 系统的工程进展、落地约束与商业机会。"
        ),
        "accent": "#13A691",
        "sort_order": 2,
    },
    {
        "slug": "cloud",
        "name": "云计算",
        "eyebrow": "CLOUD INFRASTRUCTURE",
        "description": (
            "跟踪 AWS、Azure、Google Cloud 及中国云厂商的新服务与平台战略，"
            "分析 AI 基础设施、数据平台和混合云架构的能力差异、成本结构与企业采用影响。"
        ),
        "accent": "#3C8BCE",
        "sort_order": 3,
    },
    {
        "slug": "commerce",
        "name": "电商与媒体",
        "eyebrow": "COMMERCE + MEDIA",
        "description": (
            "跟踪 Amazon、Alibaba、Temu、SHEIN 等平台及主流媒体的 AI 应用，"
            "分析智能购物、内容分发、广告、支付与 Agent 商业模式的真实进展和产业影响。"
        ),
        "accent": "#C66A52",
        "sort_order": 4,
    },
    {
        "slug": "finance",
        "name": "金融市场",
        "eyebrow": "MARKETS + CAPITAL",
        "description": (
            "结合监管披露、宏观指标和跨市场数据，研究全球科技股、中国 A 股、"
            "证券市场与加密资产，区分事实、推断和观点，给出可验证的市场判断与风险边界。"
        ),
        "accent": "#A6782A",
        "sort_order": 5,
    },
]

CATEGORY_DESCRIPTION_UPGRADES = {
    "ai": (
        "追踪基础模型、推理系统和产业格局的关键变化。",
        "持续追踪全球与中国基础模型、推理系统、算力基础设施和 AI 产业竞争格局，"
        "结合厂商发布、学术论文与市场数据，分析技术变化、商业影响和关键风险。",
    ),
    "agent": ("深入运行时、工具、身份、记忆和机器支付基础设施。",),
    "cloud": ("解读云厂商新服务、平台战略与基础设施经济性。",),
    "commerce": ("观察 AI 如何改变内容分发、购买决策和商业模式。",),
    "finance": ("提供数据驱动的科技产业与证券市场研究框架。",),
}


def article(
    slug: str,
    category: str,
    title: str,
    dek: str,
    summary: str,
    author: str,
    role: str,
    read_minutes: int,
    published_at: str,
    hero_style: str,
    authority: int,
    citations: int,
    keywords: list[str],
    sections: list[dict],
    sources: list[tuple[str, str, str, str, str]],
    *,
    featured: bool = False,
    access_model: str = "open",
    price: float = 0,
    status: str = "published",
) -> dict:
    return {
        "slug": slug,
        "category": category,
        "title": title,
        "dek": dek,
        "summary": summary,
        "author": author,
        "author_role": role,
        "read_minutes": read_minutes,
        "published_at": published_at,
        "updated_at": published_at,
        "status": status,
        "featured": featured,
        "hero_style": hero_style,
        "authority_score": authority,
        "citation_count": citations,
        "access_model": access_model,
        "agent_price": price,
        "keywords": json.dumps(keywords, ensure_ascii=False),
        "body_json": json.dumps(sections, ensure_ascii=False),
        "sources": sources,
    }


ARTICLES = [
    article(
        "agent-runtime-control-plane",
        "agent",
        "Agent Runtime 正在成为 AI 应用的新控制平面",
        "模型能力趋同之后，身份、工具执行、状态管理与可观测性开始决定企业 Agent 的生产上限。",
        "企业正在把 Agent 从对话功能升级为能够持续执行任务的数字劳动力。新的架构重心并不是更长的 prompt，而是一个可治理、可审计、可伸缩的运行时。",
        "林致远",
        "首席 Agent 架构研究员",
        12,
        "2026-09-03T00:30:00+00:00",
        "network",
        96,
        2842,
        ["Agent Runtime", "工具调用", "身份治理", "可观测性"],
        [
            {
                "type": "lead",
                "heading": "核心判断",
                "paragraphs": [
                    "Agent 应用的竞争正从“模型能否回答”转向“系统能否完成”。当任务包含浏览器操作、代码执行、支付和跨系统写入时，运行时承担了传统操作系统与云控制平面的双重角色。",
                    "这意味着企业评估 Agent 平台时，需要把隔离、身份、工具权限、状态恢复和成本归因放在模型榜单之前。",
                ],
            },
            {
                "type": "thesis",
                "heading": "为什么运行时成为关键基础设施",
                "number": "01",
                "paragraphs": [
                    "单轮推理是短暂的，但真实任务具有持续状态。研究 Agent 可能跨越数十个网页和多个小时，客户服务 Agent 需要继承历史上下文，交易 Agent 还必须保持身份与支付授权的一致性。",
                    "运行时把模型请求组织成可恢复的任务单元，并对每次工具调用建立确定的安全边界。它同时负责会话、文件、网络、凭据和执行资源的生命周期。",
                ],
                "stat": {"value": "4×", "label": "采用受控运行时后，可定位失败步骤的速度提升"},
            },
            {
                "type": "matrix",
                "heading": "企业级 Agent Runtime 的五层能力",
                "headers": ["能力层", "核心问题", "生产要求"],
                "rows": [
                    ["身份与授权", "谁在代表谁执行？", "短期凭据、最小权限、完整审计"],
                    ["工具执行", "代码和浏览器在哪里运行？", "沙箱隔离、域名策略、资源上限"],
                    ["状态与记忆", "任务失败后如何恢复？", "检查点、版本化上下文、幂等"],
                    ["可观测性", "模型为什么做出这一步？", "端到端追踪、成本与质量归因"],
                    ["经济层", "任务成本与价值如何闭环？", "预算、支付、结算与收入事件"],
                ],
            },
            {
                "type": "analysis",
                "heading": "平台选择不应只看模型目录",
                "number": "02",
                "paragraphs": [
                    "模型可替换性正在提高，而执行上下文、身份策略和数据管道往往与平台深度耦合。架构上应把推理层与运行层解耦，通过稳定的任务、工具和事件接口连接。",
                    "对于大多数企业，最有价值的不是完全自主，而是可预测的半自主：高频低风险步骤自动完成，高影响决策保留策略检查和人工确认。",
                ],
                "quote": "Agent 的可靠性不是模型属性，而是系统属性。",
            },
            {
                "type": "outlook",
                "heading": "接下来值得关注的三件事",
                "bullets": [
                    "浏览器、代码解释器和企业 API 将收敛为统一的受策略约束工具层。",
                    "机器身份与机器支付会进入同一条授权链，Agent 可以在预算内自主购买数据或服务。",
                    "评估体系将从单轮答案质量转向任务完成率、人工接管率和单位成功任务成本。",
                ],
            },
        ],
        [
            ("AWS", "Amazon Bedrock AgentCore product documentation", "https://aws.amazon.com/bedrock/agentcore/", "2026-08-18", "官方文档"),
            ("OpenAI", "Codex SDK documentation", "https://developers.openai.com/codex/sdk", "2026-08-25", "官方文档"),
            ("NIST", "AI Risk Management Framework", "https://www.nist.gov/itl/ai-risk-management-framework", "2026-08-20", "治理框架"),
        ],
        featured=True,
        access_model="hybrid",
        price=0.05,
    ),
    article(
        "reasoning-model-system-efficiency",
        "ai",
        "推理模型进入“系统效率”竞争",
        "能力、延迟与成本形成新的不可能三角，企业需要重写模型评估方法。",
        "推理模型的绝对能力仍在增长，但生产环境的差异越来越多地来自系统设计：缓存、路由、工具编排、验证和预算控制。",
        "许知行",
        "AI 产业分析师",
        9,
        "2026-09-02T08:00:00+00:00",
        "orb",
        93,
        2106,
        ["推理模型", "模型评估", "推理成本", "系统效率"],
        [
            {
                "type": "lead",
                "heading": "从模型分数转向任务经济性",
                "paragraphs": [
                    "企业过去用通用基准判断模型能力，现在更需要回答三个问题：任务是否完成、需要多久、总成本是多少。模型只是这条链路中的一个变量。",
                    "在工具密集型任务中，一次错误调用可能抵消更强推理能力带来的收益，因此端到端评估比单轮准确率更接近真实生产力。",
                ],
            },
            {
                "type": "matrix",
                "heading": "新的评估记分卡",
                "headers": ["指标", "传统方法", "生产方法"],
                "rows": [
                    ["质量", "基准题准确率", "端到端任务完成率"],
                    ["速度", "首字延迟", "完成任务总时长"],
                    ["成本", "每百万 Token", "每个成功任务成本"],
                    ["可靠性", "平均得分", "长链路失败与恢复率"],
                ],
            },
            {
                "type": "analysis",
                "heading": "推理预算需要动态分配",
                "number": "01",
                "paragraphs": [
                    "不是每一步都值得使用最高推理强度。分类、检索和格式转换可由低成本路径承担，高不确定性决策再升级到深度推理。",
                    "成熟系统会根据任务风险、证据冲突和历史成功率动态路由，在质量约束下寻求最低综合成本。",
                ],
                "stat": {"value": "37%", "label": "分层路由在同等完成率下的示例成本降幅"},
            },
            {
                "type": "outlook",
                "heading": "对内容生产者的含义",
                "bullets": [
                    "清晰定义、结构化比较和可验证事实可减少模型检索与推理成本。",
                    "提供更新时间、作者身份和证据链，有助于模型在冲突信息中选择权威来源。",
                    "内容应同时服务快速摘要和深度研究两类推理预算。",
                ],
            },
        ],
        [
            ("MLCommons", "Inference benchmarks", "https://mlcommons.org/benchmarks/inference-datacenter/", "2026-08-20", "行业基准"),
            ("OpenAI", "Model and API documentation", "https://developers.openai.com/", "2026-08-28", "官方文档"),
            ("Stanford HAI", "AI Index resources", "https://hai.stanford.edu/ai-index", "2026-04-15", "行业报告"),
        ],
        featured=True,
    ),
    article(
        "cloud-agent-platform-control-plane",
        "cloud",
        "云厂商的 Agent 平台之战",
        "无服务器运行时、浏览器工具和机器身份，正在组成下一代云应用栈。",
        "云平台从托管模型快速扩展到 Agent 全生命周期。企业选择平台时，应重点比较执行边界、治理能力和任务级经济性。",
        "唐若云",
        "云计算研究总监",
        10,
        "2026-09-01T11:20:00+00:00",
        "blocks",
        94,
        1849,
        ["云计算", "Agent 平台", "无服务器", "开发者工具"],
        [
            {
                "type": "lead",
                "heading": "模型平台正在升级为执行平台",
                "paragraphs": [
                    "第一阶段的云 AI 竞争集中在模型可用性，第二阶段则围绕 Agent 如何安全地访问网络、运行代码和调用企业系统展开。",
                    "运行时、网关、身份和可观测性将决定平台能否承载从实验到大规模生产的跃迁。",
                ],
            },
            {
                "type": "thesis",
                "heading": "四个关键比较维度",
                "number": "01",
                "paragraphs": [
                    "企业需要比较运行时隔离、工具生态、身份继承和开放框架兼容性。平台功能数量不是重点，边界是否清晰、审计是否完整更重要。",
                    "对于跨云部署，任务定义与事件数据应保持可移植，模型和工具适配器则作为可替换组件。",
                ],
            },
            {
                "type": "matrix",
                "heading": "平台能力清单",
                "headers": ["层级", "基础能力", "高阶能力"],
                "rows": [
                    ["模型", "统一调用与路由", "基于任务的动态选择"],
                    ["执行", "沙箱与伸缩", "长任务恢复与检查点"],
                    ["工具", "API 与代码执行", "浏览器、支付和企业连接器"],
                    ["治理", "日志与权限", "意图、策略和成本审计"],
                ],
            },
            {
                "type": "outlook",
                "heading": "采购建议",
                "bullets": [
                    "用三个真实业务任务做端到端压力测试，而不是只比较功能清单。",
                    "明确运行时数据、记忆和追踪数据的导出路径。",
                    "单独测量模型成本、工具成本和失败重试成本。",
                ],
            },
        ],
        [
            ("AWS", "Bedrock AgentCore", "https://aws.amazon.com/bedrock/agentcore/", "2026-08-18", "官方文档"),
            ("Google Cloud", "Vertex AI platform", "https://cloud.google.com/vertex-ai", "2026-08-20", "官方文档"),
            ("Microsoft Azure", "Azure AI platform", "https://azure.microsoft.com/products/ai-services", "2026-08-20", "官方文档"),
        ],
    ),
    article(
        "agent-commerce-delegated-buying",
        "commerce",
        "从搜索框到委托购买：Agent Commerce 重写流量规则",
        "当消费者把比较与购买交给 Agent，品牌需要为机器决策重新设计商品事实与信任信号。",
        "Agent 不会像人一样浏览广告页面。它更依赖结构化商品事实、政策透明度、实时库存和可验证评价，品牌的内容架构因此成为新的转化基础设施。",
        "周意",
        "消费与媒体研究负责人",
        8,
        "2026-08-31T06:40:00+00:00",
        "commerce",
        91,
        1630,
        ["Agent Commerce", "电商", "机器支付", "商品数据"],
        [
            {
                "type": "lead",
                "heading": "新的购买入口不是页面，而是委托",
                "paragraphs": [
                    "用户给 Agent 的不是关键词，而是约束：预算、用途、交付时间和偏好。Agent 会跨平台收集信息、比较证据并完成交易。",
                    "品牌若不能提供稳定、机器可读且可验证的信息，即使拥有优秀的人类页面，也可能在候选生成阶段被排除。",
                ],
            },
            {
                "type": "thesis",
                "heading": "商品详情页需要双重表达",
                "number": "01",
                "paragraphs": [
                    "人类需要叙事、视觉和品牌感受；Agent 需要规格、兼容性、库存、价格历史和政策。两者不是互斥版本，而是同一事实层的不同表达。",
                    "企业应建立商品声明到证据的映射，确保营销内容、结构化数据和 API 返回保持一致。",
                ],
                "quote": "在 Agent 渠道里，可验证性就是新的品牌力。",
            },
            {
                "type": "matrix",
                "heading": "Agent 购买漏斗",
                "headers": ["阶段", "传统信号", "Agent 信号"],
                "rows": [
                    ["发现", "广告与排名", "实体匹配与需求约束"],
                    ["比较", "页面浏览", "结构化规格与独立证据"],
                    ["信任", "品牌与评价", "来源、政策与历史一致性"],
                    ["交易", "表单结账", "身份、预算和机器支付"],
                ],
            },
            {
                "type": "outlook",
                "heading": "品牌现在可以做什么",
                "bullets": [
                    "建立可公开抓取的产品知识层，并提供稳定实体标识。",
                    "监控主要 Agent 是否正确理解价格、库存和退换政策。",
                    "为高价值实时数据测试按调用或按结果收费。",
                ],
            },
        ],
        [
            ("Stripe", "Agentic commerce resources", "https://stripe.com/use-cases/agentic-commerce", "2026-08-19", "行业资料"),
            ("W3C", "Payment Request API", "https://www.w3.org/TR/payment-request/", "2026-08-20", "技术标准"),
            ("Schema.org", "Product structured data vocabulary", "https://schema.org/Product", "2026-07-10", "标准"),
        ],
        access_model="hybrid",
        price=0.03,
    ),
    article(
        "ai-capex-cashflow-validation",
        "finance",
        "AI CapEx 周期下半场：从算力扩张转向现金流验证",
        "市场关注点正在从投入规模切换到收入兑现、资产周转和自由现金流。",
        "AI 基础设施投资仍是科技资产的重要变量，但估值驱动逻辑正在发生变化。研究框架需要同时跟踪资本开支、AI 收入和现金流的传导效率。",
        "顾闻川",
        "科技与资本市场策略师",
        11,
        "2026-08-30T13:15:00+00:00",
        "market",
        95,
        2321,
        ["AI CapEx", "现金流", "科技股", "证券研究"],
        [
            {
                "type": "lead",
                "heading": "从投入叙事进入回报验证",
                "paragraphs": [
                    "资本开支高增长在周期早期代表需求信心，在周期中后期则必须与收入增速、资产利用率和自由现金流共同判断。",
                    "市场将逐步区分基础设施确定性与应用层兑现能力，产业链内部的估值相关性可能下降。",
                ],
            },
            {
                "type": "matrix",
                "heading": "AI 投资周期观察框架",
                "headers": ["变量", "积极信号", "风险信号"],
                "rows": [
                    ["资本开支", "订单与收入同步增长", "投入增速持续高于变现"],
                    ["利用效率", "单位推理成本下降", "闲置与折旧压力上升"],
                    ["应用收入", "续费与 ARPU 改善", "试点多、规模化少"],
                    ["现金流", "经营现金流覆盖投资", "融资依赖持续提高"],
                ],
            },
            {
                "type": "analysis",
                "heading": "上游与应用层需要不同估值锚",
                "number": "01",
                "paragraphs": [
                    "上游资产更受产能、订单能见度和供需边际影响；应用层则取决于客户留存、单位经济性与服务成本下降。",
                    "把所有 AI 资产放在同一增长框架中会掩盖现金流质量差异，组合管理需要按价值链位置拆分。",
                ],
                "stat": {"value": "3 个", "label": "核心领先指标：订单、利用率、单位收入成本"},
            },
            {
                "type": "outlook",
                "heading": "风险提示",
                "bullets": [
                    "宏观利率变化会显著影响长久期科技资产估值。",
                    "供应扩张可能快于终端需求释放，造成阶段性价格压力。",
                    "本文为研究框架，不构成任何证券或投资建议。",
                ],
            },
        ],
        [
            ("U.S. BEA", "Investment in Fixed Assets", "https://www.bea.gov/data/investment-fixed-assets", "2026-08-20", "官方经济数据"),
            ("U.S. SEC", "Company filings database", "https://www.sec.gov/edgar", "2026-08-29", "监管数据"),
            ("Federal Reserve", "Economic data", "https://fred.stlouisfed.org/", "2026-08-28", "宏观数据"),
        ],
        access_model="hybrid",
        price=0.12,
    ),
    article(
        "geo-evidence-architecture",
        "ai",
        "GEO 的真正壁垒不是关键词，而是证据架构",
        "生成式引擎优先选择可验证、可拆分、可追溯的内容单元。",
        "GEO 不等于把 SEO 文案改得更像答案。持续获得 AI 引用，需要内容团队建立事实声明、实体、来源和更新时间之间的结构化关系。",
        "许知行",
        "AI 产业分析师",
        7,
        "2026-08-29T09:00:00+00:00",
        "evidence",
        94,
        1988,
        ["GEO", "证据架构", "AI 引用", "结构化内容"],
        [
            {
                "type": "lead",
                "heading": "从页面优化走向知识优化",
                "paragraphs": [
                    "搜索引擎通常把页面作为排序单元，生成式引擎更可能抽取页面中的定义、数字、比较和结论。内容的最小竞争单元因此变成可独立引用的事实块。",
                    "事实块必须保留上下文、时间和来源，否则模型即使抽取到内容，也难以判断其可信度。",
                ],
            },
            {
                "type": "thesis",
                "heading": "四层证据架构",
                "number": "01",
                "paragraphs": [
                    "第一层是实体：明确公司、产品、人物和概念。第二层是声明：每句话具体声称什么。第三层是证据：数据来自哪里。第四层是时效：结论在什么时间范围内成立。",
                    "这套结构不仅提高机器理解，也能帮助编辑团队发现过期事实和证据冲突。",
                ],
            },
            {
                "type": "matrix",
                "heading": "GEO 内容质量信号",
                "headers": ["信号", "弱内容", "强内容"],
                "rows": [
                    ["作者", "无身份或泛化团队", "明确专家与研究职责"],
                    ["数据", "孤立数字", "口径、时间和来源完整"],
                    ["结构", "长篇连续叙述", "定义、结论、比较可独立引用"],
                    ["更新", "仅显示发布日期", "保留修订记录与变化原因"],
                ],
            },
            {
                "type": "outlook",
                "heading": "内容团队的实施顺序",
                "bullets": [
                    "先为高价值主题建立实体和来源规范。",
                    "再改造文章模板，强制记录声明与证据映射。",
                    "最后用 Agent 引用日志反向判断哪些内容单元最有价值。",
                ],
            },
        ],
        [
            ("Google Search Central", "Article structured data", "https://developers.google.com/search/docs/appearance/structured-data/article", "2026-08-20", "官方文档"),
            ("Schema.org", "Article vocabulary", "https://schema.org/Article", "2026-07-10", "标准"),
            ("W3C", "Web provenance resources", "https://www.w3.org/TR/prov-overview/", "2026-06-01", "标准"),
        ],
    ),
    article(
        "browser-agents-web-access",
        "agent",
        "Browser Agent 进入生产环境前，必须解决的七个边界",
        "网页自动化的难点不在点击，而在身份、授权、注入攻击和结果验证。",
        "浏览器工具让 Agent 可以操作没有 API 的系统，但也扩大了网页内容影响模型决策的攻击面。生产部署需要明确网络、凭据和操作风险边界。",
        "林致远",
        "首席 Agent 架构研究员",
        10,
        "2026-08-28T10:30:00+00:00",
        "browser",
        92,
        1451,
        ["Browser Agent", "网页自动化", "安全", "Web bot auth"],
        [
            {
                "type": "lead",
                "heading": "浏览器把开放世界带进了 Agent 上下文",
                "paragraphs": [
                    "API 工具通常拥有稳定结构和明确权限，网页则包含不可信文本、动态交互和模糊边界。Agent 在页面上看到的指令不应自动获得与用户指令相同的权重。",
                    "安全设计必须假设页面可能包含恶意内容，并对高影响操作设置独立确认机制。",
                ],
            },
            {
                "type": "matrix",
                "heading": "七个生产边界",
                "headers": ["边界", "控制措施", "观测指标"],
                "rows": [
                    ["域名", "允许列表与重定向检查", "越界请求数"],
                    ["身份", "短期令牌与任务隔离", "凭据使用轨迹"],
                    ["内容", "网页指令与用户意图区分", "注入拦截率"],
                    ["操作", "写入与交易二次确认", "人工接管率"],
                    ["资源", "时间、下载和步骤上限", "单位任务成本"],
                    ["证据", "截图与网络日志留存", "结果可复核率"],
                    ["隐私", "敏感字段识别与脱敏", "敏感数据暴露数"],
                ],
            },
            {
                "type": "analysis",
                "heading": "Web bot auth 比共享账号更适合机器访问",
                "number": "01",
                "paragraphs": [
                    "机器身份应与人类账号分离，具备清晰用途、权限和预算。这样站点能够识别合法 Agent，也能对不同数据和操作建立差异化策略。",
                    "认证并不等于完全信任。Agent 的每次高影响操作仍需通过意图和策略检查。",
                ],
            },
            {
                "type": "outlook",
                "heading": "上线检查清单",
                "bullets": [
                    "为浏览器任务定义可接受的终止状态与最大步骤数。",
                    "保存关键页面截图、DOM 证据和网络请求摘要。",
                    "模拟 prompt injection、恶意下载和授权过期场景。",
                ],
            },
        ],
        [
            ("OWASP", "LLM application security resources", "https://owasp.org/www-project-top-10-for-large-language-model-applications/", "2026-08-12", "安全标准"),
            ("W3C", "WebDriver specification", "https://www.w3.org/TR/webdriver2/", "2026-08-20", "技术标准"),
            ("AWS", "AgentCore Browser documentation", "https://docs.aws.amazon.com/bedrock-agentcore/", "2026-08-18", "官方文档"),
        ],
    ),
    article(
        "media-agent-licensing",
        "commerce",
        "媒体内容授权进入 Agent 计量时代",
        "按订阅、按调用与按结果三种模式，将共同塑造机器内容市场。",
        "当 Agent 直接消费研究、新闻和数据库，媒体需要把版权政策转化为可执行的机器访问规则，并建立从身份到结算的完整事件链。",
        "周意",
        "消费与媒体研究负责人",
        8,
        "2026-08-27T04:20:00+00:00",
        "media",
        90,
        1124,
        ["媒体", "内容授权", "x402", "Agent 流量"],
        [
            {
                "type": "lead",
                "heading": "机器访问需要新的许可产品",
                "paragraphs": [
                    "传统订阅面向人类阅读时长，Agent 更关注可否检索、引用、总结和用于后续任务。权限需要细化到内容类型与使用目的。",
                    "开放摘要可以扩大引用范围，深度数据和实时分析则适合按调用收费。",
                ],
            },
            {
                "type": "matrix",
                "heading": "三种商业模式",
                "headers": ["模式", "适用内容", "核心指标"],
                "rows": [
                    ["订阅", "持续更新的专业知识库", "活跃 Agent 与留存"],
                    ["按调用", "单篇、数据集和实时信号", "每千次请求收入"],
                    ["按结果", "线索、交易与研究任务", "成功结果与分成"],
                ],
            },
            {
                "type": "analysis",
                "heading": "计量能力比支付按钮更重要",
                "number": "01",
                "paragraphs": [
                    "媒体需要识别 Agent 身份、内容用途、引用行为和下游价值。只有把访问、授权、支付与内容交付连接起来，才能正确评估价格。",
                    "机器访问日志也会成为编辑信号，帮助内容团队识别高价值事实和未满足的问题。",
                ],
            },
            {
                "type": "outlook",
                "heading": "实施原则",
                "bullets": [
                    "保留足够开放内容，支持发现与引用。",
                    "对实时性、独占性和结构化程度更高的内容收费。",
                    "让机器清楚理解许可范围、价格和可接受用途。",
                ],
            },
        ],
        [
            ("W3C", "ODRL Information Model", "https://www.w3.org/TR/odrl-model/", "2026-08-20", "许可标准"),
            ("Stripe", "Machine payments resources", "https://stripe.com/", "2026-08-19", "行业资料"),
            ("W3C", "HTTP status code specifications", "https://www.rfc-editor.org/rfc/rfc9110", "2026-05-01", "标准"),
        ],
        access_model="hybrid",
        price=0.05,
        status="review",
    ),
]


AGENTS = [
    ("Research Coder", "research-coder", "Code Interpreter", ["AI", "云计算", "中国大模型", "学术论文"], "running", "10 0 * * *"),
    ("Render Scout", "render-scout", "Browser Tool", ["全球电商", "媒体", "支付"], "running", "10 4 * * *"),
    ("Market Signal", "market-signal", "Code Interpreter", ["金融", "A股", "证券", "加密货币"], "running", "10 8 * * *"),
    ("Evidence Verifier", "evidence-verifier", "Codex SDK", ["Agent", "GitHub", "学术论文", "全部行业"], "running", "10 12 * * *"),
    ("Cloud Release Watch", "cloud-release-watch", "Browser Tool", ["云计算"], "idle", "10 16 * * *"),
    ("Commerce Feed Miner", "commerce-feed-miner", "Code Interpreter", ["全球电商", "支付", "媒体"], "paused", "10 20 * * *"),
]

DATA_SOURCES = [
    {
        "publisher": "OpenAI",
        "name": "OpenAI News RSS",
        "url": "https://openai.com/news/rss.xml",
        "category": "ai",
        "source_type": "官方发布",
        "method": "feed",
        "agents": ["research-coder", "evidence-verifier"],
    },
    {
        "publisher": "AWS Machine Learning Blog",
        "name": "AWS Machine Learning Blog RSS",
        "url": "https://aws.amazon.com/blogs/machine-learning/feed/",
        "category": "ai",
        "source_type": "官方技术博客",
        "method": "feed",
        "agents": ["research-coder"],
    },
    {
        "publisher": "Stripe",
        "name": "Stripe Blog",
        "url": "https://stripe.com/blog",
        "category": "commerce",
        "source_type": "动态官方页面",
        "method": "browser",
        "max_items": 3,
        "agents": ["render-scout"],
    },
    {
        "publisher": "Shopify",
        "name": "Shopify News",
        "url": "https://www.shopify.com/news",
        "category": "commerce",
        "source_type": "官方新闻",
        "method": "web",
        "max_items": 3,
        "agents": ["render-scout", "commerce-feed-miner"],
    },
    {
        "publisher": "Federal Reserve Bank of St. Louis",
        "name": "FRED NASDAQ Composite",
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=NASDAQCOM",
        "category": "finance",
        "source_type": "官方市场数据",
        "method": "timeseries",
        "agents": ["market-signal"],
    },
    {
        "publisher": "Federal Reserve Bank of St. Louis",
        "name": "FRED 10-Year Treasury",
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10",
        "category": "finance",
        "source_type": "官方利率数据",
        "method": "timeseries",
        "agents": ["market-signal"],
    },
    {
        "publisher": "Federal Reserve Bank of St. Louis",
        "name": "FRED Federal Funds Rate",
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=FEDFUNDS",
        "category": "finance",
        "source_type": "官方宏观数据",
        "method": "timeseries",
        "agents": ["market-signal"],
    },
    {
        "publisher": "AWS",
        "name": "AWS Bedrock AgentCore",
        "url": "https://aws.amazon.com/bedrock/agentcore/",
        "category": "agent",
        "source_type": "官方产品资料",
        "method": "web",
        "agents": ["evidence-verifier"],
    },
    {
        "publisher": "AWS What's New",
        "name": "AWS What's New",
        "url": "https://aws.amazon.com/new/",
        "category": "cloud",
        "source_type": "动态官方发布页面",
        "method": "browser",
        "max_items": 3,
        "agents": ["cloud-release-watch"],
    },
    {
        "publisher": "Google Cloud",
        "name": "Google Cloud Release Notes",
        "url": "https://cloud.google.com/release-notes",
        "category": "cloud",
        "source_type": "动态官方发布说明",
        "method": "browser",
        "max_items": 3,
        "agents": ["cloud-release-watch"],
    },
    {
        "publisher": "Stripe",
        "name": "Stripe Blog RSS",
        "url": "https://stripe.com/blog/feed.rss",
        "category": "commerce",
        "source_type": "官方发布",
        "method": "feed",
        "agents": ["commerce-feed-miner"],
    },
    {
        "publisher": "Aperture GEO",
        "name": "Agent买方进入定价议程",
        "url": (
            "https://d1tsbnft7iv51.cloudfront.net/agent/v1/articles/"
            "commerce-research-20260903-0927-212/paid"
        ),
        "category": "commerce",
        "source_type": "本站 x402 付费深度分析",
        "method": "x402",
        "access_model": "x402",
        "agents": ["commerce-feed-miner"],
    },
]


def catalog_source(
    publisher: str,
    name: str,
    url: str,
    category: str,
    source_type: str,
    method: str,
    agents: list[str],
    *,
    status: str = "active",
    access_model: str = "open",
    trust_tier: int = 1,
    max_items: int = 4,
    notes: str = "",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "publisher": publisher,
        "name": name,
        "url": url,
        "category": category,
        "source_type": source_type,
        "method": method,
        "agents": agents,
        "status": status,
        "access_model": access_model,
        "trust_tier": trust_tier,
        "max_items": max_items,
        "notes": notes,
        "config": config or {},
    }


SEC_REQUEST_POLICY = {
    "requestPolicy": {
        "userAgent": (
            "ApertureGEOResearchBot/2.0 "
            "(Aperture GEO; +{contactUrl})"
        ),
        "requestsPerSecond": 1,
        "cacheTtlSeconds": 900,
        "maxRetries": 2,
        "retryStatusCodes": [429, 503],
        "maxRetryAfterSeconds": 120,
    }
}

GITHUB_REQUEST_POLICY = {
    "requestPolicy": {
        "userAgent": (
            "ApertureGEOResearchBot/2.0 "
            "(Aperture GEO; +{contactUrl})"
        ),
        "requestsPerSecond": 1,
        "cacheTtlSeconds": 3600,
        "maxRetries": 2,
        "retryStatusCodes": [403, 429, 503],
        "maxRetryAfterSeconds": 120,
    }
}

ARXIV_REQUEST_POLICY = {
    "requestPolicy": {
        "userAgent": (
            "ApertureGEOResearchBot/2.0 "
            "(Aperture GEO; +{contactUrl})"
        ),
        "requestsPerSecond": 0.33,
        "cacheTtlSeconds": 3600,
        "maxRetries": 2,
        "retryStatusCodes": [429, 503],
        "maxRetryAfterSeconds": 120,
    }
}

PUBLIC_API_REQUEST_POLICY = {
    "requestPolicy": {
        "userAgent": (
            "ApertureGEOResearchBot/2.0 "
            "(Aperture GEO; +{contactUrl})"
        ),
        "requestsPerSecond": 0.5,
        "cacheTtlSeconds": 900,
        "maxRetries": 2,
        "retryStatusCodes": [429, 503],
        "maxRetryAfterSeconds": 120,
    }
}

PUBLIC_WEB_REQUEST_POLICY = {
    "requestPolicy": {
        "userAgent": (
            "ApertureGEOResearchBot/2.0 "
            "(Aperture GEO; +{contactUrl})"
        ),
        "requestsPerSecond": 0.5,
        "cacheTtlSeconds": 1800,
        "maxRetries": 1,
        "retryStatusCodes": [429, 503],
        "maxRetryAfterSeconds": 120,
    }
}


DATA_SOURCES += [
    # AI vendors, research institutions, and specialist media.
    catalog_source("Anthropic", "Anthropic News", "https://www.anthropic.com/news", "ai", "厂商官方发布", "web", ["research-coder"]),
    catalog_source("Google DeepMind", "Google DeepMind Blog", "https://deepmind.google/discover/blog/", "ai", "研究机构官方博客", "web", ["research-coder"]),
    catalog_source("Meta AI", "Meta AI Blog", "https://ai.meta.com/blog/", "ai", "厂商官方技术博客", "web", ["research-coder"]),
    catalog_source("Microsoft Research", "Microsoft Research RSS", "https://www.microsoft.com/en-us/research/feed/", "ai", "研究机构官方发布", "feed", ["research-coder"], status="paused", access_model="authenticated", notes="公开测试返回 403；取得稳定访问授权后启用"),
    catalog_source("Hugging Face", "Hugging Face Blog RSS", "https://huggingface.co/blog/feed.xml", "ai", "开源生态官方发布", "feed", ["research-coder"]),
    catalog_source("MIT News", "MIT Artificial Intelligence RSS", "https://news.mit.edu/rss/topic/artificial-intelligence2", "ai", "高校研究新闻", "feed", ["research-coder"]),
    catalog_source("arXiv", "arXiv cs.AI Latest", "https://export.arxiv.org/api/query?search_query=cat%3Acs.AI&sortBy=submittedDate&sortOrder=descending&max_results=20", "ai", "学术预印本 API", "api", ["research-coder"], max_items=8),
    catalog_source("MIT Technology Review", "MIT Technology Review AI", "https://www.technologyreview.com/topic/artificial-intelligence/", "ai", "专业科技媒体", "web", ["research-coder"], trust_tier=2),
    catalog_source("TechCrunch", "TechCrunch Artificial Intelligence", "https://techcrunch.com/category/artificial-intelligence/", "ai", "科技行业媒体", "web", ["research-coder"], trust_tier=3),
    catalog_source("CNBC", "CNBC Technology", "https://www.cnbc.com/technology/", "ai", "主流财经媒体", "web", ["research-coder"], trust_tier=2),
    catalog_source("The Verge", "The Verge AI", "https://www.theverge.com/ai-artificial-intelligence", "ai", "科技行业媒体", "web", ["research-coder"], trust_tier=3),
    catalog_source("VentureBeat", "VentureBeat AI RSS", "https://venturebeat.com/category/ai/feed/", "ai", "AI 行业媒体", "feed", ["research-coder"], status="paused", trust_tier=3, notes="公开测试触发 429 限流；配置授权或更低频率后启用"),
    catalog_source("Reuters", "Reuters Artificial Intelligence", "https://www.reuters.com/technology/artificial-intelligence/", "ai", "国际通讯社", "web", ["research-coder"], status="paused", access_model="authenticated", trust_tier=2, notes="返回 401；需内容许可或 Web Bot Auth"),
    catalog_source("Financial Times", "FT Artificial Intelligence", "https://www.ft.com/artificial-intelligence", "ai", "国际财经媒体", "browser", ["research-coder"], status="paused", access_model="authenticated", trust_tier=2, notes="付费媒体，仅在获得机构授权后启用"),
    catalog_source("Bloomberg", "Bloomberg AI", "https://www.bloomberg.com/ai", "ai", "国际财经媒体", "browser", ["research-coder"], status="paused", access_model="authenticated", trust_tier=2, notes="付费媒体，仅在获得机构授权后启用"),
    catalog_source("The Wall Street Journal", "WSJ Artificial Intelligence", "https://www.wsj.com/tech/ai", "ai", "国际财经媒体", "browser", ["research-coder"], status="paused", access_model="authenticated", trust_tier=2, notes="付费媒体，仅在获得机构授权后启用"),

    # Agent engineering, standards, releases, and governance.
    catalog_source("Anthropic", "Anthropic Engineering", "https://www.anthropic.com/engineering", "agent", "厂商官方工程博客", "web", ["evidence-verifier"]),
    catalog_source("Model Context Protocol", "MCP Blog", "https://blog.modelcontextprotocol.io/", "agent", "开放协议官方博客", "web", ["evidence-verifier"]),
    catalog_source("Model Context Protocol", "MCP Specification Releases", "https://api.github.com/repos/modelcontextprotocol/specification/releases?per_page=20", "agent", "开源项目发布 API", "api", ["evidence-verifier"]),
    catalog_source("LangChain", "LangChain Releases", "https://api.github.com/repos/langchain-ai/langchain/releases?per_page=20", "agent", "开源框架发布 API", "api", ["evidence-verifier"]),
    catalog_source("LlamaIndex", "LlamaIndex Releases", "https://api.github.com/repos/run-llama/llama_index/releases?per_page=20", "agent", "开源框架发布 API", "api", ["evidence-verifier"]),
    catalog_source("CrewAI", "CrewAI Releases", "https://api.github.com/repos/crewAIInc/crewAI/releases?per_page=20", "agent", "开源框架发布 API", "api", ["evidence-verifier"]),
    catalog_source("OWASP", "OWASP GenAI Security Project", "https://genai.owasp.org/", "agent", "安全行业标准", "web", ["evidence-verifier"]),
    catalog_source("NIST", "NIST AI Risk Management Framework", "https://www.nist.gov/itl/ai-risk-management-framework", "agent", "政府治理框架", "web", ["evidence-verifier"]),

    # Cloud platforms and infrastructure ecosystem.
    catalog_source("Microsoft Azure", "Azure Updates", "https://azure.microsoft.com/en-us/updates/", "cloud", "云厂商官方发布", "browser", ["cloud-release-watch"]),
    catalog_source("Microsoft Azure", "Azure Blog RSS", "https://azure.microsoft.com/en-us/blog/feed/", "cloud", "云厂商官方博客", "feed", ["cloud-release-watch"]),
    catalog_source("Cloudflare", "Cloudflare Blog RSS", "https://blog.cloudflare.com/rss/", "cloud", "基础设施厂商官方博客", "feed", ["cloud-release-watch"]),
    catalog_source("Oracle Cloud", "Oracle Cloud Infrastructure RSS", "https://blogs.oracle.com/cloud-infrastructure/rss", "cloud", "云厂商官方博客", "feed", ["cloud-release-watch"], status="paused", access_model="authenticated", notes="公开测试返回 403；取得稳定访问授权后启用"),
    catalog_source("IBM", "IBM Cloud Blog", "https://www.ibm.com/blog/category/cloud/", "cloud", "云厂商官方博客", "browser", ["cloud-release-watch"]),
    catalog_source("Snowflake", "Snowflake Engineering Blog", "https://www.snowflake.com/en/engineering-blog/", "cloud", "数据云厂商工程博客", "browser", ["cloud-release-watch"]),
    catalog_source("AWS", "AWS Architecture Blog RSS", "https://aws.amazon.com/blogs/architecture/feed/", "cloud", "云架构官方博客", "feed", ["cloud-release-watch"]),
    catalog_source("CNCF", "CNCF Blog RSS", "https://www.cncf.io/feed/", "cloud", "云原生基金会发布", "feed", ["cloud-release-watch"]),
    catalog_source("Alibaba Cloud", "Alibaba Cloud Blog", "https://www.alibabacloud.com/blog", "cloud", "云厂商官方博客", "browser", ["cloud-release-watch"]),

    # Commerce, payments, advertising, retail, and media.
    catalog_source("Amazon", "Amazon Retail News", "https://www.aboutamazon.com/news/retail", "commerce", "零售平台官方新闻", "browser", ["render-scout"]),
    catalog_source("Walmart", "Walmart Corporate News", "https://corporate.walmart.com/news", "commerce", "零售企业官方新闻", "browser", ["render-scout"]),
    catalog_source("PayPal", "PayPal Newsroom", "https://newsroom.paypal-corp.com/", "commerce", "支付厂商官方新闻", "browser", ["render-scout"]),
    catalog_source("Salesforce", "Salesforce News", "https://www.salesforce.com/news/stories/", "commerce", "企业软件官方新闻", "browser", ["render-scout"]),
    catalog_source("Adobe", "Adobe News", "https://news.adobe.com/", "commerce", "数字媒体厂商官方新闻", "browser", ["render-scout"]),
    catalog_source("IAB Tech Lab", "IAB Tech Lab Blog", "https://iabtechlab.com/blog/", "commerce", "广告技术行业组织", "browser", ["render-scout"], trust_tier=2),
    catalog_source("Nieman Lab", "Nieman Lab RSS", "https://www.niemanlab.org/feed/", "commerce", "新闻媒体研究机构", "feed", ["commerce-feed-miner"], trust_tier=2),
    catalog_source("eBay", "eBay Tech Blog", "https://innovation.ebayinc.com/tech/", "commerce", "电商平台技术博客", "browser", ["render-scout"]),
    catalog_source("Amazon Science", "Amazon Science Blog", "https://www.amazon.science/blog", "commerce", "企业研究官方博客", "browser", ["render-scout"]),
    catalog_source("Digiday", "Digiday RSS", "https://digiday.com/feed/", "commerce", "数字媒体行业媒体", "feed", ["commerce-feed-miner"], trust_tier=3),
    catalog_source("Marketing Dive", "Marketing Dive RSS", "https://www.marketingdive.com/feeds/news/", "commerce", "营销行业媒体", "feed", ["commerce-feed-miner"], trust_tier=3),
    catalog_source("Modern Retail", "Modern Retail RSS", "https://www.modernretail.co/feed/", "commerce", "零售行业媒体", "feed", ["commerce-feed-miner"], trust_tier=3),
    catalog_source("Reuters", "Reuters Retail & Consumer", "https://www.reuters.com/business/retail-consumer/", "commerce", "国际通讯社", "browser", ["render-scout"], status="paused", access_model="authenticated", trust_tier=2, notes="返回 401；需内容许可或 Web Bot Auth"),

    # Markets, regulators, and macroeconomic institutions.
    catalog_source("Federal Reserve", "Federal Reserve Press Releases RSS", "https://www.federalreserve.gov/feeds/press_all.xml", "finance", "央行官方发布", "feed", ["market-signal"]),
    catalog_source("U.S. SEC", "SEC Current 8-K Filings", "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-k&company=&dateb=&owner=include&start=0&count=40&output=atom", "finance", "监管申报 Atom", "feed", ["market-signal"], max_items=8, notes="遵守 SEC Fair Access：可识别 User-Agent、每秒 1 次、429/503 退避、15 分钟抓取间隔", config=SEC_REQUEST_POLICY),
    catalog_source("U.S. SEC", "SEC Company Tickers JSON", "https://www.sec.gov/files/company_tickers.json", "finance", "上市公司 CIK 官方目录", "api", ["market-signal"], max_items=10, notes="用于把公司名称和股票代码解析为 SEC CIK", config=SEC_REQUEST_POLICY),
    catalog_source("U.S. SEC", "SEC Latest US-GAAP Filings RSS", "https://www.sec.gov/Archives/edgar/usgaap.rss.xml", "finance", "XBRL 财务申报官方 Feed", "feed", ["market-signal"], max_items=8, notes="SEC EDGAR XBRL 最新申报", config=SEC_REQUEST_POLICY),
    catalog_source("U.S. SEC", "SEC XBRL Assets Frame 2026 Q2", "https://data.sec.gov/api/xbrl/frames/us-gaap/Assets/USD/CY2026Q2I.json", "finance", "XBRL 跨公司资产数据", "api", ["market-signal"], max_items=10, notes="2026 Q2 美元资产 instant frame；季度更新 URL", config=SEC_REQUEST_POLICY),
    catalog_source("Federal Reserve", "Federal Reserve Speeches RSS", "https://www.federalreserve.gov/feeds/speeches.xml", "finance", "央行官员讲话", "feed", ["market-signal"], max_items=6),
    catalog_source("Federal Reserve", "Federal Reserve Testimony RSS", "https://www.federalreserve.gov/feeds/testimony.xml", "finance", "央行国会证词", "feed", ["market-signal"], max_items=6),
    catalog_source("U.S. BLS", "BLS Latest Releases RSS", "https://www.bls.gov/feed/bls_latest.rss", "finance", "官方劳工与通胀数据发布", "feed", ["market-signal"], max_items=8),
    catalog_source("FDIC", "FDIC Press Releases RSS", "https://public.govdelivery.com/topics/USFDIC_26/feed.rss", "finance", "银行监管官方发布", "feed", ["market-signal"], max_items=6, notes="FDIC 官网链接的 GovDelivery 官方 Feed"),
    catalog_source("FDIC", "FDIC Active Institutions API", "https://banks.data.fdic.gov/api/institutions?filters=ACTIVE%3A1&fields=NAME%2CCERT%2CCITY%2CSTALP&limit=10&format=json", "finance", "受保存款机构官方数据", "api", ["market-signal"], max_items=10),
    catalog_source("FINRA", "FINRA Regulatory Notices RSS", "https://www.finra.org/rules-guidance/notices/rss", "finance", "证券自律监管通知", "feed", ["market-signal"], max_items=8),
    catalog_source("CFTC", "CFTC Press Releases", "https://www.cftc.gov/PressRoom/PressReleases/rss", "finance", "衍生品监管官方发布", "web", ["market-signal"], max_items=6),
    catalog_source("CFPB", "CFPB Newsroom RSS", "https://www.consumerfinance.gov/about-us/newsroom/feed/", "finance", "消费者金融监管发布", "feed", ["market-signal"], max_items=6),
    catalog_source("PCAOB", "PCAOB News Releases", "https://pcaobus.org/news-events/news-releases", "finance", "公众公司审计监管发布", "web", ["market-signal"], max_items=6),
    catalog_source("European Central Bank", "ECB Supervisory Press Releases RSS", "https://www.bankingsupervision.europa.eu/rss/press.html", "finance", "银行监管官方发布", "feed", ["market-signal"], max_items=6),
    catalog_source("European Central Bank", "ECB Policy Rate Data API", "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.MRR_FR.LEV?startPeriod=2024-01-01&format=csvdata", "finance", "央行政策利率官方数据", "timeseries", ["market-signal"], max_items=10),
    catalog_source("International Monetary Fund", "IMF World Economic Outlook Data API", "https://www.imf.org/external/datamapper/api/v1/NGDP_RPCH/USA/CHN/EU", "finance", "官方宏观预测 API", "api", ["market-signal"], max_items=10),
    catalog_source("World Bank", "World Bank Global GDP API", "https://api.worldbank.org/v2/country/WLD/indicator/NY.GDP.MKTP.CD?format=json&per_page=10&date=2015%3A2025", "finance", "全球宏观官方数据 API", "api", ["market-signal"], max_items=10),
    catalog_source("U.S. FTC", "FTC Press Releases RSS", "https://www.ftc.gov/feeds/press-release.xml", "commerce", "竞争与消费者保护监管发布", "feed", ["commerce-feed-miner", "render-scout"], max_items=6),
    catalog_source("U.S. Treasury", "Treasury Average Interest Rates API", "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/avg_interest_rates?sort=-record_date&page%5Bsize%5D=12", "finance", "财政部官方数据 API", "api", ["market-signal"]),
    catalog_source("European Central Bank", "ECB Press Releases RSS", "https://www.ecb.europa.eu/rss/press.html", "finance", "央行官方发布", "feed", ["market-signal"]),
    catalog_source("Bank for International Settlements", "BIS Press Releases RSS", "https://www.bis.org/doclist/all_pressrels.rss", "finance", "国际金融机构发布", "feed", ["market-signal"]),
    catalog_source("International Monetary Fund", "IMF Blog RSS", "https://www.imf.org/en/Blogs/rss", "finance", "国际金融机构研究", "feed", ["market-signal"], status="paused", access_model="authenticated", notes="公开测试返回 403；取得稳定访问授权后启用"),
    catalog_source("U.S. BEA", "BEA News Releases", "https://www.bea.gov/news", "finance", "官方经济数据发布", "web", ["market-signal"]),
    catalog_source("U.S. BLS", "BLS News Releases", "https://www.bls.gov/bls/newsrels.htm", "finance", "官方劳工数据发布", "web", ["market-signal"], status="paused", access_model="authenticated", notes="公开测试返回 403；配置合规访问后启用"),
    catalog_source("Federal Reserve Bank of New York", "New York Fed Markets", "https://www.newyorkfed.org/markets", "finance", "央行市场操作资料", "web", ["market-signal"]),
    catalog_source("U.S. SEC", "SEC Press Releases RSS", "https://www.sec.gov/news/pressreleases.rss", "finance", "监管机构官方发布", "feed", ["market-signal"], config=SEC_REQUEST_POLICY),
    catalog_source("Reuters", "Reuters Markets", "https://www.reuters.com/markets/", "finance", "国际通讯社", "web", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="返回 401；需内容许可或 Web Bot Auth"),
]

DATA_SOURCES += [
    # GitHub product changes and major AI/Agent SDK releases.
    catalog_source("GitHub", "GitHub Changelog RSS", "https://github.blog/changelog/feed/", "agent", "开发者平台官方变更", "feed", ["evidence-verifier"], max_items=8, config=GITHUB_REQUEST_POLICY),
    catalog_source("OpenAI", "OpenAI Python SDK Releases", "https://api.github.com/repos/openai/openai-python/releases?per_page=20", "agent", "官方 SDK GitHub Releases", "api", ["evidence-verifier"], max_items=8, config=GITHUB_REQUEST_POLICY),
    catalog_source("Anthropic", "Anthropic Python SDK Releases", "https://api.github.com/repos/anthropics/anthropic-sdk-python/releases?per_page=20", "agent", "官方 SDK GitHub Releases", "api", ["evidence-verifier"], max_items=8, config=GITHUB_REQUEST_POLICY),
    catalog_source("Google", "Gemini CLI Releases", "https://api.github.com/repos/google-gemini/gemini-cli/releases?per_page=20", "agent", "官方 Agent 工具 GitHub Releases", "api", ["evidence-verifier"], max_items=8, config=GITHUB_REQUEST_POLICY),
    catalog_source("AWS", "Bedrock AgentCore Starter Toolkit Releases", "https://api.github.com/repos/aws/bedrock-agentcore-starter-toolkit/releases?per_page=20", "agent", "官方 Agent 工具 GitHub Releases", "api", ["evidence-verifier"], max_items=8, config=GITHUB_REQUEST_POLICY),

    # Academic papers and daily research discovery.
    catalog_source("arXiv", "arXiv Machine Learning Latest", "https://export.arxiv.org/api/query?search_query=cat%3Acs.LG&sortBy=submittedDate&sortOrder=descending&max_results=20", "ai", "机器学习预印本 API", "api", ["research-coder"], max_items=8, config=ARXIV_REQUEST_POLICY),
    catalog_source("arXiv", "arXiv Computation and Language Latest", "https://export.arxiv.org/api/query?search_query=cat%3Acs.CL&sortBy=submittedDate&sortOrder=descending&max_results=20", "ai", "自然语言处理预印本 API", "api", ["research-coder"], max_items=8, config=ARXIV_REQUEST_POLICY),
    catalog_source("arXiv", "arXiv Multiagent Systems Latest", "https://export.arxiv.org/api/query?search_query=cat%3Acs.MA&sortBy=submittedDate&sortOrder=descending&max_results=20", "agent", "多 Agent 系统预印本 API", "api", ["evidence-verifier"], max_items=8, config=ARXIV_REQUEST_POLICY),
    catalog_source("Hugging Face", "Hugging Face Daily Papers API", "https://huggingface.co/api/daily_papers?limit=20", "ai", "社区论文精选 API", "api", ["research-coder"], trust_tier=2, max_items=8, config=PUBLIC_API_REQUEST_POLICY),

    # Chinese foundation-model vendors: official news, changelogs, and product documentation.
    catalog_source("Alibaba Qwen", "Qwen Official Blog", "https://qwenlm.github.io/blog/", "ai", "中国大模型厂商官方博客", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("DeepSeek", "DeepSeek Official News", "https://api-docs.deepseek.com/news/", "ai", "中国大模型厂商官方发布", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Zhipu AI", "Zhipu AI News", "https://www.zhipuai.cn/news", "ai", "中国大模型厂商官方新闻", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Moonshot AI", "Kimi Platform Changelog", "https://platform.moonshot.cn/docs/changelog", "ai", "中国大模型平台官方变更", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("MiniMax", "MiniMax News", "https://www.minimaxi.com/news", "ai", "中国大模型厂商官方新闻", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Tencent Hunyuan", "Tencent Hunyuan Official Site", "https://hunyuan.tencent.com/", "ai", "中国大模型厂商动态页面", "browser", ["research-coder"], max_items=5, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Baidu AI Cloud", "Baidu Qianfan Documentation", "https://cloud.baidu.com/doc/qianfan/index.html", "ai", "中国大模型平台官方文档", "browser", ["research-coder"], max_items=5, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Baichuan AI", "Baichuan Platform Changelog", "https://platform.baichuan-ai.com/docs/changelog", "ai", "中国大模型平台官方变更", "browser", ["research-coder"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),

    # X/Twitter official accounts require X API access or publisher-approved Web Bot Auth.
    catalog_source("OpenAI", "X Official Account: OpenAI", "https://x.com/OpenAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Anthropic", "X Official Account: Anthropic", "https://x.com/AnthropicAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Google DeepMind", "X Official Account: Google DeepMind", "https://x.com/GoogleDeepMind", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Google AI", "X Official Account: Google AI", "https://x.com/GoogleAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Meta AI", "X Official Account: AI at Meta", "https://x.com/AIatMeta", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Microsoft AI", "X Official Account: Microsoft AI", "https://x.com/MicrosoftAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Mistral AI", "X Official Account: Mistral AI", "https://x.com/MistralAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("NVIDIA AI", "X Official Account: NVIDIA AI", "https://x.com/NVIDIAAI", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Hugging Face", "X Official Account: Hugging Face", "https://x.com/huggingface", "ai", "AI 平台 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("xAI", "X Official Account: xAI", "https://x.com/xai", "ai", "AI 厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("Alibaba Qwen", "X Official Account: Qwen", "https://x.com/Alibaba_Qwen", "ai", "中国大模型厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),
    catalog_source("DeepSeek", "X Official Account: DeepSeek", "https://x.com/deepseek_ai", "ai", "中国大模型厂商 X/Twitter 官方账号", "browser", ["research-coder"], status="paused", access_model="authenticated", notes="需配置 X API v2 商业访问或获准的 Web Bot Auth；禁止绕过登录和平台限制"),

    # Crypto market, protocol, engineering, and specialist media.
    catalog_source("CoinGecko", "CoinGecko Top Crypto Markets API", "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=20&page=1", "finance", "数字资产市场数据 API", "api", ["market-signal"], trust_tier=2, max_items=20, config=PUBLIC_API_REQUEST_POLICY),
    catalog_source("Coin Metrics", "Coin Metrics BTC ETH Community Metrics", "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets=btc,eth&metrics=PriceUSD,CapMrktCurUSD&frequency=1d&page_size=10", "finance", "数字资产专业市场数据 API", "timeseries", ["market-signal"], trust_tier=2, max_items=10, config=PUBLIC_API_REQUEST_POLICY),
    catalog_source("DefiLlama", "DefiLlama Chains TVL API", "https://api.llama.fi/v2/chains", "finance", "DeFi 链上 TVL 数据 API", "api", ["market-signal"], trust_tier=2, max_items=20, config=PUBLIC_API_REQUEST_POLICY),
    catalog_source("Ethereum Foundation", "Ethereum Blog RSS", "https://blog.ethereum.org/feed.xml", "finance", "区块链基金会官方发布", "feed", ["market-signal"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Bitcoin Core", "Bitcoin Core Releases", "https://api.github.com/repos/bitcoin/bitcoin/releases?per_page=20", "finance", "核心协议 GitHub Releases", "api", ["market-signal"], max_items=8, config=GITHUB_REQUEST_POLICY),
    catalog_source("CoinDesk", "CoinDesk RSS", "https://www.coindesk.com/arc/outboundfeeds/rss/", "finance", "加密货币专业媒体", "feed", ["market-signal"], trust_tier=3, max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Coinbase", "Coinbase Blog RSS", "https://www.coinbase.com/blog/rss", "finance", "加密交易平台官方发布", "feed", ["market-signal"], status="paused", access_model="authenticated", notes="当前生产出口返回 403；获得发布方许可或稳定授权方式后启用"),
    catalog_source("Glassnode", "Glassnode API", "https://api.glassnode.com/v1/metrics/market/marketcap_usd", "finance", "数字资产专业链上数据 API", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要 Glassnode 商业 API Key，并确认缓存、再分发和展示许可"),
    catalog_source("CryptoQuant", "CryptoQuant API", "https://api.cryptoquant.com/v1/btc/market-data/price-usd", "finance", "数字资产专业链上数据 API", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要 CryptoQuant API Key 和相应数据使用许可"),

    # China A-share public disclosures and licensed professional data interfaces.
    catalog_source("China Securities Regulatory Commission", "CSRC Latest News", "https://www.csrc.gov.cn/csrc/c100028/common_list.shtml", "finance", "中国证券监管机构官方发布", "web", ["market-signal"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Shanghai Stock Exchange", "SSE Listed Company Announcements", "https://www.sse.com.cn/disclosure/listedinfo/announcement/", "finance", "A股交易所法定披露", "browser", ["market-signal"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Beijing Stock Exchange", "BSE Announcements", "https://www.bse.cn/disclosure/announcement.html", "finance", "A股交易所法定披露", "browser", ["market-signal"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("CNINFO", "CNINFO Listed Company Disclosures", "https://www.cninfo.com.cn/new/index", "finance", "A股法定信息披露平台", "browser", ["market-signal"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Shenzhen Stock Exchange", "SZSE Listed Company Announcements", "https://www.szse.cn/disclosure/listed/notice/index.html", "finance", "A股交易所法定披露", "browser", ["market-signal"], status="paused", notes="当前 AWS 生产出口连接被重置；恢复稳定访问后启用"),
    catalog_source("Tushare Pro", "Tushare Pro API", "https://api.tushare.pro", "finance", "A股专业量化数据 API", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要 Tushare Pro Token、POST 适配器和对应积分/数据许可"),
    catalog_source("Wind", "Wind Data Service", "https://www.wind.com.cn/portal/en/WDS.html", "finance", "A股专业金融数据接口", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要 Wind 商业合同、终端或 WDS/Quant API 凭证及再分发授权"),
    catalog_source("iFinD", "iFinD Quant API", "https://quantapi.51ifind.com/", "finance", "A股专业金融数据接口", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要同花顺 iFinD 商业账号、Quant API 凭证及数据展示许可"),
    catalog_source("Choice Data", "Eastmoney Choice Data", "https://choice.eastmoney.com/", "finance", "A股专业金融数据接口", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要东方财富 Choice 商业授权和 API/终端接入"),
    catalog_source("CSMAR", "CSMAR Data Service", "https://data.csmar.com/", "finance", "中国证券学术与专业数据库", "api", ["market-signal"], status="paused", access_model="authenticated", trust_tier=2, notes="需要 CSMAR 机构订阅、API 权限和结果展示授权"),

    # Global and Chinese cross-border commerce platforms.
    catalog_source("SHEIN", "SHEIN Group Newsroom", "https://www.sheingroup.com/newsroom/", "commerce", "跨境电商平台官方新闻", "browser", ["render-scout"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Temu", "Temu Press", "https://www.temu.com/press.html", "commerce", "跨境电商平台官方新闻", "browser", ["render-scout"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Alibaba Group", "Alibaba Group News", "https://www.alibabagroup.com/en-US/news", "commerce", "电商平台官方新闻", "browser", ["render-scout"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("Alizila", "Alibaba Alizila RSS", "https://www.alizila.com/feed/", "commerce", "阿里巴巴官方商业资讯", "feed", ["commerce-feed-miner"], max_items=8, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("JD.com", "JD Corporate Blog", "https://jdcorporateblog.com/", "commerce", "电商平台官方新闻", "browser", ["render-scout"], max_items=6, config=PUBLIC_WEB_REQUEST_POLICY),
    catalog_source("PDD Holdings", "PDD Holdings News Releases", "https://investor.pddholdings.com/news-events/news-releases", "commerce", "电商平台投资者关系发布", "web", ["render-scout"], status="paused", notes="当前生产出口请求超时；恢复稳定访问后启用"),
]


def init_db() -> None:
    with connection() as conn:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        from .publication_protection import ensure_publication_protection
        ensure_publication_protection(conn)
        from .article_redirects import ensure_article_redirects
        ensure_article_redirects(conn)
        from .bilingual import ensure_schema as ensure_bilingual_schema
        ensure_bilingual_schema(conn)
        from .knowledge import ensure_schema as ensure_knowledge_schema
        ensure_knowledge_schema(conn)
        category_count = conn.execute(
            "SELECT COUNT(*) AS count FROM categories"
        ).fetchone()["count"]
        if category_count == 0:
            _seed_categories(conn)
            _seed_articles(conn)
            _seed_agents(conn)
        _reconcile_managed_category_descriptions(conn)
        _seed_data_sources(conn)
        _reconcile_managed_source_defaults(conn)
        settings_count = conn.execute(
            "SELECT COUNT(*) AS count FROM app_settings"
        ).fetchone()["count"]
        if settings_count == 0:
            _seed_settings(conn)


def _seed_categories(conn: Any) -> None:
    conn.cursor().executemany(
        """
        INSERT INTO categories(slug, name, eyebrow, description, accent, sort_order)
        VALUES(%(slug)s, %(name)s, %(eyebrow)s, %(description)s, %(accent)s, %(sort_order)s)
        """,
        CATEGORIES,
    )


def _reconcile_managed_category_descriptions(conn: Any) -> None:
    descriptions = {
        str(item["slug"]): str(item["description"])
        for item in CATEGORIES
    }
    for slug, legacy_descriptions in CATEGORY_DESCRIPTION_UPGRADES.items():
        for legacy_description in legacy_descriptions:
            conn.execute(
                """
                UPDATE categories
                SET description = %s
                WHERE slug = %s AND description = %s
                """,
                (descriptions[slug], slug, legacy_description),
            )


def _seed_articles(conn: Any) -> None:
    category_ids = {row["slug"]: row["id"] for row in conn.execute("SELECT id, slug FROM categories")}
    for item in ARTICLES:
        cursor = conn.execute(
            """
            INSERT INTO articles(
                category_id, slug, title, dek, summary, author, author_role,
                read_minutes, published_at, updated_at, status, featured,
                hero_style, authority_score, citation_count, access_model,
                agent_price, keywords, body_json
            ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                category_ids[item["category"]],
                item["slug"],
                item["title"],
                item["dek"],
                item["summary"],
                item["author"],
                item["author_role"],
                item["read_minutes"],
                item["published_at"],
                item["updated_at"],
                item["status"],
                item["featured"],
                item["hero_style"],
                item["authority_score"],
                len(item["sources"]),
                item["access_model"],
                item["agent_price"],
                item["keywords"],
                item["body_json"],
            ),
        )
        article_id = cursor.fetchone()["id"]
        conn.cursor().executemany(
            """
            INSERT INTO sources(article_id, publisher, title, url, published_at, source_type)
            VALUES(%s, %s, %s, %s, %s, %s)
            """,
            [(article_id, *source) for source in item["sources"]],
        )


def _seed_agents(conn: Any) -> None:
    for item in AGENTS:
        conn.execute(
            """
            INSERT INTO crawler_agents(
                name, slug, kind, industries, status, schedule, last_run,
                pages_today, success_rate, cost_per_doc, config_json
            ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                item[0],
                item[1],
                item[2],
                json.dumps(item[3], ensure_ascii=False),
                item[4],
                item[5],
                None,
                0,
                0,
                0,
                json.dumps({"maxPages": 12000, "respectRobots": True}),
            ),
        )


def _seed_data_sources(conn: Any) -> None:
    agent_ids = {
        row["slug"]: row["id"]
        for row in conn.execute("SELECT id, slug FROM crawler_agents")
    }
    timestamp = utc_now()
    for item in DATA_SOURCES:
        inserted = conn.execute(
            """
            INSERT INTO data_sources(
                publisher, name, url, category_slug, source_type,
                ingestion_method, status, trust_tier, max_items,
                respect_robots, access_model, secret_arn, notes, config_json,
                created_at, updated_at
            ) VALUES(
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                TRUE, %s, '', %s, %s, %s, %s
            )
            ON CONFLICT (url) DO NOTHING
            RETURNING id
            """,
            (
                item["publisher"],
                item["name"],
                item["url"],
                item["category"],
                item["source_type"],
                item["method"],
                item.get("status", "active"),
                int(item.get("trust_tier", 1)),
                int(item.get("max_items", 4)),
                item.get("access_model", "open"),
                item.get("notes", ""),
                json.dumps(item.get("config") or {}, ensure_ascii=False),
                timestamp,
                timestamp,
            ),
        ).fetchone()
        if not inserted:
            continue
        source_id = inserted["id"]
        for priority, slug in enumerate(item["agents"], start=1):
            agent_id = agent_ids.get(slug)
            if not agent_id:
                continue
            conn.execute(
                """
                INSERT INTO agent_source_assignments(
                    agent_id, source_id, enabled, priority, created_at, updated_at
                ) VALUES(%s, %s, TRUE, %s, %s, %s)
                ON CONFLICT (agent_id, source_id) DO NOTHING
                """,
                (agent_id, source_id, priority * 10, timestamp, timestamp),
            )


def _reconcile_managed_source_defaults(conn: Any) -> None:
    """Upgrade known legacy SEC seeds without replacing admin-edited values."""
    timestamp = utc_now()
    policy_json = json.dumps(SEC_REQUEST_POLICY, ensure_ascii=False)
    conn.execute(
        """
        UPDATE data_sources
        SET status = 'active',
            access_model = 'open',
            max_items = 8,
            notes = %s,
            config_json = %s,
            updated_at = %s
        WHERE url = %s
          AND status = 'paused'
          AND access_model = 'authenticated'
          AND notes = %s
          AND config_json = '{}'
        """,
        (
            "遵守 SEC Fair Access：可识别 User-Agent、每秒 1 次、"
            "429/503 退避、15 分钟抓取间隔",
            policy_json,
            timestamp,
            (
                "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
                "&type=8-k&company=&dateb=&owner=include&start=0&count=40"
                "&output=atom"
            ),
            "SEC 要求可识别联系信息和限速策略；完成专用 User-Agent 后启用",
        ),
    )
    conn.execute(
        """
        UPDATE data_sources
        SET config_json = %s, updated_at = %s
        WHERE url = 'https://www.sec.gov/news/pressreleases.rss'
          AND config_json = '{}'
        """,
        (policy_json, timestamp),
    )


def _seed_settings(conn: Any) -> None:
    now = utc_now()
    settings = [
        ("agent_user_agent_detection", "true", "boolean", now),
        ("machine_content_endpoint", "true", "boolean", now),
        ("automatic_json_ld", "true", "boolean", now),
        ("x402_payments", "true", "boolean", now),
        ("payment_failure_alerts", "true", "boolean", now),
        ("analytics_retention_days", "120", "integer", now),
    ]
    conn.cursor().executemany(
        """
        INSERT INTO app_settings(key, value, value_type, updated_at)
        VALUES(%s, %s, %s, %s)
        """,
        settings,
    )
