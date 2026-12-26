"""用 15 道验收题检查答题质量，使用 .env 里当前选的模型。用云端模型时会产生少量费用。

python scripts/check_answers.py [结果文件.json]
"""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

from app import ai, chat_model

QUESTIONS = (
    "防风草种子多少钱",
    "阿比盖尔喜欢什么礼物",
    "南瓜是哪个季节的",
    "银河剑怎么获得",
    "春季有哪些节日",
    "马怎么获得",
    "有多少种农作物",
    "一个草莓种子和一个防风草种子一共多少钱",
    "第一年春天种什么最赚钱",
    "农舍第一次升级要多少钱",
    "克林特几点开门",
    "沙漠商人用什么换三倍浓缩咖啡",
    "骷髅洞穴怎么进",
    "鲶鱼在哪里钓",
    "传说之鱼卖多少钱",
)


def ask(question: str) -> dict:
    began = time.time()
    said = ""
    shown = {"mode": "off", "text": ""}
    for event in ai.stream_answer(question):
        if event["kind"] == "meta":
            shown["mode"] = event["mode"]
        elif event["kind"] == "delta":
            said += event["text"]
            shown["text"] = said
        elif event["kind"] == "replace":
            shown = {"mode": event["mode"], "text": event["text"]}
    # said 是模型的原话，被校验拦下时也留着，方便看是模型错还是校验太严。
    return {"question": question, "said": said, **shown, "seconds": round(time.time() - began, 1)}


def main() -> None:
    problem = chat_model.unavailable()
    if problem:
        sys.exit(f"模型还不能用：{problem}（请检查 .env）")
    cloud = chat_model.provider() == "cloud"
    print("模型：", chat_model.cloud_model() if cloud else "本机 Ollama")
    with ThreadPoolExecutor(5 if cloud else 1) as pool:
        results = list(pool.map(ask, QUESTIONS))
    for number, item in enumerate(results, 1):
        state = "已回答" if item["mode"] != "off" else "没给答案"
        print(f"\n{number}. {item['question']}（{state}，{item['seconds']} 秒）\n{item['text']}")
        if item["mode"] == "off" and item["said"] != item["text"]:
            print(f"  被拦下的原话：{item['said']}")
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
