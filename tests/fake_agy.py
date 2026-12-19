"""A stand-in for the Antigravity CLI (`agy`) speaking its stream-json protocol, for runner tests.

FAKE_MODE: ok (default) | quota_once (first call fails with a quota error) | partial (first reply
drops a line and breaks a tag) | slip (first reply skips two lines but keeps counting, so later
answers land on the wrong numbers). FAKE_STATE: file used to count calls across processes.
"""
import json
import os
import re
import sys

PROTECTED = re.compile(r"\\n|<LSTag\b[^>]*>|</LSTag>|</?(?:i|b|hl|B|I)>|<[Bb][Rr]\s*/?>|\[\d+\]|\[[A-Za-z][A-Za-z0-9]*_[\w-]+\]")


_GREEK = str.maketrans("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
                       "αβκδεφγηιξκλμνοπθρστυβωχυζΑΒΚΔΕΦΓΗΙΞΚΛΜΝΟΠΘΡΣΤΥΒΩΧΥΖ")


def greekify(text: str) -> str:
    """Letter-for-letter 'Greek': keeps length, capitals and punctuation, like a real translation."""
    out = []
    pos = 0
    for m in PROTECTED.finditer(text):
        out.append(text[pos:m.start()].translate(_GREEK))
        out.append(m.group(0))
        pos = m.end()
    out.append(text[pos:].translate(_GREEK))
    return "".join(out).replace("?", ";")


def emit(ev):
    sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if "-p" in args and args[args.index("-p") + 1] == "/quota":  # print-mode quota report, no model call
        groups = json.load(open(os.environ["FAKE_QUOTA_FILE"])) if os.environ.get("FAKE_QUOTA_FILE") else []
        emit({"status": "SUCCESS", "response": "", "command": {"name": "usage", "data": {"groups": groups}}})
        return
    model = args[args.index("--model") + 1] if "--model" in args else ""
    if os.environ.get("FAKE_NO_QUOTA_FOR") and model.startswith(os.environ["FAKE_NO_QUOTA_FOR"]):
        sys.stderr.write("error: Your AI credits balance is too low to continue.\n")
        emit({"event": "result", "result": {"status": "ERROR", "response": "", "error": "Your AI credits balance is too low to continue.",
                                            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        sys.exit(1)
    msg = json.loads(sys.stdin.readline())
    prompt = msg["message"]["content"]
    state = os.environ.get("FAKE_STATE")
    calls = 0
    if state:
        try:
            calls = int(open(state).read() or 0)
        except OSError:
            calls = 0
        open(state, "w").write(str(calls + 1))
    mode = os.environ.get("FAKE_MODE", "ok")
    emit({"event": "init", "init": {"model": "fake"}})
    if os.environ.get("FAKE_DELAY"):  # a slow model, to test stopping mid-request
        import time
        time.sleep(float(os.environ["FAKE_DELAY"]))
    if mode == "quota_once" and calls == 0:
        emit({"event": "result", "result": {"status": "ERROR", "response": "",
                                            "error": "You have exhausted your quota on this model. Your quota will reset after 0h0m2s.",
                                            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        sys.exit(1)
    if mode == "block_line" and "Blinded" in re.split(r"## (?:Lines to|Items to review)", prompt, maxsplit=1)[-1]:
        emit({"event": "result", "result": {"status": "ERROR", "response": "",
                                            "error": "Your previous response was blocked by content safety filters: This output "
                                                     "contains sensitive words that violate Google's Generative AI Prohibited Use policy.",
                                            "usage": {"input_tokens": 10, "output_tokens": 0}}})
        sys.exit(1)
    section = None
    lines = []
    for raw in prompt.splitlines():
        if raw.startswith("## "):
            section = raw
            continue
        if not section or raw.startswith("#"):
            continue
        m = re.match(r"^(\d+)\| (.*)$", raw)
        if section.startswith(("## Lines to translate", "## Lines to fix")) and m:
            lines.append(f"{m.group(1)}| {greekify(m.group(2))}")
        elif section.startswith("## Candidate terms") and m:
            lines.append(f"{m.group(1)}| όρος {m.group(1)} | other | neuter")
    if section and section.startswith("## Items to review"):
        lines = ["OK"]
    if mode == "stubborn":  # never keeps tags: lines with markup can never pass the check
        lines = [re.sub(r"<[^>]+>|\[\d+\]", "", x) for x in lines]
    if mode == "slip" and calls == 0 and len(lines) > 6:
        nums = [re.match(r"^(\d+)\|", x).group(1) for x in lines]
        texts = [x.split("| ", 1)[1] for x in lines]
        del texts[2:4]  # the model loses two lines and numbers the rest in sequence
        lines = [f"{n}| {t}" for n, t in zip(nums, texts)]
    if mode == "partial" and calls == 0 and len(lines) > 1:
        lines = lines[:-1]
        lines[0] = re.sub(r"<[^>]+>", "", lines[0])
    if section and section.startswith("## Lines to translate"):
        lines.append("+ Testterm | Δοκιμή | other | feminine")
    reply = "\n".join(lines) + "\n"
    emit({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": reply}})
    emit({"event": "result", "result": {"status": "SUCCESS", "response": reply, "num_turns": 1,
                                        "usage": {"input_tokens": len(prompt) // 4, "output_tokens": len(reply) // 4}}})


if __name__ == "__main__":
    main()
