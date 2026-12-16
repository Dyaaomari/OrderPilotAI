"""Demo messages shared by the UI and the real-LLM smoke test."""

EXAMPLES = {
    "Kunafa to Zarqa (recommended first)":
        "مرحبا، بدي 2 كيلو كنافة ناعمة بكرا الساعة 4 العصر توصيل للزرقاء، بس التوصيل ما يزيد عن 2 دينار",
    "Normal pickup":
        "بدي صينية مقلوبة باذنجان بعد بكرا الساعة 2 الظهر، رح اجي آخذها من المطبخ",
    "Mansaf x2 (stock shortage)":
        "بدي 2 منسف بكرا الساعة 1 الظهر، بمر آخذهم من المطبخ",
    "Missing area (clarification)":
        "بدي علبة ورق عنب بكرا الساعة 5 توصيل",
    "Odd input":
        "شو الأخبار؟",
}

# Courier quotes for the Phase One Kunafa -> Zarqa story. They are loaded into the
# courier sandbox through its admin API; the agent still has to fetch, rank, refresh
# and validate them itself.
ZARQA_SCENARIO = [
    {"courier": "Courier A", "fee_jod": 1.80, "travel_min": 40, "food_suitable": True,
     "available": True, "expires_in_min": 60},
    {"courier": "Courier B", "fee_jod": 1.50, "travel_min": 40, "food_suitable": False,
     "available": True, "expires_in_min": 60},
    {"courier": "Courier C", "fee_jod": 2.50, "travel_min": 35, "food_suitable": True,
     "available": True, "expires_in_min": 60},
]
