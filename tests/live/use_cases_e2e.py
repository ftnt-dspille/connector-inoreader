"""
End-to-end proof for the use-case playbook collection "Sample - Inoreader - <version>".

Runs the playbooks on a live FortiSOAR whose "Lab Inoreader" configuration holds a working Inoreader
OAuth grant, then checks each run's summary against what the Inoreader account reports directly.

Write safety: the write cases (subscribe, tag, mark read, file into a folder) act only on a throwaway
subscription that this harness adds and removes. The harness refuses to start if that feed is already
in the account, so it never changes a subscription it did not create. It never runs a playbook against
the whole reading list: the blank-stream case proves the playbook refuses one.

Budget: the run uses about 40 Inoreader API requests. The Pro plan allows 100 per zone per day, so run it
once per day, not in a loop.

A case passes when the run ended in the state the playbook is designed for. A run that ends
"finished with error" is expected when a step failed and the playbook carried on (ignore_errors); the
failing step is named in the check.

Usage:
    python tests/live/use_cases_e2e.py --fsr-alias <pyfsr registry alias> [--config "Lab Inoreader"] \
        [--only "Subscribe: Add Feed and Verify,..."]
"""

import argparse
import sys
import time
import warnings

warnings.filterwarnings("ignore")
from pyfsr.instances import InstanceRegistry  # noqa: E402

COLLECTION_PREFIX = "Sample - Inoreader"
CONNECTOR = "inoreader"
READING_LIST = "user/-/state/com.google/reading-list"
# A public feed used only as the throwaway subscription for the write cases.
THROWAWAY_FEED = "https://blog.python.org/feeds/posts/default"
THROWAWAY_ID = "feed/" + THROWAWAY_FEED
NEVER_FEED = "https://example.org/soar-e2e-never-subscribed.xml"
LABEL = "soar-e2e-review"
FOLDER = "soar-e2e-folder"

TRIAGE = "Triage: Feed Backlog"
SUBSCRIBE = "Subscribe: Add Feed and Verify"
TAG = "Tag: Label and Archive Reviewed Articles"
ORGANISE = "Organise: File Feed Into Folder"


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def text_of(steps):
    out = []
    for s in steps.values():
        res = s.get("result") if isinstance(s, dict) else None
        if isinstance(res, dict) and isinstance(res.get("summary"), str):
            out.append(res["summary"])
    return "\n".join(out)


def run_ok_or_expected_error(r, steps, expected_error_step):
    """Accept 'finished', or 'finished with error' only when the failing step is the expected ignored one."""
    if r.status == "finished":
        return
    failed = [k for k, v in steps.items() if "error" in str(v.get("status", "")).lower()]
    check(
        r.status == "finished with error" and failed and all(f == expected_error_step for f in failed),
        f"run {r.pk} ended {r.status}; failed steps {failed}",
    )


class Ctx:
    def __init__(self, a, fsr):
        self.a, self.fsr = a, fsr
        self.uuids = {}

    def op(self, opname, **params):
        return self.fsr.connectors.execute(CONNECTOR, opname, config=self.a.config, params=params).data

    def run(self, name, **env):
        r = self.fsr.playbooks.run_and_wait(playbook_uuid=self.uuids[name], env=env, timeout=self.a.timeout)
        # Step records are written after the run reports finished, and not all at once. Read until the
        # snapshot holds the End step and a summary, and stops changing between two reads.
        steps, previous = {}, None
        for _ in range(40):
            e = self.fsr.playbooks.run_env(r.pk)
            steps = {k: {"status": v.status, "result": v.result} for k, v in (e.steps or {}).items()}
            snapshot = repr(sorted((k, repr(v)) for k, v in steps.items()))
            if "End" in steps and text_of(steps) and snapshot == previous:
                break
            previous = snapshot
            time.sleep(3)
        return r, steps

    def subscription_ids(self):
        subs = self.op("get_subscriptions") or {}
        return [s.get("id") for s in subs.get("subscriptions", [])]

    def label_count(self):
        items = self.op("get_stream_contents", stream_id=f"user/-/label/{LABEL}", max_records=100)
        return len(items.get("items", []))

    def unread_ids(self, stream_id):
        refs = self.op("get_item_ids", stream_id=stream_id, unread_only=True, max_records=50)
        return refs.get("itemRefs", [])


# ---------------------------------------------------------------------------------------
# Triage (read only)
# ---------------------------------------------------------------------------------------


def c_triage_under(c):
    uc = c.op("get_unread_counts") or {}
    backlog = next((x.get("count", 0) for x in uc.get("unreadcounts", []) if x.get("id") == READING_LIST), 0)
    r, s = c.run(TRIAGE, threshold=1000000000, item_limit=3)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check("under the threshold" in t, f"summary: {t[:300]}")
    check(f"backlog is {backlog} unread" in t, f"direct backlog {backlog} not in summary: {t[:300]}")
    return f"backlog {backlog} under a 1000000000 threshold: no articles pulled"


def c_triage_over(c):
    uc = c.op("get_unread_counts") or {}
    feeds = [
        x for x in uc.get("unreadcounts", []) if x.get("id") != READING_LIST and int(x.get("count", 0)) > 0
    ]
    busiest = max(feeds, key=lambda x: int(x.get("count", 0))) if feeds else None
    r, s = c.run(TRIAGE, threshold=0, item_limit=3)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    t = text_of(s)
    if busiest is None:
        check(
            "under the threshold" in t or "no feed has unread" in t,
            f"no feeds with unread, summary: {t[:300]}",
        )
        return "no feed has unread articles: nothing pulled"
    check(f"Busiest feed: {busiest['id']}" in t, f"busiest feed {busiest['id']} not in summary: {t[:300]}")
    check("Pulled" in t and "newest unread article(s)" in t, f"summary: {t[:300]}")
    return f"busiest feed matched the direct count ({busiest.get('count')} unread); articles pulled"


# ---------------------------------------------------------------------------------------
# Subscribe (writes to the throwaway feed only)
# ---------------------------------------------------------------------------------------


def c_subscribe_new(c):
    r, s = c.run(SUBSCRIBE, feed_url=THROWAWAY_FEED)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check("Subscribed to" in t and "is in the subscription list" in t, f"summary: {t[:300]}")
    check(THROWAWAY_ID in c.subscription_ids(), "throwaway feed not in the account after the add")
    return "throwaway feed added and read back in the subscription list"


def c_subscribe_again(c):
    before = c.subscription_ids()
    r, s = c.run(SUBSCRIBE, feed_url=THROWAWAY_FEED)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    check("Already subscribed to" in text_of(s), f"summary: {text_of(s)[:300]}")
    after = c.subscription_ids()
    check(
        after.count(THROWAWAY_ID) == 1 and len(after) == len(before), "a duplicate subscription was created"
    )
    return "already subscribed: no change, exactly one subscription"


def c_subscribe_not_a_feed(c):
    before = c.subscription_ids()
    r, s = c.run(SUBSCRIBE, feed_url=NEVER_FEED)
    check(r.status in ("finished", "finished with error"), f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check("NOT in the subscription list yet" in t or "Not subscribed to" in t, f"summary: {t[:300]}")
    check(len(c.subscription_ids()) == len(before), "a subscription was created for a non-feed URL")
    return "non-feed URL: playbook reported the feed missing; no subscription created"


# ---------------------------------------------------------------------------------------
# Tag and archive (writes to the throwaway feed only)
# ---------------------------------------------------------------------------------------


def wait_for_unread(c, polls=8, pause=60):
    """A new subscription fills in its first articles after Inoreader fetches the feed. Poll, bounded."""
    for _ in range(polls):
        if c.unread_ids(THROWAWAY_ID):
            return True
        time.sleep(pause)
    return False


def c_tag_ok(c):
    check(wait_for_unread(c), "no unread articles appeared on the throwaway feed within the wait")
    r, s = c.run(TAG, stream_id=THROWAWAY_ID, tag_name=LABEL, max_articles=5, mark_read=False, older_than="")
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check("Tagged" in t and f'with the label "{LABEL}"' in t, f"summary: {t[:300]}")
    check("covers the tagged set" in t, f"verification not confirmed: {t[:300]}")
    check("Marked read: no" in t, f"mark read ran without being asked: {t[:300]}")
    on_label = c.label_count()
    check(on_label >= 1, f"label {LABEL} reads {on_label} articles after tagging")
    return f"tagged unread articles; label reads back {on_label} article(s)"


def c_tag_mark_read(c):
    check(c.unread_ids(THROWAWAY_ID), "no unread articles left on the throwaway feed to mark")
    r, s = c.run(
        TAG,
        stream_id=THROWAWAY_ID,
        tag_name=LABEL,
        max_articles=5,
        mark_read=True,
        older_than="2099-01-01T00:00:00Z",
    )
    check(r.status in ("finished", "finished with error"), f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check("Marked read: yes" in t, f"summary: {t[:300]}")
    check(not c.unread_ids(THROWAWAY_ID), "unread articles remain on the throwaway feed after mark read")
    return "stream marked read up to the date; no unread left on the throwaway feed"


def c_tag_refuses_blank_stream(c):
    before = c.label_count()
    r, s = c.run(
        TAG, stream_id="", tag_name=LABEL, max_articles=5, mark_read=True, older_than="2099-01-01T00:00:00Z"
    )
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    check("no stream was given" in text_of(s), f"summary: {text_of(s)[:300]}")
    check(c.label_count() == before, "the label changed although the stream was blank")
    return "blank stream refused: nothing tagged or marked read"


# ---------------------------------------------------------------------------------------
# Organise (writes to the throwaway feed only)
# ---------------------------------------------------------------------------------------


def c_organise_ok(c):
    r, s = c.run(ORGANISE, feed_url=THROWAWAY_FEED, folder_name=FOLDER)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    t = text_of(s)
    check(f'into the folder "{FOLDER}"' in t and "folder exists on the account" in t, f"summary: {t[:300]}")
    subs = (c.op("get_subscriptions") or {}).get("subscriptions", [])
    mine = [x for x in subs if x.get("id") == THROWAWAY_ID]
    check(
        mine and any(cat.get("id") == f"user/-/label/{FOLDER}" for cat in mine[0].get("categories", [])),
        f"folder not on the subscription: {mine[:1]}",
    )
    return "throwaway feed filed into the folder and read back"


def c_organise_refuses_unsubscribed(c):
    before = c.subscription_ids()
    r, s = c.run(ORGANISE, feed_url=NEVER_FEED, folder_name=FOLDER)
    check(r.status == "finished", f"run {r.pk} ended {r.status}")
    check("NOT filed" in text_of(s), f"summary: {text_of(s)[:300]}")
    check(c.subscription_ids() == before, "the account changed for a feed that is not subscribed")
    return "feed not subscribed: refused to file it; account unchanged"


CASES = [
    (TRIAGE + " (under threshold)", c_triage_under),
    (TRIAGE + " (over threshold)", c_triage_over),
    (SUBSCRIBE, c_subscribe_new),
    (SUBSCRIBE + " (already subscribed)", c_subscribe_again),
    (SUBSCRIBE + " (not a feed)", c_subscribe_not_a_feed),
    (TAG, c_tag_ok),
    (TAG + " (mark read)", c_tag_mark_read),
    (TAG + " (blank stream)", c_tag_refuses_blank_stream),
    (ORGANISE, c_organise_ok),
    (ORGANISE + " (not subscribed)", c_organise_refuses_unsubscribed),
]


def cleanup(c):
    """Remove only what this harness created: the label on the throwaway feed, and the feed itself."""
    try:
        ids = [
            x.get("id")
            for x in c.op("get_item_ids", stream_id=f"user/-/label/{LABEL}", max_records=1000).get(
                "itemRefs", []
            )
        ]
        if ids:
            c.op("edit_tag", item_ids=",".join(ids), remove_custom_tag=LABEL)
    except Exception as e:  # noqa: BLE001
        print(f"cleanup label {LABEL}: {type(e).__name__}: {str(e)[:150]}")
    try:
        if THROWAWAY_ID in c.subscription_ids():
            c.op("edit_subscription", stream_id=THROWAWAY_ID, action="unsubscribe")
    except Exception as e:  # noqa: BLE001
        print(f"cleanup unsubscribe {THROWAWAY_ID}: {type(e).__name__}: {str(e)[:150]}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--fsr-alias", required=True)
    p.add_argument("--config", default="Lab Inoreader")
    p.add_argument("--only")
    p.add_argument("--timeout", type=int, default=300)
    a = p.parse_args()
    fsr = InstanceRegistry.load().client(a.fsr_alias)
    c = Ctx(a, fsr)
    cols = fsr.get("/api/3/workflow_collections", params={"name$like": f"{COLLECTION_PREFIX}%", "$limit": 10})
    newest = sorted(cols["hydra:member"], key=lambda x: x["name"])
    check(newest, "sample collection not installed")
    wfs = fsr.get(
        "/api/3/workflows",
        params={"collection": newest[-1]["@id"], "$limit": 100, "$export": "false", "$fields": "name,uuid"},
    )
    c.uuids = {w["name"]: w["uuid"] for w in wfs["hydra:member"]}
    check(
        THROWAWAY_ID not in c.subscription_ids(),
        "the throwaway feed is already in the account; refusing to touch an existing subscription",
    )
    only = {x.strip() for x in a.only.split(",")} if a.only else None
    results = []
    fsr.system_settings.set_playbook_debug_logging(True)
    try:
        for name, fn in CASES:
            if only and name not in only and name.split(" (")[0] not in only:
                continue
            t0 = time.time()
            try:
                ev = fn(c)
                results.append((name, "PASS", f"{ev} [{time.time() - t0:.0f}s]"))
            except Exception as e:  # noqa: BLE001
                results.append((name, "FAIL", f"{type(e).__name__}: {e}"[:500]))
            print(f"{results[-1][1]:<5} {name}: {results[-1][2]}", flush=True)
    finally:
        cleanup(c)
        fsr.system_settings.set_playbook_debug_logging(False)
    fails = [r for r in results if r[1] == "FAIL"]
    print(f"\n{sum(r[1] == 'PASS' for r in results)} passed, {len(fails)} failed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
