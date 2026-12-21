"""Проверка раскладки формата «Post Text»: python tools/test_classic_text_post.py"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import post_layout as p  # noqa: E402

PARA = "Первая фраза абзаца, довольно длинная, про ателье. Вторая фраза, подлиннее, про моду и ремесло."


def check(title, body):
    started = time.time()
    plan = p.plan_classic_post(title, body)
    # Ни одно слово не потеряно и не переставлено.
    assert " ".join(" ".join(s) for s in plan["slides"]).split() == body.split()
    capacity = p.CLASSIC_BOTTOM - p.CLASSIC_TOP
    m = plan["metrics"]
    heights = [
        sum(len(p._wrap(x, m.font, p.CLASSIC_W)) for x in s) * m.line_h + (len(s) - 1) * m.gap
        for s in plan["slides"]
    ]
    heights[0] += plan["title_h"]
    assert max(heights) <= capacity
    lines = [round(h / m.line_h) for h in heights]
    print(plan["size"], lines, f"{time.time() - started:.1f}s")
    return lines


assert len(check("Коротко", "Одна фраза.")) == 1
for count in (8, 14, 20):
    rows = check("Заголовок на две строки примерно вот такой", "\n\n".join([PARA] * count))
    if len(rows) > 2:
        assert max(rows[:-1]) - min(rows[:-1]) <= 3 and rows[-1] <= max(rows[:-1]) + 1
check("Заголовок", "\n\n".join([PARA] * 26))
print("OK")
