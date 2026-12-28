"""用 check_questions.txt 里的题检查小谷，自动判断对错，并指出错在哪一步。

python scripts/check_answers.py              只检查资料里有没有答案，不调用 AI，不花钱
python scripts/check_answers.py --ai         每题都让 AI 答，用 .env 里选的模型，会产生费用
python scripts/check_answers.py --ai 15      只挑 15 题让 AI 答
后面还可以加一个文件名，把每题的回答存成 json。
"""

import json
import re
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

from app import ai, answer_cache, chat_model

FILE = Path(__file__).with_name("check_questions.txt")
# 用户看不懂「要点」是什么，回答里不该出现。
JARGON = re.compile(r"要点|提供的资料|根据资料|资料中|资料里")


def load() -> list[tuple[str, list[str]]]:
    rows = []
    for line in FILE.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            question, *words = (part.strip() for part in line.split("|"))
            rows.append((question, words))
    return rows


def _plain(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d)|\s", "", text)


def missing(text: str, words: list[str]) -> list[str]:
    text = _plain(text)
    return [word for word in words if not any(_plain(one) in text for one in word.split("/"))]


def check(row: tuple[str, list[str]], use_ai: bool) -> dict:
    question, words = row
    nothing = words == ["无"]
    result = {"question": question, "wrong": "", "answer": "", "notes": ""}
    began = time.perf_counter()
    packed = None if ai._off_topic_reply(question) else ai._retrieve(question)
    result["found_in"] = time.perf_counter() - began
    result["notes"] = (packed or {}).get("notes", "")
    ready = (packed or {}).get("answer", "")
    lost = [] if nothing else missing(ready or result["notes"], words)
    if lost:
        result["wrong"] = f"没检索到：{'、'.join(lost)}"
    if not use_ai or not packed:
        result["answer"] = ready
        return result

    mode, said = "off", ""
    began = time.perf_counter()
    for event in ai.stream_answer(question):
        if event["kind"] == "meta":
            mode = event["mode"]
        elif event["kind"] == "delta":
            result.setdefault("first_word", time.perf_counter() - began)
            said += event["text"]
            result["answer"] = said
        elif event["kind"] == "replace":
            mode, result["answer"] = event["mode"], event["text"]
    result.update(mode=mode, said=said, seconds=time.perf_counter() - began)
    if nothing:
        if mode != "off" and not re.search(r"没有|没查到|没写", result["answer"]):
            result["wrong"] = "Wiki 里没有答案，却答了"
    elif mode == "off":
        result["wrong"] = "被核对拦下，或没答出来" + (f"。原话：{said}" if said != result["answer"] else "")
    elif missing(result["answer"], words):
        reason = "资料里就没有" if lost else "资料里有，AI 没写"
        result["wrong"] = f"{reason}：{'、'.join(missing(result['answer'], words))}"
    elif mode != "wiki" and JARGON.search(result["answer"]):
        result["wrong"] = f"出现了用户看不懂的话：{JARGON.search(result['answer'])[0]}"
    else:
        result["wrong"] = ""
    return result


def main() -> None:
    args = sys.argv[1:]
    use_ai = "--ai" in args
    size = next((int(arg) for arg in args if arg.isdigit()), 0)
    save = next((arg for arg in args if arg.endswith(".json")), "")
    rows = load()
    if size:
        rows = rows[:: max(1, len(rows) // size)][:size]
    if use_ai:
        problem = chat_model.unavailable()
        if problem:
            sys.exit(f"模型还不能用：{problem}（请检查 .env）")
        cloud = chat_model.provider() == "cloud"
        print("模型：", chat_model.cloud_model() if cloud else "本机 Ollama")
        answer_cache.find = lambda *_: ""  # 每次都重新问，也不把测试的回答存给用户看
        answer_cache.save = lambda *_: None
    with ThreadPoolExecutor(5 if use_ai and cloud else 1) as pool:
        results = list(pool.map(lambda row: check(row, use_ai), rows))
    wrong = [item for item in results if item["wrong"]]
    for item in results if use_ai else wrong:
        print(f"\n{'✗' if item['wrong'] else '✓'} {item['question']}")
        if item["wrong"]:
            print(f"  {item['wrong']}")
        if use_ai:
            print(f"  {item['answer']}")
    ready = sum(1 for item in results if item["answer"]) if not use_ai else 0
    print(f"\n{len(results)} 题，{len(results) - len(wrong)} 题通过，{len(wrong)} 题有问题。")
    if not use_ai:
        print(f"其中 {ready} 题不用 AI 就能直接回答。")
    print(f"查资料平均 {statistics.mean(item['found_in'] for item in results):.2f} 秒。")
    timed = [item for item in results if item.get("mode", "off") not in ("off", "wiki")]
    if timed:
        first = statistics.mean(item["first_word"] for item in timed)
        whole = statistics.mean(item["seconds"] for item in timed)
        print(f"用 AI 的题，平均 {first:.1f} 秒出第一个字，{whole:.1f} 秒写完。")
    if save:
        Path(save).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
