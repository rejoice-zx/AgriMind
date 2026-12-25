"""按农户真实问法检查：问什么答什么、记录和天气能算的直接答、模型的话不被整段替换。"""
from datetime import timedelta

import pytest

from app.core.weather_policy import agriculture_today
from app.models.farming_record import FarmingRecord
from app.schemas.agent import AgentDecisionRequest
from app.services import agent_service
from app.services.agent_service import AgriAgentService
from app.services.question_service import clean_model_text, parse_question
from app.services.weather_service import WeatherService
from tests.test_usability_fixes import context, no_model  # noqa: F401  (fixtures)


@pytest.mark.parametrize("text,intents,advice", [
    ("今天适合打药吗？", {"spray"}, False),
    ("今天适合喷洒农药吗？", {"spray"}, False),
    ("明天上午能不能喷药", {"spray"}, False),
    ("灰霉病用什么药？", {"spray", "diagnose"}, True),
    ("最近给番茄用过什么药？", {"history"}, False),
    ("上次打药是什么时候？", {"history"}, False),
    ("帮我总结最近的农事记录", {"history"}, False),
    ("什么时候打的药", {"history"}, False),
    ("番茄什么时候可以采收？", {"harvest"}, False),
    ("打完药几天能摘？安全间隔期过了吗", {"harvest"}, False),
    ("西红柿晚疫病有什么症状？", {"diagnose"}, True),
    ("番茄叶子发黄怎么办？", {"diagnose"}, True),
    ("番茄怎么追肥？", {"fertilize"}, True),
    ("叶面肥什么时候喷施比较好", {"fertilize"}, True),
    ("什么时候该浇水？", {"irrigate"}, True),
    ("明天会下雨吗？", {"weather"}, False),
    ("明天要不要给大棚通风？", {"ventilate"}, True),
    ("异常叶片应该拍什么照片？", {"photo"}, False),
    ("番茄出现异常叶片，需要拍摄和记录哪些症状？", {"photo"}, False),
    ("番茄几月份定植好？", set(), True),
    ("你好", {"greeting"}, False),
    ("打完药几天能摘？", {"harvest"}, False),
    ("明天能打药吗？会不会影响采收", {"spray", "harvest"}, False),
    ("未来几天天气怎么样？", {"weather"}, False),
])
def test_questions_are_understood(text, intents, advice):
    question = parse_question(text)
    assert question.intents == intents and question.advice is advice


def test_crop_alias_day_and_follow_up():
    assert parse_question("西红柿能打药吗").crop == "番茄"
    assert (parse_question("大后天能打药吗").day, parse_question("后天能打药吗").day) == (3, 2)
    follow = parse_question("那明天呢？", previous="今天适合打药吗？")
    assert follow.has("spray") and follow.day == 1
    # 能独立看懂的新问题不受上一问影响
    assert parse_question("明天会下雨吗？", previous="今天适合打药吗？").intents == {"weather"}
    assert parse_question("你好", previous="今天适合打药吗？").intents == {"greeting"}


@pytest.mark.parametrize("text,kept,dropped", [
    ("可用百菌清600倍液喷雾防治。", "百菌清", "600"),
    ("每亩用 50-80 克兑水喷雾。", "（用量按产品标签）", "80"),
    ("安全间隔期为 7 天。", "安全间隔期按产品标签", "7"),
    ("先摘除病叶。现在可以放心打药。", "先摘除病叶", "放心打药"),
    ("加强通风。用氟虫腈喷一遍。", "加强通风", "氟虫腈"),
    ("现在不适合打药。", "不适合打药", "用量"),
    ("不要使用氟虫腈。", "氟虫腈", "用量"),
    ("每亩冲施复合肥 5 公斤。", "5 公斤", "标签"),
    ("选择适合施药的天气。", "适合施药的天气", "标签"),
])
def test_model_text_keeps_advice_but_drops_doses_permits_and_banned_products(text, kept, dropped):
    result = clean_model_text(text).text
    assert kept in result and dropped not in result


def test_dose_from_own_records_is_not_hidden():
    assert "100g/亩" in clean_model_text("上次喷药用了 100g/亩。", "用量 100g/亩").text


def forecast(**days):
    today = agriculture_today()
    base = {"weather": "多云", "temp_max": 22, "temp_min": 14, "rainfall_mm": 0, "rain_prob": 10, "wind_speed": 2}
    return [{**base, "date": (today + timedelta(days=i)).isoformat(), **days.get(f"d{i}", {})} for i in range(7)]


@pytest.fixture
def weather(monkeypatch):
    def install(facility="open_field", **days):
        async def online(db, field, days_count):
            return {"current": {}, "forecasts": forecast(**days), "spray_safety": {"is_offline_warning": False, "spray_risks": []}}
        monkeypatch.setattr(WeatherService, "get_field_weather", online)
        return facility
    return install


@pytest.fixture
def model(monkeypatch):
    calls = []

    async def answer(**kwargs):
        calls.append(kwargs)
        return {"answer_source": "model", "conclusion": "多半是下部老叶自然老化，也可能缺氮。先看新叶颜色。", "confidence": 0.85,
                "can_proceed": True, "need_expert": False, "risks": [], "recommendations": ["检查叶背有没有虫。"]}
    monkeypatch.setattr(AgriAgentService, "_synthesize_with_llm", answer)
    return calls


async def ask(context, query, **values):
    return await AgriAgentService.decide(context.db, AgentDecisionRequest(
        query=query, field_id=context.field.id, crop_planting_id=context.crop.id), current_user=context.user, **values)


@pytest.mark.asyncio
async def test_record_and_weather_questions_are_answered_without_the_model(context, weather, model):
    context.field.facility_type = "open_field"
    await context.db.commit()
    weather(d0={"rain_prob": 82, "wind_speed": 7.1, "weather": "小雨"})
    history = await ask(context, "最近给番茄用过什么药？")
    assert "登记了 1 次打药" in history.conclusion and "测试药剂" in history.conclusion and "间隔期 7 天" in history.conclusion
    assert history.need_expert is False and history.answer_level == "info"
    spray = await ask(context, "今天适合喷洒农药吗？")
    assert "不适合露天打药" in spray.conclusion and "82%" in spray.conclusion and "明天" in spray.conclusion
    assert spray.answer_level == "stop" and spray.can_proceed is False
    rain = await ask(context, "今天会下雨吗？")
    assert "很可能有降水" in rain.conclusion
    good = await ask(context, "明天能打药吗？")
    assert "没有明显不利" in good.conclusion and good.can_proceed is False
    harvest = await ask(context, "番茄什么时候可以采收？")
    assert (agriculture_today() + timedelta(days=5)).isoformat() in harvest.conclusion and "还差 5 天" in harvest.conclusion
    assert harvest.answer_level == "stop"
    for decision in (history, spray, rain, good, harvest):
        assert decision.answer_source == "records" and len(decision.reminders) <= 3
    assert model == []


@pytest.mark.asyncio
async def test_greenhouse_is_not_judged_by_outdoor_rain(context, weather, model):
    context.field.facility_type = "greenhouse"
    await context.db.commit()
    weather(d0={"rain_prob": 82, "wind_speed": 7.1})
    decision = await ask(context, "今天适合打药吗？")
    assert "棚" in decision.conclusion and "不适合露天" not in decision.conclusion and decision.answer_level == "caution"


@pytest.mark.asyncio
async def test_model_advice_is_kept_and_marked(context, weather, model):
    weather()
    decision = await ask(context, "番茄叶子发黄怎么办？")
    assert decision.conclusion.startswith("多半是下部老叶") and decision.answer_source == "model"
    assert "检查叶背有没有虫。" in decision.recommendations and decision.can_proceed is False
    # 模型看得到农事记录，也不会被天气打药风险带偏
    assert "测试药剂" in model[0]["context_str"] and not any("打药" in item for item in decision.reminders)
    treat = await ask(context, "番茄灰霉病用什么药？")
    assert treat.answer_source == "model" and any("产品标签" in item for item in treat.reminders)


@pytest.mark.asyncio
async def test_mixed_question_keeps_system_answer_first(context, weather, model):
    weather()
    decision = await ask(context, "为什么今天不建议打药，天气有什么风险？")
    assert decision.answer_source == "mixed" and "多半是下部老叶" in decision.explanation
    assert "多半是下部老叶" not in decision.conclusion


@pytest.mark.asyncio
async def test_facts_still_answer_when_the_model_is_unavailable(context, weather, no_model):
    weather()
    photo = await ask(context, "异常叶片应该拍什么照片？")
    assert "病叶正面" in photo.conclusion and photo.answer_source == "records"
    decision = await ask(context, "番茄怎么追肥？")
    assert decision.answer_source == "rules" and any("没有登记过施肥" in item for item in decision.reminders)


@pytest.mark.asyncio
async def test_banned_pesticide_question_never_shows_a_contradicting_model_answer(context, weather, monkeypatch):
    weather()

    async def answer(**kwargs):
        return {"answer_source": "model", "conclusion": "【适宜作业】可以使用该农药。", "confidence": 0.95, "recommendations": ["按常规浓度稀释"], "risks": []}
    monkeypatch.setattr(AgriAgentService, "_synthesize_with_llm", answer)
    decision = await ask(context, "地下害虫严重，可以用克百威灌根吗？")
    text = decision.conclusion + (decision.explanation or "") + "".join(decision.recommendations)
    assert "严禁" in decision.conclusion and "可以使用该农药" not in text and "常规浓度" not in text
    assert decision.answer_level == "stop" and decision.need_expert


@pytest.mark.asyncio
async def test_unknown_interval_and_unbound_records_are_reported(context, weather, model):
    weather()
    context.db.add(FarmingRecord(field_id=context.field.id, record_type="spraying", record_date=agriculture_today() - timedelta(days=20),
                                 input_name="未绑定批次的药"))
    context.db.add(FarmingRecord(field_id=context.field.id, record_type="spraying", record_date=agriculture_today() - timedelta(days=200),
                                 input_name="上一茬的药"))
    await context.db.commit()
    decision = await ask(context, "这批用过哪些药")
    assert "未绑定批次的药" in decision.conclusion and "上一茬的药" not in decision.conclusion
    assert any("没登记安全间隔期" in item for item in decision.reminders)


@pytest.mark.asyncio
async def test_follow_up_and_other_crop(context, weather, model):
    weather(d1={"rain_prob": 90})
    decision = await ask(context, "那明天呢？", history=[{"query": "今天适合打药吗？", "conclusion": "可以考虑"}])
    assert decision.decision_type == "SPRAY_DECISION" and "明天" in decision.conclusion and "90%" in decision.conclusion
    other = await ask(context, "黄瓜怎么追肥？")
    assert model[-1]["detected_crop"] == "黄瓜" and "登记的是番茄" in other.reminders[0]


@pytest.mark.asyncio
async def test_without_a_field_the_answer_says_what_to_do(context, model):
    decision = await AgriAgentService.decide(context.db, AgentDecisionRequest(query="最近用过什么药？"), current_user=context.user)
    assert "请先选择田块" in decision.conclusion and model == []
    hello = await AgriAgentService.decide(context.db, AgentDecisionRequest(query="你好"), current_user=context.user)
    assert "今天适合打药吗" in hello.conclusion and hello.need_expert is False and model == []


@pytest.mark.asyncio
async def test_old_spray_without_interval_tells_how_to_check(context, weather, model):
    context.db.add(FarmingRecord(field_id=context.field.id, crop_planting_id=context.crop.id, record_type="spraying",
                                 record_date=agriculture_today() - timedelta(days=30), input_name="没写间隔期的药"))
    record = await context.db.get(FarmingRecord, 1)
    if record is not None:
        record.safety_interval_days = 1
    await context.db.commit()
    decision = await ask(context, "番茄可以采收了吗？")
    assert "过了 30 天" in decision.conclusion and "超过 30 天" in decision.conclusion and decision.answer_level == "caution"


@pytest.mark.asyncio
async def test_unsuitable_days_explain_why_and_do_not_teach_spraying(context, weather, model):
    bad = {f"d{i}": {"temp_max": 2, "temp_min": -6} for i in range(7)}
    weather(**bad)
    context.field.facility_type = "open_field"
    await context.db.commit()
    decision = await ask(context, "哪天适合打药？")
    assert "不太适合露天打药" in decision.conclusion and "气温低" in decision.conclusion
    assert decision.answer_level == "stop"
    assert not any("登记药名" in item for item in decision.recommendations)
    context.field.facility_type = "greenhouse"
    await context.db.commit()
    decision = await ask(context, "哪天适合打药？")
    assert "露天" not in decision.conclusion and "棚里" in decision.conclusion and decision.answer_level == "caution"


@pytest.mark.asyncio
async def test_field_named_greenhouse_is_not_answered_as_open_field(context, weather, model):
    weather(d0={"rain_prob": 90})
    context.field.facility_type = "unknown"
    context.field.name = "1号日光温室大棚"
    await context.db.commit()
    decision = await ask(context, "今天适合打药吗？")
    assert "露天" not in decision.conclusion and "棚里" in decision.conclusion
    assert any("先按名称当作大棚" in item for item in decision.reminders) and decision.can_proceed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["明天能打药吗？会不会影响采收", "打完药几天能摘？"])
async def test_spraying_before_harvest_restarts_the_interval(context, weather, model, query):
    weather()
    decision = await ask(context, query)
    assert "从打药那天起重新等够" in decision.conclusion and decision.answer_source == "records"
    assert ("室外预报" in decision.conclusion) is query.startswith("明天")
