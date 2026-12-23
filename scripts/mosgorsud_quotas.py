"""Strict Moscow civil case quotas. A publication or a chunk never consumes a slot."""
import json
import re
from collections import Counter
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).with_name("mosgorsud_categories.json")


def normalized(label):
    return " ".join(label.casefold().split())


def allocate(total, weights):
    # Largest remainders with config order as a deterministic tie breaker.
    denominator = sum(weights.values())
    result = {k: total * w // denominator for k, w in weights.items()}
    ranked = sorted(weights, key=lambda k: -(total * weights[k] % denominator))
    for k in ranked[:total - sum(result.values())]:
        result[k] += 1
    return result


class Quotas:
    def __init__(self, target, config):
        self.target = target
        self.mapping = {}
        weights = {}
        for group in config["groups"]:
            name, weight = group["name"], group["weight"]
            if not name or name in weights or type(weight) is not int or weight <= 0 or not group["categories"]:
                raise ValueError(f"Некорректная группа: {name}")
            weights[name] = weight
            for category in group["categories"]:
                key = (str(category["code"]), normalized(category["name"]))
                if key in self.mapping:
                    raise ValueError(f"Повтор категории: {key}")
                self.mapping[key] = name
        if sum(weights.values()) != 100:
            raise ValueError("Сумма весов должна быть равна 100")
        self.limits = allocate(target, weights)
        self.goal = max((target + 1) // 2, 7 * target // 10)
        self.preferred = allocate(self.goal, self.limits)
        self.pairs = Counter()
        self.singles = Counter()
        self.attempts = Counter()

    def group(self, label):
        match = re.fullmatch(r"(\d+)\s*[-–—]\s*(.+)", (label or "").strip())
        return self.mapping.get((match[1], normalized(match[2]))) if match else None

    def add(self, case):
        name = self.group(case.get("category"))
        if not name:
            return
        case["category_group"] = name
        self.attempts[name] += 1
        if case["original_count"]:
            (self.pairs if case["multi"] else self.singles)[name] += 1

    def capacity(self):
        # For each group the feasible number of pairs lies between lo and hi.
        lo, hi = {}, {}
        for name, limit in self.limits.items():
            hi[name] = min(self.pairs[name], limit)
            lo[name] = min(hi[name], max(0, limit - self.singles[name]))
        return lo, hi

    def minimum_ready(self):
        lo, hi = self.capacity()
        return (sum(lo.values()) <= self.goal and 2 * sum(hi.values()) >= self.target and
                all(self.singles[k] + hi[k] >= n for k, n in self.limits.items()))

    def ready(self):
        lo, hi = self.capacity()
        return (sum(lo.values()) <= self.goal <= sum(hi.values()) and
                all(self.singles[k] + hi[k] >= n for k, n in self.limits.items()))

    def wants(self, name, upper):
        if not name or not self.limits[name]:
            return False
        limit = self.limits[name]
        pairs, singles = self.pairs[name], self.singles[name]
        if pairs + singles < limit:
            return True
        lo, hi = self.capacity()
        if sum(lo.values()) > self.goal and lo[name] and not upper:
            return True
        if not upper or pairs >= limit or sum(hi.values()) >= self.goal:
            return False
        # Prefer local review targets, then compensate across groups if needed.
        return pairs < self.preferred[name] or any(
            hi[k] < self.preferred[k] and self.attempts[k] >= 2 * n
            for k, n in self.limits.items())

    def select(self, records):
        lo, hi = self.capacity()
        take = lo.copy()
        remaining = self.goal - sum(take.values())
        for limits in (self.preferred, hi):
            for name in take:
                extra = max(0, min(remaining, min(limits[name], hi[name]) - take[name]))
                take[name] += extra
                remaining -= extra
        pairs = {k: [] for k in take}
        singles = {k: [] for k in take}
        for path, case in records.items():
            if case["original_count"] and case.get("category_group") in take:
                (pairs if case["multi"] else singles)[case["category_group"]].append(path)
        selected, report = [], {}
        for name, limit in self.limits.items():
            def priority(p):
                c = records[p]
                return ({"all_visible_levels": 0, "partial": 1}.get(c.get("coverage"), 2),
                        not c.get("decision_then_review"), c.get("review_before_first", False),
                        len(c.get("gaps", [])))
            pairs[name].sort(key=priority)
            singles[name].sort(key=priority)
            chosen = pairs[name][:take[name]] + singles[name][:limit-take[name]]
            selected.extend(chosen)
            report[name] = dict(target=limit, cases=len(chosen), missing=limit-len(chosen),
                                multi=take[name], inspected=self.attempts[name])
        return selected, report
