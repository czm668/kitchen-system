# -*- coding: utf-8 -*-
"""顾客消息「意图分流」：先把不是客诉的请求摘出来，别什么都建工单。

## 为什么单独一层
原来的客服入口来者不拒：顾客问「菜单有什么」「我的单到哪了」「谢谢」，
只要 ≥5 个字就建一张客诉工单，管理端后台被闲聊淹没，真正的客诉反而被埋掉。
这一层在写工单**之前**判断意图：

* `complaint`：真实投诉 → 建工单，走 handler 的阶段/卡点分析。
* `urge`：催菜 → 直接调订单域催厨房，不建工单。
* `order_query`：查订单进度 → 直接返回订单状态摘要。
* `menu_query`：问菜单/价格/推荐 → 返回可点的菜。
* `chitchat`：致谢/问候/闲聊 → 友好回应，不建工单。
* `other`：拿不准 → 按客诉处理（宁可多受理，不漏掉真实投诉）。

## 子意图（`sub`）：一个意图里的六种问法不能共用一句答复

`menu_query` 原来把「推荐 / 多少钱 / 几点开门 / 怎么点 / 忌口 / 热量」全收进来，
`chat._menu_query` 只能统一回一段菜品列表——顾客问营业时间，AI 报了一遍菜单；
问「水煮鱼多少钱」，答的是最便宜的 4 道（见 `16_AI客服FAQ话术库.md` §九）。

所以本层在**不改 `INTENTS` 六个值**的前提下多输出一个 `sub`：
`INTENTS` 是对外契约（单测、前端、审计都在用），`sub` 只是给 `chat` 层选答案用的
内部路由键。这样既有断言零返工，又不会把「问价格」和「问地址」答成同一句。

## 边界
* **确定性优先**：规则层用关键词匹配，离线也能跑；在线模型可 Return 一个
  `intent` 字段覆盖，但取值必须落在本模块白名单里（见 `INTENTS`）。
* **疑似投诉优先于一切**：命中「异物/变质/投诉/态度差」等强信号时，即使
  同时出现「谢谢」也判为 complaint——不能因为礼貌用语漏掉真投诉。
* 本层只输出意图与置信度，**不执行动作、不改状态**，动作由 service 层做。
"""
from __future__ import annotations

from typing import Any, Mapping

from .handoff import allergy_reaction

__all__ = ["INTENTS", "SUBS", "ORDER_DISH_VERBS", "classify_intent", "intent_result"]

INTENTS = ("complaint", "urge", "order_query", "menu_query", "chitchat", "other")

#: 子意图白名单。`""` 表示该意图不需要再细分（complaint/chitchat/other 走工单与兜底）。
SUBS = (
    # menu_query
    "list", "recommend", "price", "taste", "allergy", "eta", "soldout",
    "portion", "combo", "nutrition", "store_info", "takeaway", "howto",
    "payment", "order_dish", "drink",
    # order_query
    "status", "add", "cancel", "missing", "wrong", "table_change", "lost",
    "queue",
    # urge
    "escalate",
    # other
    "service",
)

#: 强投诉信号：命中任一即判 complaint（优先级最高）
_COMPLAINT_STRONG = (
    "投诉", "客诉", "异物", "头发", "虫子", "钢丝球",
    # 「玻璃」「塑料」已移出：它们是包装材质词，裸词会把「打包用塑料盒吗」
    # 判成投诉。真食安（「菜里有玻璃」「吃出塑料片」）由 handoff 的
    # 语境判定接住——那边要求词附近出现「吃/喝/里/这」等体感词。
    "变质", "馊", "发霉", "吃坏", "食物中毒", "拉肚子", "进医院",
    # 食安异物要具体到物：裸「卫生」会把「卫生间在哪」判成投诉，
    # 所以只收「不卫生/卫生差」这类带贬义的说法。
    "不卫生", "卫生差", "卫生问题", "卫生状况",
    "沙子", "沙粒", "石子",
    # 态度类要带贬义才算：只收「态度差」不收裸「态度」，
    # 否则「你们服务态度很好」会被判成投诉。
    "态度差", "态度太差", "态度很差", "态度恶劣", "态度不好", "态度烂",
    "骂人", "凶", "不理人", "太差了", "太失望",
    "要退款", "要赔偿", "赔钱", "不敢吃",
    # 「过敏」不在这里：购买前问「我对花生过敏」是选菜问题。
    # 事故与询问由 `allergy_reaction()`（与 handoff 同一口径）区分。
    # 明确表达「等太久」的不满，是投诉而非普通催菜。注意「还要多久」
    # 单独出现仍是催菜（见 _URGE），这里只收带不满时长的说法。
    "等了很久", "等太久", "很久没上", "很久还没上", "等半天", "催了好几次",
    "等了一个", "等了半个",
    # 叫了服务员一直没人来，是服务失约，不是普通现场请求。
    "没人",
)
#: 一出现就是投诉的负向事实词，不需要语气词配合（温度词本身就是事实）。
_COMPLAINT_HARD = ("难吃", "不熟", "生的", "凉了", "凉的", "冷了", "冷的",
                   "脏", "少辣做错", "上错菜", "漏送", "少上", "等太久",
                   "很久还没上", "糊了", "不新鲜",
                   # 口味/分量的负向事实：带「太」本身就是不满。
                   # 裸「辣」仍是口味询问（见 _MENU_SUBS 的 taste）。
                   # 「太咸」不列：已由 _COMPLAINT_SOFT + _NEGATIVE_TONE 接住。
                   # 放 hard 不放 strong：strong 不认否定，「不太辣」会被误判。
                   "太辣", "辣得", "太油", "太少")
#: 需要配合不满语气（不/太/很/没/错/差）才算投诉：「咸/淡/糊」单独出现
#: 可能是在问口味（「有清淡点的菜吗」），不能一律判投诉。
_COMPLAINT_SOFT = ("咸", "淡", "糊")
_NEGATIVE_TONE = ("不", "太", "很", "没", "错", "差")

_URGE = ("催", "催菜", "快一点", "快点", "还要多久", "还要多长时间", "怎么还不",
         "怎么还没", "什么时候上", "催一下", "加急", "赶紧上")
_ORDER_QUERY = ("我的订单", "订单状态", "单到哪", "查订单", "查单", "送到哪",
                "出餐了吗", "做好了没", "做好了吗", "好了吗", "好了没", "好没好",
                "上齐", "齐了吗", "还要等几号", "订单进度")
_MENU_QUERY = ("菜单", "有什么菜", "推荐", "多少钱", "价格", "招牌", "特色菜",
               "有什么好吃", " calorie", "热量", "忌口", "素食", "素菜",
               "营业时间", "几点开门", "几点关门", "怎么点菜", "怎么下单")
_CHITCHAT = ("谢谢", "感谢", "好的", "你好", "您好", "在吗", "嗨", "hi", "hello",
             "辛苦了", "不客气", "再见", "拜拜")

#: 门店/设施/支付类问法。这些原来既不在 `_MENU_QUERY` 也不在 `_ORDER_QUERY`，
#: 会掉进 `other`（有单时甚至被判成 complaint）——问「你们店在哪」变成投诉单，
#: 是分流层最不该出现的误伤。现在统一归到 `menu_query` 的
#: `store_info` / `payment` 子意图，由 `chat` 层给专门答复。
#: 注意用「店在哪/门店」而不是裸「在哪」：裸词会把「我的菜在哪」也吞进来。
_STORE_INFO_QUERY = (
    "营业", "几点开", "几点关", "几点下", "下班", "打烊", "休息日", "开门",
    "地址", "门店在哪", "店在哪", "地址在哪", "怎么走", "停车",
    "电话", "预订", "订位", "包间", "包厢", "宝宝椅", "儿童椅", "儿童座椅",
    "宠物", "带狗", "带猫", "wifi", "wi-fi", "无线网", "洗手间", "厕所", "卫生间",
    "优惠", "打折", "会员", "折扣",
    # 做法/新鲜度也属门店事实：没有记录就如实说问一下，别把一句咨询变成投诉。
    "现做", "现炒", "预制", "新鲜",
)
#: 支付问法。与门店事实分开列，避免「能开发票吗」被 `store_info` 先命中。
_PAYMENT_QUERY = (
    "发票", "刷卡", "团购", "付款", "付钱", "结账", "买单", "支付",
    "扫码付", "支付方式", "怎么付", "信用卡", "花呗", "微信", "云闪付",
    "美团", "抖音", "代金券", "券",
)
#: 合并表只用于「是否算 menu_query」的粗判；子意图判定各引各的，不再抄第二份。
_STORE_QUERY = _STORE_INFO_QUERY + _PAYMENT_QUERY

#: 子意图判定表：**顺序即优先级**，先命中的赢。
#: 例：「推荐个不辣的」同时命中 recommend 与 taste，放前面的是推荐（顾客要的是选菜）；
#: 「这个菜还有吗」命中 soldout 而不是 price（问的是有没有，不是多少钱）。
_MENU_SUBS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("store_info", _STORE_INFO_QUERY),
    ("payment", _PAYMENT_QUERY),
    ("howto", ("怎么点", "怎么下单", "如何下单", "哪下单", "在哪点", "怎么买")),
    # 不含「不吃」：把「我不吃辣」判成忌口会让 AI 去念配料表，它其实是在说口味。
    # 不含「咸/淡」：那是投诉信号（太咸/太淡），归 `_COMPLAINT_MID`，别被菜单抢走。
    ("allergy", ("过敏", "忌口", "素食", "吃素", "清真",
                 # 食材咨询与忌口同一答案层：念配方主料、不承诺「绝对不含」。
                 # 「里有」要求「菜里有花生吗」这种完整说法，裸「有」不收。
                 "里有", "配料", "食材")),
    ("nutrition", ("热量", "卡路里", "卡路", "低脂", "减肥", "减脂", "健身")),
    ("takeaway", ("打包", "外卖", "带走", "外带")),
    ("price", ("多少钱", "价格", "多贵", "便宜", "价位", "收费")),
    ("soldout", ("还有吗", "有吗", "还有没有", "卖完", "卖光", "沽清", "售完", "没了吗")),
    ("eta", ("多久", "等多长", "几分钟", "多长时间", "快吗", "来得及")),
    ("recommend", ("推荐", "招牌", "特色", "好吃", "必点", "清淡")),
    ("combo", ("几个人", "怎么配", "套餐", "搭配", "点什么")),
    ("portion", ("分量", "份量", "多少克", "几两", "够吃", "够不够",
                 "够两", "够三", "够四", "够五")),
    ("taste", ("辣", "口味", "葱", "蒜", "甜", "咸", "太油", "油腻", "少油")),
)

#: 饮品：菜单里**没有**上架任何饮料（菜品表只有菜/汤/主食）。
#: 诚实回答「小程序点不了，跟服务员点」，不能编一个「已加购」。
_DRINK = ("饮料", "可乐", "雪碧", "芬达", "啤酒", "白酒", "红酒", "果汁",
          "茶水", "茶", "咖啡", "矿泉水", "汽水", "酸梅汤")

#: 现场服务请求：需要服务员到桌，AI 派不了人，但也不能变成客诉工单。
#: 「没人」不在这里——那是服务失约，已进 `_COMPLAINT_STRONG`。
_SERVICE = ("服务员", "叫服务", "加水", "倒水", "续水", "点水", "开水",
            "热水", "凉水", "杯水", "接水", "餐具", "筷子", "勺子", "叉子",
            "刀叉", "纸巾", "湿巾", "牙签", "收拾", "清理", "擦桌", "抹布",
            "空调", "风扇", "暖气", "换位置", "换个位", "换个座", "换座", "换个桌", "换桌",
            "吵", "音乐", "声音", "拍照", "拍张", "合影", "充电", "插座",
            "先别上", "晚点再上", "等会再上")

#: 订单子意图：同序优先。`cancel` 在 `wrong` 前——「点错了」是要撤单，
#: 「上错菜」才是错菜，前者更常见。
_ORDER_SUBS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("queue", ("排队", "等位", "人多", "满了吗", "还有位置", "有位置", "空位", "有座")),
    ("add", ("加菜", "再加", "补一个", "加个", "追加")),
    ("cancel", ("退菜", "取消", "不要了", "点错", "不要这个", "不想要")),
    ("wrong", ("上错", "不是我点", "上错菜")),
    ("missing", ("少一个", "漏", "没上齐", "差一个", "还差", "少上", "没上")),
    ("table_change", ("换桌", "并桌", "拼桌", "换到")),
    ("lost", ("找不到订单", "单没了", "看不到订单", "订单没了")),
)

#: 催菜里「已经催过还不来」的说法：答复要提超时升级，不能只回「已催」。
_URGE_ESCALATE = ("催了两次", "催了好几次", "催了没用", "催了也没", "还是没",
                  "一直没上", "还没上", "还没来", "催过")

#: 明确「我要点这道」的说法。光一个菜名（"青椒肉丝"）只是提了一道菜，
#: 不能擅自下单（后厨会立刻看到并开做）；带上这些动词才是购买指令。
#: 注意「点」单字范围大，所以只在**同时命中菜名**时才生效（见 classify_intent）。
ORDER_DISH_VERBS = (
    "点一份", "点一个", "点两", "点三", "点道", "点个", "点",
    "来一份", "来一个", "来两", "来道", "来个", "来一份",
    "我要", "要一份", "要一个", "下单", "订一份", "订个",
)


def _first_sub(text: str, table: tuple[tuple[str, tuple[str, ...]], ...],
               default: str) -> str:
    """按表顺序返回首个命中的子意图，都不命中给 `default`。"""
    for sub, words in table:
        if any(w in text for w in words):
            return sub
    return default


def classify_intent(text: Any, *, has_order: bool = False,
                    force_complaint: bool = False,
                    dish_names: tuple[str, ...] = ()) -> dict[str, Any]:
    """规则意图识别。返回 `{intent, sub, confidence, signals}`。

    `force_complaint` 用于「顾客明确勾选了要补偿/上传了证据」等场景——
    这些动作本身就是投诉意图，直接跳过分流。

    `dish_names` 是在售菜名（由 `chat` 层从菜品表取，规则层不碰仓储）。
    顾客只说一个菜名时旧逻辑会掉进兜底：有订单判 complaint、无订单判 other，
    而 `chat` 的 other 也走建工单分支——「青椒肉丝」就这样变成客诉。
    传入菜名后，命中菜名且在售，归 `menu_query/order_dish`，不再建工单。
    """
    raw = str(text or "").strip()
    low = raw.lower()
    if force_complaint:
        return {"intent": "complaint", "sub": "", "confidence": 1.0,
                "signals": ["force_complaint"]}

    # 1) 强投诉信号优先（防止礼貌用语掩盖真投诉）
    strong = [w for w in _COMPLAINT_STRONG if w in raw or w in low]
    if strong:
        return {"intent": "complaint", "sub": "", "confidence": 0.95,
                "signals": strong[:3]}

    # 1.5) 过敏事故（已经吃下去/已经有反应）——与 handoff 同一把尺子。
    #      购买前问「我对花生过敏」不算，继续往下走，会落到 allergy 子意图。
    reacted = allergy_reaction(raw)
    if reacted:
        return {"intent": "complaint", "sub": "", "confidence": 0.95,
                "signals": reacted[:3]}

    # 2) 明确的功能性请求（催菜/查单/菜单/门店）——命中即返回，不建工单
    #    子意图关键词也算命中：顾客说「能打包吗」「要排队吗」时，
    #    旧词表里一个都没有，会掉进 other 甚至被判成 complaint。
    urge = [w for w in _URGE if w in raw]
    if urge:
        return {"intent": "urge",
                "sub": "escalate" if any(w in raw for w in _URGE_ESCALATE) else "",
                "confidence": 0.9, "signals": urge[:3]}
    order_q = [w for w in _ORDER_QUERY if w in raw]
    order_sub = _first_sub(raw, _ORDER_SUBS, "")
    if order_q or order_sub:
        return {"intent": "order_query", "sub": order_sub or "status",
                "confidence": 0.88, "signals": order_q[:3]}

    # 2.4) 投诉负向事实词——必须早于菜单与菜名。
    #      「米饭是凉的」含菜名、可能是点单；「水煮鱼太咸了」含菜名，
    #      旧顺序会把它们导进 order_dish 去报价。温度/变质类事实先行，
    #      语气类（咸/淡/糊）再看有没有不满语气。
    # 「不太辣/不要太油」是要口味轻一点，不是投诉：否定词紧贴时摘掉该词。
    # 逐词判断，避免「不太辣，但太油了」连「太油」一起放过。
    _mild = ("不太辣", "别太辣", "不要太辣", "不太油", "别太油", "不要太油",
             "不太少", "别太少")
    hard = [w for w in _COMPLAINT_HARD
            if w in raw and not any(w in m and m in raw for m in _mild)]
    if hard:
        return {"intent": "complaint", "sub": "", "confidence": 0.85,
                "signals": hard[:3]}
    soft = [w for w in _COMPLAINT_SOFT if w in raw
            and not any((p + w) in raw for p in ("不太", "别太", "不要太"))]
    if soft and any(w in raw for w in _NEGATIVE_TONE):
        return {"intent": "complaint", "sub": "", "confidence": 0.75,
                "signals": soft[:3]}

    menu_q = [w for w in _MENU_QUERY if w in raw]
    store_q = [w for w in _STORE_QUERY if w in raw or w in low]
    menu_sub = _first_sub(raw, _MENU_SUBS, "")
    if menu_q or store_q or menu_sub:
        # 门店类问法也算 menu_query（它答的是「关于门店/菜单的事实」），
        # 靠 sub 区分具体答什么，避免「问地址」被答成菜单列表。
        return {"intent": "menu_query", "sub": menu_sub or "list",
                "confidence": 0.85, "signals": (menu_q or store_q)[:3]}

    # 2.6) 在售菜名 → 点单子意图。放在菜单子意图**之后**，
    #      否则「水煮鱼多少钱」的 price、「推荐个不辣的」的 recommend 会被菜名抢走。
    #      强投诉/负向事实已在前面返回，所以「青椒肉丝里有头发」「米饭是凉的」
    #      不会被这里接走。
    #      带点单动词（点/来一份/我要…）才置 wants=True，chat 层据此决定是否真下单。
    if dish_names:
        hit = max((str(n) for n in dish_names if str(n) and str(n) in raw),
                  key=len, default="")
        if hit:
            wants = any(v in raw for v in ORDER_DISH_VERBS)
            # 「米饭还有吗/今天有吗」问的是**有没有**，不是报价，更不是下单。
            # 带明确购买动词时仍按点单（「有米饭吗，来一碗」想的是点）。
            if "吗" in raw and not wants:
                return {"intent": "menu_query", "sub": "soldout",
                        "confidence": 0.8, "signals": [hit, "availability"]}
            return {"intent": "menu_query", "sub": "order_dish",
                    "confidence": 0.92 if wants else 0.82,
                    "signals": [hit, "order_intent" if wants else "dish_mention"]}

    # 2.65) 饮品：菜单没上架，诚实引导到服务员，不建工单、也不假下单。
    drink = [w for w in _DRINK if w in raw]
    if drink:
        return {"intent": "menu_query", "sub": "drink", "confidence": 0.8,
                "signals": drink[:3]}

    # 2.7) 明确说要下单、但还没提菜名 → 也归点单，由 chat 引导说菜名。
    #      「我要下单 / 点菜」不含疑问词，不会命中 howto，旧逻辑直接掉兜底变客诉。
    if any(v in raw for v in ("我要下单", "下单吧", "点菜")):
        return {"intent": "menu_query", "sub": "order_dish",
                "confidence": 0.8, "signals": ["order_intent_no_dish"]}

    # 2.8) 现场服务请求（加水/餐具/叫服务员/调空调）——需要人到桌，
    #      但 AI 派不了人，也不该把「要双筷子」变成一张客诉单。
    service = [w for w in _SERVICE if w in raw]
    if service:
        return {"intent": "other", "sub": "service", "confidence": 0.8,
                "signals": service[:3]}

    # 4) 纯闲聊（整句都很短且只含致谢词）
    chit = [w for w in _CHITCHAT if w in raw]
    if chit and len(raw) <= 16:
        return {"intent": "chitchat", "sub": "", "confidence": 0.8,
                "signals": chit[:3]}

    # 5) 拿不准 —— 按投诉处理，宁可多受理
    return {"intent": "complaint" if has_order else "other", "sub": "",
            "confidence": 0.5, "signals": []}


def intent_result(intent: str, *, confidence: float = 0.8,
                  reply: str = "", action: str = "",
                  sub: str = "",
                  data: Mapping[str, Any] | None = None,
                  routed: bool = True) -> dict[str, Any]:
    """统一的意图分流响应形状，供路由层直接返回给前端。"""
    if intent not in INTENTS:
        intent = "other"
    return {
        "routed": routed,            # True=被分流，没建工单
        "intent": intent,
        "sub": sub if sub in SUBS else "",
        "confidence": round(float(confidence), 3),
        "reply": str(reply or ""),
        "action": str(action or ""),  # urge / order / menu / none
        "data": dict(data or {}),
    }
