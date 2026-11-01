#!/usr/bin/env python3
"""媒体保留期单测：旧删新留、失败记录、async_map、坏行、幂等。无需联网，不碰真实 data/。"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

NOW = 1_800_000_000
TTL = 86400
OLD = NOW - 2 * TTL


def run():
    tmp = tempfile.mkdtemp()
    data = os.path.join(tmp, "data")
    media = os.path.join(data, "media")
    os.makedirs(media)

    def touch(name, ts):
        p = os.path.join(media, name)
        with open(p, "wb") as f:
            f.write(b"fake")
        os.utime(p, (ts, ts))

    touch("old_success.png", OLD)
    touch("new_success.png", NOW)
    touch("fresh_touched.png", NOW)  # 记录旧、图新：保守规则，图与记录都留
    jobs = [
        {"id": "old_success", "created": OLD, "status": "success"},
        {"id": "new_success", "created": NOW, "status": "success"},
        {"id": "old_failed", "created": OLD, "status": "failed"},
        {"id": "new_failed", "created": NOW, "status": "failed"},
        {"id": "fresh_touched", "created": OLD, "status": "success"},
    ]
    with open(os.path.join(data, "jobs.jsonl"), "w", encoding="utf-8") as f:
        for r in jobs:
            f.write(json.dumps(r) + "\n")
        f.write("this is not json\n")
    amap = {
        "a_old_done": {"created": OLD, "status": "done"},
        "a_old_proc": {"created": OLD, "status": "processing"},
        "a_new": {"created": NOW, "status": "done"},
    }
    with open(os.path.join(data, "async_map.json"), "w", encoding="utf-8") as f:
        json.dump(amap, f)

    got = main._cleanup_expired_media(data_dir=data, ttl_s=TTL, now=NOW)
    assert got == (1, 2, 1), f"counts {got} != (1, 2, 1)"
    assert not os.path.exists(os.path.join(media, "old_success.png")), "old media not deleted"
    assert os.path.exists(os.path.join(media, "new_success.png")), "new media wrongly deleted"
    assert os.path.exists(os.path.join(media, "fresh_touched.png")), "fresh-touched media wrongly deleted"
    with open(os.path.join(data, "jobs.jsonl"), encoding="utf-8") as f:
        lines = f.readlines()
    ids = []
    for ln in lines:
        try:
            ids.append(json.loads(ln)["id"])
        except Exception:
            ids.append("<badline>")
    assert ids == ["new_success", "new_failed", "fresh_touched", "<badline>"], f"jobs left {ids}"
    with open(os.path.join(data, "async_map.json"), encoding="utf-8") as f:
        m = json.load(f)
    assert sorted(m.keys()) == ["a_new", "a_old_proc"], f"async left {sorted(m.keys())}"
    got2 = main._cleanup_expired_media(data_dir=data, ttl_s=TTL, now=NOW)
    assert got2 == (0, 0, 0), f"second run not idempotent: {got2}"
    print("media-ttl: all assertions pass (1 img deleted, 2 jobs pruned, 1 async pruned, 2nd run 0)")


if __name__ == "__main__":
    run()
