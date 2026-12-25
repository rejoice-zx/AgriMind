"""看懂农户的问题，并用田块记录和天气直接回答能算清楚的部分。

这里只做确定性的事：分辨问的是什么、查了哪些记录、按天气规则和已登记的间隔期推算。
一般种植知识交给模型回答，模型文字经 clean_model_text 处理后再展示。
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.core.pesticide_standards import find_all_banned_pesticides
from app.core.weather_policy import agriculture_today, evaluate_spray_weather, finite_number
from app.models.farming_record import (
    FIELD_MANAGEMENT_TYPES, IRRIGATION_TYPES, is_fertilizing_record, is_spraying_record,
)

# 答案里的“别做”只用于真正的停止信号；“缺信息”与“一般说明”分开，避免所有问题都显示成暂缓实施。
LEVEL_STOP, LEVEL_CAUTION, LEVEL_INFO = "stop", "caution", "info"

CROP_ALIASES = {
    "番茄": ("番茄", "西红柿", "圣女果"), "黄瓜": ("黄瓜",), "辣椒": ("辣椒", "青椒", "尖椒", "彩椒"),
    "茄子": ("茄子",), "西瓜": ("西瓜",), "甜瓜": ("甜瓜", "香瓜"), "草莓": ("草莓",),
    "土豆": ("土豆", "马铃薯"), "白菜": ("白菜",), "生菜": ("生菜",), "豆角": ("豆角", "豇豆"),
    "玉米": ("玉米",), "小麦": ("小麦",), "水稻": ("水稻",), "葡萄": ("葡萄",),
}
DISEASES = ("灰霉病", "早疫病", "晚疫病", "叶霉病", "白粉病", "霜霉病", "青枯病", "病毒病", "炭疽病",
            "枯萎病", "根腐病", "疫病", "叶斑病", "软腐病")

_SPRAY = re.compile(r"打药|喷药|施药|用药|上药|农药|药剂|防虫|防病|杀虫|杀菌|打[^，。？?]{0,4}药|喷[^，。？?]{0,8}药|喷洒|喷施|喷雾|用[^，。？?]{0,4}药|什么药|哪种药|啥药")
_FOLIAR = re.compile(r"喷洒|喷施|喷雾")
_HISTORY = re.compile(
    r"[用打喷施浇追做干灌]过|上次|上一次|最近一次|多久没|几天没|履历|历史|"
    r"(?:农事|用药|施药|打药|施肥|浇水|灌溉|作业|田间)(?:的)?记录|记录(?:里|中)|"
    r"(?:总结|汇总|回顾|(?<!怎么)(?<!如何)整理)[^，。？?]{0,8}(?:农事|作业|记录|用药|施肥)|"
    r"[用打喷施浇追](?:了|的)(?:什么|哪些|几次|多少次)|(?:什么时候|哪天)[^，。？?]{0,6}[用打喷施浇追]的")
_FERTILIZE = re.compile(r"施肥|水肥|冲施|追肥|底肥|基肥|氮肥|钾肥|磷肥|叶面肥|补肥|缺肥|复合肥|有机肥|上肥|用什么肥|肥料")
_IRRIGATE = re.compile(r"浇水|灌溉|滴灌|浇[^，。？?]{0,3}水|补水|缺水|要不要浇|该浇|能浇")
_WEATHER = re.compile(r"天气|下雨|降雨|有雨|雨水|刮风|大风|气温|多少度|降温|升温|霜冻|寒潮|下雪|高温|预报")
_VENTILATE = re.compile(r"通风|放风|保温|盖膜|揭膜|揭帘|棚温|湿度大")
_INTERVAL = re.compile(r"安全间隔期|间隔期")
_HARVEST = re.compile(r"采收|采摘|收获|能摘|可以摘|该摘|上市|能不能摘|可以吃|能吃")
_TIMING = re.compile(r"适合|适宜|能不能|能否|可不可以|可以|能[^，。？?]{0,12}吗|行吗|行不行|要不要|什么时候|何时|哪天|几点|今天|明天|后天|周末|现在|还能|多久|几天|天气|风险|时间")
_DIAGNOSE = re.compile(r"诊断|得病|发黄|变黄|枯萎|萎蔫|打蔫|斑点|病斑|生病|卷叶|烂|发霉|长虫|虫害|害虫|病害|症状|什么病|不长|落花|落果|裂果")
_PHOTO = re.compile(r"拍(?:什么|哪|照|摄|些)|怎么拍|照片[^，。？?]{0,6}(?:怎么|什么|哪)")
_AFTER_SPRAY = re.compile(r"[打喷施用](?:完|了|过)药|[打喷施用]药(?:之后|以后|后|完)")
_GDD = re.compile(r"积温|几天成熟|多久成熟|什么时候(?:开花|成熟|结果)|生长期|物候")
_ADVICE = re.compile(r"怎么|怎样|如何|为什么|为啥|原因|建议|方案|注意什么|注意事项|管理|什么药|哪种药|啥药|分析|解释|需要|补充|区别|症状")
_GREETING = re.compile(r"^(?:你好|您好|在吗|嗨|哈喽|hi|hello|谢谢|多谢|感谢|你是谁|你能做什么|你会什么|能帮我什么|怎么用)[啊呀吗呢了你]*[！!。.？?~～\s]*$", re.I)
_FOLLOW_UP = re.compile(r"^(?:那|那么|然后|还有|如果|要是|换成|明天|后天|大后天|周末|为什么|怎么办)")


@dataclass
class Question:
    text: str
    intents: set = field(default_factory=set)
    advice: bool = False          # 想听建议或解释，需要模型
    topic: str = "all"            # 历史查询问的是哪类记录
    day: Optional[int] = None     # 0=今天，1=明天……
    several_days: bool = False
    crop: Optional[str] = None
    disease: Optional[str] = None

    def has(self, *names: str) -> bool:
        return bool(self.intents.intersection(names))

    @property
    def after_spray(self) -> bool:
        return self.has("harvest") and bool(_AFTER_SPRAY.search(self.text))

    @property
    def needs_records(self) -> bool:
        return self.has("history", "harvest", "spray", "weather", "irrigate")


def _parse_day(text: str) -> Tuple[Optional[int], bool]:
    for words, offset in ((("大后天",), 3), (("后天",), 2), (("明天", "明日", "明早", "明晚"), 1),
                          (("今天", "今日", "现在", "今晚", "今早", "眼下"), 0)):
        if any(word in text for word in words):
            return offset, False
    weekday = re.search(r"(?:周|星期|礼拜)([一二三四五六日天])", text)
    if weekday:
        target = "一二三四五六日".index(weekday.group(1).replace("天", "日"))
        return (target - agriculture_today().weekday()) % 7, False
    if "周末" in text:
        return (5 - agriculture_today().weekday()) % 7, False
    return None, bool(re.search(r"最近|近期|这几天|未来|这周|本周|下周|一周|几天|哪天|什么时候|何时", text))


def _intents(text: str) -> set:
    found = set()
    if _GREETING.match(text.strip()):
        return {"greeting"}
    if _HISTORY.search(text):
        found.add("history")
    spray_words = _SPRAY.search(text)
    # “喷施叶面肥”是施肥，不是打药
    if spray_words and _FOLIAR.fullmatch(spray_words.group()) and "肥" in text and "药" not in text:
        spray_words = None
    if spray_words and "history" not in found and not _INTERVAL.search(text):
        found.add("spray")
    if _FERTILIZE.search(text) and "history" not in found:
        found.add("fertilize")
    if _IRRIGATE.search(text) and "history" not in found and "fertilize" not in found:
        found.add("irrigate")
    if (_HARVEST.search(text) and _TIMING.search(text) or _INTERVAL.search(text)) and "history" not in found:
        found.add("harvest")
        # “打完药几天能摘”问的是采收，不是问能不能打药
        if _AFTER_SPRAY.search(text):
            found.discard("spray")
    if _PHOTO.search(text):
        found.add("photo")
    elif _DIAGNOSE.search(text) or any(name in text for name in DISEASES):
        found.add("diagnose")
    if _GDD.search(text):
        found.add("gdd")
    if _VENTILATE.search(text):
        found.add("ventilate")
    if _WEATHER.search(text):
        found.add("weather")
    return found


def parse_question(text: str, has_image: bool = False, previous: Optional[str] = None) -> Question:
    """previous 是同一对话里的上一问；“那明天呢？”这类短追问沿用它的话题。"""
    intents = _intents(text)
    source = text
    if previous and not has_image and len(text.strip()) <= 14 and "greeting" not in intents and (
            not intents or _FOLLOW_UP.match(text.strip())):
        inherited = _intents(previous) - {"greeting"}
        if not intents and inherited:
            intents, source = inherited, previous + " " + text
    if has_image:
        intents.add("diagnose")
        intents.discard("greeting")
    day, several = _parse_day(text)
    if day is None and not several and source is not text:
        day, several = _parse_day(source)
    topic = "all"
    if "history" in intents:
        if "肥" in source:
            topic = "fertilize"
        elif "药" in source:
            topic = "spray"
        elif re.search(r"浇|灌|滴", source):
            topic = "irrigate"
    crop = next((name for name, words in CROP_ALIASES.items() if any(word in source for word in words)), None)
    disease = next((name for name in DISEASES if name in source), None)
    # “天气怎么样”是在问情况，不是求建议
    advice = bool(_ADVICE.search(source.replace("怎么样", ""))) or not intents or bool(
        intents.intersection({"fertilize", "irrigate", "diagnose", "gdd", "ventilate"}) - ({"diagnose"} if "spray" in intents else set()))
    if intents == {"greeting"} or intents == {"photo"}:
        advice = False
    # “检查农事记录有什么注意事项”靠记录本身就能答；历史查询只有问原因、建议时才需要模型
    if intents == {"history"}:
        advice = bool(re.search(r"为什么|为啥|建议|分析|怎么办|怎么改", source))
    return Question(text=text, intents=intents, advice=advice, topic=topic, day=day, several_days=several,
                    crop=crop, disease=disease)


@dataclass
class Facts:
    """系统能确定的内容。lead 直接回答问题；side 是与问题相关、但不足以单独回答的事实。"""
    lead: List[str] = field(default_factory=list)
    side: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    level: str = LEVEL_INFO

    def raise_level(self, level: str) -> None:
        order = (LEVEL_INFO, LEVEL_CAUTION, LEVEL_STOP)
        self.level = max(self.level, level, key=order.index)


# ---------------------------------------------------------------- 日期与天气

def day_name(offset: int) -> str:
    day = agriculture_today() + timedelta(days=offset)
    label = {0: "今天", 1: "明天", 2: "后天", 3: "大后天"}.get(offset)
    text = f"{day.month} 月 {day.day} 日"
    return f"{label}（{text}）" if label else text


def _forecasts(weather: Optional[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    today, result = agriculture_today(), {}
    for item in (weather or {}).get("forecasts") or []:
        try:
            offset = (date.fromisoformat(str(item.get("date"))) - today).days
        except (TypeError, ValueError, AttributeError):
            continue
        if offset >= 0 and any(finite_number(item.get(key)) is not None for key in ("temp_max", "rain_prob", "rainfall_mm", "wind_speed")):
            result[offset] = item
    return result


def _day_text(item: Dict[str, Any]) -> str:
    parts = [str(item["weather"])] if item.get("weather") and item["weather"] != "未知" else []
    low, high = finite_number(item.get("temp_min")), finite_number(item.get("temp_max"))
    if low is not None and high is not None:
        parts.append(f"{low:g}～{high:g}℃")
    if finite_number(item.get("rain_prob")) is not None:
        parts.append(f"降水概率 {item['rain_prob']:g}%")
    if finite_number(item.get("wind_speed")) is not None:
        parts.append(f"最大风速 {item['wind_speed']:.1f} 米/秒")
    return "，".join(parts)


def _spray_problems(item: Dict[str, Any]) -> List[str]:
    """沿用系统统一的预防性天气规则，换成大白话；另外提示明显低温。"""
    check, problems = evaluate_spray_weather(item), []
    if check["reason_code"] == "weather_unknown":
        problems.append("预报数据不完整")
    if check["has_rain_soon"]:
        problems.append(f"可能有降水（概率 {item['rain_prob']:g}%）" if finite_number(item.get("rain_prob")) is not None else "有降水")
    if check["strong_wind_risk"]:
        problems.append(f"风大（最大 {item['wind_speed']:.1f} 米/秒）")
    if check["high_temp_risk"]:
        problems.append(f"气温高（最高 {item['temp_max']:g}℃）")
    high = finite_number(item.get("temp_max"))
    if high is not None and high < 10:
        problems.append(f"气温低（最高 {high:g}℃）")
    return problems


def _no_weather(weather: Optional[Dict[str, Any]]) -> str:
    advice = str(((weather or {}).get("spray_safety") or {}).get("advice") or "")
    if "经纬度" in advice:
        return "这块田还没有填位置，查不到天气预报。请到“农场与田块”补上天气位置。"
    return "暂时查不到天气预报。"


RESET_INTERVAL = "打了药，采收就要从打药那天起重新等够标签上的安全间隔期；快采收时先算好日子再打。"
SPRAY_RECORD_STEP = "打完药当天登记药名、用量和日期，方便以后推算采收时间。"


def spray_weather_facts(question: Question, weather: Optional[Dict[str, Any]], facility: str) -> Facts:
    facts, days = Facts(), _forecasts(weather)
    indoor = facility in ("greenhouse", "tunnel", "other")
    offset = question.day if question.day is not None else 0
    good = [day for day, item in sorted(days.items()) if day <= 7 and not _spray_problems(item)]
    target = days.get(offset)
    if question.day is None and question.several_days and days:
        if good:
            names = "、".join(f"{day_name(day)}{days[day].get('weather') or ''}" for day in good[:3])
            text = f"未来几天里，按室外预报条件较好的是：{names}。" + ("棚内还要看温度、湿度和能不能通风。" if indoor else "")
        else:
            kinds = [re.sub(r"（.*?）", "", problem) for item in days.values() for problem in _spray_problems(item)]
            reasons = "、".join(kind for kind, _ in Counter(kinds).most_common(3))
            text = (f"未来几天室外条件都一般，主要是{reasons}。棚内打药主要看棚里的温度、湿度和能不能通风，建议到棚里看过再定。" if indoor else
                    f"未来几天都不太适合露天打药，主要是{reasons}。" + ("如果这块是大棚，主要看棚内温湿度和通风。" if facility == "unknown" else ""))
            facts.raise_level(LEVEL_CAUTION if indoor else LEVEL_STOP)
    elif target is None:
        # 预报里没有这一天时，只用同一次查询给出的风险，不拿别的日期顶替
        risks = [] if not weather or (weather.get("spray_safety") or {}).get("is_offline_warning", True) else list(
            (weather.get("spray_safety") or {}).get("risks") or [])
        if risks and facility == "open_field":
            text = f"{day_name(offset)}不适合打药：{'；'.join(map(str, risks))}。"
            facts.raise_level(LEVEL_STOP)
        elif risks:
            text = f"还不能确定{day_name(offset)}适不适合打药：{'；'.join(map(str, risks))}"
            facts.raise_level(LEVEL_CAUTION)
        else:
            reason = f"天气预报里没有{day_name(offset)}的数据。" if days else _no_weather(weather)
            text = f"还不能判断{day_name(offset)}适不适合打药：{reason}可以先看现场的风、雨和气温。"
            facts.raise_level(LEVEL_CAUTION)
    else:
        problems = _spray_problems(target)
        name = day_name(offset)
        if indoor:
            text = f"{name}能不能打，主要看棚里的温度、湿度和能不能通风，先到棚里看过再定。" + (
                f"室外{'、'.join(problems)}，通风可能受影响。" if problems else f"室外预报没有明显不利：{_day_text(target)}。")
            facts.raise_level(LEVEL_CAUTION)
        elif problems:
            text = f"{name}不适合露天打药：{'、'.join(problems)}。"
            if facility == "unknown":
                text += "如果这块是大棚，风和雨影响较小，要看棚内温湿度和通风。"
            facts.raise_level(LEVEL_STOP if problems != ["预报数据不完整"] else LEVEL_CAUTION)
        else:
            text = f"{name}的室外预报没有明显不利：{_day_text(target)}。"
            text += "从天气看可以考虑，" + ("如果是大棚还要看棚内情况；" if facility == "unknown" else "") + "动手前再看一眼现场。"
        later = [day for day in good if day > offset][:2]
        if problems and later:
            text += f"后面条件较好的是{'、'.join(day_name(day) for day in later)}。"
    if re.search(r"上午|下午|几点|早上|傍晚|中午", question.text):
        text += "预报只有全天数据，分不出上午还是下午。"
    facts.lead.append(text)
    # 已经说了不适合，就不再教怎么打药
    if facts.level != LEVEL_STOP:
        facts.side.append("以上只看天气，不构成作业许可；药剂和用量以产品标签为准。")
        facts.steps = ["动手前核对产品标签：适用作物、用量和安全间隔期。", SPRAY_RECORD_STEP]
    else:
        facts.steps = ["等没雨、风小、气温合适时再打，动手前重新看一次预报。"]
    if facility == "unknown":
        facts.side.append("这块田还没登记是露地还是大棚，到“农场与田块”补上后判断会更准。")
    return facts


def weather_facts(question: Question, weather: Optional[Dict[str, Any]], facility: str) -> Facts:
    facts, days = Facts(), _forecasts(weather)
    if not days:
        facts.lead.append(_no_weather(weather))
        facts.raise_level(LEVEL_CAUTION)
        return facts
    if question.day is not None:
        shown = [question.day] if question.day in days else []
        if not shown:
            facts.lead.append(f"天气预报里没有{day_name(question.day)}的数据。")
            facts.raise_level(LEVEL_CAUTION)
            return facts
    else:
        shown = [day for day in sorted(days) if day < (5 if question.several_days or "风险" in question.text else 2)]
    asks_rain = re.search(r"雨|雪", question.text)
    if len(shown) == 1:
        item, chance = days[shown[0]], finite_number(days[shown[0]].get("rain_prob"))
        head = ""
        if asks_rain and chance is not None:
            head = "很可能有降水，" if chance >= 50 else "有可能下，但概率不高，" if chance >= 20 else "基本不会下，"
        facts.lead.append(f"{day_name(shown[0])}{head}{_day_text(item)}。")
    else:
        facts.lead.append("室外预报：\n" + "\n".join(f"- {day_name(day)}：{_day_text(days[day])}" for day in shown))
    lows = [(finite_number(days[day].get("temp_min")), day) for day in shown if finite_number(days[day].get("temp_min")) is not None]
    highs = [(finite_number(days[day].get("temp_max")), day) for day in shown if finite_number(days[day].get("temp_max")) is not None]
    if lows and min(lows)[0] <= 5:
        facts.side.append(f"{day_name(min(lows)[1])}最低 {min(lows)[0]:g}℃，注意防寒保温。")
    if highs and max(highs)[0] >= 32:
        facts.side.append(f"{day_name(max(highs)[1])}最高 {max(highs)[0]:g}℃，注意遮阴降温，避开中午作业。")
    windy = [day for day in shown if (finite_number(days[day].get("wind_speed")) or 0) >= 8]
    if windy:
        facts.side.append(f"{day_name(windy[0])}风比较大，检查棚膜和支架是否牢固。")
    if facility != "open_field":
        facts.side.append("这是室外天气，棚内温湿度要以实测为准。")
    return facts


# ---------------------------------------------------------------- 农事记录

def _matches_topic(record_type: str, topic: str) -> bool:
    if topic == "spray":
        return is_spraying_record(record_type)
    if topic == "fertilize":
        return is_fertilizing_record(record_type)
    if topic == "irrigate":
        value = str(record_type or "").strip().lower()
        return value in IRRIGATION_TYPES or "灌" in value or "浇" in value
    return True


def _type_name(record_type: str) -> str:
    value = str(record_type or "").strip().lower()
    if is_spraying_record(value):
        return "打药"
    if _matches_topic(value, "irrigate"):
        return "浇水"
    if is_fertilizing_record(value):
        return "施肥"
    if value in FIELD_MANAGEMENT_TYPES:
        return "田间管理"
    return {"weeding": "除草", "harvest": "采收", "inspection": "巡田"}.get(value, value if re.search(r"[一-鿿]", value) else "其他农事")


def _ago(days: Any) -> str:
    return "今天" if days == 0 else f"{days} 天前" if isinstance(days, int) and days > 0 else ""


def record_line(item: Dict[str, Any]) -> str:
    parts = [f"{item.get('record_date')}（{_ago(item.get('days_ago'))}）" if _ago(item.get("days_ago")) else str(item.get("record_date")),
             _type_name(item.get("record_type"))]
    name = item.get("input_name")
    amount = item.get("input_amount")
    unit = item.get("unit") or ""
    detail = str(name) if name else ""
    if amount is not None:
        detail += f"，用量 {amount:g}{unit}" if isinstance(amount, (int, float)) else f"，用量 {amount}{unit}"
    if detail:
        parts.append(detail.strip("，"))
    if item.get("description") and item["description"] != "常规田间农事作业":
        parts.append(str(item["description"])[:60])
    text = " · ".join(parts)
    if is_spraying_record(item.get("record_type")):
        interval = item.get("safety_interval_days")
        text += f" · 间隔期 {interval} 天" if interval is not None else " · 没登记间隔期"
    return text


def _window(text: str) -> Tuple[Optional[int], str]:
    number = re.search(r"(?:近|最近|过去)?\s*(\d{1,3})\s*天", text)
    if number:
        return int(number.group(1)), f"最近 {number.group(1)} 天"
    for words, days, label in ((("半个月", "两周", "两个星期"), 15, "最近半个月"), (("一周", "这周", "本周", "一个星期"), 7, "最近一周"),
                               (("一个月", "这个月", "本月"), 30, "最近一个月"), (("昨天",), 1, "昨天到今天"), (("今天",), 0, "今天")):
        if any(word in text for word in words):
            return days, label
    return None, ""


def history_facts(question: Question, history: Optional[Dict[str, Any]], crop: Optional[str]) -> Facts:
    facts = Facts()
    if history is None:
        facts.lead.append("农事记录暂时读取失败，请稍后再问，或到农事日历里查看。")
        facts.raise_level(LEVEL_CAUTION)
        return facts
    what = {"spray": "打药", "fertilize": "施肥", "irrigate": "浇水", "all": "农事"}[question.topic]
    scope = f"这批{crop}" if crop else "这块田"
    items = [item for item in history.get("records") or [] if _matches_topic(item.get("record_type"), question.topic)]
    days, label = _window(question.text)
    recent = [item for item in items if days is None or (isinstance(item.get("days_ago"), int) and 0 <= item["days_ago"] <= days)]
    if not items:
        facts.lead.append(f"{scope}没有登记过{what}记录。没有记录不等于没做过，如果实际做过请补登。")
    elif not recent:
        facts.lead.append(f"{scope}{label}没有{what}记录。更早的最近一次是：{record_line(items[0])}。")
    elif re.search(r"上次|上一次|最近一次|多久没|几天没", question.text):
        facts.lead.append(f"{scope}最近一次{what}：{record_line(recent[0])}。")
    else:
        shown = recent[:6]
        facts.lead.append(f"{scope}{label + '里' if label else ''}登记了 {len(recent)} 次{what}：\n" + "\n".join(f"- {record_line(item)}" for item in shown)
                          + (f"\n\n只列出最近 {len(shown)} 次，其余在农事日历里查看。" if len(recent) > len(shown) else ""))
    checked = recent if question.topic in ("spray", "all") else []
    missing = [item for item in checked if is_spraying_record(item.get("record_type")) and item.get("safety_interval_days") is None]
    if missing:
        facts.side.append(f"有 {len(missing)} 次打药没登记安全间隔期，会影响推算采收时间，请查产品标签补上。")
    banned = sorted({name for item in checked for name in find_all_banned_pesticides(f"{item.get('input_name') or ''} {item.get('description') or ''}")})
    if banned:
        facts.side.insert(0, f"记录里出现了禁限用农药：{'、'.join(banned)}，请先核实，不要采收上市。")
        facts.raise_level(LEVEL_STOP)
    return facts


def irrigation_facts(history: Optional[Dict[str, Any]], weather: Optional[Dict[str, Any]], facility: str) -> Facts:
    facts = Facts()
    records = [item for item in (history or {}).get("records") or [] if _matches_topic(item.get("record_type"), "irrigate")]
    if history is not None:
        facts.side.append(f"最近一次登记浇水是 {records[0]['record_date']}（{_ago(records[0].get('days_ago'))}）。" if records else "这批还没有登记过浇水，系统不知道上次什么时候浇的。")
    rainy = [day for day, item in sorted(_forecasts(weather).items()) if day <= 2 and (finite_number(item.get("rain_prob")) or 0) >= 50]
    if rainy and facility in ("open_field", "unknown"):
        facts.side.append(f"{day_name(rainy[0])}很可能有降水，露地可以等一等再浇。")
    return facts


def fertilization_facts(history: Optional[Dict[str, Any]], planting: Dict[str, Any]) -> Facts:
    facts = Facts()
    records = [item for item in (history or {}).get("records") or [] if _matches_topic(item.get("record_type"), "fertilize")]
    if history is not None:
        facts.side.append(f"最近一次登记施肥：{record_line(records[0])}。" if records else "这批还没有登记过施肥。")
    stage = planting.get("growth_stage")
    if stage in (None, "", "待核实"):
        facts.side.append("生育期还没登记，到“农场与田块”更新后建议会更贴合。")
    return facts


def harvest_facts(safety: Dict[str, Any], planting: Dict[str, Any]) -> Facts:
    facts, today = Facts(), agriculture_today()
    if safety.get("status") == "unknown":
        facts.lead.append("请先选择具体的种植批次，才能按用药记录推算采收时间。")
        facts.raise_level(LEVEL_CAUTION)
        return facts
    records = safety.get("records") or []
    banned = sorted({name for item in records for name in item.get("banned_names") or []})
    unknown = [item for item in records if item.get("safety_interval_days") is None or item["safety_interval_days"] < 0]
    earliest = date.fromisoformat(safety["earliest_from_recorded_intervals"]) if safety.get("earliest_from_recorded_intervals") else None
    stage = planting.get("growth_stage")
    other_banned = [reason for reason in safety.get("reasons") or [] if "禁限用成分名称" in reason]
    if banned or other_banned:
        facts.lead.append(f"先不要采收上市：{'用药记录里有禁限用农药 ' + '、'.join(banned) if banned else '农事记录里出现了禁限用农药名称'}，请先核实情况。")
        facts.raise_level(LEVEL_STOP)
    elif earliest and earliest > today:
        wait = (earliest - today).days
        facts.lead.append(f"现在还不能采收：按登记的安全间隔期，最早要到 {earliest.isoformat()}，还差 {wait} 天。")
        facts.raise_level(LEVEL_STOP)
        if unknown:
            facts.side.append(f"另有 {len(unknown)} 次打药没登记间隔期，实际日期可能更晚。")
    elif unknown:
        item = max(unknown, key=lambda row: row["date"])
        passed = (today - date.fromisoformat(str(item["date"]))).days
        name = item.get("input_name") or "农药（没写药名）"
        if passed <= 0:
            facts.lead.append(f"今天刚登记用了 {name}，先不要采收。查产品标签把安全间隔期补上，系统就能推算最早采收日期。")
        else:
            facts.lead.append(f"要先查一下标签：{item['date']} 用的 {name} 没登记安全间隔期，到今天过了 {passed} 天。"
                              f"标签上的间隔期超过 {passed} 天，就还不能采收；没超过，这次用药就不影响采收。")
        if len(unknown) > 1:
            facts.side.append(f"共有 {len(unknown)} 次打药没登记间隔期，每次都要这样核对。")
        facts.steps.append("找到这个药的包装或标签，把安全间隔期补登到农事记录里。")
        facts.raise_level(LEVEL_CAUTION)
    elif earliest:
        facts.lead.append(f"按登记的用药记录，安全间隔期在 {earliest.isoformat()} 已经满了，从用药记录看没有限制。")
    else:
        facts.lead.append("这批没有登记过打药，按记录看没有安全间隔期的限制。如果实际打过药，请先补登再看。")
    if stage and stage not in ("采收期", "全生育期", "待核实"):
        facts.side.append(f"档案里的生育期还是“{stage}”，没有到采收期；如果实际已经成熟，请更新批次。")
    if facts.level != LEVEL_STOP:
        facts.side.append("能不能采还要看果实成熟度，并以产品标签的间隔期为准。")
    expected = planting.get("expected_harvest_date") or safety.get("expected_harvest_date")
    if expected:
        overdue = (today - date.fromisoformat(str(expected))).days
        facts.side.append(f"登记的预计采收日期 {expected} 已过去 {overdue} 天，如果已经采完请结束这个批次。" if overdue > 0 else f"登记的预计采收日期是 {expected}。")
    return facts


def gdd_facts(planting: Dict[str, Any]) -> Facts:
    text = "系统没有定植以来的完整温度记录，算不出积温，也给不出准确的成熟日期。"
    if planting.get("planting_date"):
        text += f"这批 {planting['planting_date']} 定植，到今天 {planting.get('days_planted', 0)} 天"
        text += f"，登记的预计采收日期是 {planting['expected_harvest_date']}。" if planting.get("expected_harvest_date") else "。"
    return Facts(lead=[text], level=LEVEL_CAUTION)


PHOTO_GUIDE = ("建议拍这几张：\n- 整株一张，看得出发病在上部还是下部\n- 病叶正面、背面各一张，病斑对焦清楚、占画面一半以上\n"
               "- 如果茎、果或根也有问题，再各拍一张\n\n同时记下：哪天发现的、大约多少株有问题、最近几天的天气，以及近期打药、施肥和浇水情况。")
GREETING = ("你好，可以直接问我这块田的事，例如：\n- 今天适合打药吗？\n- 最近用过什么药？\n- 什么时候可以采收？\n- 未来几天天气怎么样？\n\n"
            "也可以问一般的种植问题，或上传病叶照片。")


# ---------------------------------------------------------------- 模型文字

_NUMBER = r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百千两半]+)"
_DOSE = re.compile(rf"(?:每亩|亩用|稀释|兑水)?\s*{_NUMBER}(?:\s*[-~～—至到]+\s*{_NUMBER})?\s*(?:倍液|倍|毫升|ml|升|克|kg|g|公斤|千克|斤)(?:\s*/\s*(?:亩|升|L))?", re.I)
_PESTICIDE_CONTEXT = re.compile(r"药|剂|喷|稀释|倍液|防治|杀菌|杀虫|除草|乳油|悬浮|可湿性|菌|虫|病")
_FERTILIZER_ONLY = re.compile(r"肥|尿素|磷酸二氢钾")
_INTERVAL_DAYS = re.compile(rf"((?:安全)?间隔期[^，。；\n]{{0,8}}?){_NUMBER}(?:\s*[-~～至到]+\s*{_NUMBER})?\s*(?:天|日)")
_PERMIT = re.compile(r"(?:可以|可(?!用)|适宜|适合|允许|批准|立即|马上|直接|放心)(?:放心|直接|立即|马上|进行|正常|安排)?"
                     r"(?:打药|喷药|施药|喷洒|喷施|喷雾|用药|作业|采收|采摘|执行)(?!的|前|时|后|条件|窗口|安全)")
_BANNED_WARNING = re.compile(r"禁止|禁用|严禁|限用|(?:不得|不能|不要|切勿|避免)使用")


@dataclass
class Cleaned:
    text: str = ""
    banned: List[str] = field(default_factory=list)
    dose_masked: bool = False
    permit_removed: bool = False


def clean_model_text(text: Any, evidence: str = "") -> Cleaned:
    """模型文字上屏前的处理：去掉推荐禁用农药和“可以作业”的句子，遮住没有依据的用药剂量与间隔期天数。"""
    result, kept = Cleaned(), []
    for sentence in re.findall(r"[^。！？!?；;\n]*[。！？!?；;\n]+|[^。！？!?；;\n]+$", str(text or "")):
        banned = find_all_banned_pesticides(sentence)
        if banned and not _BANNED_WARNING.search(sentence):
            result.banned.extend(banned)
            continue
        permit = _PERMIT.search(sentence)
        if permit and not re.search(r"不|勿|别|未|禁|否|何时|什么时候", sentence[max(0, permit.start() - 5):permit.start()]):
            result.permit_removed = True
            continue

        def mask(match: re.Match) -> str:
            if match.group().strip() in evidence:
                return match.group()
            result.dose_masked = True
            return "（用量按产品标签）"
        if _PESTICIDE_CONTEXT.search(sentence) and not (_FERTILIZER_ONLY.search(sentence) and not re.search(r"药|菌|虫|倍液", sentence)):
            sentence = _DOSE.sub(mask, sentence)

        def mask_interval(match: re.Match) -> str:
            if match.group() in evidence:
                return match.group()
            result.dose_masked = True
            return re.sub(r"(?:[\s:：]|为|是|约|至少|大约|一般)+$", "", match.group(1)) + "按产品标签"
        kept.append(_INTERVAL_DAYS.sub(mask_interval, sentence))
    result.text = re.sub(r"[，,、]\s*(?=（用量按产品标签）)", "", "".join(kept)).strip()
    return result
