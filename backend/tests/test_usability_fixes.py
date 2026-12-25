"""问答依据、离线兜底、写锁、天气文字、农事表单与登录锁定的回归测试。"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_current_user
from app.api.farming_records import router as records_router
from app.core.field_environment import environment_context, environment_text
from app.core.weather_policy import agriculture_today
from app.database import get_db
from app.middleware.rate_limit import LOGIN_IP_MAX_FAILURES, FailureWindowLimiter
from app.models.crop import CropPlanting
from app.models.farm import Farm
from app.models.farming_record import FarmingRecord
from app.models.field import Field
from app.models.user import User
from app.schemas.agent import AgentDecisionRequest, AgentDecisionResponse
from app.services import agent_service
from app.services.agent_service import AgriAgentService, AgriTools
from app.services.weather_service import WMO_WEATHER, WeatherService


@pytest_asyncio.fixture
async def context(test_session, monkeypatch):
    user = User(username="usability-owner", password_hash="x", role="customer", is_active=True)
    test_session.add(user)
    await test_session.flush()
    farm = Farm(name="测试农场", owner_id=user.id)
    test_session.add(farm)
    await test_session.flush()
    field = Field(farm_id=farm.id, name="1号棚", area=1)
    test_session.add(field)
    await test_session.flush()
    crop = CropPlanting(field_id=field.id, crop="番茄", planting_date=agriculture_today() - timedelta(days=30), status="active")
    test_session.add(crop)
    await test_session.flush()
    test_session.add(FarmingRecord(field_id=field.id, crop_planting_id=crop.id, record_type="spraying",
        record_date=agriculture_today() - timedelta(days=2), input_name="测试药剂", safety_interval_days=7))
    await test_session.commit()

    async def offline(db, field, days):
        return WeatherService._fallback_safe_weather(days)
    monkeypatch.setattr(WeatherService, "get_field_weather", offline)
    return SimpleNamespace(db=test_session, user=user, field=field, crop=crop)


@pytest.fixture
def no_model(monkeypatch):
    async def resolve(*args, **kwargs):
        return {"api_key": "", "base_url": "", "model_name": ""}
    monkeypatch.setattr(agent_service.SettingsService, "resolve_agri_model", resolve)
    monkeypatch.setattr(agent_service.settings, "LLM_API_KEY", "", raising=False)


async def ask(context, query):
    return await AgriAgentService.decide(context.db, AgentDecisionRequest(
        query=query, field_id=context.field.id, crop_planting_id=context.crop.id), current_user=context.user)


@pytest.mark.asyncio
async def test_harvest_question_evidence_is_readable_text(context):
    decision = await ask(context, "番茄什么时候可以采收？")
    assert all(isinstance(item["content"], str) for item in decision.evidences)
    history = next(item for item in decision.evidences if "施药履历" in item["source"])["content"]
    assert "测试药剂" in history and (agriculture_today() + timedelta(days=5)).isoformat() in history
    assert not any(item["content"].startswith("{") for item in decision.evidences)


@pytest.mark.asyncio
async def test_missing_model_says_so_instead_of_answering_something_else(context, no_model):
    decision = await ask(context, "番茄种植要注意什么？")
    assert decision.answer_source == "rules" and decision.can_proceed is False
    assert "还没有得到回答" in decision.conclusion and "严禁" not in decision.conclusion


@pytest.mark.asyncio
async def test_answer_source_and_old_payload_compatibility(context, monkeypatch):
    async def model(**kwargs):
        return {"answer_source": "model", "conclusion": "一般说明", "confidence": 0.9, "recommendations": [], "risks": []}
    monkeypatch.setattr(AgriAgentService, "_synthesize_with_llm", model)
    decision = await ask(context, "番茄种植要注意什么？")
    assert decision.answer_source == "model"
    old = decision.model_dump()
    old.pop("answer_source")
    assert AgentDecisionResponse.model_validate(old).answer_source is None


@pytest.mark.asyncio
async def test_no_open_transaction_while_waiting_for_the_model(context, monkeypatch):
    now = agriculture_today().isoformat() + "T08:00:00+08:00"

    async def online(db, field, days):
        return {"current": {"temperature": 20, "humidity": 60, "rainfall": 0, "wind_speed": 1, "weather": "晴朗",
                            "timestamp": now, "source": "test"}, "spray_safety": {}, "forecasts": []}
    monkeypatch.setattr(WeatherService, "get_field_weather", online)
    original, commits = context.db.commit, []

    async def commit():
        commits.append(1)
        await original()
    monkeypatch.setattr(context.db, "commit", commit)
    await AgriTools.get_weather(context.db, field_id=context.field.id)
    assert commits and not context.db.in_transaction()


def test_weather_codes_have_plain_names():
    assert WMO_WEATHER[85] == "小阵雪" and WMO_WEATHER[73] == "中雪"
    assert set(WMO_WEATHER) >= {0, 45, 56, 57, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99}


def test_environment_text_is_plain_language():
    text = environment_text(environment_context(SimpleNamespace(facility_type="greenhouse")))
    assert "温室/大棚" in text and "尚无现场观测" in text and "{" not in text


@pytest.mark.asyncio
async def test_record_form_rejects_cleared_date_and_long_dosage(context):
    app = FastAPI()
    app.include_router(records_router)
    app.dependency_overrides[get_db] = lambda: context.db
    app.dependency_overrides[get_current_user] = lambda: context.user
    body = {"field_id": context.field.id, "record_type": "irrigation", "operation_content": "滴灌"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
        cleared = await client.post("/api/farming-records", json={**body, "operation_date": None})
        assert cleared.status_code == 422 and "作业日期" in cleared.json()["detail"]
        long_text = await client.post("/api/farming-records", json={**body, "dosage": "每亩大概用了两桶水，兑药以后均匀喷洒到叶面和叶背"})
        assert long_text.status_code == 422 and "用量" in long_text.json()["detail"]
        assert (await client.post("/api/farming-records", json=body)).status_code == 201


def test_one_account_lockout_leaves_other_accounts_usable():
    limiter = FailureWindowLimiter(max_failures=5, window_seconds=300, ip_max_failures=LOGIN_IP_MAX_FAILURES)
    ip, typo, admin = ("ip", "local"), ("account", "typo"), ("account", "admin")
    for _ in range(5):
        assert limiter.begin_attempt((ip, typo))
        limiter.finish_attempt((ip, typo), False, typo)
    assert not limiter.begin_attempt((ip, typo))
    assert 290 < limiter.retry_after((ip, typo)) <= 300
    assert limiter.begin_attempt((ip, admin))
    limiter.finish_attempt((ip, admin), True, admin)
    for index in range(LOGIN_IP_MAX_FAILURES - 5):
        key = ("account", f"guess-{index}")
        assert limiter.begin_attempt((ip, key))
        limiter.finish_attempt((ip, key), False, key)
    assert not limiter.begin_attempt((ip, admin))
