"""Draft the next 7 days of posts with an AI model and add them to the queue as drafts.

Works with any OpenAI-compatible chat API (Google Gemini, Groq, OpenRouter,
OpenAI, a local model...). Configure with environment variables:

    LLM_API_KEY    API key for the provider
    LLM_BASE_URL   e.g. https://generativelanguage.googleapis.com/v1beta/openai
    LLM_MODEL      a model name your provider offers

New posts get "status": "draft". They show up in the Control Panel for
review and get no "Open in X" link until approved.

Usage:
    python scripts/draft_week.py            # draft if fewer than 14 days are queued ahead
    python scripts/draft_week.py --force    # draft 7 more days regardless
    python scripts/draft_week.py --dry-run  # print the prompt, call nothing
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from poster import QUEUE_FILE, check, load_queue, tweet_weight  # noqa: E402

METRICS_FILE = ROOT / "tracking" / "post-metrics.csv"
DAYS_PER_DRAFT = 7
MAX_AHEAD = 14
ATTEMPTS = 3
BOOKS_FILE = ROOT / "content" / "books.json"
STORIES_FILE = ROOT / "content" / "stories.json"

SYSTEM_PROMPT = """You write X (Twitter) posts for @Sudhirkrs17, an Indian creator who explains
how money works: personal finance first, then payments and fintech, and books.
Audience: salaried Indians aged 22-40. Voice: clear, practical, friendly, no jargon, no hype.

Hard rules:
- Every tweet (each thread part, each poll question) must be at most 270 characters.
  Emoji, ₹, •, → count double, so use them sparingly.
- Line 1 is a hook: a number, a surprise or a stake. Where it fits, it also names the topic in the plain
  word people search for (UPI, SIP, repo rate, home loan EMI, credit card...), not a vague teaser.
- Use specific numbers only when they are simple, well-known or computable from the post
  itself (e.g. SIP or EMI maths). Never invent statistics, dates, rules or quotes. If unsure
  of a regulation's current details, describe it generally.
- No stock tips, no "guaranteed returns", no investment recommendations for specific securities.
- No links. No hashtags, not even one.
- Do not repeat topics or hooks from the recent posts you are given.
- Book posts (pillar "books") use ONLY the "books" list you are given, never a book that isn't in it.
  Share one idea from the book in your own words (use its "idea" as the source). You may put text in
  quotation marks ONLY if it is the exact "quote" text of that book, copied word for word. Never invent,
  shorten or reword a quote. Name the book and author. No quotation marks if the book has no quote.
- Thread final parts end with: Follow @Sudhirkrs17 for ...

Why this changed: the account has under 200 followers and its posts reach about 20 people each, so every
post has to make a stranger stop and make them want to save or answer it. Write for a stranger, not a follower.
- Make the reader the main character: "you", "your salary", "your card statement". Never "people often...".
- Line 1 follows one of these frames (vary them, never open two posts the same way):
  uncomfortable number ("A ₹50,000 salary becomes ₹... after ..."), confession ("Things I got wrong about ..."),
  mirror question ("How much does your bank earn on your money while you sleep?"),
  unfair ranking ("The most overrated credit card perks, ranked."),
  wrong instruction ("Don't ... Do ... instead."), little scene (only from the "stories" list),
  ready-made result ("5 charges on your credit card statement nobody explains").
- Prefer these shapes, because people save them: a ranking or list of 3-7 short items, a before/after
  with simple numbers, or one step of how a payment or money flow really works (UPI, cards, salary, loans).
  Stay on three topics: salary and where it goes, UPI/payments mechanics, credit cards and loans, plus
  evergreen SIP/insurance basics. Do not spread across many topics.
- Do not end with a generic question. End with one easy, specific question only when it fits naturally.
- First-person stories ("I", "my", a scene from the author's life) are allowed ONLY from the "stories"
  list you are given, using only the facts written there. Never invent details, amounts, dates, names,
  feelings or outcomes. If the list is empty, write no first-person posts.
- AI-and-money posts are not a separate category now. Mention AI only where it directly explains a payment
  or money flow, and then label the pillar "payments" or "personal-finance".

Mix for the 14 posts (7 days x am/pm):
- 5 payments or fintech "how it really works" posts, 6 personal-finance (rankings, lists, before/after,
  wrong-instruction), 1 books, up to 2 stories (only if the stories list has any, otherwise personal-finance)
- 3 threads of 5-7 parts (mornings), no polls, at most 1 engagement question, the rest single tweets.

Return ONLY a JSON object, no commentary:
{"posts": [{"day": <int>, "slot": "am"|"pm",
            "pillar": "personal-finance"|"payments"|"fintech"|"books"|"engagement",
            "type": "tweet"|"thread"|"poll",
            "parts": ["tweet 1", "tweet 2", ...],
            "poll": {"options": ["<=25 chars", ...2-4 items], "duration_minutes": 1440}  (polls only)
           }, ...]}
Single tweets and polls have exactly one part."""


def today_ist(queue):
    return datetime.now(ZoneInfo(queue["timezone"])).date()


def engagement_rate(row):
    views = int(row.get("views") or 0)
    if views <= 0:
        return 0.0
    score = sum(int(row.get(k) or 0) for k in ("likes",)) + 2 * sum(
        int(row.get(k) or 0) for k in ("replies", "reposts", "bookmarks"))
    return score / views


def top_posts(queue, n=5):
    if not METRICS_FILE.exists():
        return []
    by_id = {p["id"]: p for p in queue["posts"]}
    rows = [r for r in csv.DictReader(METRICS_FILE.open(encoding="utf-8")) if r.get("post_id") in by_id]
    rows.sort(key=engagement_rate, reverse=True)
    out = []
    for r in rows[:n]:
        p = by_id[r["post_id"]]
        out.append({"pillar": p["pillar"], "type": p["type"], "views": r.get("views"),
                    "engagement_rate": round(engagement_rate(r), 4), "first_tweet": p["parts"][0]})
    return out


def load_books():
    if not BOOKS_FILE.exists():
        return []
    return json.loads(BOOKS_FILE.read_text(encoding="utf-8")).get("books", [])


def load_stories():
    """The author's own real stories. Only entries with written details may become posts."""
    if not STORIES_FILE.exists():
        return []
    items = json.loads(STORIES_FILE.read_text(encoding="utf-8")).get("stories", [])
    return [x for x in items if x.get("details", "").strip()]


def short_title(title):
    return re.split(r"[:(,]", title)[0].strip().lower()


def unused_books(queue, books):
    """Books not yet mentioned in any scheduled post, so book posts don't repeat."""
    text = " ".join(" ".join(p["parts"]) for p in queue["posts"]).lower()
    fresh = [b for b in books if short_title(b["title"]) not in text]
    return fresh if len(fresh) >= 4 else books


def squash(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def build_messages(queue, first_day):
    days = list(range(first_day, first_day + DAYS_PER_DRAFT))
    recent = [p["parts"][0].splitlines()[0] for p in queue["posts"][-40:]]
    best = top_posts(queue)
    user = {
        "days_to_write": days,
        "slots": {"am": queue["slots"]["am"] + " IST", "pm": queue["slots"]["pm"] + " IST"},
        "recent_hooks_do_not_repeat": recent,
        "best_performing_posts_write_more_like_these": best or "no metrics yet",
    }
    user["stories"] = [{k: x[k] for k in ("topic", "details") if k in x} for x in load_stories()]
    books = unused_books(queue, load_books())
    if books:
        user["books"] = [{k: b[k] for k in ("title", "author", "idea", "quote") if k in b} for b in books]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Write the posts for these days.\n" + json.dumps(user, ensure_ascii=False, indent=1)},
    ]


def _ask(model, messages, timeout):
    """One request. Returns the reply text, or raises (retryable, problem)."""
    base = os.environ["LLM_BASE_URL"].rstrip("/")
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.8}).encode()
    req = urllib.request.Request(
        base + "/chat/completions", data=body, method="POST",
        headers={"Authorization": "Bearer " + os.environ["LLM_API_KEY"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300].replace("\n", " ")
        raise _Retry(f"HTTP {e.code}: {detail}", retryable=e.code in (429, 500, 502, 503, 504))
    except (TimeoutError, urllib.error.URLError, KeyError, IndexError, ValueError) as e:
        raise _Retry(f"no usable answer ({type(e).__name__}: {e})", retryable=True)


class _Retry(Exception):
    def __init__(self, problem, retryable):
        super().__init__(problem)
        self.problem, self.retryable = problem, retryable


def call_llm(messages):
    """Ask the model. A week of posts is a long answer, so allow up to 10 minutes. When the
    model is busy or times out, retry with growing waits, then try other fast models
    from the same provider before giving up with a clear reason."""
    from llm_models import fallback_models
    timeout = float(os.environ.get("LLM_TIMEOUT", 600))
    wait = float(os.environ.get("LLM_RETRY_WAIT", 20))
    primary = os.environ["LLM_MODEL"].strip().removeprefix("models/")
    problem = ""
    models = [(primary, 4)]  # (model, attempts)
    tried_fallbacks = False
    while models:
        model, attempts = models.pop(0)
        for attempt in range(attempts):
            try:
                reply = _ask(model, messages, timeout)
                if model != primary:
                    print(f"Used fallback model {model} because {primary} was unavailable.", file=sys.stderr)
                return reply
            except _Retry as e:
                problem = f"{model}: {e.problem}"
                print(f"AI call to {model}, attempt {attempt + 1} failed: {e.problem}", file=sys.stderr)
                if not e.retryable:
                    break
                if attempt < attempts - 1:
                    time.sleep(wait * (2 ** attempt))  # 20 s, 40 s, 80 s
        if not models and not tried_fallbacks:
            tried_fallbacks = True
            models = [(m, 2) for m in fallback_models(primary)]
            if models:
                print(f"Trying other models: {[m for m, _ in models]}", file=sys.stderr)
    sys.exit(f"The AI service did not answer (also tried other models): {problem}")


def parse_posts(text):
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("no JSON object in the response")
    return json.loads(match.group(0))["posts"]


def validate(queue, posts, days):
    errors = []
    want = {(d, s) for d in days for s in ("am", "pm")}
    got = set()
    for p in posts:
        key = (p.get("day"), p.get("slot"))
        if key not in want:
            errors.append(f"unexpected day/slot {key}")
        elif key in got:
            errors.append(f"duplicate day/slot {key}")
        got.add(key)
        if p.get("type") == "poll":
            errors.append(f"day {key[0]} {key[1]}: no polls, write a single tweet or thread instead")
        for i, part in enumerate(p.get("parts") or [], 1):
            if p.get("pillar") == "books":
                allowed = [squash(b["quote"]) for b in load_books() if b.get("quote")]
                for span in re.findall(r'[“"]([^”"]{20,})[”"]', part):
                    if not any(squash(span) in q for q in allowed):
                        errors.append(f"day {key[0]} {key[1]} part {i}: the quoted text isn't an exact quote from the books list; "
                                      "paraphrase it without quotation marks or use the book's exact quote")
            if re.search(r"(?<!\w)#[A-Za-z]", part):
                errors.append(f"day {key[0]} {key[1]} part {i}: remove the hashtag")
            if tweet_weight(part) > 280:
                errors.append(f"day {key[0]} {key[1]} part {i} is {tweet_weight(part)} weighted chars (max 280)")
    missing = want - got
    if missing:
        errors.append(f"missing day/slots {sorted(missing)}")
    if not errors:
        trial = dict(queue, posts=queue["posts"] + [normalise(p) for p in posts])
        errors += check(trial)
    return errors


def normalise(p):
    item = {"id": f"d{p['day']:02d}-{p['slot']}", "day": p["day"], "slot": p["slot"],
            "pillar": p.get("pillar", "personal-finance"), "type": p["type"],
            "parts": [s.strip() for s in p["parts"]], "status": "draft"}
    if p["type"] == "poll":
        item["poll"] = {"options": p["poll"]["options"], "duration_minutes": int(p["poll"].get("duration_minutes", 1440))}
    return item


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    queue = load_queue()
    start = date.fromisoformat(queue["start_date"])
    last_day = max(p["day"] for p in queue["posts"])
    today_num = (today_ist(queue) - start).days + 1
    if not args.force and last_day - today_num >= MAX_AHEAD:
        print(f"Queue already runs {last_day - today_num} days ahead; nothing to draft.")
        return
    first = last_day + 1
    days = list(range(first, first + DAYS_PER_DRAFT))
    messages = build_messages(queue, first)
    if args.dry_run:
        print(json.dumps(messages, ensure_ascii=False, indent=1))
        return
    for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        if not os.environ.get(k):
            sys.exit(f"Missing environment variable {k}. See README: Weekly AI drafts.")

    for attempt in range(1, ATTEMPTS + 1):
        reply = call_llm(messages)
        try:
            posts = parse_posts(reply)
            errors = validate(queue, posts, days)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            errors = [f"could not read the response: {e}"]
        if not errors:
            break
        print(f"Attempt {attempt}: {len(errors)} problem(s): {errors[:5]}")
        messages += [{"role": "assistant", "content": reply},
                     {"role": "user", "content": "Fix these problems and return the full JSON again:\n- " + "\n- ".join(errors)}]
    else:
        sys.exit("The model did not return valid posts after several attempts.")

    new = sorted((normalise(p) for p in posts), key=lambda p: (p["day"], p["slot"]))
    queue["posts"] += new
    QUEUE_FILE.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    first_date = start.toordinal() + first - 1
    print(f"Drafted {len(new)} posts for days {days[0]}-{days[-1]} "
          f"(from {date.fromordinal(first_date):%a %d %b}).")


if __name__ == "__main__":
    main()
