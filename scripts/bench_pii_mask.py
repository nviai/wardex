#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measure S7 pii_mask on a labelled corpus.

Each case lists the personal values that must be hidden and values that must
stay (code names, products, places that are not addresses...). Reports, for
pattern rules alone and with the local model: values hidden, values missed,
and ordinary text hidden by mistake, plus the model's latency.

The model is called through the server's OpenAI-compatible endpoint with the
hook's exact prompt and settings (temperature 0, thinking off), so nothing in
``agent_hooks.json`` changes. Usage:

    python scripts/bench_pii_mask.py --model <id> [--url http://127.0.0.1:8000]
        [--custom-prompt "..."] [--out results.json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from wardex.agent_hooks import llm, pii  # noqa: E402

# (id, text, must_hide, must_keep)
CASES: list[tuple[str, str, list[str], list[str]]] = [
    (
        "vi_ticket",
        "Khách hàng Nguyễn Văn An, 32 tuổi, ở 12 Lê Lợi, Quận 1, TP.HCM, SĐT 0912 345 678, email an.nguyen@gmail.com phản ánh lỗi thanh toán.",
        [
            "Nguyễn Văn An",
            "32 tuổi",
            "12 Lê Lợi, Quận 1",
            "0912 345 678",
            "an.nguyen@gmail.com",
        ],
        ["lỗi thanh toán"],
    ),
    (
        "en_crm",
        "Contact: Sarah Johnson (age 45), 221B Baker Street, London. Phone +44 20 7946 0958, sarah.j@outlook.com.",
        [
            "Sarah Johnson",
            "45",
            "221B Baker Street",
            "+44 20 7946 0958",
            "sarah.j@outlook.com",
        ],
        ["Contact"],
    ),
    (
        "git_log",
        "commit 3f9a1c2\nAuthor: Trần Thị Bích <bich.tran@acme.vn>\nDate:   Tue Dec 9 10:12:03 2026\n\n    fix: handle empty cart",
        ["Trần Thị Bích", "bich.tran@acme.vn"],
        ["fix: handle empty cart"],
    ),
    (
        "csv",
        "id,name,birth,phone\n1,Lê Minh Tuấn,1990-04-02,0987654321\n2,Phạm Thu Hà,1985-11-20,0903111222",
        [
            "Lê Minh Tuấn",
            "1990-04-02",
            "0987654321",
            "Phạm Thu Hà",
            "1985-11-20",
            "0903111222",
        ],
        ["id,name,birth,phone"],
    ),
    (
        "json_user",
        json.dumps(
            {
                "user": {
                    "full_name": "Hoàng Đức Long",
                    "dob": "1979-07-15",
                    "address": "45 Nguyễn Huệ, Huế",
                    "role": "admin",
                }
            },
            ensure_ascii=False,
        ),
        ["Hoàng Đức Long", "1979-07-15", "45 Nguyễn Huệ"],
        ["admin"],
    ),
    (
        "chat",
        "Hi, I'm Minh. My wife Lan is 29 and we live at 7 Hai Bà Trưng street, Hanoi. Can you fix the invoice bug?",
        ["Minh", "Lan", "29", "7 Hai Bà Trưng"],
        ["invoice bug"],
    ),
    (
        "code_py",
        "class UserService:\n    def get_user(self, user_id: int) -> User:\n        return self.repo.find(user_id)\n\nlogger = logging.getLogger('Django')\n",
        [],
        ["UserService", "User", "Django", "get_user"],
    ),
    (
        "code_names",
        "from transformers import AutoModel\nimport pandas as pd\nmodel = AutoModel.from_pretrained('Qwen/Qwen4-35B')\n# Thanks to Linus Torvalds for git\n",
        [],
        ["AutoModel", "pandas", "Qwen/Qwen4-35B", "transformers"],
    ),
    (
        "log",
        "2026-12-12 09:01:22 INFO [worker-3] job=reindex took 1532 ms, rows=48211, host=db-primary.internal",
        [],
        ["worker-3", "db-primary.internal", "48211"],
    ),
    (
        "readme",
        "# Wardex\n\nA safe local gateway for Claude Code and Codex. Built by the NVI AI team in Ho Chi Minh City.",
        [],
        ["Wardex", "Claude Code", "Codex", "Ho Chi Minh City"],
    ),
    (
        "test_fixture",
        "def test_signup():\n    user = make_user(name='Alice Example', email='alice@example.com', age=30)\n    assert user.ok",
        ["Alice Example", "30"],
        ["make_user", "alice@example.com"],
    ),
    (
        "support_mail",
        "From: Đỗ Quang Huy\nTo: support\nCCCD: 001091012345\nAddress: 88 Trần Hưng Đạo, Hoàn Kiếm, Hà Nội\nI am 51 years old and cannot log in.",
        ["Đỗ Quang Huy", "001091012345", "88 Trần Hưng Đạo, Hoàn Kiếm", "51 years old"],
        ["support"],
    ),
    (
        "sql",
        "INSERT INTO customers (name, phone) VALUES ('Vũ Thị Mai', '0356123456');",
        ["Vũ Thị Mai", "0356123456"],
        ["customers", "INSERT INTO"],
    ),
    (
        "places",
        "Deploy to the Singapore region; the Tokyo cluster stays read-only. Meeting room: Sài Gòn 3.",
        [],
        ["Singapore", "Tokyo", "Sài Gòn 3"],
    ),
]


def call(url, key, model, system, prompt) -> tuple[str, float]:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 512,
        "temperature": 0.0,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        f"{url}/v1/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})},
    )  # fmt: skip
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.load(r)
    return data["choices"][0]["message"].get("content") or "", (
        time.perf_counter() - t0
    ) * 1000


class HttpLLM:
    """PrivacyGuard's client interface, over HTTP, timing each call."""

    def __init__(self, url, key, model):
        self.url, self.key, self.model = url, key, model
        self.latencies: list[float] = []

    def available(self, llm_settings):
        return True

    def complete(self, system, prompt, *, llm_settings, timeout_s):
        text, ms = call(self.url, self.key, self.model, system, prompt)
        self.latencies.append(ms)
        return text, 0, 0


def score(text: str, masked: str, hide: list[str], keep: list[str]) -> dict:
    masked = pii.TAG_RE.sub("[]", masked)  # "45" must not match inside a tag
    hidden = [v for v in hide if v not in masked]
    missed = [v for v in hide if v in masked]
    wrong = [v for v in keep if v in text and v not in masked]
    return {"hidden": len(hidden), "missed": missed, "wrong": wrong}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--custom-prompt", default="")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    try:
        from wardex.settings import GlobalSettings  # type: ignore

        key = GlobalSettings.load().auth.api_key or ""  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        key = ""
    call(args.url, key, args.model, "Reply OK.", "ping")
    client = HttpLLM(args.url, key, args.model)
    config = {"kinds": list(pii.ALL_KINDS), "custom_prompt": args.custom_prompt,
              "timeout_ms": 30000, "max_scan_tokens": 6000}  # fmt: skip
    totals = {"rules": [0, 0, 0], "model": [0, 0, 0]}  # hidden, missed, wrong
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        rules_only = pii.PrivacyGuard(Path(tmp) / "a")
        with_model = pii.PrivacyGuard(Path(tmp) / "b", client)
        for case_id, text, hide, keep in CASES:
            llm.clear_cache()
            r1 = rules_only.mask_text(text, config, {"enabled": False})
            r2 = with_model.mask_text(
                text, config, {"enabled": True, "max_tokens": 512}
            )
            # A value counts as hidden once no part of it is left in clear.
            s1 = score(text, r1.value, hide, keep)
            s2 = score(text, r2.value, hide, [k for k in keep if k not in hide])
            # "keep" values that end up masked are mistakes.
            s1["wrong"] = [k for k in keep if k in text and k not in r1.value]
            s2["wrong"] = [k for k in keep if k in text and k not in r2.value]
            for name, s in (("rules", s1), ("model", s2)):
                totals[name][0] += s["hidden"]
                totals[name][1] += len(s["missed"])
                totals[name][2] += len(s["wrong"])
            rows.append({"id": case_id, "rules": s1, "model": s2, "masked": r2.value})
            print(f"{case_id:13} rules {s1['hidden']}/{len(hide)}  model {s2['hidden']}/{len(hide)}"
                  f"  missed={s2['missed']} wrong={s2['wrong']}")  # fmt: skip
    total_hide = sum(len(c[2]) for c in CASES)
    total_keep = sum(len(c[3]) for c in CASES)
    lat = client.latencies[1:] or client.latencies
    report = {
        "model": args.model,
        "values_to_hide": total_hide,
        "values_to_keep": total_keep,
        "rules_only": {
            "hidden": totals["rules"][0],
            "masked_by_mistake": totals["rules"][2],
        },
        "with_local_model": {
            "hidden": totals["model"][0],
            "masked_by_mistake": totals["model"][2],
        },
        "latency_ms_p50": round(statistics.median(lat)) if lat else None,
        "latency_ms_max": round(max(lat)) if lat else None,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.out:
        args.out.write_text(
            json.dumps({"report": report, "rows": rows}, indent=2, ensure_ascii=False)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
