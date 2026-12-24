import io
import json
import urllib.error

from agent import slack

HOOK = "https://hooks.slack.com/services/T/B/x"
STATE = {"run_id": "r1", "title": "Fix login"}


class _Resp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _capture(statuses=(200,)):
    sent, codes = [], list(statuses)

    def opener(req, timeout):
        sent.append((req.full_url, json.loads(req.data.decode()), timeout))
        code = codes.pop(0) if codes else 200
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, "bad", {}, io.BytesIO(b"invalid_blocks"))
        return _Resp(code)

    return sent, opener


def test_post_sends_a_card_like_the_review_agent():
    sent, opener = _capture()
    assert slack.post(HOOK, {**STATE, "pr_url": "https://github.com/o/r/pull/7", "pr_number": 7},
                      ":memo: PR #7 opened", "*Tests*\n✅ changed tests: 3 passed", ["💰 *$1.52* this step", "$3.10 this run"],
                      opener=opener)
    url, body, _ = sent[0]
    assert url == HOOK and body["unfurl_links"] is False and body["unfurl_media"] is False
    kinds = [b["type"] for b in body["blocks"]]
    assert kinds == ["header", "context", "section", "context"]
    head, run, sec, facts = body["blocks"]
    assert head["text"] == {"type": "plain_text", "text": ":memo: PR #7 opened", "emoji": True}
    assert run["elements"][0]["text"] == "🤖 *implement-agent*  ·  `r1`  ·  Fix login  ·  <https://github.com/o/r/pull/7|PR #7>"
    assert sec["text"]["text"] == "*Tests*\n✅ changed tests: 3 passed"
    assert facts["elements"][0]["text"] == "💰 *$1.52* this step  ·  $3.10 this run"
    assert body["text"].startswith(":memo: PR #7 opened  ·  implement-agent `r1` · Fix login")


def test_card_without_body_or_facts_has_only_header_and_run_line():
    body = slack.card(STATE, ":rocket: Started")
    assert [b["type"] for b in body["blocks"]] == ["header", "context"]


def test_run_line_escapes_the_task_title():
    line = slack.run_line({"run_id": "r1", "title": "a <b> & c"})
    assert "a &lt;b&gt; &amp; c" in line and "PR #" not in line


def test_mentions_in_body_and_facts_never_ping():
    body = slack.card(STATE, "x", "hi <!channel> <@U123>", ["<!here>"])
    text = json.dumps(body)
    assert "<!channel>" not in text and "<@U123>" not in text and "<!here>" not in text
    assert "&lt;!channel>" in body["blocks"][2]["text"]["text"]


def test_long_body_is_split_into_sections_under_the_limit_and_code_blocks_stay_closed():
    long = "```\n" + "\n".join("line %d %s" % (i, "x" * 60) for i in range(200)) + "\n```"
    blocks = slack.card(STATE, "t", long)["blocks"]
    secs = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert len(secs) >= 2 and all(len(t) <= 3000 for t in secs)
    assert all(t.count("```") % 2 == 0 for t in secs)


def test_header_is_cut_to_slack_limit_and_whitespace_is_folded():
    body = slack.card(STATE, ":x:   " + "y" * 400)
    head = body["blocks"][0]["text"]["text"]
    assert len(head) <= 150 and head.startswith(":x: y")


def test_refused_layout_is_resent_as_text_only():
    sent, opener = _capture(statuses=(400, 200))
    assert slack.post(HOOK, STATE, "t", "b", opener=opener)
    assert "blocks" in sent[0][1] and "blocks" not in sent[1][1] and sent[1][1]["text"].startswith("t  ·  implement-agent")


def test_post_refuses_missing_or_foreign_webhook():
    called = []
    assert not slack.post(None, {}, "x", opener=lambda *a, **k: called.append(1))
    assert not slack.post("https://evil.example/hook", {}, "x", opener=lambda *a, **k: called.append(1))
    assert called == []


def test_post_never_raises_and_reports_refusal():
    def boom(req, timeout):
        raise OSError("down")

    assert not slack.post(HOOK, {}, "x", opener=boom)
    sent, opener = _capture(statuses=(500,))
    assert not slack.post(HOOK, {}, "x", opener=opener)


def test_fallback_text_is_capped():
    assert len(slack.card({}, "x", "y" * 10000)["text"]) <= 3800
