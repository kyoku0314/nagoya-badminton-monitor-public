"""In-memory decisions for the current scan. Only public filter totals go to Actions."""
from collections import Counter
import re

FILTERS = {
    "UNVERIFIED":"日期未确认", "LEAD":"未满提前天数", "RANGE":"超出预约范围",
    "CLOSED":"休馆", "VENUE":"场馆未核实", "AREA":"非重点区", "TIME":"时段不符",
}
REASONS = {
    "MISSING":"缺本轮编号", "OCCUPIED":"已有预约或时段重叠", "CONFIRMED":"云端已确认",
    "CONFLICT":"云端时段冲突", "SUPPRESSED":"取消保护", "PENDING":"云端待核对",
    "SAME":"本轮同一时段已约", "LIMIT":"达到本轮上限", "TIMEOUT":"本轮时间不足",
}


class Decisions:
    def __init__(self):
        self.filtered = Counter()
        self.skipped = Counter()
        self.examples = []
        self.candidates = 0
        self.success = 0
        self.occupied = set()

    def skip(self, reason, row):
        self.skipped[reason] += 1
        if reason == "OCCUPIED":
            interval = row["date"], row["time"]
            if interval in self.occupied:
                return 0  # Count skipped candidates, show only one example per interval.
            self.occupied.add(interval)
        # The rest of the details are already in the monthly availability embed.
        if len(self.examples) < 5 and reason not in ("SAME","LIMIT","TIMEOUT"):
            self.examples.append(f"{row['date'][5:]} {row['time']} {row['venue']} · {REASONS[reason]}")
        return 0

    def text(self, stopped=False):
        total = sum(self.skipped.values())
        lines = [f"🏸 自动预约{'中止' if stopped else ''}｜候选 {self.candidates} 条｜已核实新增 {self.success} 面｜跳过 {total} 条"]
        if stopped:
            lines[0] += f"｜未完成 {max(0,self.candidates-total-self.success)} 条"
        for label, counts, names in (("筛选",self.filtered,FILTERS),("跳过",self.skipped,REASONS)):
            if counts:
                lines.append(label+" · "+"、".join(f"{names[k]} {v}" for k,v in counts.items()))
        return "\n".join(lines+self.examples)

    def attach(self, snapshot, send):
        # Use only the ephemeral, validated scan's receipt. PATCH leaves embeds
        # intact and never re-mentions anyone. No extra POST for ordinary skips.
        receipt = snapshot.get("discord_report") or {}
        mid = receipt.get("id")
        content = receipt.get("content")
        if not isinstance(mid,str) or not re.fullmatch("[0-9]{1,22}",mid) or not isinstance(content,str):
            return False
        text = content+"\n"+self.text()
        while len(text.encode("utf-16-le")) > 4000 and "\n" in text[len(content)+1:]:
            text = text.rsplit("\n",1)[0]
        if len(text.encode("utf-16-le")) > 4000:
            return False
        return send({"content":text,"allowed_mentions":{"parse":[]}}, "booking summary", message_id=mid)==mid
