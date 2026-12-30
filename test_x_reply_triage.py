import hashlib
import io
import json
import shlex
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import x_reply_triage as xrt

DEMO = json.loads(xrt.DEMO_INPUT.read_text(encoding="utf-8"))
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)


def burst(n=20, gap_min=10, reply_share=0.6, likes=0, texts=("the harness decides everything",)):
    return [{"created_at": (T0 - timedelta(minutes=gap_min * i)).isoformat(), "text": f"{texts[i % len(texts)]} #{i}",
             "is_reply": i < n * reply_share, "likes": likes} for i in range(n)]


def labels(result):
    return {it["author"]: it["label"] for it in result["items"]}


class DemoLabels(unittest.TestCase):
    def test_demo_sample_sorts_as_designed(self):
        got = labels(xrt.triage(DEMO))
        for handle in ("demo_maya_builds", "demo_wang_pm", "demo_lin_trades", "demo_busy_newsdesk", "demo_tg_fan"):
            self.assertEqual(got[handle], "human", handle)
        for handle in ("demo_agent_harness_daily", "demo_token_is_power", "demo_growth_loop_ai"):
            self.assertEqual(got[handle], "ai_like", handle)
        for handle in ("demo_airdrop_claim", "demo_fuli_520"):
            self.assertEqual(got[handle], "spam", handle)
        self.assertEqual(got["demo_ghost_x"], "unverified")

    def test_counts_cover_every_reply(self):
        result = xrt.triage(DEMO)
        self.assertEqual(sum(result["counts"]["replies"].values()), len(DEMO["replies"]))


class Signals(unittest.TestCase):
    def test_pinned_post_does_not_hide_a_burst(self):
        posts = burst() + [{"created_at": (T0 - timedelta(days=90)).isoformat(), "text": "pinned", "is_reply": False, "likes": 50}]
        f = xrt.author_features(posts)
        self.assertGreaterEqual(f["posts_per_hour"], 5)
        self.assertEqual(xrt.classify("nice", f)[0], "ai_like")

    def test_busy_account_with_real_engagement_is_human(self):
        f = xrt.author_features(burst(reply_share=0.1, likes=40, texts=("news update",)))
        self.assertEqual(xrt.classify("can we quote this?", f)[0], "human")

    def test_slow_account_is_human_even_with_zero_likes(self):
        f = xrt.author_features(burst(gap_min=600, likes=0))
        self.assertEqual(xrt.classify("good point", f)[0], "human")

    def test_spam_word_alone_does_not_make_spam(self):
        f = xrt.author_features(burst(gap_min=480, reply_share=0.3, likes=5, texts=("今天整理了笔记",)))
        self.assertEqual(xrt.classify("TG: 群里也在讨论这个", f)[0], "human")

    def test_promo_reply_from_reply_only_account_is_spam(self):
        f = xrt.author_features(burst(gap_min=1, reply_share=1.0, texts=("想赚钱的私我",)))
        self.assertEqual(xrt.classify("想赚钱的私我，日入500U", f)[0], "spam")

    def test_too_few_posts_is_not_ai_like(self):
        f = xrt.author_features(burst(n=4, gap_min=5))
        self.assertEqual(xrt.classify("great", f)[0], "human")

    def test_theme_prefers_longest_chinese_term(self):
        f = xrt.author_features(burst(texts=("智能体要能续跑", "做智能体先做日志", "智能体不是聊天机器人", "好奇你们智能体怎么评测")))
        self.assertEqual(f["theme_term"], "智能体")

    def test_missing_author_data_is_unverified(self):
        self.assertEqual(xrt.classify("hi", None)[0], "unverified")
        self.assertEqual(xrt.classify("hi", {"n": 0})[0], "unverified")

    def test_sharing_different_links_is_not_copy_paste(self):
        posts = [{"created_at": (T0 - timedelta(hours=6 * i)).isoformat(), "is_reply": False, "likes": 4,
                  "text": f"new write-up: https://example.com/post/{i}"} for i in range(8)]
        f = xrt.author_features(posts)
        self.assertEqual(f["dup_share"], 0)
        self.assertEqual(xrt.classify("thanks, useful", f)[0], "human")

    def test_bad_timestamp_is_skipped_not_fatal(self):
        posts = burst(n=10) + [{"created_at": "not a date", "text": "x", "is_reply": True, "likes": 0}]
        self.assertEqual(xrt.author_features(posts)["n"], 10)

    def test_new_account_with_promo_word_needs_behaviour_to_be_spam(self):
        f = xrt.author_features(burst(n=2, gap_min=600, reply_share=0.0, likes=2, texts=("hello world",)))
        self.assertNotEqual(xrt.classify("TG: 一起聊", f)[0], "spam")


class Rendering(unittest.TestCase):
    def test_markdown_in_both_languages(self):
        en = xrt.render_md(xrt.triage(DEMO, "en"))
        zh = xrt.render_md(xrt.triage(DEMO, "zh"))
        self.assertIn("Humans — worth a reply", en)
        self.assertIn("Read-only", en)
        self.assertIn("真人（值得回）", zh)
        self.assertIn("「智能体」", zh)
        self.assertNotIn("draft:", en)
        self.assertIn("normal rhythm", en)  # humans show their signals too

    def test_untrusted_text_cannot_inject_markdown(self):
        data = json.loads(json.dumps(DEMO))
        data["replies"][0]["text"] = "![x](https://evil.example/t.png) <img src=x> [a](b)"
        data["replies"][0]["url"] = "javascript:alert(1)"
        out = xrt.render_md(xrt.triage(data))
        self.assertNotIn("![x](", out)
        self.assertNotIn("<img", out)
        self.assertIn("&lt;img", out)
        self.assertNotIn("javascript:", out)

    def test_input_cannot_smuggle_a_draft(self):
        data = json.loads(json.dumps(DEMO))
        for r in data["replies"]:
            r["draft"] = "smuggled"
        result = xrt.triage(data)
        self.assertFalse(any("draft" in it for it in result["items"]))

    def test_cli_rejects_bad_numbers(self):
        with self.assertRaises(SystemExit) as caught:
            xrt.main(["collect", "--owner", "me", "--max-pages", "0"])
        self.assertEqual(caught.exception.code, 2)

    def test_cli_demo_writes_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(xrt.main(["demo", "--out-dir", tmp]), 0)
            out = json.loads(Path(tmp, "triage.json").read_text(encoding="utf-8"))
            self.assertEqual(out["schema"], xrt.OUTPUT_SCHEMA)
            self.assertTrue(Path(tmp, "triage.md").exists())

    def test_cli_rejects_other_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "bad.json")
            bad.write_text('{"schema": "other"}', encoding="utf-8")
            self.assertEqual(xrt.main(["triage", str(bad), "--out-dir", tmp]), 2)


def script(tmp: str, name: str, body: str) -> str:
    path = Path(tmp, name)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(path))}"


FAKE_XREACH = """
    import json, sys
    args = sys.argv[1:]
    t0 = "Sat Oct 10 12:00:00 +0000 2026"
    if args[0] == "user":
        print(json.dumps({"restId": "u0", "screenName": "me"}))
    elif args[0] == "search" and args[1].startswith("to:"):
        print(json.dumps({"items": [
            {"id": "5", "text": "@me my reply in my own thread", "createdAt": t0, "user": {"restId": "u0"}},
            {"id": "1", "text": "@me nice", "createdAt": t0, "user": {"restId": "u1"}},
            {"id": "2", "text": "@me same", "createdAt": t0, "user": {"restId": "u1"}},
            {"id": "3", "text": "@me hi", "createdAt": t0, "user": {"restId": "u2", "screenName": "bob"}},
            {"id": "4", "text": "my own reply", "createdAt": t0, "user": {"restId": "u0", "screenName": "me"}},
        ]}))
    elif args[0] == "tweet":
        print(json.dumps({"id": args[1], "user": {"screenName": "alice"}}))
    elif args[0] == "search" and args[1].startswith("from:"):
        if args[1] == "from:bob":
            sys.exit("boom")
        print(json.dumps({"items": [{"id": str(i), "text": "post", "createdAt": t0,
                                      "isReply": True, "likeCount": 0} for i in range(3)]}))
"""


class Collector(unittest.TestCase):
    def test_collect_resolves_handles_and_survives_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = xrt.collect("me", "2026-10-01", xreach=script(tmp, "xreach.py", FAKE_XREACH),
                               pause=0, log=lambda _: None)
        self.assertEqual([r["author"] for r in data["replies"]], ["alice", "alice", "bob"])
        self.assertEqual(len(data["authors"]["alice"]["recent"]), 3)
        self.assertIn("error", data["authors"]["bob"])
        self.assertEqual(data["coverage"], {"replies": 3, "accounts": 2, "accounts_checked": 2, "accounts_failed": 1})
        self.assertEqual(xrt.triage(data)["counts"]["replies"]["unverified"], 1)


FAKE_LLM = """
    import json, sys
    sys.stdin.read()
    print("Sure:")
    print(json.dumps([
        {"id": "demo-0001", "label": "human", "draft": "Claude for this one.", "why": "real question"},
        {"id": "demo-0010", "label": "spam", "draft": "should be dropped", "why": "bait"},
        {"id": "demo-0009", "label": "human", "draft": "Mostly scripts.", "why": "reads like a person"},
    ]))
"""


class ModelPass(unittest.TestCase):
    def test_drafts_only_for_humans_and_overrides_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = xrt.triage(DEMO, llm_cmd=script(tmp, "llm.py", FAKE_LLM))
        items = {it["id"]: it for it in result["items"]}
        self.assertEqual(items["demo-0001"]["draft"], "Claude for this one.")
        self.assertNotIn("draft", items["demo-0010"])
        self.assertEqual(items["demo-0009"]["label"], "human")
        self.assertEqual(items["demo-0009"]["rule_label"], "ai_like")
        self.assertTrue(result["llm"].startswith("ok"))

    def test_failed_model_keeps_rule_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = xrt.triage(DEMO, llm_cmd=script(tmp, "llm.py", "import sys; sys.exit(3)"))
        self.assertTrue(result["llm"].startswith("failed"))
        self.assertEqual(labels(result)["demo_agent_harness_daily"], "ai_like")


class DefensiveParsing(unittest.TestCase):
    def test_bad_recent_and_post_text(self):
        for recent in (None, 1, "posts", {}, tuple(burst())):
            self.assertEqual(xrt.author_features(recent), {"n": 0})
        posts = [{"created_at": T0.isoformat(), "text": v} for v in (None, {}, ["spam"])]
        posts.append({"created_at": T0.isoformat()})
        f = xrt.author_features([None, 1, [], *posts])
        self.assertEqual(f["n"], 4)
        self.assertEqual(f["samples"], ["", "", ""])
        self.assertEqual((f["spam_share"], f["theme_share"], f["dup_share"]), (0, 0, 0))
        mixed = [dict(p, text=v) for p, v in zip(posts, ("", None, "same", "same"))]
        self.assertEqual(xrt.author_features(mixed)["dup_share"], 0.25)

    def test_duplicate_handles_keep_first_largest_sample(self):
        authors = {"alice": {"recent": burst(1)}, "Alice": {"recent": burst(3, likes=7)},
                   "ALICE": {"recent": burst(3)}, "@alice": {"recent": []},
                   "@Alice": {"error": "failed", "recent": burst(5)}}
        result = xrt.triage({"authors": authors, "replies": [{"author": "@alice"}]})
        self.assertEqual(result["items"][0]["features"], xrt.author_features(burst(3, likes=7)))

    def test_likes(self):
        for value in (True, False, None, {}, [], "N/A", -2, "-3", float("inf"), float("nan"), "Infinity"):
            self.assertEqual(xrt._parse_likes(value), 0, repr(value))
        for value in (12, 12.9, "12", " 12.5 "):
            self.assertEqual(xrt._parse_likes(value), 12)
        posts = [dict(p, likes=v) for p, v in zip(burst(), ["12", {}, "N/A", 5.8])]
        self.assertEqual(xrt.author_features(posts)["median_likes"], 2.5)
        self.assertEqual(xrt.author_features(burst(2, likes=10**400))["median_likes"], 10**400)

    def test_bad_collections_and_records(self):
        for bad in (None, 1, "bad", []):
            self.assertEqual(xrt.triage({"authors": bad, "replies": [{}]})["items"][0]["label"], "unverified")
        for bad in (None, 1, "bad", {"author": "me"}):
            self.assertEqual(xrt.triage({"replies": bad})["items"], [])
        data = {"authors": {"bad": [], "other": None, "ok": {"recent": burst(1)}},
                "replies": [None, [], "bad", {"author": "bad"}, {"author": {}},
                            {"author": "ok", "text": None}, {"author": "ok", "text": ["spam"]}]}
        result = xrt.triage(data)
        self.assertEqual([i["label"] for i in result["items"]], ["unverified"] * 2 + ["human"] * 2)
        self.assertEqual([i["text"] for i in result["items"][2:]], ["", ""])
        self.assertIn("4 replies", xrt.render_md(result))

    def test_account_matching_and_counts_preserve_display_handles(self):
        handles = ["@Alice", "alice", "  @@ALICE ", "@", "@@"]
        result = xrt.triage({"authors": {"Alice": {"recent": burst(1)}},
                             "replies": [{"author": h} for h in handles]})
        self.assertEqual([i["author"] for i in result["items"]], handles)
        self.assertEqual(result["counts"]["replies"]["human"], 3)
        self.assertEqual(result["counts"]["accounts"]["human"], 1)
        self.assertIn("5 replies from 3 accounts", xrt.render_md(result))

    def test_owner_filtered_after_lookup_and_on_failed_lookup(self):
        rows = [{"id": "1", "user": {"restId": "1"}}, {"id": "2", "user": {"restId": "2"}},
                {"id": "3", "user": {"screenName": "ME"}}]
        with patch.object(xrt, "xreach_json", side_effect=[{}, rows, {"user": {"screenName": "@mE"}},
                                                           RuntimeError("lookup failed")]):
            result = xrt.collect("Me", "2026-01-01", pause=0, log=lambda _: None)
        self.assertEqual(result["authors"], {"id:2": {"error": "RuntimeError: lookup failed"}})
        self.assertEqual([r["id"] for r in result["replies"]], ["2"])


class Verdicts(unittest.TestCase):
    def test_noisy_fenced_json_and_invalid_ids(self):
        data = {"replies": [{}, {"id": 1}, {"id": ""}, {"id": " "}, {"id": "1"}, {"id": "2"}]}
        output = '[info] [] [{}] [42] \n```json\n[{"id":"1","label":"human"}, {"id":2,"label":"spam"}]\n``` [done]'
        with patch.object(xrt.subprocess, "run", return_value=xrt.subprocess.CompletedProcess([], 0, output)):
            result = xrt.triage(data, llm_cmd="model")
        self.assertEqual(result["llm"], "ok (3/6)")
        self.assertEqual([i["label"] for i in result["items"]],
                         ["unverified", "human", "unverified", "unverified", "human", "spam"])

    def test_best_matching_verdict_array(self):
        data = {"replies": [{"id": " 0 "}, {"id": 1}, {"id": True}, {"id": "True"}]}
        output = """
        [{"id":"other","label":"human"}]
        [{"id":0,"label":"spam"},{"id":1,"label":"spam"}]
        [{"id":0,"label":"human"},{"id":" 1 ","why":"reviewed"},{"id":true,"label":"spam"}]
        [{"id":0},{"id":1}]
        [{"id":0,"label":"spam"},{"id":"other","label":"spam"}]
        """
        with patch.object(xrt.subprocess, "run", return_value=xrt.subprocess.CompletedProcess([], 0, output)):
            result = xrt.triage(data, llm_cmd="model")
        self.assertEqual(result["llm"], "ok (2/4)")
        self.assertEqual([i["label"] for i in result["items"]], ["human"] + ["unverified"] * 3)
        self.assertEqual(result["items"][1]["llm_note"], "reviewed")

    def test_blank_command_skips_model(self):
        with patch.object(xrt.subprocess, "run") as run:
            self.assertIsNone(xrt.triage({"replies": [{}]}, llm_cmd=" \t ")["llm"])
            run.assert_not_called()

    def test_unusable_model_output(self):
        for code, output in [(0, "[info] [1] [done]"), (3, '[{"id":"1"}]')]:
            with patch.object(xrt.subprocess, "run", return_value=xrt.subprocess.CompletedProcess([], code, output)):
                with self.assertRaises(RuntimeError):
                    xrt.llm_pass([], "model", "en")

    def test_verdict_strings_and_inline_markdown(self):
        values = [None, True, 42, ["x"], {}, " \t ", "  hello\r\n# title\t- [x](y)  "]
        verdicts = {str(i): {"label": "human", "draft": v, "why": v} for i, v in enumerate(values)}
        data = {"owner": "me\r# owner", "replies": [{"id": k, "author": "a\n- author"} for k in verdicts]}
        with patch.object(xrt, "llm_pass", return_value=verdicts):
            result = xrt.triage(data, llm_cmd="model")
        for item in result["items"][:-1]:
            self.assertNotIn("draft", item)
            self.assertNotIn("llm_note", item)
        item = result["items"][-1]
        self.assertEqual(item["draft"], values[-1].strip())
        self.assertEqual(item["llm_note"], item["draft"])
        item["reasons"] = ["ok\n# reason"]
        out = xrt.render_md(result)
        self.assertIn("@me # owner", out)
        self.assertIn("@a - author", out)
        self.assertIn("  - ok # reason", out)
        for field in ("draft", "note"):
            self.assertIn(f"  - {field}: " + r"hello # title - \[x\]\(y\)", out.splitlines())
        self.assertNotRegex(out, r"[\r\t]|\n(?:# title|- author)")


class CliAndFiles(unittest.TestCase):
    def assert_cli_error(self, *args):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(xrt.main(list(args)), 2)
        self.assertTrue(err.getvalue().startswith("error: "))
        self.assertNotIn("Traceback", err.getvalue())

    def test_input_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "input")
            self.assert_cli_error("triage", tmp)
            self.assert_cli_error("triage", str(path))
            for payload in (b"\xff", b"{", b"null", b"[]", b"42", b"[" * 2000 + b"]" * 2000):
                path.write_bytes(payload)
                self.assert_cli_error("triage", str(path))
            with patch.object(xrt.json, "loads", side_effect=ValueError("integer too long")):
                self.assert_cli_error("triage", str(path))

    def test_collect_validation(self):
        with patch.object(xrt, "collect") as collect:
            for owner in ("", "   ", " @@@ ", "@ @", "@ me", "OR", "a OR b", "from:me", "a-b", "é"):
                self.assert_cli_error("collect", "--owner", owner)
            for since in ("2026-02-29", "2026-01-1", "20260201", "2026-13-01", "tomorrow"):
                self.assert_cli_error("collect", "--owner", "me", "--since", since)
            collect.assert_not_called()

    def test_collect_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = ["collect", "--owner", "me_1", "--out", str(Path(tmp, "out"))]
            for failure in (RuntimeError("search failed"), xrt.subprocess.SubprocessError("timeout"), None):
                with patch.object(xrt, "collect", return_value={}, side_effect=failure), \
                        patch.object(xrt, "_atomic_write_text", side_effect=OSError("write failed")):
                    with redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(xrt.main(args), 1)
                    self.assertEqual(err.getvalue(), f"error: {failure or 'write failed'}\n")

    def test_atomic_utf8_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "out")
            xrt._atomic_write_text(path, "中文\n\ud800\n")
            self.assertEqual(path.read_bytes(), "中文\n?\n".encode("utf-8"))

    def test_collect_atomic_output(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(xrt, "collect", return_value={"coverage": {}}) as collect:
            path = Path(tmp, "data", "replies.json")
            with patch.object(xrt.os, "replace", wraps=xrt.os.replace) as replace:
                self.assertEqual(xrt.main(["collect", "--owner", " @Me ", "--since", "2024-02-29", "--out", str(path)]), 0)
            self.assertEqual(collect.call_args.args[:2], ("Me", "2024-02-29"))
            self.assertEqual(replace.call_args.args[1], path)
            self.assertEqual(json.loads(path.read_text()), {"coverage": {}})

    def test_failed_replace_preserves_original_and_removes_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "old")
            path.write_text("old")

            def fail(src, dst):
                self.assertEqual(Path(src).parent, path.parent)
                self.assertEqual(Path(src).read_text(), "new")
                self.assertEqual(path.read_text(), "old")
                raise OSError("failed")

            with patch.object(xrt.os, "replace", side_effect=fail), self.assertRaises(OSError):
                xrt._atomic_write_text(path, "new")
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_text(), "old")

    def test_render_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(xrt, "render_md", side_effect=ValueError):
            with self.assertRaises(ValueError):
                xrt.write_outputs({}, Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_demo_output_matches_original_bytes(self):
        # SHA-256 of the original Markdown and JSON with only the clock fixed.
        hashes = {
            "en": ("78a1d78fe088065f68cb3c62b1842daaee0bd81d8594c0e9a128556293e537b0",
                   "a0ae1b5de846841df61c492b86dd6833f25574f1b75ab3c0dcf2197970ef7d4e"),
            "zh": ("0ed35ba06fe16781f36d68236bb134cfb103cd5692e00b3764434ef6bd03b987",
                   "97005597f1761731b6326502eb1d07849de6869456ec9426242ed5340a441d2d"),
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(xrt, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
            for lang, expected in hashes.items():
                with patch.object(xrt.os, "replace", wraps=xrt.os.replace) as replace:
                    self.assertEqual(xrt.main(["demo", "--lang", lang, "--out-dir", tmp]), 0)
                self.assertEqual(replace.call_count, 2)
                for ext, digest in zip(("md", "json"), expected):
                    self.assertEqual(hashlib.sha256(Path(tmp, "triage." + ext).read_bytes()).hexdigest(), digest, lang)


if __name__ == "__main__":
    unittest.main()
